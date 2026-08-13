"""Route handlers for pen, plot settings, paper, and pen-calibration endpoints."""

from __future__ import annotations

import math
import serial
import time
from fastapi import Body, Header, HTTPException, Request
from typing import Optional

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import pen_calibration
    from server import pen_profiles
    from server import hardware
    from server import settings as settings_utils
except ImportError:
    import pen_calibration
    import pen_profiles
    import hardware
    import settings as settings_utils

def plotter_pen(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)

    position = str(payload.get("position", "")).lower()
    if position not in {"up", "down"}:
        raise HTTPException(status_code=400, detail="position must be 'up' or 'down'")

    saved_pen_settings = srv.current_pen_settings()
    if "pen_pos_down" in payload:
        payload["pen_pos_down"] = srv.validate_pen_position(payload["pen_pos_down"], "pen_pos_down")
    if "pen_pos_up" in payload:
        payload["pen_pos_up"] = srv.validate_pen_position(payload["pen_pos_up"], "pen_pos_up")
    up_pos = int(payload.get("pen_pos_up", saved_pen_settings["pen_pos_up"]))
    down_pos = int(payload.get("pen_pos_down", saved_pen_settings["pen_pos_down"]))
    plot_defaults = srv.current_plot_settings()

    # Allow per-command override of pen delays; fall back to global plot settings.
    if "pen_delay_up" in payload:
        payload["pen_delay_up"] = srv.validate_pen_delay_up(payload["pen_delay_up"])
    if "pen_delay_down" in payload:
        payload["pen_delay_down"] = srv.validate_pen_delay_down(payload["pen_delay_down"])
    delay_up_ms = int(payload.get("pen_delay_up", plot_defaults.get("pen_delay_up", srv.DEFAULT_PEN_DELAY_UP)))
    delay_down_ms = int(payload.get("pen_delay_down", plot_defaults.get("pen_delay_down", srv.DEFAULT_PEN_DELAY_DOWN)))

    srv.require_hardware_idle()
    try:
        with srv.hardware_lock:
            result = srv.run_pen_manual_direct_first(
                raised=position == "up",
                up_pos=up_pos,
                down_pos=down_pos,
                raise_rate=plot_defaults.get("pen_rate_raise", srv.DEFAULT_PEN_RATE_RAISE),
                lower_rate=srv.DEFAULT_PEN_RATE_LOWER,
                delay_up_ms=delay_up_ms,
                delay_down_ms=delay_down_ms,
            )
    except serial.SerialException as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=repr(exc)) from exc
    if not result.get("ok"):
        raise HTTPException(status_code=500, detail=result)

    if result["ok"] and ("pen_pos_down" in payload or "pen_pos_up" in payload):
        with srv.pen_settings_lock:
            if "pen_pos_down" in payload:
                srv.pen_settings["pen_pos_down"] = int(payload["pen_pos_down"])
            if "pen_pos_up" in payload:
                srv.pen_settings["pen_pos_up"] = int(payload["pen_pos_up"])
            srv.save_pen_settings_unlocked()
            result["pen_settings"] = dict(srv.pen_settings)
    else:
        result["pen_settings"] = saved_pen_settings

    # Track live height for Shift+arrow Z jog (absolute map position).
    srv.set_pen_live_height(up_pos if position == "up" else down_pos)
    result["pen_live_height"] = srv.current_pen_live_height()
    result["pen_delay_up_ms"] = delay_up_ms
    result["pen_delay_down_ms"] = delay_down_ms
    return result


def plotter_pen_jog(
    request: Request,
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    """Nudge pen height on the absolute 0–100 software map (direct Z control).

    Used by Shift+ArrowUp / Shift+ArrowDown so the operator can walk the servo
    to the visual physical limits without thinking in PWM units.
    """
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()

    payload = payload or {}
    plot_defaults = srv.current_plot_settings()
    pen_defaults = srv.current_pen_settings()

    if "position" in payload and payload["position"] is not None:
        target = float(payload["position"])
    else:
        try:
            delta = float(payload.get("delta", 0))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="delta must be a number") from exc
        live = srv.current_pen_live_height()
        if live is None:
            # Start from mid-band between saved up/down so first jog is sane.
            live = (float(pen_defaults["pen_pos_up"]) + float(pen_defaults["pen_pos_down"])) / 2.0
        target = live + delta

    if not math.isfinite(target):
        raise HTTPException(status_code=400, detail="position must be finite")
    target = max(0.0, min(100.0, target))
    from_height = srv.current_pen_live_height()
    rate = int(plot_defaults.get("pen_rate_raise", srv.DEFAULT_PEN_RATE_RAISE))

    srv.mark_manual_hardware_priority(2.0)
    try:
        with srv.hardware_lock:
            with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
                result = hardware.run_pen_to_height_on_port(
                    port,
                    axicli_config=srv.AXICLI_CONFIG,
                    height=target,
                    from_height=from_height,
                    rate_percent=rate,
                    label=f"Z jog to {target:g}",
                )
    except serial.SerialException as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=repr(exc)) from exc
    finally:
        srv.mark_manual_hardware_priority(0.5)

    srv.set_pen_live_height(target)
    return {
        "ok": True,
        "pen_live_height": srv.current_pen_live_height(),
        "pwm": result.get("pwm"),
        "delay_ms": result.get("delay_ms"),
        "method": result.get("method"),
        "message": (
            f"Z map height {target:g}/100 "
            f"(0 = map floor / deepest, 100 = map ceiling / highest). "
            f"Shift+↑ raise, Shift+↓ lower until it stops moving."
        ),
    }


def plotter_pen_settings(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    """Save pen positions without moving the servo."""
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)

    resolved_profile_id = None
    if "pen_profile_id" in payload:
        try:
            resolved_profile_id = pen_profiles.resolve_profile(payload["pen_profile_id"])["id"]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    gradual_updates = {}
    if "gradual_ramp_mm" in payload:
        gradual_updates["gradual_ramp_mm"] = settings_utils.validate_gradual_distance_mm(
            payload["gradual_ramp_mm"], "gradual_ramp_mm"
        )
    if "gradual_exit_ramp_mm" in payload:
        gradual_updates["gradual_exit_ramp_mm"] = settings_utils.validate_gradual_distance_mm(
            payload["gradual_exit_ramp_mm"], "gradual_exit_ramp_mm"
        )
    if "gradual_tail_mm" in payload:
        gradual_updates["gradual_tail_mm"] = settings_utils.validate_gradual_distance_mm(
            payload["gradual_tail_mm"], "gradual_tail_mm", max_mm=25.0
        )
    if "gradual_segment_mm" in payload:
        gradual_updates["gradual_segment_mm"] = settings_utils.validate_gradual_segment_mm(
            payload["gradual_segment_mm"]
        )

    with srv.pen_settings_lock:
        if "pen_pos_down" in payload:
            srv.pen_settings["pen_pos_down"] = srv.validate_pen_position(payload["pen_pos_down"], "pen_pos_down")
        if "pen_pos_up" in payload:
            srv.pen_settings["pen_pos_up"] = srv.validate_pen_position(payload["pen_pos_up"], "pen_pos_up")
        if "pause_clearance_pos" in payload:
            srv.pen_settings["pause_clearance_pos"] = srv.validate_pen_position(
                payload["pause_clearance_pos"],
                "pause_clearance_pos",
            )
        if resolved_profile_id is not None:
            srv.pen_settings["pen_profile_id"] = resolved_profile_id
        srv.pen_settings.update(gradual_updates)
        srv.save_pen_settings_unlocked()
        return {"ok": True, "pen_settings": dict(srv.pen_settings)}


def plotter_pen_go_height(
    request: Request,
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    """Drive Z to an absolute map height (used by the pen-setup wizard)."""
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()

    payload = payload or {}
    plot_defaults = srv.current_plot_settings()
    if "height" not in payload and payload.get("top"):
        target = float(pen_calibration.SETUP_TOP_HEIGHT)
    else:
        try:
            target = float(payload.get("height", pen_calibration.SETUP_TOP_HEIGHT))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="height must be a number") from exc
    if not math.isfinite(target):
        raise HTTPException(status_code=400, detail="height must be finite")
    target = max(0.0, min(100.0, target))
    from_height = srv.current_pen_live_height()
    rate = int(plot_defaults.get("pen_rate_raise", srv.DEFAULT_PEN_RATE_RAISE))

    srv.mark_manual_hardware_priority(15.0)
    try:
        with srv.hardware_lock:
            with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
                result = hardware.run_pen_to_height_on_port(
                    port,
                    axicli_config=srv.AXICLI_CONFIG,
                    height=target,
                    from_height=from_height,
                    rate_percent=rate,
                    label=f"Z setup go to {target:g}",
                )
    except serial.SerialException as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=repr(exc)) from exc
    finally:
        srv.mark_manual_hardware_priority(2.0)

    if not result.get("ok"):
        raise HTTPException(status_code=500, detail=result)

    srv.set_pen_live_height(target)
    return {
        "ok": True,
        "pen_live_height": srv.current_pen_live_height(),
        "height": target,
        "method": result.get("method"),
        "pwm": result.get("pwm"),
        "delay_ms": result.get("delay_ms"),
        "message": (
            f"Z is at map {target:g}/100 "
            f"(0 = deepest, 100 = highest)."
        ),
    }


def plotter_pen_setup_commit(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    """Save heights from the guided pen-setup wizard and return mount feedback."""
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)

    try:
        pen_up = int(payload.get("pen_pos_up", pen_calibration.SETUP_TOP_HEIGHT))
        contact = int(payload["contact"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=400,
            detail="Provide integer contact and optional pen_pos_up",
        ) from exc

    pen_down = payload.get("pen_pos_down")
    if pen_down is not None:
        try:
            pen_down = int(pen_down)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="pen_pos_down must be an integer") from exc

    press = payload.get("press_below_contact", pen_calibration.DEFAULT_PRESS_BELOW_CONTACT)
    try:
        press = int(press)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="press_below_contact must be an integer") from exc

    try:
        finalized = pen_calibration.finalize_pen_setup_heights(
            pen_up=pen_up,
            contact=contact,
            pen_down=pen_down,
            press_below_contact=press,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    evaluation = finalized["evaluation"]
    with srv.pen_settings_lock:
        srv.pen_settings["pen_pos_up"] = finalized["pen_pos_up"]
        srv.pen_settings["pen_pos_down"] = finalized["pen_pos_down"]
        srv.pen_settings["pause_clearance_pos"] = finalized["pause_clearance_pos"]
        srv.save_pen_settings_unlocked()
        saved = dict(srv.pen_settings)

    grade = evaluation.get("grade")
    message_parts = [
        f"Pen setup saved: up {finalized['pen_pos_up']}, "
        f"down {finalized['pen_pos_down']}, "
        f"pause clearance {finalized['pause_clearance_pos']} "
        f"(first contact {finalized['contact']}).",
        evaluation.get("mount_hint") or "",
        evaluation.get("gradual_hint") or "",
    ]
    if grade == "poor":
        message_parts.append(
            "Remount the pen using the guidance above, then run Calibrate pen again "
            "before relying on gradual soft-in/out."
        )
    elif grade == "marginal":
        message_parts.append(
            "Setup is usable; remounting for a wider span will improve gradual ramps."
        )
    else:
        message_parts.append("Optional: Run Pen Test Strip to verify contact and clearance.")

    return {
        "ok": evaluation.get("ok", False) or grade in {"good", "marginal"},
        "pen_settings": saved,
        "contact": finalized["contact"],
        "evaluation": evaluation,
        "message": " ".join(part for part in message_parts if part).strip(),
    }


def plotter_pen_setup_evaluate(
    request: Request,
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    """Preview mount/gradual feedback without saving (live wizard coaching)."""
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    payload = payload or {}
    pen_defaults = srv.current_pen_settings()
    try:
        pen_up = int(payload.get("pen_pos_up", pen_defaults.get("pen_pos_up", 100)))
        pen_down = int(payload.get("pen_pos_down", pen_defaults.get("pen_pos_down", 60)))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="pen heights must be integers") from exc
    contact = payload.get("contact")
    if contact is not None:
        try:
            contact = int(contact)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="contact must be an integer") from exc
    evaluation = pen_calibration.evaluate_pen_z_setup(
        pen_up=pen_up,
        pen_down=pen_down,
        contact=contact,
    )
    return {"ok": True, "evaluation": evaluation}


def plotter_pen_calibrate(
    request: Request,
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    """Run pen-height calibration from the current position.

    1. Contact-dot ladder (high/light → low/heavy) to find the lightest solid pen-down.
    2. Clearance dashes with a pen-up gap to verify pen-up clears the paper.
    """
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()
    srv.require_software_position()
    srv.require_position_calibration_enabled("pen calibration")

    payload = payload or {}
    pen_defaults = srv.current_pen_settings()
    plot_defaults = srv.current_plot_settings()

    if "pen_pos_down" in payload:
        down_pos = srv.validate_pen_position(payload["pen_pos_down"], "pen_pos_down")
    else:
        down_pos = int(pen_defaults["pen_pos_down"])
    if "pen_pos_up" in payload:
        up_pos = srv.validate_pen_position(payload["pen_pos_up"], "pen_pos_up")
    else:
        up_pos = int(pen_defaults["pen_pos_up"])
    if up_pos <= down_pos:
        raise HTTPException(
            status_code=400,
            detail="pen_pos_up must be greater than pen_pos_down for calibration",
        )

    contact_step = int(payload.get("contact_step", pen_calibration.DEFAULT_CONTACT_STEP))
    extra_deep = int(payload.get("extra_deep", pen_calibration.DEFAULT_CONTACT_EXTRA_DEEP))
    if contact_step < 1 or contact_step > 25:
        raise HTTPException(status_code=400, detail="contact_step must be between 1 and 25")
    if extra_deep < 0 or extra_deep > 20:
        raise HTTPException(status_code=400, detail="extra_deep must be between 0 and 20")

    # Persist panel heights used for the clearance strip and contact ladder.
    with srv.pen_settings_lock:
        srv.pen_settings["pen_pos_down"] = down_pos
        srv.pen_settings["pen_pos_up"] = up_pos
        srv.save_pen_settings_unlocked()
        saved_pen = dict(srv.pen_settings)

    footprint = pen_calibration.calibration_footprint(
        pen_up=up_pos,
        pen_down=down_pos,
        contact_step=contact_step,
        extra_deep=extra_deep,
    )
    start = srv.current_software_position()
    try:
        actions = pen_calibration.build_calibration_actions(
            start,
            pen_up=up_pos,
            pen_down=down_pos,
            contact_step=contact_step,
            extra_deep=extra_deep,
            validate_bed_target=srv.validate_bed_target,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    raise_rate = int(plot_defaults.get("pen_rate_raise", srv.DEFAULT_PEN_RATE_RAISE))
    lower_rate = int(srv.DEFAULT_PEN_RATE_LOWER)
    delay_up_ms = int(plot_defaults.get("pen_delay_up", srv.DEFAULT_PEN_DELAY_UP))
    delay_down_ms = int(plot_defaults.get("pen_delay_down", srv.DEFAULT_PEN_DELAY_DOWN))

    test_log_path = srv.LOGS_DIR / "pen-calibration.log"
    end_position = None
    srv.mark_manual_hardware_priority(60.0)
    try:
        with srv.hardware_lock:
            with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
                srv.require_enabled_high_resolution_motors(port)
                with test_log_path.open("a", encoding="utf-8", errors="replace") as log:
                    log.write(
                        f"\nPen calibration at {srv.now():.3f} "
                        f"start=({start['x_mm']:.3f},{start['y_mm']:.3f}) "
                        f"up={up_pos} down={down_pos} "
                        f"contact={footprint['contact_heights']}\n"
                    )
                    log.flush()
                    live_h = srv.current_pen_live_height()
                    for action in actions:
                        kind = action["type"]
                        if kind == "pen":
                            action_down_delay = delay_down_ms
                            if not action["raised"] and delay_down_ms < 50:
                                action_down_delay = 50
                            srv._run_pen_servo_on_port_locked(
                                port,
                                raised=bool(action["raised"]),
                                up_pos=int(action.get("up_pos", up_pos)),
                                down_pos=int(action.get("down_pos", down_pos)),
                                raise_rate=raise_rate,
                                lower_rate=lower_rate,
                                delay_up_ms=delay_up_ms,
                                delay_down_ms=action_down_delay,
                                label=action.get("label"),
                                log=log,
                            )
                            srv.set_pen_live_height(up_pos if action["raised"] else down_pos)
                            live_h = srv.current_pen_live_height()
                        elif kind == "height":
                            h = float(action["height"])
                            hardware.run_pen_to_height_on_port(
                                port,
                                axicli_config=srv.AXICLI_CONFIG,
                                height=h,
                                from_height=live_h,
                                rate_percent=raise_rate,
                                label=action.get("label"),
                                log=log,
                            )
                            srv.set_pen_live_height(h)
                            live_h = h
                        elif kind == "move":
                            end_position = srv._move_to_bed_target_on_port_locked(
                                port,
                                {"x_mm": action["x_mm"], "y_mm": action["y_mm"]},
                                speed_mm_s=float(action["speed_mm_s"]),
                                log=log,
                            )
                        elif kind == "dwell":
                            ms = max(0, int(action.get("ms", 0)))
                            log.write(f"{action.get('label', 'Dwell')}: {ms} ms\n")
                            log.flush()
                            if ms > 0:
                                time.sleep(ms / 1000.0)
                        else:
                            raise RuntimeError(f"Unknown pen calibration action: {action!r}")
                    # Final hard raise with the panel pen-up/down (distinct SC targets).
                    srv._run_pen_servo_on_port_locked(
                        port,
                        raised=True,
                        up_pos=up_pos,
                        down_pos=down_pos,
                        raise_rate=raise_rate,
                        lower_rate=lower_rate,
                        delay_up_ms=max(delay_up_ms, 0),
                        delay_down_ms=delay_down_ms,
                        extra_settle_ms=150,
                        label="Final pen-up after calibration",
                        log=log,
                    )
                    log.write("Pen calibration complete.\n")
                    log.flush()
    except HTTPException:
        raise
    except serial.SerialException as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=repr(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail={"message": "Pen calibration failed", "error": repr(exc)},
        ) from exc
    finally:
        srv.mark_manual_hardware_priority(2.0)

    message = pen_calibration.describe_what_to_look_for(
        pen_up=up_pos,
        pen_down=down_pos,
        contact_step=contact_step,
        extra_deep=extra_deep,
    )
    message = f"{message} {pen_calibration.suggested_pen_down_note()}"

    return {
        "ok": True,
        "message": message,
        "pen_settings": saved_pen,
        "start": start,
        "end": end_position or start,
        "footprint": footprint,
        "contact_heights": footprint["contact_heights"],
        "log_path": str(test_log_path),
    }


def plotter_plot_settings(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)

    with srv.plot_settings_lock:
        if "speed_pendown" in payload:
            srv.plot_settings["speed_pendown"] = srv.validate_speed_setting(payload["speed_pendown"], "speed_pendown")
        if "speed_penup" in payload:
            srv.plot_settings["speed_penup"] = srv.validate_speed_setting(payload["speed_penup"], "speed_penup")
        if "pen_delay_down" in payload:
            srv.plot_settings["pen_delay_down"] = srv.validate_pen_delay_down(payload["pen_delay_down"])
        if "pen_delay_up" in payload:
            srv.plot_settings["pen_delay_up"] = srv.validate_pen_delay_up(payload["pen_delay_up"])
        if "pen_rate_raise" in payload:
            srv.plot_settings["pen_rate_raise"] = srv.validate_pen_rate_raise(payload["pen_rate_raise"])
        if "soft_out_mm" in payload:
            srv.plot_settings["soft_out_mm"] = srv.validate_soft_out_mm(payload["soft_out_mm"])
        if "auto_dip_enabled" in payload:
            srv.plot_settings["auto_dip_enabled"] = srv.resolve_auto_dip_flag(payload["auto_dip_enabled"])
        if "dip_interval_s" in payload:
            srv.plot_settings["dip_interval_s"] = srv.validate_dip_interval(payload["dip_interval_s"])
        if "break_long_strokes" in payload:
            srv.plot_settings["break_long_strokes"] = srv.resolve_auto_dip_flag(payload["break_long_strokes"])
        srv.save_plot_settings_unlocked()
        return {"ok": True, "plot_settings": dict(srv.plot_settings)}


def plotter_paper(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    return {"paper": srv.current_paper_settings(), "paper_sizes": srv.PAPER_SIZES_MM}


def plotter_paper_update(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)

    editable = {"enabled", "size", "orientation", "top_right"}
    unknown = set(payload) - editable - {"top_right_from_current"}
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown paper fields: {', '.join(sorted(unknown))}")

    with srv.paper_settings_lock:
        candidate = srv.current_paper_settings()
        if payload.get("top_right_from_current"):
            candidate["top_right"] = srv.current_software_position()
        for key in editable:
            if key in payload:
                candidate[key] = payload[key]
        try:
            validated = srv.validate_paper_settings(candidate)
        except (ValueError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            raise HTTPException(status_code=400, detail=detail) from exc
        srv.paper_settings.clear()
        srv.paper_settings.update(validated)
        srv.save_paper_settings_unlocked()
        return {"ok": True, "paper": srv.current_paper_settings(), "paper_sizes": srv.PAPER_SIZES_MM}

