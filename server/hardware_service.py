"""Direct EBB serial control, motor-resolution management, servo commands, process launching, and hardware telemetry.

Wraps the low-level hardware primitives with the runtime state (locks, caches, active process) owned by server.py.
"""

from __future__ import annotations

import subprocess
import serial
import json
import math
import traceback
import time
import threading
import uuid
from pathlib import Path
from fastapi import HTTPException

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import hardware
    from server import timing_log
    from server import plot_execution
    from server import positioning
except ImportError:
    import hardware
    import timing_log
    import plot_execution
    import positioning

def require_hardware_idle() -> None:
    with srv.jobs_lock:
        active = srv.active_running_job_unlocked()
    if active:
        raise HTTPException(
            status_code=409,
            detail=f"Plotter is busy with running job {active.get('id')}",
        )


def set_active_process(proc: subprocess.Popen | None, job_id: str | None = None) -> None:
    
    with srv.active_process_lock:
        srv.active_process = proc
        srv.active_process_job_id = job_id


def reconcile_position_after_axicli(job_id: str | None, log) -> dict | None:
    """Refresh the software cursor from EBB counters after AxiCLI releases serial."""
    last_error: Exception | None = None
    for _attempt in range(3):
        try:
            with srv.hardware_lock:
                with serial.Serial(srv.PLOTTER_PORT, timeout=1) as port:
                    _axis_1, _axis_2, raw_current = srv.read_step_position(port)
            actual = srv.current_position_estimate(raw_current)
            if actual is None:
                raise RuntimeError("Controller returned no usable XY position")
            with srv.position_lock:
                srv.set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
                srv.mark_position_reference_unlocked("plotter_reconciled")
                srv.save_position_offset_unlocked()
            log.write(
                "Position reconciled after AxiCLI"
                f"{f' job {job_id}' if job_id else ''}: "
                f"({actual['x_mm']:.3f}, {actual['y_mm']:.3f}) mm\n"
            )
            log.flush()
            return actual
        except (serial.SerialException, RuntimeError, ValueError) as exc:
            last_error = exc
            time.sleep(0.05)

    with srv.position_lock:
        srv.invalidate_position_reference_unlocked("plot_position_unverified")
    log.write(
        "WARNING: Position could not be verified after AxiCLI; "
        f"cursor and Home were cleared: {last_error!r}\n"
    )
    log.flush()
    return None


def run_axicli_command(cmd: list[str], log, *, job_id: str | None = None) -> int:
    # Hold hardware_lock only for Popen + registration, not for proc.wait().
    # Releasing before wait() lets the telemetry worker run; it checks
    # active_process to avoid touching the serial port while axicli owns it.
    # active_process_lock is held across Popen + set_active_process so that
    # pause_job cannot observe a half-registered process (SIGINT race fix).
    with srv.hardware_lock:
        with srv.active_process_lock:
            proc = subprocess.Popen(
                cmd,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
            )
            srv.set_active_process(proc, job_id)
    try:
        returncode = proc.wait()
    finally:
        srv.set_active_process(None, None)
    srv.reconcile_position_after_axicli(job_id, log)
    return returncode


def axicli_cmd() -> list[str]:
    return plot_execution.axicli_cmd(srv.AXICLI, srv.AXICLI_CONFIG)


def serial_query(port: serial.Serial, command: str, *, ack: bool = True) -> tuple[str, str | None]:
    return hardware.serial_query(port, command, ack=ack)


def steps_to_xy_mm(axis_1: int, axis_2: int) -> dict:
    return hardware.steps_to_xy_mm(axis_1, axis_2)


def xy_mm_to_steps(x_mm: float, y_mm: float) -> tuple[int, int]:
    return hardware.xy_mm_to_steps(x_mm, y_mm)


def raw_command(port: serial.Serial, command: str) -> str:
    return hardware.raw_command(port, command)


def read_motor_resolution(port: serial.Serial) -> tuple[int | None, int | None]:
    return hardware.read_motor_resolution(port)


def require_enabled_high_resolution_motors(port: serial.Serial) -> None:
    resolution = srv.read_motor_resolution(port)
    with srv.motor_resolution_cache_lock:
        srv.motor_resolution_cache["value"] = resolution
        srv.motor_resolution_cache["checked_at"] = time.monotonic()
    if resolution != (1, 1):
        raise HTTPException(
            status_code=409,
            detail=(
                "Motors must already be enabled in high-resolution mode. "
                "Enable motors, then recalibrate before moving."
            ),
        )


def enable_high_res_motors_preserving_bed_position(port: serial.Serial, *, log=None) -> dict:
    """Issue EM,1,1 without destroying calibrated bed coordinates.

    EBB ``EM,1,1`` always clears global step counters to 0 while the carriage
    stays put. If we leave ``position_offset`` unchanged, software immediately
    believes the head is at the calibration origin and absolute moves (especially
    blue-marker diagonals) drive toward the wrong place and grind.
    """
    _a1, _a2, raw_before = srv.read_step_position(port)
    bed_before = srv.current_position_estimate(raw_before)

    response = srv.raw_command(port, "EM,1,1\r")
    if not response.startswith("OK"):
        raise RuntimeError(f"Could not enable motors: {response!r}")

    # Counters are now zero at the same physical location.
    with srv.position_lock:
        if bed_before is not None and srv.position_bed_calibrated:
            srv.position_offset["x_mm"] = float(bed_before["x_mm"])
            srv.position_offset["y_mm"] = float(bed_before["y_mm"])
            srv.set_current_position_unlocked(bed_before["x_mm"], bed_before["y_mm"])
            srv.save_position_offset_unlocked()
            preserved = dict(bed_before)
        else:
            preserved = None

    srv.invalidate_motor_resolution_cache()
    resolution = srv.read_motor_resolution(port)
    with srv.motor_resolution_cache_lock:
        srv.motor_resolution_cache["value"] = resolution
        srv.motor_resolution_cache["checked_at"] = time.monotonic()

    if log is not None and preserved is not None:
        log.write(
            f"Motors re-enabled (EM); step counters cleared. "
            f"Preserved bed position at ({preserved['x_mm']:.3f}, {preserved['y_mm']:.3f}) mm.\n"
        )
        log.flush()

    return {
        "response": response,
        "resolution": resolution,
        "preserved_bed_position": preserved,
    }


def ensure_enabled_high_resolution_motors_for_job(port: serial.Serial, log=None) -> None:
    resolution = srv.read_motor_resolution(port)
    with srv.motor_resolution_cache_lock:
        srv.motor_resolution_cache["value"] = resolution
        srv.motor_resolution_cache["checked_at"] = time.monotonic()
    if resolution == (1, 1):
        return

    if log:
        log.write(f"Motors were not enabled in high-resolution mode ({resolution}); enabling for job recovery.\n")
        log.flush()
    result = srv.enable_high_res_motors_preserving_bed_position(port, log=log)
    if result["resolution"] != (1, 1):
        raise RuntimeError(f"Motors did not enter high-resolution mode: {result['resolution']}")


def require_cached_high_resolution_motors(port: serial.Serial) -> None:
    with srv.motor_resolution_cache_lock:
        cached_value = srv.motor_resolution_cache["value"]
        checked_at = srv.motor_resolution_cache["checked_at"]
    if cached_value == (1, 1) and time.monotonic() - checked_at <= srv.MOTOR_RESOLUTION_CACHE_TTL_S:
        return
    srv.require_enabled_high_resolution_motors(port)


def invalidate_motor_resolution_cache() -> None:
    with srv.motor_resolution_cache_lock:
        srv.motor_resolution_cache["value"] = None
        srv.motor_resolution_cache["checked_at"] = 0.0


def wait_for_motion_idle(port: serial.Serial, timeout_s: float) -> None:
    hardware.wait_for_motion_idle(port, timeout_s)


def read_step_position(port: serial.Serial) -> tuple[int, int, dict]:
    return hardware.read_step_position(port)


def ebb_command(port: serial.Serial, command: str) -> str:
    return hardware.ebb_command(port, command)


def current_axidraw_servo_config() -> dict:
    return hardware.current_axidraw_servo_config(srv.AXICLI_CONFIG)


def servo_pwm_for_pen_position(config: dict, pen_position: float) -> int:
    return hardware.servo_pwm_for_pen_position(config, pen_position)


def servo_rate_value(config: dict, rate_percent: float) -> int:
    return hardware.servo_rate_value(config, rate_percent)


def servo_travel_delay_ms(
    config: dict,
    up_position: float,
    down_position: float,
    rate_percent: float,
    *,
    extra_settle_ms: int = 0,
) -> int:
    return hardware.servo_travel_delay_ms(
        config,
        up_position,
        down_position,
        rate_percent,
        extra_settle_ms=extra_settle_ms,
    )


def _run_pen_servo_on_port_locked(
    port: serial.Serial,
    *,
    raised: bool,
    up_pos: int,
    down_pos: int,
    raise_rate: int,
    lower_rate: int,
    delay_up_ms: int = 0,
    delay_down_ms: int = 0,
    extra_settle_ms: int = 0,
    label: str | None = None,
    log=None,
) -> dict:
    return hardware.run_pen_servo_on_port(
        port,
        axicli_config=srv.AXICLI_CONFIG,
        raised=raised,
        up_pos=up_pos,
        down_pos=down_pos,
        raise_rate=raise_rate,
        lower_rate=lower_rate,
        delay_up_ms=delay_up_ms,
        delay_down_ms=delay_down_ms,
        extra_settle_ms=extra_settle_ms,
        label=label,
        log=log,
    )


def _run_dip_servo_on_port_locked(port: serial.Serial, job: dict, *, raised: bool, log) -> None:
    well = job["ink_well"]
    srv._run_pen_servo_on_port_locked(
        port,
        raised=raised,
        up_pos=well["clearance_pos"],
        down_pos=well["dip_pos"],
        raise_rate=srv.DIP_SERVO_RATE_RAISE,
        lower_rate=srv.DIP_SERVO_RATE_LOWER,
        extra_settle_ms=srv.DIP_SERVO_EXTRA_SETTLE_MS,
        label="Raise to clearance" if raised else "Lower into ink",
        log=log,
    )


def _run_dip_servo_locked(job: dict, *, raised: bool, log) -> None:
    with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
        srv._run_dip_servo_on_port_locked(port, job, raised=raised, log=log)


def mark_manual_hardware_priority(duration_s: float | None = None) -> None:
    
    duration = srv.MANUAL_HARDWARE_PRIORITY_GRACE_S if duration_s is None else float(duration_s)
    with srv.manual_hardware_priority_lock:
        srv.manual_hardware_priority_until = max(srv.manual_hardware_priority_until, time.monotonic() + max(0.0, duration))


def manual_hardware_priority_active() -> bool:
    with srv.manual_hardware_priority_lock:
        return time.monotonic() < srv.manual_hardware_priority_until


def set_pen_live_height(height: float | None) -> None:
    
    with srv.pen_live_height_lock:
        if height is None:
            srv.pen_live_height = None
        else:
            srv.pen_live_height = max(0.0, min(100.0, float(height)))


def current_pen_live_height() -> float | None:
    with srv.pen_live_height_lock:
        return srv.pen_live_height


def reconcile_software_position_from_raw(raw_xy_mm: dict | None) -> dict | None:
    """Pull the software cursor onto the live step-counter bed estimate.

    Absolute UI moves (blue head marker) target bed coordinates. If the on-screen
    cursor is dead-reckoned and drifts from QS, the user draws a short diagonal
    from the wrong start and the machine makes a long absolute move instead —
    often into a hard stop (grinding). Prefer the controller whenever we have QS.
    """
    if raw_xy_mm is None:
        return None
    estimated = srv.apply_position_offset(raw_xy_mm)
    if estimated is None:
        return None
    with srv.position_lock:
        if not srv.position_bed_calibrated:
            return estimated
        srv.set_current_position_unlocked(estimated["x_mm"], estimated["y_mm"])
        return dict(srv.position_current) if srv.position_current is not None else estimated


def overlay_live_hardware_fields(state: dict) -> dict:
    result = dict(state)
    with srv.active_process_lock:
        active_pid = srv.active_process.pid if srv.active_process else None
        active_job = srv.active_process_job_id
    with srv.position_lock:
        raw_xy_mm = result.get("raw_position_estimate")
        result["position_offset"] = dict(srv.position_offset)
        result["position_calibration_id"] = srv.position_calibration_id
        result["position_calibration_enabled"] = srv.position_calibration_enabled
        result["position_bed_calibrated"] = srv.position_bed_calibrated
        result["position_reference_reason"] = srv.position_reference_reason
        result["position_reference_updated_at"] = srv.position_reference_updated_at
        result["home_position"] = dict(srv.home_position) if srv.home_position is not None else None
        # Prefer live step counters over dead-reckoned software whenever QS is present.
        step_estimate = srv.apply_position_offset(raw_xy_mm) if raw_xy_mm is not None else None
        if step_estimate is not None:
            result["position_estimate"] = step_estimate
            result["position_source"] = "step_counter"
            result["software_position_estimate"] = (
                dict(srv.position_current) if srv.position_current is not None else None
            )
        elif srv.position_current is not None:
            result["position_estimate"] = dict(srv.position_current)
            result["position_source"] = "software"
        else:
            result["position_estimate"] = None
            result["position_source"] = "none"
    result["active_process"] = {"pid": active_pid, "job_id": active_job}
    result["paper"] = srv.current_paper_settings()
    live = srv.current_pen_live_height()
    result["pen_live_height"] = live
    pen_defaults = srv.current_pen_settings()
    result["pen_pos_up"] = pen_defaults.get("pen_pos_up")
    result["pen_pos_down"] = pen_defaults.get("pen_pos_down")
    return result


def cached_hardware_snapshot() -> dict:
    with srv.hardware_state_lock:
        state = json.loads(json.dumps(srv.cached_hardware_state))
    state = srv.overlay_live_hardware_fields(state)
    updated_at = state.get("telemetry_updated_at")
    state["telemetry_age_s"] = round(srv.now() - updated_at, 3) if updated_at else None
    return state


def update_cached_hardware_state(fields: dict) -> None:
    with srv.hardware_state_lock:
        srv.cached_hardware_state.clear()
        srv.cached_hardware_state.update(fields)


def publish_step_position_to_cache(
    axis_1: int,
    axis_2: int,
    raw_xy_mm: dict,
) -> None:
    """Push post-move QS into the telemetry cache immediately.

    Manual moves hold ``manual_hardware_priority`` so the telemetry worker skips
    the port. Without this, ``/plotter/state`` keeps serving pre-move step
    counters: the blue @ freezes while software advanced, and the next absolute
    drag aims from a stale origin (diagonal grinds / no-ops).
    """
    with srv.hardware_state_lock:
        srv.cached_hardware_state["steps"] = {
            "axis_1": int(axis_1),
            "axis_2": int(axis_2),
            "raw": f"{int(axis_1)},{int(axis_2)}",
        }
        srv.cached_hardware_state["raw_position_estimate"] = dict(raw_xy_mm)
        srv.cached_hardware_state["bed_position_unoffset"] = srv.raw_xy_to_bed_xy(raw_xy_mm)
        srv.cached_hardware_state["telemetry_stale"] = False
        srv.cached_hardware_state["telemetry_updated_at"] = srv.now()
        srv.cached_hardware_state["busy"] = False


def motor_enabled_from_raw_pins(raw: dict | None) -> bool | None:
    if not isinstance(raw, dict):
        return None

    def enabled(value) -> bool | None:
        pin = str(value).rsplit(",", 1)[-1].strip()
        if pin == "0":
            return True
        if pin == "1":
            return False
        return None

    axes = [enabled(raw.get("axis_1")), enabled(raw.get("axis_2"))]
    if False in axes:
        return False
    if axes == [True, True]:
        return True
    return None


def invalidate_position_if_motors_disabled(raw: dict | None) -> bool:
    if srv.motor_enabled_from_raw_pins(raw) is not False:
        return False
    with srv.position_lock:
        if srv.position_current is None and srv.home_position is None and not srv.position_bed_calibrated:
            return False
        srv.invalidate_position_reference_unlocked("motors_disabled")
    return True


def read_hardware_state_from_device(previous: dict | None = None, *, full: bool = False) -> dict:
    previous = previous or {}
    try:
        with serial.Serial(srv.PLOTTER_PORT, timeout=srv.TELEMETRY_SERIAL_TIMEOUT_S) as port:
            version = previous.get("firmware")
            motor_enable_raw = previous.get("motor_enable_raw")
            if full or not version:
                version, _ = srv.serial_query(port, "v\r", ack=False)

            pen_up, pen_ack = srv.serial_query(port, "QP\r")
            button, button_ack = srv.serial_query(port, "QB\r")
            steps, steps_ack = srv.serial_query(port, "QS\r")

            axis_1 = axis_2 = None
            raw_xy_mm = None
            try:
                axis_1_text, axis_2_text = steps.split(",", 1)
                axis_1 = int(axis_1_text)
                axis_2 = int(axis_2_text)
                raw_xy_mm = srv.steps_to_xy_mm(axis_1, axis_2)
            except ValueError:
                pass

            if full or not motor_enable_raw:
                motor_1_raw, _ = srv.serial_query(port, "PI,E,0\r", ack=False)
                motor_2_raw, _ = srv.serial_query(port, "PI,C,1\r", ack=False)
                motor_enable_raw = {"axis_1": motor_1_raw, "axis_2": motor_2_raw}
    except serial.SerialException as exc:
        return {
            "busy": False,
            "connected": False,
            "port": srv.PLOTTER_PORT,
            "error": str(exc),
            "telemetry_stale": False,
            "telemetry_updated_at": srv.now(),
        }

    srv.invalidate_position_if_motors_disabled(motor_enable_raw)
    # Keep dead-reckoned software cursor aligned with QS so absolute marker
    # drags start from the real head location.
    if srv.motor_enabled_from_raw_pins(motor_enable_raw) is not False:
        srv.reconcile_software_position_from_raw(raw_xy_mm)
    return srv.overlay_live_hardware_fields(
        {
            "busy": False,
            "connected": True,
            "port": srv.PLOTTER_PORT,
            "firmware": version,
            "pen_up": pen_up == "1",
            "button_pressed": button == "1",
            "steps": {"axis_1": axis_1, "axis_2": axis_2, "raw": steps},
            "raw_position_estimate": raw_xy_mm,
            "bed_position_unoffset": srv.raw_xy_to_bed_xy(raw_xy_mm),
            "motor_enable_raw": motor_enable_raw,
            "acks": {"pen": pen_ack, "button": button_ack, "steps": steps_ack},
            "telemetry_stale": False,
            "telemetry_updated_at": srv.now(),
        }
    )


def poll_hardware_state_once(*, full: bool = False) -> bool:
    if srv.manual_hardware_priority_active():
        return False
    # While an axicli subprocess owns the serial port, do not attempt to read
    # the device.  Mark the cache as busy/stale so the UI shows a meaningful
    # state instead of frozen telemetry.
    with srv.active_process_lock:
        has_active_process = srv.active_process is not None
    if has_active_process:
        with srv.hardware_state_lock:
            srv.cached_hardware_state["busy"] = True
            srv.cached_hardware_state["telemetry_stale"] = True
            srv.cached_hardware_state["telemetry_updated_at"] = srv.now()
        return True
    if not srv.hardware_lock.acquire(blocking=False):
        return False
    try:
        previous = srv.cached_hardware_snapshot()
        srv.update_cached_hardware_state(srv.read_hardware_state_from_device(previous, full=full))
        return True
    finally:
        srv.hardware_lock.release()


def hardware_telemetry_worker() -> None:
    last_full_poll = 0.0
    while True:
        try:
            monotonic_now = time.monotonic()
            full = monotonic_now - last_full_poll >= srv.TELEMETRY_FULL_POLL_INTERVAL_S
            if srv.poll_hardware_state_once(full=full):
                if full:
                    last_full_poll = monotonic_now
        except Exception as exc:
            snapshot = srv.cached_hardware_snapshot()
            snapshot.update(
                {
                    "busy": False,
                    "connected": False,
                    "port": srv.PLOTTER_PORT,
                    "error": repr(exc),
                    "telemetry_stale": True,
                    "telemetry_updated_at": srv.now(),
                }
            )
            srv.update_cached_hardware_state(snapshot)
        time.sleep(max(0.05, srv.TELEMETRY_POLL_INTERVAL_S))


def read_hardware_state() -> dict:
    return srv.cached_hardware_snapshot()

