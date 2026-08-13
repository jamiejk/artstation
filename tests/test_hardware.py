import tempfile
import unittest
from pathlib import Path

from server import hardware


class FakeSerialPort:
    def __init__(self, responses):
        self.responses = list(responses)
        self.writes = []

    def write(self, data):
        self.writes.append(data.decode("ascii"))

    def readline(self):
        if not self.responses:
            return b""
        return (self.responses.pop(0) + "\n").encode("ascii")


class HardwareProtocolTests(unittest.TestCase):
    def test_step_conversion_round_trips_xy_mm(self):
        axis_1, axis_2 = hardware.xy_mm_to_steps(25.4, 12.7)
        xy = hardware.steps_to_xy_mm(axis_1, axis_2)

        self.assertAlmostEqual(xy["x_mm"], 25.4, places=3)
        self.assertAlmostEqual(xy["y_mm"], 12.7, places=3)

    def test_direct_pen_servo_writes_expected_standard_commands(self):
        # SC4, SC5, SC11, SC12, SC8, SC9, SR, SP
        port = FakeSerialPort(["OK"] * 8)

        with tempfile.TemporaryDirectory() as tmpdir:
            config = Path(tmpdir) / "axidraw_servo_conf.py"
            config.write_text("servo_min = 9000\nservo_max = 28500\n", encoding="utf-8")
            result = hardware.run_pen_servo_on_port(
                port,
                axicli_config=config,
                raised=False,
                up_pos=100,
                down_pos=0,
                raise_rate=100,
                lower_rate=20,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["method"], "direct_ebb")
        self.assertEqual(
            port.writes[:7],
            [
                "SC,4,28500\r",
                "SC,5,9000\r",
                "SC,11,2340\r",
                "SC,12,468\r",
                "SC,8,8\r",
                "SC,9,3\r",
                "SR,60000,1\r",
            ],
        )
        self.assertTrue(port.writes[7].startswith("SP,0,"))
        self.assertTrue(port.writes[7].endswith(",1\r"))

    def test_pen_to_height_sets_absolute_pwm(self):
        port = FakeSerialPort(["OK"] * 8)
        with tempfile.TemporaryDirectory() as tmpdir:
            config = Path(tmpdir) / "axidraw_servo_conf.py"
            config.write_text("servo_min = 7000\nservo_max = 30600\n", encoding="utf-8")
            result = hardware.run_pen_to_height_on_port(
                port,
                axicli_config=config,
                height=50,
                from_height=100,
                rate_percent=100,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["height"], 50.0)
        # mid of 7000..30600
        self.assertEqual(result["pwm"], 18800)
        self.assertEqual(port.writes[0], "SC,4,18800\r")
        self.assertEqual(port.writes[1], "SC,5,18800\r")
        self.assertTrue(port.writes[-1].startswith("SP,0,"))

    def test_move_to_bed_target_sends_sm_and_returns_updated_position(self):
        axis_1, axis_2 = hardware.xy_mm_to_steps(25.4, 0.0)
        # QS before SM (pre-check), SM OK, QG idle, QS after SM (post-check)
        port = FakeSerialPort(
            [
                "0,0",
                "OK",  # QS before
                "OK",  # SM
                "0",  # QG idle
                f"{axis_1},{axis_2}",
                "OK",  # QS after
            ]
        )

        result = hardware.move_to_bed_target_on_port(
            port,
            {"x_mm": 25.4, "y_mm": 0.0},
            current_position={"x_mm": 0.0, "y_mm": 0.0},
            bed_delta_to_raw_delta=lambda x, y: {"x_mm": x, "y_mm": y},
            validate_bed_target=lambda x, y: (x, y),
            update_position=lambda _a1, _a2, raw: raw,
            speed_mm_s=25.4,
        )

        self.assertEqual(port.writes[0], "QS\r")
        self.assertEqual(port.writes[1], f"SM,1000,{axis_1},{axis_2}\r")
        self.assertEqual(port.writes[2], "QG\r")
        self.assertEqual(port.writes[3], "QS\r")
        self.assertEqual(result, {"x_mm": 25.4, "y_mm": 0.0})

    def test_long_diagonal_move_uses_single_sm_not_l_path(self):
        # Formerly forced into H-then-V when distance > 50 mm; both axes should
        # ride one SM so manual/dip travel is not clunky.
        axis_1, axis_2 = hardware.xy_mm_to_steps(60.0, 80.0)
        port = FakeSerialPort(
            [
                "0,0",
                "OK",  # QS before
                "OK",  # SM
                "0",  # QG idle
                f"{axis_1},{axis_2}",
                "OK",  # QS after
            ]
        )

        result = hardware.move_to_bed_target_on_port(
            port,
            {"x_mm": 60.0, "y_mm": 80.0},
            current_position={"x_mm": 0.0, "y_mm": 0.0},
            bed_delta_to_raw_delta=lambda x, y: {"x_mm": x, "y_mm": y},
            validate_bed_target=lambda x, y: (x, y),
            update_position=lambda _a1, _a2, raw: raw,
            speed_mm_s=100.0,
        )

        sm_writes = [w for w in port.writes if w.startswith("SM,")]
        self.assertEqual(len(sm_writes), 1)
        self.assertIn(f",{axis_1},{axis_2}\r", sm_writes[0])
        self.assertAlmostEqual(result["x_mm"], 60.0, places=6)
        self.assertAlmostEqual(result["y_mm"], 80.0, places=6)

    def test_plan_sm_duration_respects_max_step_rate_on_diagonal(self):
        # Many steps in a short bed distance (45° style) must stretch duration.
        duration = hardware.plan_sm_duration_ms(
            0,
            50_000,
            distance_mm=100.0,
            speed_mm_s=200.0,
        )
        self.assertGreaterEqual(duration, int(__import__("math").ceil(50_000 / hardware.EBB_MAX_STEP_RATE_PER_MS)))
        self.assertLessEqual(50_000 / duration, hardware.EBB_MAX_STEP_RATE_PER_MS)

    def test_plan_sm_duration_uses_bed_speed_when_under_rate_cap(self):
        duration = hardware.plan_sm_duration_ms(
            800,
            800,
            distance_mm=50.0,
            speed_mm_s=50.0,
        )
        self.assertEqual(duration, 1000)

    def test_read_step_position_raises_on_empty_response(self):
        port = FakeSerialPort(["", "OK"])
        with self.assertRaises(RuntimeError) as ctx:
            hardware.read_step_position(port)
        self.assertIn("Unexpected QS response", str(ctx.exception))

    def test_read_step_position_raises_on_non_numeric_response(self):
        port = FakeSerialPort(["abc,def", "OK"])
        with self.assertRaises(RuntimeError) as ctx:
            hardware.read_step_position(port)
        self.assertIn("Unexpected QS response", str(ctx.exception))
        self.assertIn("abc,def", str(ctx.exception))

    def test_read_step_position_raises_on_missing_comma(self):
        port = FakeSerialPort(["12345", "OK"])
        with self.assertRaises(RuntimeError) as ctx:
            hardware.read_step_position(port)
        self.assertIn("Unexpected QS response", str(ctx.exception))

    def test_read_step_position_succeeds_on_valid_response(self):
        port = FakeSerialPort(["1000,2000", "OK"])
        axis_1, axis_2, xy = hardware.read_step_position(port)
        self.assertEqual(axis_1, 1000)
        self.assertEqual(axis_2, 2000)
        self.assertIn("x_mm", xy)
        self.assertIn("y_mm", xy)


if __name__ == "__main__":
    unittest.main()
