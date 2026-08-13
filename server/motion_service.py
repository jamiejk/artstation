"""Bed-relative motion, pen commands, ink-dip cycles, and homing.

Owns operator/job motion paths (jog moves, Home return, dip circles) and manual pen command fallbacks. Coordinates runtime state via the server namespace.
"""

from __future__ import annotations

import subprocess
import serial
import time
import math
from pathlib import Path
from fastapi import HTTPException

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import hardware
    from server import timing_log
except ImportError:
    import hardware
    import timing_log

def run_axicli_pen_manual(
    *,
    raised: bool,
    up_pos: int,
    down_pos: int,
    raise_rate: int,
    lower_rate: int,
    delay_up_ms: int,
    delay_down_ms: int,
) -> dict:
    if not (0 <= up_pos <= 100 and 0 <= down_pos <= 100):
        raise ValueError("AxiCLI manual pen commands require pen positions between 0 and 100")
    cmd = srv.axicli_cmd() + [
        "--mode",
        "manual",
        "--manual_cmd",
        "raise_pen" if raised else "lower_pen",
        "--port",
        srv.PLOTTER_PORT,
        "--pen_pos_up",
        str(up_pos),
        "--pen_pos_down",
        str(down_pos),
        "--pen_rate_raise",
        str(raise_rate),
        "--pen_rate_lower",
        str(lower_rate),
        "--pen_delay_up",
        str(delay_up_ms),
        "--pen_delay_down",
        str(delay_down_ms),
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return {
        "ok": proc.returncode == 0,
        "position": "up" if raised else "down",
        "method": "axicli_manual",
        "returncode": proc.returncode,
        "output": proc.stdout,
    }


def run_pen_manual_direct_first(
    *,
    raised: bool,
    up_pos: int,
    down_pos: int,
    raise_rate: int,
    lower_rate: int,
    delay_up_ms: int,
    delay_down_ms: int,
) -> dict:
    try:
        with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
            return srv._run_pen_servo_on_port_locked(
                port,
                raised=raised,
                up_pos=up_pos,
                down_pos=down_pos,
                raise_rate=raise_rate,
                lower_rate=lower_rate,
                delay_up_ms=delay_up_ms,
                delay_down_ms=delay_down_ms,
            )
    except Exception as direct_exc:
        fallback = srv.run_axicli_pen_manual(
            raised=raised,
            up_pos=up_pos,
            down_pos=down_pos,
            raise_rate=raise_rate,
            lower_rate=lower_rate,
            delay_up_ms=delay_up_ms,
            delay_down_ms=delay_down_ms,
        )
        fallback["fallback_from"] = "direct_ebb"
        fallback["direct_error"] = repr(direct_exc)
        return fallback


def run_control_command(cmd: list[str]) -> dict:
    srv.require_hardware_idle()
    with srv.hardware_lock:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "command": cmd,
        "output": proc.stdout,
    }


def run_manual_command(manual_cmd: str, extra: list[str] | None = None) -> dict:
    cmd = srv.manual_command_cmd(manual_cmd, extra)
    result = srv.run_control_command(cmd)
    if not result["ok"]:
        raise HTTPException(status_code=500, detail=result)
    return result


def manual_command_cmd(manual_cmd: str, extra: list[str] | None = None) -> list[str]:
    cmd = srv.axicli_cmd() + [
        "--mode",
        "manual",
        "--manual_cmd",
        manual_cmd,
        "--port",
        srv.PLOTTER_PORT,
    ]
    if extra:
        cmd.extend(extra)
    return cmd


def try_return_home_after_abandoned_plot(*, reason: str, prior_status: str | None) -> dict | None:
    """Best-effort Home after cancelling/deleting a mid-plot job.

    Returns ``None`` when the prior status does not need a home move.
    Never raises: cancel/delete already committed; the operator still gets a
    structured home result (ok or error) so the UI can report a failed walk.
    """
    if prior_status not in srv.ABANDONED_PLOT_HOME_STATUSES:
        return None
    try:
        result = srv.checked_return_home()
        return {
            "attempted": True,
            "ok": True,
            "reason": reason,
            "prior_status": prior_status,
            **result,
        }
    except HTTPException as exc:
        return {
            "attempted": True,
            "ok": False,
            "reason": reason,
            "prior_status": prior_status,
            "status_code": exc.status_code,
            "error": exc.detail,
        }
    except Exception as exc:  # pragma: no cover - defensive
        return {
            "attempted": True,
            "ok": False,
            "reason": reason,
            "prior_status": prior_status,
            "error": repr(exc),
        }


def checked_return_home() -> dict:
    srv.require_hardware_idle()
    home = srv.current_home_position()

    actions = []
    pen_defaults = srv.current_pen_settings()
    plot_defaults = srv.current_plot_settings()
    # Keep the telemetry poller off the port for the whole home move so it
    # cannot clobber a mid-move QS read, and so the post-move cache publish
    # remains authoritative until the grace window ends.
    srv.mark_manual_hardware_priority(8.0 + srv.MANUAL_HARDWARE_PRIORITY_GRACE_S)

    with srv.hardware_lock:
        try:
            with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
                srv.require_cached_high_resolution_motors(port)
                pen_up, pen_ack = srv.serial_query(port, "QP\r")
                actions.append(
                    {
                        "action": "check_pen",
                        "pen_up": pen_up == "1",
                        "raw": pen_up,
                        "ack": pen_ack,
                    }
                )

                if pen_up != "1":
                    raise_result = srv._run_pen_servo_on_port_locked(
                        port,
                        raised=True,
                        up_pos=pen_defaults["pen_pos_up"],
                        down_pos=pen_defaults["pen_pos_down"],
                        raise_rate=plot_defaults.get("pen_rate_raise", srv.DEFAULT_PEN_RATE_RAISE),
                        lower_rate=srv.DEFAULT_PEN_RATE_LOWER,
                        delay_up_ms=plot_defaults.get("pen_delay_up", srv.DEFAULT_PEN_DELAY_UP),
                        delay_down_ms=plot_defaults.get("pen_delay_down", srv.DEFAULT_PEN_DELAY_DOWN),
                    )
                    raise_result["action"] = "raise_pen"
                    actions.append(raise_result)

                actual = srv._move_to_bed_target_on_port_locked(
                    port,
                    home,
                    speed_mm_s=min(srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S, 120.0),
                )
                actions.append({"action": "move_home", "ok": True, "home_position": home, "actual_position": actual})
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail={"actions": actions, "error": repr(exc)}) from exc

    home_error_mm = math.hypot(actual["x_mm"] - home["x_mm"], actual["y_mm"] - home["y_mm"])

    if home_error_mm > 0.5:
        raise HTTPException(
            status_code=500,
            detail={
                "message": "Controller did not return to the saved home position",
                "home_position": home,
                "actual_position": actual,
                "error_mm": round(home_error_mm, 4),
                "actions": actions,
            },
        )

    srv.mark_manual_hardware_priority(srv.MANUAL_HARDWARE_PRIORITY_GRACE_S)
    return {
        "ok": True,
        "pen_was_up": actions[0]["pen_up"],
        "raised_pen": any(action["action"] == "raise_pen" for action in actions),
        "position_estimate": actual,
        "home_position": home,
        "home_error_mm": round(home_error_mm, 4),
        "actions": actions,
    }


def _move_to_bed_target_on_port_locked(
    port: serial.Serial,
    target: dict,
    *,
    speed_mm_s: float,
    log=None,
) -> dict:
    _axis_1, _axis_2, raw_current = srv.read_step_position(port)
    current = srv.current_position_estimate(raw_current)
    if current is None:
        raise RuntimeError("Could not calculate current position")

    def update_position(axis_1: int, axis_2: int, raw_after: dict) -> dict:
        actual = srv.current_position_estimate(raw_after)
        if actual is None:
            raise RuntimeError("Could not calculate position after movement")
        with srv.position_lock:
            srv.set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
            srv.save_position_offset_unlocked()
        # Push QS into the telemetry cache immediately. Home / paper-align /
        # ink-well paths hold the serial port, so the poller would otherwise
        # keep serving pre-move step counters and the blue @ would freeze.
        srv.publish_step_position_to_cache(axis_1, axis_2, raw_after)
        return actual

    return hardware.move_to_bed_target_on_port(
        port,
        target,
        current_position=current,
        bed_delta_to_raw_delta=srv.bed_delta_to_raw_delta,
        validate_bed_target=srv.validate_bed_target,
        update_position=update_position,
        speed_mm_s=speed_mm_s,
        log=log,
    )


def _move_to_bed_target_locked(target: dict, *, speed_mm_s: float, log) -> dict:
    with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
        srv.require_enabled_high_resolution_motors(port)
        return srv._move_to_bed_target_on_port_locked(port, target, speed_mm_s=speed_mm_s, log=log)


def current_hardware_bed_position_locked(*, allow_job_motor_enable: bool = False, log=None) -> dict:
    with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
        if allow_job_motor_enable:
            srv.ensure_enabled_high_resolution_motors_for_job(port, log=log)
        else:
            srv.require_enabled_high_resolution_motors(port)
        _axis_1, _axis_2, raw_current = srv.read_step_position(port)
    current = srv.current_position_estimate(raw_current)
    if current is None:
        raise RuntimeError("Could not calculate current hardware position")
    with srv.position_lock:
        srv.set_current_position_unlocked(current["x_mm"], current["y_mm"])
        srv.save_position_offset_unlocked()
    return current


def align_job_to_plot_origin(job: dict, log) -> dict | None:
    origin = job.get("plot_origin")
    if not isinstance(origin, dict):
        return None
    target_x, target_y = srv.validate_bed_target(origin["x_mm"], origin["y_mm"])
    pen_defaults = srv.current_pen_settings()
    plot_defaults = srv.current_plot_settings()
    log.write(
        f"\nAligning job origin to paper: ({target_x:.3f}, {target_y:.3f}) "
        f"anchor={origin.get('anchor', '-')}\n"
    )
    log.flush()

    with srv.hardware_lock:
        with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
            srv.require_cached_high_resolution_motors(port)
            srv._run_pen_servo_on_port_locked(
                port,
                raised=True,
                up_pos=pen_defaults["pen_pos_up"],
                down_pos=pen_defaults["pen_pos_down"],
                raise_rate=plot_defaults.get("pen_rate_raise", srv.DEFAULT_PEN_RATE_RAISE),
                lower_rate=srv.DEFAULT_PEN_RATE_LOWER,
                delay_up_ms=plot_defaults.get("pen_delay_up", srv.DEFAULT_PEN_DELAY_UP),
                delay_down_ms=plot_defaults.get("pen_delay_down", srv.DEFAULT_PEN_DELAY_DOWN),
                label="Raise pen before paper-origin alignment",
                log=log,
            )
            actual = srv._move_to_bed_target_on_port_locked(
                port,
                {"x_mm": target_x, "y_mm": target_y},
                speed_mm_s=min(srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S, 120.0),
                log=log,
            )
            response = srv.raw_command(port, "CS\r")
            if not response.startswith("OK"):
                raise RuntimeError(f"Unexpected CS response while aligning job origin: {response!r}")

    with srv.position_lock:
        srv.position_offset["x_mm"] = target_x
        srv.position_offset["y_mm"] = target_y
        srv.set_home_position_unlocked(target_x, target_y)
        srv.set_current_position_unlocked(target_x, target_y)
        srv.save_position_offset_unlocked()

    result = {
        "requested_position": {"x_mm": target_x, "y_mm": target_y},
        "actual_before_zero": actual,
        "controller_zero_response": response,
    }
    srv.update_job(job["id"], last_origin_alignment=result)
    return result


def _sm_bed_delta_on_port(
    port: serial.Serial,
    delta_x: float,
    delta_y: float,
    *,
    speed_mm_s: float,
) -> dict:
    """Drive a bed-frame delta with one smooth SM (true diagonal when both axes move).

    Duration is planned with the EBB step-rate cap so high manual speeds do not
    send over-rate commands (which get ignored or grind).
    """
    distance = math.hypot(delta_x, delta_y)
    _a1_before, _a2_before, raw_before = srv.read_step_position(port)
    if distance < 0.001:
        return raw_before

    raw_delta = srv.bed_delta_to_raw_delta(delta_x, delta_y)
    axis_1_delta, axis_2_delta = srv.xy_mm_to_steps(raw_delta["x_mm"], raw_delta["y_mm"])
    duration_ms = hardware.plan_sm_duration_ms(
        axis_1_delta,
        axis_2_delta,
        distance_mm=distance,
        speed_mm_s=speed_mm_s,
    )
    response = srv.raw_command(port, f"SM,{duration_ms},{axis_1_delta},{axis_2_delta}\r")
    if not response.startswith("OK"):
        raise RuntimeError(f"EBB move failed: {response!r}")
    srv.wait_for_motion_idle(port, max(2.0, duration_ms / 1000.0 + 1.0))
    axis_1_after, axis_2_after, raw_after = srv.read_step_position(port)

    if max(abs(axis_1_delta), abs(axis_2_delta)) >= 80:
        d1 = axis_1_after - _a1_before
        d2 = axis_2_after - _a2_before
        if d1 == 0 and d2 == 0:
            raise RuntimeError(
                "EBB accepted SM but step counters did not change "
                f"(commanded steps {axis_1_delta},{axis_2_delta} over {duration_ms} ms). "
                "Motors may be disabled, stalled, or the move was ignored as over-rate."
            )
        tol = max(40, int(0.05 * max(abs(axis_1_delta), abs(axis_2_delta))))
        if abs(d1 - axis_1_delta) > tol or abs(d2 - axis_2_delta) > tol:
            raise RuntimeError(
                "EBB move step mismatch: "
                f"commanded ({axis_1_delta}, {axis_2_delta}), "
                f"observed ({d1}, {d2}), tol={tol}. "
                "Position tracking would drift; recalibrate if this persists."
            )
    return raw_after


def _run_bed_delta_locked(
    port: serial.Serial,
    delta_x: float,
    delta_y: float,
    *,
    speed_mm_s: float,
) -> None:
    """Move by a bed delta in one smooth SM (true diagonal when both axes move)."""
    distance = math.hypot(delta_x, delta_y)
    if distance < 0.001:
        return
    srv._sm_bed_delta_on_port(port, delta_x, delta_y, speed_mm_s=speed_mm_s)


def _run_dip_circles_on_port_locked(port: serial.Serial, job: dict, log) -> dict:
    well = job["ink_well"]
    count = int(well.get("dip_circle_count", 0) or 0)
    diameter_mm = float(well.get("dip_circle_diameter_mm", 0.0) or 0.0)
    if count <= 0 or diameter_mm <= 0:
        return {"count": 0, "diameter_mm": diameter_mm}

    centre = well["centre"]
    centre_x, centre_y = srv.validate_bed_target(centre["x_mm"], centre["y_mm"])
    radius_mm = diameter_mm / 2.0
    segments = max(8, int(srv.DIP_CIRCLE_SEGMENTS))
    speed_mm_s = min(srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S, max(1.0, srv.DIP_CIRCLE_SPEED_MM_S))
    targets: list[tuple[float, float]] = [(centre_x + radius_mm, centre_y)]
    for _circle in range(count):
        for segment in range(1, segments + 1):
            theta = (math.tau * segment) / segments
            targets.append(
                (
                    centre_x + radius_mm * math.cos(theta),
                    centre_y + radius_mm * math.sin(theta),
                )
            )
    targets.append((centre_x, centre_y))
    for target_x, target_y in targets:
        srv.validate_bed_target(target_x, target_y)

    log.write(
        f"Dip circle agitation: {count} circle(s), diameter={diameter_mm:.1f} mm, "
        f"speed={speed_mm_s:.1f} mm/s\n"
    )
    log.flush()

    for target_x, target_y in targets:
        # Re-read QS each leg so any shortfall cannot compound across the circle.
        _a1, _a2, raw_now = srv.read_step_position(port)
        here = srv.current_position_estimate(raw_now)
        if here is None:
            raise RuntimeError("Could not read position during dip circles")
        srv._run_bed_delta_locked(
            port,
            target_x - here["x_mm"],
            target_y - here["y_mm"],
            speed_mm_s=speed_mm_s,
        )
    axis_1_after, axis_2_after, raw_after = srv.read_step_position(port)

    actual = srv.current_position_estimate(raw_after)
    if actual is None:
        actual = {"x_mm": centre_x, "y_mm": centre_y}
    with srv.position_lock:
        srv.set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
        srv.save_position_offset_unlocked()
    srv.publish_step_position_to_cache(axis_1_after, axis_2_after, raw_after)
    return {
        "count": count,
        "diameter_mm": diameter_mm,
        "actual_position": actual,
    }


def _run_dip_circles_locked(job: dict, log) -> dict:
    with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
        srv.require_enabled_high_resolution_motors(port)
        return srv._run_dip_circles_on_port_locked(port, job, log)


def execute_dip_cycle(job: dict, log, *, return_position: dict | None = None) -> dict:
    cycle_start = timing_log.monotonic()
    well = job.get("ink_well")
    if not job.get("auto_dip_enabled") or not well:
        raise RuntimeError("Automatic dipping is not configured for this job")

    if return_position is None:
        return_position = srv.current_software_position()

    speed_mm_s = min(
        srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S,
        float(well.get("travel_speed_mm_s", srv.DEFAULT_INK_WELL_TRAVEL_SPEED_MM_S)),
    )
    with srv.hardware_lock:
        with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
            phase_start = timing_log.monotonic()
            srv.ensure_enabled_high_resolution_motors_for_job(port, log=log)
            srv._run_dip_servo_on_port_locked(port, job, raised=True, log=log)
            timing_log.write_timing(log, "dip_clearance_raise", phase_start, job_id=job.get("id"))
            srv.update_job(job["id"], dip_return_position=dict(return_position))
            phase_start = timing_log.monotonic()
            srv._move_to_bed_target_on_port_locked(port, well["centre"], speed_mm_s=speed_mm_s, log=log)
            timing_log.write_timing(log, "dip_travel_to_well", phase_start, job_id=job.get("id"))
            phase_start = timing_log.monotonic()
            srv._run_dip_servo_on_port_locked(port, job, raised=False, log=log)
            circle_result = srv._run_dip_circles_on_port_locked(port, job, log)
            time.sleep(well["dwell_ms"] / 1000.0)
            timing_log.write_timing(
                log,
                "dip_load_pen",
                phase_start,
                job_id=job.get("id"),
                dwell_ms=well.get("dwell_ms"),
                circles=circle_result.get("count"),
            )
            phase_start = timing_log.monotonic()
            srv._run_dip_servo_on_port_locked(port, job, raised=True, log=log)
            if well.get("drip_dwell_ms", 0):
                time.sleep(well["drip_dwell_ms"] / 1000.0)
            timing_log.write_timing(
                log,
                "dip_raise_after_load",
                phase_start,
                job_id=job.get("id"),
                drip_dwell_ms=well.get("drip_dwell_ms", 0),
            )
            phase_start = timing_log.monotonic()
            actual = srv._move_to_bed_target_on_port_locked(port, return_position, speed_mm_s=speed_mm_s, log=log)
            timing_log.write_timing(log, "dip_return_to_plot", phase_start, job_id=job.get("id"))
            # Final QS snapshot so the blue @ matches the metal after the cycle.
            axis_1_end, axis_2_end, raw_end = srv.read_step_position(port)
            actual = srv.current_position_estimate(raw_end) or actual
            with srv.position_lock:
                srv.set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
                srv.save_position_offset_unlocked()
            srv.publish_step_position_to_cache(axis_1_end, axis_2_end, raw_end)

    error_mm = math.hypot(
        actual["x_mm"] - return_position["x_mm"],
        actual["y_mm"] - return_position["y_mm"],
    )
    if error_mm > 0.5:
        raise RuntimeError(f"Dip return verification failed with {error_mm:.4f} mm error")
    result = {
        "return_position": dict(return_position),
        "actual_position": actual,
        "return_error_mm": round(error_mm, 4),
        "dip_circles": circle_result,
    }
    result["timing"] = timing_log.write_timing(
        log,
        "dip_cycle_total",
        cycle_start,
        job_id=job.get("id"),
        return_error_mm=result["return_error_mm"],
    )
    return result


def attempt_dip_clearance_raise(job: dict, log) -> None:
    try:
        with srv.hardware_lock:
            srv._run_dip_servo_locked(job, raised=True, log=log)
    except Exception as exc:
        log.write(f"Emergency clearance raise also failed: {exc!r}\n")
        log.flush()


def attempt_pause_clearance_raise(job: dict, log) -> dict:
    """Raise to the dedicated pause clearance after AxiDraw releases the port."""
    pen_defaults = srv.current_pen_settings()
    plot_defaults = srv.current_plot_settings()
    clearance_pos = srv.validate_pen_position(
        pen_defaults.get("pause_clearance_pos", srv.DEFAULT_PAUSE_CLEARANCE_POS),
        "pause_clearance_pos",
    )
    try:
        with srv.hardware_lock:
            result = srv.run_pen_manual_direct_first(
                raised=True,
                up_pos=clearance_pos,
                down_pos=int(job.get("pen_pos_down", pen_defaults["pen_pos_down"])),
                raise_rate=int(job.get("pen_rate_raise", plot_defaults["pen_rate_raise"])),
                lower_rate=srv.DEFAULT_PEN_RATE_LOWER,
                delay_up_ms=int(job.get("pen_delay_up", plot_defaults["pen_delay_up"])),
                delay_down_ms=int(job.get("pen_delay_down", plot_defaults["pen_delay_down"])),
            )
        if not result.get("ok"):
            raise RuntimeError(f"Pause clearance command failed: {result!r}")
        log.write(f"Pause safety lift completed at clearance position {clearance_pos}.\n")
        log.flush()
        return {"ok": True, "position": clearance_pos, "method": result.get("method")}
    except Exception as exc:
        log.write(f"WARNING: Pause safety lift failed: {exc!r}\n")
        log.flush()
        return {"ok": False, "position": clearance_pos, "error": repr(exc)}


def return_from_failed_dip_without_loading_ink(job: dict, log, return_position: dict) -> dict:
    with srv.hardware_lock:
        well = job.get("ink_well") or {}
        speed_mm_s = min(
            srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S,
            float(well.get("travel_speed_mm_s", srv.DEFAULT_INK_WELL_TRAVEL_SPEED_MM_S)),
        )
        with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
            srv.ensure_enabled_high_resolution_motors_for_job(port, log=log)
            srv._run_dip_servo_on_port_locked(port, job, raised=True, log=log)
            actual = srv._move_to_bed_target_on_port_locked(port, return_position, speed_mm_s=speed_mm_s, log=log)
    error_mm = math.hypot(
        actual["x_mm"] - return_position["x_mm"],
        actual["y_mm"] - return_position["y_mm"],
    )
    if error_mm > 0.5:
        raise RuntimeError(f"Skip-dip return verification failed with {error_mm:.4f} mm error")
    return {
        "return_position": dict(return_position),
        "actual_position": actual,
        "return_error_mm": round(error_mm, 4),
        "skipped": True,
    }


def return_home(log) -> int:
    """
    Return to the start/home position after a layer.

    This uses the direct EBB motion path so job cleanup follows the same
    calibrated bed-coordinate model as browser Home and ink-well movement.
    """
    with srv.position_lock:
        home = dict(srv.home_position) if srv.home_position is not None else None
    if home is None:
        log.write("Cannot return home: calibrate the plotter first.\n")
        log.flush()
        return 1

    log.write("\nReturning to start/home:\n")
    log.flush()

    with srv.hardware_lock:
        try:
            with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
                srv.require_cached_high_resolution_motors(port)
                pen_up, pen_ack = srv.serial_query(port, "QP\r")

                log.write(f"Pen state before homing: {'up' if pen_up == '1' else 'down'}")
                if pen_ack:
                    log.write(f" ({pen_ack})")
                log.write("\n")

                if pen_up != "1":
                    pen_defaults = srv.current_pen_settings()
                    plot_defaults = srv.current_plot_settings()
                    srv._run_pen_servo_on_port_locked(
                        port,
                        raised=True,
                        up_pos=pen_defaults["pen_pos_up"],
                        down_pos=pen_defaults["pen_pos_down"],
                        raise_rate=plot_defaults.get("pen_rate_raise", srv.DEFAULT_PEN_RATE_RAISE),
                        lower_rate=srv.DEFAULT_PEN_RATE_LOWER,
                        delay_up_ms=plot_defaults.get("pen_delay_up", srv.DEFAULT_PEN_DELAY_UP),
                        delay_down_ms=plot_defaults.get("pen_delay_down", srv.DEFAULT_PEN_DELAY_DOWN),
                        label="Raise pen before homing",
                        log=log,
                    )

                actual = srv._move_to_bed_target_on_port_locked(
                    port,
                    home,
                    speed_mm_s=min(srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S, 120.0),
                    log=log,
                )
            home_error_mm = math.hypot(actual["x_mm"] - home["x_mm"], actual["y_mm"] - home["y_mm"])
            if home_error_mm > 0.5:
                log.write(
                    f"Home verification failed: expected {home}, actual {actual}, "
                    f"error={home_error_mm:.4f} mm\n"
                )
                log.flush()
                return 1
        except (serial.SerialException, RuntimeError, ValueError) as exc:
            log.write(f"Could not return home: {exc}\n")
            log.flush()
            return 1
        return 0

