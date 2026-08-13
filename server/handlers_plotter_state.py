"""Route handlers for plotter state, motors, home, position, and motion endpoints."""

from __future__ import annotations

import subprocess
import math
import time
import serial
from fastapi import Body, Header, HTTPException, Request
from typing import Optional

try:
    from server import server as srv
except ImportError:
    import server as srv

def plotter_state(
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.check_token(x_plotter_token)

    with srv.jobs_lock:
        latest_jobs = [
            {
                "id": job.get("id"),
                "status": job.get("status"),
                "current_layer": job.get("current_layer"),
                "current_layer_name": job.get("current_layer_name"),
                "operator_message": job.get("operator_message"),
                "plot_footprint": srv.job_plot_footprint(job),
                "plot_origin": job.get("plot_origin"),
                "paper": job.get("paper"),
                "plot_preview": srv.job_plot_preview(job) if job.get("status") in srv.PLOT_PREVIEW_STATUSES else None,
            }
            for job in sorted(srv.jobs.values(), key=lambda item: item.get("created_at") or 0, reverse=True)[:5]
        ]

    return {
        "server": {
            "ok": True,
            "queue_size": srv.job_queue.qsize(),
            "operator_prompt": dict(srv.operator_prompt),
        },
        "hardware": srv.read_hardware_state(),
        "jobs": latest_jobs,
    }


def plotter_motors(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)

    enabled = bool(payload.get("enabled"))
    preserved = None
    with srv.hardware_lock:
        try:
            with serial.Serial(srv.PLOTTER_PORT, timeout=1) as port:
                if enabled:
                    motor_1, motor_2 = srv.read_motor_resolution(port)
                    if (motor_1, motor_2) == (1, 1):
                        return {
                            "ok": True,
                            "message": "Motors already enabled; position calibration preserved.",
                            "position_invalidated": False,
                        }
                    # EM clears step counters — re-anchor offset to the current bed point.
                    enable_result = srv.enable_high_res_motors_preserving_bed_position(port)
                    response = enable_result["response"]
                    preserved = enable_result["preserved_bed_position"]
                else:
                    response = srv.raw_command(port, "EM,0,0\r")
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    if not response.startswith("OK"):
        raise HTTPException(status_code=500, detail=f"Unexpected motor response: {response!r}")

    result = {
        "ok": True,
        "method": "direct_ebb",
        "response": response,
    }

    srv.invalidate_motor_resolution_cache()
    with srv.hardware_state_lock:
        srv.cached_hardware_state.pop("motor_enable_raw", None)
    if enabled:
        result["position_invalidated"] = False
        result["preserved_bed_position"] = preserved
        result["message"] = (
            "Motors enabled; step counters were cleared by the controller and "
            "bed coordinates were re-anchored to the current physical position."
            if preserved is not None
            else "Motors enabled."
        )
    else:
        with srv.position_lock:
            srv.invalidate_position_reference_unlocked("motors_disabled")
        result["position_invalidated"] = True
        result["message"] = "Motors disabled; recalibrate after re-enabling before moving."
    return result


def plotter_set_home(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()

    with srv.position_lock:
        if srv.position_calibration_enabled and not srv.position_bed_calibrated:
            raise HTTPException(
                status_code=409,
                detail="Set Bed Top Left successfully before setting Home while Plot Bed Calibration is ON.",
            )

    with srv.hardware_lock:
        with serial.Serial(srv.PLOTTER_PORT, timeout=1) as port:
            srv.require_enabled_high_resolution_motors(port)
            _axis_1, _axis_2, raw_current = srv.read_step_position(port)
            with srv.position_lock:
                calibration_enabled = srv.position_calibration_enabled
            if calibration_enabled:
                current = srv.current_position_estimate(raw_current)
                if current is None:
                    raise HTTPException(status_code=500, detail="Could not calculate current hardware position")
            else:
                current = {"x_mm": 0.0, "y_mm": 0.0}
            port.write(b"CS\r")
            response = port.readline().decode("ascii", errors="replace").strip()

    if not response.startswith("OK"):
        raise HTTPException(status_code=500, detail=f"Unexpected CS response: {response!r}")

    with srv.position_lock:
        # CS makes the current physical point the controller origin. Preserve
        # its calibrated bed coordinate by making raw zero map to that point.
        srv.position_offset["x_mm"] = current["x_mm"]
        srv.position_offset["y_mm"] = current["y_mm"]
        srv.set_current_position_unlocked(current["x_mm"], current["y_mm"])
        srv.set_home_position_unlocked(current["x_mm"], current["y_mm"])
        srv.mark_position_reference_unlocked(
            "home_set" if calibration_enabled else "local_home_set"
        )
        srv.save_position_offset_unlocked()

    return {
        "ok": True,
        "message": (
            "Current calibrated position is now Home"
            if calibration_enabled
            else "Current physical position is now local Home (0, 0)"
        ),
        "response": response,
        "position_offset": dict(srv.position_offset),
        "position_estimate": current,
        "home_position": current,
        "bed_calibrated": srv.position_bed_calibrated,
    }


def plotter_calibrate_top_left(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    """Stamp the current physical point as bed top-left after a free-hand park.

    Intended sequence (operator UI modal):
      1. Disable motors so the head can be moved by hand.
      2. Park at the physical top-left (PCB corner).
      3. Call this endpoint — enables high-res motors (EM clears step counters
         at the parked point) and maps that point to bed (0, BED_HEIGHT).

    Do **not** use the preserve-bed-position enable helper here: the whole point
    is that the operator moved by hand to a new origin.
    """
    
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()

    top_left = {"x_mm": 0.0, "y_mm": srv.BED_HEIGHT_MM}

    with srv.hardware_lock:
        try:
            with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
                # EM,1,1 enables high-res and clears QS to 0 at the current point.
                response = srv.raw_command(port, "EM,1,1\r")
                if not response.startswith("OK"):
                    raise HTTPException(status_code=500, detail=f"Could not enable motors: {response!r}")
                # CS keeps controller origin aligned with the cleared counters.
                port.write(b"CS\r")
                cs_response = port.readline().decode("ascii", errors="replace").strip()
                if not cs_response.startswith("OK"):
                    raise HTTPException(status_code=500, detail=f"Unexpected CS response: {cs_response!r}")
                _a1, _a2, raw_after = srv.read_step_position(port)
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    srv.invalidate_motor_resolution_cache()
    with srv.motor_resolution_cache_lock:
        srv.motor_resolution_cache["value"] = (1, 1)
        srv.motor_resolution_cache["checked_at"] = time.monotonic()
    with srv.hardware_state_lock:
        srv.cached_hardware_state.pop("motor_enable_raw", None)

    
    with srv.position_lock:
        # New calibration identity invalidates ink-well centre / paper anchors
        # tied to the previous frame.
        srv.renew_position_calibration_unlocked()
        srv.position_calibration_enabled = True
        srv.position_offset["x_mm"] = top_left["x_mm"]
        srv.position_offset["y_mm"] = top_left["y_mm"]
        srv.position_bed_calibrated = True
        srv.set_current_position_unlocked(top_left["x_mm"], top_left["y_mm"])
        srv.set_home_position_unlocked(top_left["x_mm"], top_left["y_mm"])
        srv.mark_position_reference_unlocked("bed_calibrated")
        srv.save_position_offset_unlocked()
        offset = dict(srv.position_offset)
        current = dict(srv.position_current) if srv.position_current is not None else dict(top_left)
        home = dict(srv.home_position) if srv.home_position is not None else dict(top_left)
        cal_id = srv.position_calibration_id

    srv.publish_step_position_to_cache(_a1, _a2, raw_after)

    return {
        "ok": True,
        "message": (
            f"Bed top-left calibrated at (0, {srv.BED_HEIGHT_MM:g}) mm. "
            "Motors are on. Re-set the ink well centre if you use dipping."
        ),
        "position_estimate": current,
        "home_position": home,
        "position_offset": offset,
        "bed_calibrated": True,
        "calibration_enabled": True,
        "position_calibration_id": cal_id,
        "motors_enabled": True,
        "controller_zero_response": cs_response,
        "enable_response": response,
    }


def plotter_set_position(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()

    if "x_mm" not in payload and "y_mm" not in payload:
        raise HTTPException(status_code=400, detail="Provide x_mm, y_mm, or both")

    reset_home = bool(payload.get("reset_home", False))

    with srv.hardware_lock:
        try:
            with serial.Serial(srv.PLOTTER_PORT, timeout=1) as port:
                motor_1, motor_2 = srv.read_motor_resolution(port)
                if reset_home and (motor_1, motor_2) != (1, 1):
                    # Calibrate path issues CS next, which redefines origin; still
                    # avoid a bare EM that would desync offset if CS were skipped.
                    enable_result = srv.enable_high_res_motors_preserving_bed_position(port)
                    enable_response = enable_result["response"]
                    if not enable_response.startswith("OK"):
                        raise HTTPException(status_code=500, detail=f"Could not enable motors: {enable_response!r}")
                _axis_1, _axis_2, raw_current = srv.read_step_position(port)
                bed_current = srv.raw_xy_to_bed_xy(raw_current)
                if bed_current is None:
                    raise HTTPException(status_code=500, detail="Could not transform current position")
                with srv.position_lock:
                    current = srv.current_position_estimate(raw_current) or {"x_mm": 0.0, "y_mm": 0.0}
                    next_x = float(payload["x_mm"]) if "x_mm" in payload else current["x_mm"]
                    next_y = float(payload["y_mm"]) if "y_mm" in payload else current["y_mm"]
                    next_x, next_y = srv.validate_bed_target(next_x, next_y)
                calibration_response = None
                if reset_home:
                    port.write(b"CS\r")
                    calibration_response = port.readline().decode("ascii", errors="replace").strip()
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=f"Could not read current position: {exc}") from exc

    with srv.position_lock:
        srv.renew_position_calibration_unlocked()
        if reset_home:
            if not calibration_response or not calibration_response.startswith("OK"):
                raise HTTPException(status_code=500, detail=f"Unexpected CS response: {calibration_response!r}")
            srv.position_offset["x_mm"] = next_x
            srv.position_offset["y_mm"] = next_y
            srv.set_home_position_unlocked(next_x, next_y)
        else:
            if "x_mm" in payload:
                srv.position_offset["x_mm"] = next_x - bed_current["x_mm"]
            if "y_mm" in payload:
                srv.position_offset["y_mm"] = next_y - bed_current["y_mm"]
        srv.position_bed_calibrated = True
        srv.set_current_position_unlocked(next_x, next_y)
        srv.mark_position_reference_unlocked("bed_calibrated")
        srv.save_position_offset_unlocked()
        offset = dict(srv.position_offset)
        current = dict(srv.position_current)

    return {
        "ok": True,
        "raw_position": raw_current,
        "bed_position_unoffset": bed_current,
        "position_offset": offset,
        "position_estimate": current,
        "home_position": dict(srv.home_position) if srv.home_position is not None else None,
        "home_reset": reset_home,
        "position_source": "software",
        "bed_calibrated": srv.position_bed_calibrated,
    }


def plotter_position_calibration_toggle(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    enabled = bool(payload.get("enabled"))
    acknowledged = bool(payload.get("acknowledge_unsafe"))
    if not enabled and not acknowledged:
        raise HTTPException(
            status_code=400,
            detail="Disabling plot-bed calibration may make absolute moves unsafe; acknowledge_unsafe is required.",
        )
    
    with srv.position_lock:
        srv.position_calibration_enabled = enabled
        srv.mark_position_reference_unlocked(
            "calibration_enabled" if enabled else "calibration_disabled"
        )
        srv.save_position_offset_unlocked()
        return {
            "ok": True,
            "calibration_enabled": srv.position_calibration_enabled,
            "bed_calibrated": srv.position_bed_calibrated,
            "position_calibration_id": srv.position_calibration_id,
            "position_estimate": dict(srv.position_current) if srv.position_current is not None else None,
            "home_position": dict(srv.home_position) if srv.home_position is not None else None,
            "message": (
                "Plot-bed calibration enabled."
                if enabled
                else "Plot-bed calibration disabled; arrow controls now use unrestricted local relative movement."
            ),
        }


def plotter_return_home(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)

    return srv.checked_return_home()


def plotter_move(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()
    srv.require_software_position()

    x_value = payload.get("x_mm")
    y_value = payload.get("y_mm")
    if x_value is None and y_value is None:
        raise HTTPException(status_code=400, detail="Provide x_mm, y_mm, or both")

    absolute = bool(payload.get("absolute", False))
    x_delta = float(x_value) if x_value is not None else 0.0
    y_delta = float(y_value) if y_value is not None else 0.0

    current = srv.current_software_position()
    target_x = float(x_value) if absolute and x_value is not None else current["x_mm"] + x_delta
    target_y = float(y_value) if absolute and y_value is not None else current["y_mm"] + y_delta
    target_x, target_y = srv.validate_bed_target(target_x, target_y)
    srv.check_motion_keepout(current, target_x, target_y)

    results = []
    with srv.hardware_lock:
        with serial.Serial(srv.PLOTTER_PORT, timeout=1) as port:
            srv.require_enabled_high_resolution_motors(port)
            if absolute:
                steps, _ = srv.serial_query(port, "QS\r")
                try:
                    axis_1_text, axis_2_text = steps.split(",", 1)
                    raw_current = srv.steps_to_xy_mm(int(axis_1_text), int(axis_2_text))
                    current = srv.current_position_estimate(raw_current)
                    if current is None:
                        raise ValueError("No current position available")
                except ValueError as exc:
                    raise HTTPException(status_code=500, detail=f"Could not parse current position: {steps!r}") from exc

                x_delta = (float(x_value) - current["x_mm"]) if x_value is not None else 0.0
                y_delta = (float(y_value) - current["y_mm"]) if y_value is not None else 0.0

        raw_delta = srv.bed_delta_to_raw_delta(x_delta, y_delta)

        for manual_cmd, delta in (("walk_mmx", raw_delta["x_mm"]), ("walk_mmy", raw_delta["y_mm"])):
            if abs(delta) < 0.001:
                continue
            cmd = srv.axicli_cmd() + [
                "--mode",
                "manual",
                "--manual_cmd",
                manual_cmd,
                "--dist",
                f"{delta:.4f}",
                "--port",
                srv.PLOTTER_PORT,
            ]
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            result = {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "command": cmd,
                "output": proc.stdout,
            }
            results.append(result)
            if proc.returncode != 0:
                raise HTTPException(status_code=500, detail={"failed": result, "results": results})

        with srv.position_lock:
            current = srv.current_position_estimate(None) or {"x_mm": 0.0, "y_mm": 0.0}
            srv.set_current_position_unlocked(current["x_mm"] + x_delta, current["y_mm"] + y_delta)
            srv.save_position_offset_unlocked()
            current = dict(srv.position_current)

    return {
        "ok": True,
        "absolute": absolute,
        "x_delta_mm": x_delta,
        "y_delta_mm": y_delta,
        "raw_delta_mm": raw_delta,
        "position_estimate": current,
        "results": results,
    }


def plotter_jog(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()

    x_mm = float(payload.get("x_mm", 0.0) or 0.0)
    y_mm = float(payload.get("y_mm", 0.0) or 0.0)
    speed_mm_s = float(payload.get("speed_mm_s", 25.0) or 25.0)

    if abs(x_mm) < 0.001 and abs(y_mm) < 0.001:
        raise HTTPException(status_code=400, detail="Jog distance is zero")
    if speed_mm_s <= 0:
        raise HTTPException(status_code=400, detail="speed_mm_s must be positive")
    if speed_mm_s > srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S:
        raise HTTPException(
            status_code=400,
            detail=f"speed_mm_s must be <= {srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S:g}",
        )
    if max(abs(x_mm), abs(y_mm)) > 50:
        raise HTTPException(status_code=400, detail="Jog distance must be <= 50 mm per command")

    distance = (x_mm * x_mm + y_mm * y_mm) ** 0.5
    # Priority window: two segments if diagonal.
    srv.mark_manual_hardware_priority(max(2.0, distance / max(speed_mm_s, 1e-6) * 2) + srv.MANUAL_HARDWARE_PRIORITY_GRACE_S)

    with srv.hardware_lock:
        try:
            with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
                srv.require_cached_high_resolution_motors(port)
                _axis_1_before, _axis_2_before, raw_before = srv.read_step_position(port)
                current = srv.current_position_estimate(raw_before)
                if current is None:
                    raise HTTPException(status_code=500, detail="Could not calculate current hardware position")
                target_x = current["x_mm"] + x_mm
                target_y = current["y_mm"] + y_mm
                with srv.position_lock:
                    calibration_enabled = srv.position_calibration_enabled
                    bed_calibrated = srv.position_bed_calibrated
                if calibration_enabled and bed_calibrated:
                    target_x, target_y = srv.validate_bed_target(target_x, target_y)
                    # Recompute deltas after clamp so we don't SM past the bed.
                    x_mm = target_x - current["x_mm"]
                    y_mm = target_y - current["y_mm"]
                    srv.check_motion_keepout(current, target_x, target_y)
                elif not (math.isfinite(target_x) and math.isfinite(target_y)):
                    raise HTTPException(status_code=400, detail="Jog target must be finite")
                raw_after = srv._sm_bed_delta_on_port(port, x_mm, y_mm, speed_mm_s=speed_mm_s)
                axis_1_after, axis_2_after, raw_after = srv.read_step_position(port)
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    with srv.position_lock:
        actual = srv.current_position_estimate(raw_after) or {"x_mm": target_x, "y_mm": target_y}
        srv.set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
        srv.save_position_offset_unlocked()
        current = dict(srv.position_current)
    srv.publish_step_position_to_cache(axis_1_after, axis_2_after, raw_after)

    return {
        "ok": True,
        "x_mm": x_mm,
        "y_mm": y_mm,
        "target": {"x_mm": target_x, "y_mm": target_y},
        "raw_delta_mm": srv.bed_delta_to_raw_delta(x_mm, y_mm),
        "position_estimate": current,
        "motion": "direct_sm",
    }


def plotter_move_to(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()
    srv.require_position_calibration_enabled("Absolute movement")
    srv.require_software_position()

    if "x_mm" not in payload or "y_mm" not in payload:
        raise HTTPException(status_code=400, detail="Provide both x_mm and y_mm")
    target_x, target_y = srv.validate_bed_target(payload["x_mm"], payload["y_mm"])
    current_pos = srv.current_software_position()
    srv.check_motion_keepout(current_pos, target_x, target_y)
    speed_mm_s = float(payload.get("speed_mm_s", 60.0) or 60.0)
    client_x = payload.get("client_x_mm")
    client_y = payload.get("client_y_mm")

    if speed_mm_s <= 0:
        raise HTTPException(status_code=400, detail="speed_mm_s must be positive")
    if speed_mm_s > srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S:
        raise HTTPException(
            status_code=400,
            detail=f"speed_mm_s must be <= {srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S:g}",
        )

    srv.mark_manual_hardware_priority(2.0 + srv.MANUAL_HARDWARE_PRIORITY_GRACE_S)
    client_position_error_mm = None
    frame_snapped = False

    with srv.hardware_lock:
        try:
            with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
                srv.require_enabled_high_resolution_motors(port)
                _axis_1_now, _axis_2_now, raw_current = srv.read_step_position(port)
                with srv.position_lock:
                    before = srv.apply_position_offset(raw_current)
                    current = srv.snap_position_estimate_into_bed_unlocked(raw_current)
                    if current is None:
                        raise ValueError("No current position available")
                    if before is not None and (
                        abs(before["x_mm"] - current["x_mm"]) > 0.05
                        or abs(before["y_mm"] - current["y_mm"]) > 0.05
                    ):
                        frame_snapped = True
                if client_x is not None and client_y is not None:
                    try:
                        client_position_error_mm = round(
                            math.hypot(
                                float(client_x) - current["x_mm"],
                                float(client_y) - current["y_mm"],
                            ),
                            3,
                        )
                    except (TypeError, ValueError):
                        client_position_error_mm = None
                delta_x = target_x - current["x_mm"]
                delta_y = target_y - current["y_mm"]
                distance = math.hypot(delta_x, delta_y)
                srv.mark_manual_hardware_priority(
                    max(2.0, distance / max(speed_mm_s, 1e-6) * 2) + srv.MANUAL_HARDWARE_PRIORITY_GRACE_S
                )

                if abs(delta_x) < 0.001 and abs(delta_y) < 0.001:
                    return {
                        "ok": True,
                        "message": "Already at target",
                        "target": {"x_mm": target_x, "y_mm": target_y},
                        "current": current,
                        "end": current,
                        "client_position_error_mm": client_position_error_mm,
                        "bed_frame_snapped": frame_snapped,
                    }

                # One smooth SM (true diagonal); duration is step-rate capped.
                raw_after = srv._sm_bed_delta_on_port(port, delta_x, delta_y, speed_mm_s=speed_mm_s)
                axis_1_after, axis_2_after, raw_after = srv.read_step_position(port)
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=f"Could not read current position: {exc}") from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    with srv.position_lock:
        actual = srv.current_position_estimate(raw_after)
        if actual is None:
            raise HTTPException(status_code=500, detail="Could not calculate position after movement")
        srv.set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
        srv.save_position_offset_unlocked()
        end = dict(srv.position_current)
    srv.publish_step_position_to_cache(axis_1_after, axis_2_after, raw_after)

    return {
        "ok": True,
        "target": {"x_mm": target_x, "y_mm": target_y},
        "start": current,
        "end": end,
        "delta": {"x_mm": delta_x, "y_mm": delta_y},
        "raw_delta_mm": srv.bed_delta_to_raw_delta(delta_x, delta_y),
        "motion": "direct_sm",
        "client_position_error_mm": client_position_error_mm,
        "bed_frame_snapped": frame_snapped,
    }

