"""Route handlers for ink-well setup and test endpoints."""

from __future__ import annotations

from fastapi import Body, Header, HTTPException, Request
from typing import Optional

try:
    from server import server as srv
except ImportError:
    import server as srv

def plotter_ink_well(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    return {"ink_well": srv.current_ink_well_settings()}


def plotter_ink_well_update(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)

    editable = {
        "centre",
        "radius_mm",
        "clearance_pos",
        "dip_pos",
        "dwell_ms",
        "drip_dwell_ms",
        "travel_speed_mm_s",
        "dip_circle_count",
        "dip_circle_diameter_mm",
        "installed",
    }
    unknown = set(payload) - editable - {"centre_from_current"}
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown ink well fields: {', '.join(sorted(unknown))}")

    with srv.ink_well_settings_lock:
        candidate = srv.current_ink_well_settings()
        if payload.get("centre_from_current"):
            candidate["centre"] = srv.current_software_position()
            candidate["calibration_id"] = srv.current_position_calibration_id()
        for key in editable:
            if key in payload:
                candidate[key] = payload[key]

        calibration_keys = {
            "centre",
            "radius_mm",
            "clearance_pos",
            "dip_pos",
            "dwell_ms",
            "drip_dwell_ms",
            "dip_circle_count",
            "dip_circle_diameter_mm",
            "calibration_id",
        }
        calibration_changed = bool(payload.get("centre_from_current")) or any(
            candidate.get(key) != srv.ink_well_settings.get(key)
            for key in calibration_keys
        )
        if calibration_changed:
            candidate["test_passed"] = False
            candidate["tested_at"] = None
            candidate["installed"] = False

        try:
            srv.validate_ink_well_settings(
                candidate,
                require_ready=bool(candidate.get("installed")),
            )
            if candidate.get("installed"):
                srv.require_ink_well_current_calibration(candidate)
        except (ValueError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            raise HTTPException(status_code=400, detail=detail) from exc

        srv.ink_well_settings.clear()
        srv.ink_well_settings.update(candidate)
        srv.save_ink_well_settings_unlocked()
        return {
            "ok": True,
            "ink_well": srv.current_ink_well_settings(),
            "test_required": not bool(srv.ink_well_settings.get("test_passed")),
        }


def plotter_ink_well_test(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()
    srv.require_software_position()

    settings = srv.current_ink_well_settings()
    try:
        srv.validate_ink_well_settings(settings, require_ready=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    missing = [
        key
        for key in ("centre", "radius_mm", "clearance_pos", "dip_pos")
        if settings.get(key) is None
    ]
    if missing:
        raise HTTPException(status_code=400, detail=f"Ink well setup is incomplete: {', '.join(missing)}")
    try:
        srv.require_ink_well_current_calibration(settings)
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"{exc} Run the test again after re-setting the centre.",
        ) from exc

    test_job = {
        "id": "__ink_well_test__",
        "auto_dip_enabled": True,
        "ink_well": srv.ink_well_plot_snapshot({**settings, "test_passed": True}),
    }
    test_log_path = srv.LOGS_DIR / "ink-well-test.log"
    try:
        with test_log_path.open("a", encoding="utf-8", errors="replace") as log:
            log.write(f"\nInk well test at {srv.now():.3f}\n")
            result = srv.execute_dip_cycle(test_job, log)
    except HTTPException:
        with test_log_path.open("a", encoding="utf-8", errors="replace") as log:
            srv.attempt_dip_clearance_raise(test_job, log)
        raise
    except Exception as exc:
        with test_log_path.open("a", encoding="utf-8", errors="replace") as log:
            srv.attempt_dip_clearance_raise(test_job, log)
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        raise HTTPException(
            status_code=500,
            detail={"message": "Ink well test failed", "error": detail},
        ) from exc

    with srv.ink_well_settings_lock:
        srv.ink_well_settings["test_passed"] = False
        srv.ink_well_settings["tested_at"] = srv.now()
        srv.ink_well_settings["installed"] = False
        srv.save_ink_well_settings_unlocked()
        saved = srv.current_ink_well_settings()
    return {
        "ok": True,
        "message": "Ink well test cycle finished. Confirm it passed only if the nib touched fluid cleanly.",
        "result": result,
        "ink_well": saved,
        "log_path": str(test_log_path),
    }


def plotter_ink_well_confirm_test(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.require_localhost(request)
    srv.check_token(x_plotter_token)

    with srv.ink_well_settings_lock:
        candidate = srv.current_ink_well_settings()
        if candidate.get("tested_at") is None:
            raise HTTPException(status_code=400, detail="Run the ink well test cycle before confirming it passed")
        candidate["test_passed"] = True
        candidate["installed"] = True
        try:
            srv.validate_ink_well_settings(candidate, require_ready=True)
            srv.require_ink_well_current_calibration(candidate)
        except (ValueError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            raise HTTPException(status_code=400, detail=detail) from exc
        srv.ink_well_settings.clear()
        srv.ink_well_settings.update(candidate)
        srv.save_ink_well_settings_unlocked()
        saved = srv.current_ink_well_settings()
    return {
        "ok": True,
        "message": "Ink well test confirmed and ink well check enabled.",
        "ink_well": saved,
    }

