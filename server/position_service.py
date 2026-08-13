"""Bed-coordinate, calibration, and software-position accessors.

Owns offset persistence, Home/current position bookkeeping, bed-target and keep-out validation, and raw<->bed coordinate transforms. Position state lives in server.py and is reached via the server namespace.
"""

from __future__ import annotations

import math
import uuid
from fastapi import HTTPException

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import state_store
    from server import positioning
except ImportError:
    import state_store
    import positioning

try:
    from server.ink_dip import find_keepout_collision, segment_intersects_keepout
except ImportError:
    from ink_dip import find_keepout_collision, segment_intersects_keepout

def load_position_offset() -> None:
    
    
    try:
        data = state_store.read_json(srv.POSITION_PATH)
        if data is None:
            return
        if data.get("state_version") != srv.POSITION_STATE_VERSION:
            print("Ignoring legacy position state; recalibration is required", flush=True)
            return
        srv.position_offset = {
            "x_mm": float(data.get("x_mm", 0.0)),
            "y_mm": float(data.get("y_mm", 0.0)),
        }
        has_calibration_id = False
        if isinstance(data.get("calibration_id"), str) and data["calibration_id"]:
            srv.position_calibration_id = data["calibration_id"]
            has_calibration_id = True
        srv.position_calibration_enabled = bool(data.get("calibration_enabled", True))
        srv.position_bed_calibrated = bool(data.get("bed_calibrated", False))
        srv.position_reference_reason = str(
            data.get("position_reference_reason")
            or ("restored" if srv.position_bed_calibrated else "not_calibrated")
        )
        srv.position_reference_updated_at = float(data.get("position_reference_updated_at") or srv.now())
        current = data.get("current_position")
        if isinstance(current, dict):
            srv.position_current = {
                "x_mm": float(current.get("x_mm", 0.0)),
                "y_mm": float(current.get("y_mm", 0.0)),
            }
        home = data.get("home_position")
        if isinstance(home, dict):
            srv.home_position = {
                "x_mm": float(home.get("x_mm", 0.0)),
                "y_mm": float(home.get("y_mm", 0.0)),
            }
        if not has_calibration_id:
            srv.save_position_offset_unlocked()
    except Exception as exc:
        print(f"Could not load {srv.POSITION_PATH}: {exc}", flush=True)


def save_position_offset_unlocked() -> None:
    data = {
        "state_version": srv.POSITION_STATE_VERSION,
        "x_mm": srv.position_offset["x_mm"],
        "y_mm": srv.position_offset["y_mm"],
        "calibration_id": srv.position_calibration_id,
        "calibration_enabled": srv.position_calibration_enabled,
        "bed_calibrated": srv.position_bed_calibrated,
        "position_reference_reason": srv.position_reference_reason,
        "position_reference_updated_at": srv.position_reference_updated_at,
    }
    if srv.position_current is not None:
        data["current_position"] = dict(srv.position_current)
    if srv.home_position is not None:
        data["home_position"] = dict(srv.home_position)
    state_store.write_json(srv.POSITION_PATH, data)


def renew_position_calibration_unlocked() -> None:
    
    srv.position_calibration_id = uuid.uuid4().hex


def mark_position_reference_unlocked(reason: str) -> None:
    
    srv.position_reference_reason = str(reason)
    srv.position_reference_updated_at = srv.now()


def current_position_calibration_id() -> str:
    with srv.position_lock:
        return srv.position_calibration_id


def raw_xy_to_bed_xy(raw_xy: dict | None) -> dict | None:
    return positioning.raw_xy_to_bed_xy(raw_xy)


def bed_delta_to_raw_delta(x_mm: float, y_mm: float) -> dict:
    return positioning.bed_delta_to_raw_delta(x_mm, y_mm)


def apply_position_offset(raw_xy: dict | None) -> dict | None:
    bed_xy = srv.raw_xy_to_bed_xy(raw_xy)
    if bed_xy is None:
        return None
    with srv.position_lock:
        return {
            "x_mm": bed_xy["x_mm"] + srv.position_offset["x_mm"],
            "y_mm": bed_xy["y_mm"] + srv.position_offset["y_mm"],
        }


def current_position_estimate(raw_xy: dict | None) -> dict | None:
    if raw_xy is not None:
        return srv.apply_position_offset(raw_xy)
    with srv.position_lock:
        if srv.position_current is not None:
            return dict(srv.position_current)
    return None


def set_current_position_unlocked(x_mm: float, y_mm: float) -> None:
    """Record the live head coordinate.

    Do **not** clamp to the bed here. Clamping software XY while QS/offset stay
    unclamped makes the blue @ disagree with the controller: a short drag "right"
    still targets left of the true head and the motors grind against each other
    or a hard stop. Bed limits are enforced on *targets* (validate_bed_target).
    """
    
    srv.position_current = {"x_mm": float(x_mm), "y_mm": float(y_mm)}


def snap_position_estimate_into_bed_unlocked(raw_xy: dict | None) -> dict | None:
    """If QS+offset is outside the bed, shift the offset so the live point maps inside.

    Used after rail crashes / desync so absolute moves do not always aim left of a
    phantom X past the right edge (or similar).
    """
    estimated = srv.apply_position_offset(raw_xy)
    if estimated is None:
        return None
    clamped = positioning.clamp_bed_position(
        estimated["x_mm"],
        estimated["y_mm"],
        bed_width_mm=srv.BED_WIDTH_MM,
        bed_height_mm=srv.BED_HEIGHT_MM,
    )
    dx = clamped["x_mm"] - estimated["x_mm"]
    dy = clamped["y_mm"] - estimated["y_mm"]
    if abs(dx) < 1e-9 and abs(dy) < 1e-9:
        srv.set_current_position_unlocked(estimated["x_mm"], estimated["y_mm"])
        return estimated
    srv.position_offset["x_mm"] = float(srv.position_offset["x_mm"]) + dx
    srv.position_offset["y_mm"] = float(srv.position_offset["y_mm"]) + dy
    srv.set_current_position_unlocked(clamped["x_mm"], clamped["y_mm"])
    srv.mark_position_reference_unlocked("bed_frame_snapped")
    srv.save_position_offset_unlocked()
    return dict(clamped)


def set_home_position_unlocked(x_mm: float, y_mm: float) -> None:
    
    srv.home_position = positioning.clamp_bed_position(
        x_mm,
        y_mm,
        bed_width_mm=srv.BED_WIDTH_MM,
        bed_height_mm=srv.BED_HEIGHT_MM,
    )


def current_home_position() -> dict:
    with srv.position_lock:
        if srv.home_position is None:
            raise HTTPException(status_code=409, detail="Calibrate the plotter before returning home")
        return dict(srv.home_position)


def invalidate_position_reference_unlocked(reason: str = "position_unverified") -> None:
    
    srv.position_current = None
    srv.home_position = None
    srv.position_bed_calibrated = False
    srv.position_offset["x_mm"] = 0.0
    srv.position_offset["y_mm"] = 0.0
    srv.renew_position_calibration_unlocked()
    srv.mark_position_reference_unlocked(reason)
    srv.save_position_offset_unlocked()


def require_software_position() -> None:
    with srv.position_lock:
        calibrated = srv.position_current is not None
    if not calibrated:
        raise HTTPException(
            status_code=409,
            detail="Calibrate the current position first with Set X/Y before jogging or dragging.",
        )


def require_position_calibration_enabled(action: str) -> None:
    with srv.position_lock:
        enabled = srv.position_calibration_enabled
        calibrated = srv.position_bed_calibrated
    if not enabled or not calibrated:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{action} requires a completed Plot Bed Calibration. "
                "Use Calibrate bed… (free-move to top-left, then confirm), "
                "or arrow controls for relative movement until then."
            ),
        )


def validate_bed_target(x_mm: float, y_mm: float) -> tuple[float, float]:
    x_mm = float(x_mm)
    y_mm = float(y_mm)
    if not math.isfinite(x_mm) or not math.isfinite(y_mm):
        raise HTTPException(status_code=400, detail="Target coordinates must be finite numbers")
    if not (0 <= x_mm <= srv.BED_WIDTH_MM and 0 <= y_mm <= srv.BED_HEIGHT_MM):
        raise HTTPException(
            status_code=400,
            detail=f"Target must be within 0..{srv.BED_WIDTH_MM:g}mm X and 0..{srv.BED_HEIGHT_MM:g}mm Y",
        )
    return x_mm, y_mm


def check_motion_keepout(current: dict, target_x: float, target_y: float) -> None:
    """Block manual motion that crosses an installed ink well keep-out zone.

    Only checks when bed calibration is active and the ink well is marked
    installed. Raises HTTPException(400) on collision.
    """
    with srv.position_lock:
        calibration_enabled = srv.position_calibration_enabled
        bed_calibrated = srv.position_bed_calibrated
    if not calibration_enabled or not bed_calibrated:
        return
    well = srv.current_ink_well_settings()
    if not well.get("installed"):
        return
    centre = well.get("centre")
    radius = well.get("radius_mm")
    if centre is None or radius is None:
        return
    collision = segment_intersects_keepout(
        (current["x_mm"], current["y_mm"]),
        (target_x, target_y),
        centre_mm=(centre["x_mm"], centre["y_mm"]),
        radius_mm=radius,
    )
    if collision is not None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Movement blocked: path crosses the installed ink well keep-out zone "
                f"(centre {centre['x_mm']:.1f}, {centre['y_mm']:.1f} mm, "
                f"radius {radius:.1f} mm). "
                f"Disable the ink well check or move around it."
            ),
        )


def current_software_position() -> dict:
    with srv.position_lock:
        if srv.position_current is None:
            raise HTTPException(status_code=409, detail="Software position is not calibrated")
        return dict(srv.position_current)

