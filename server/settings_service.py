"""Runtime settings accessors and validation for pen, plot, paper, and ink-well configuration.

Wraps settings_store and settings helpers around the in-memory settings dicts owned by server.py; all state access goes through the server namespace so there is a single source of truth.
"""

from __future__ import annotations

import math
from fastapi import HTTPException

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import settings as settings_utils
    from server import settings_store
    from server import pen_profiles
    from server import state_store
except ImportError:
    import settings as settings_utils
    import settings_store
    import pen_profiles
    import state_store

def load_pen_settings() -> None:
    def normalize(defaults: dict, data: dict) -> dict:
        try:
            profile_id = pen_profiles.resolve_profile(
                data.get("pen_profile_id", defaults["pen_profile_id"])
            )["id"]
        except ValueError:
            profile_id = defaults["pen_profile_id"]
        profile = pen_profiles.resolve_profile(profile_id)
        # Older settings only stored profile id; seed ramps from the catalog.
        seeded = pen_profiles.seed_gradual_from_profile(
            {
                **data,
                "pen_profile_id": profile_id,
            }
        )
        return {
            "pen_pos_up": int(data.get("pen_pos_up", defaults["pen_pos_up"])),
            "pen_pos_down": int(data.get("pen_pos_down", defaults["pen_pos_down"])),
            "pause_clearance_pos": int(
                data.get("pause_clearance_pos", defaults["pause_clearance_pos"])
            ),
            "pen_profile_id": profile_id,
            "gradual_ramp_mm": settings_utils.validate_gradual_distance_mm(
                seeded.get("gradual_ramp_mm", profile["gradual_ramp_mm"]),
                "gradual_ramp_mm",
            ),
            "gradual_exit_ramp_mm": settings_utils.validate_gradual_distance_mm(
                seeded.get("gradual_exit_ramp_mm", profile["gradual_exit_ramp_mm"]),
                "gradual_exit_ramp_mm",
            ),
            "gradual_tail_mm": settings_utils.validate_gradual_distance_mm(
                seeded.get("gradual_tail_mm", profile["gradual_tail_mm"]),
                "gradual_tail_mm",
                max_mm=25.0,
            ),
            "gradual_segment_mm": settings_utils.validate_gradual_segment_mm(
                seeded.get("gradual_segment_mm", profile["gradual_segment_mm"] or 0.5)
            ),
        }

    settings_store.load_settings(
        path=srv.PEN_SETTINGS_PATH,
        target=srv.pen_settings,
        lock=srv.pen_settings_lock,
        defaults={
            "pen_pos_up": srv.DEFAULT_PEN_POS_UP,
            "pen_pos_down": srv.DEFAULT_PEN_POS_DOWN,
            "pause_clearance_pos": srv.DEFAULT_PAUSE_CLEARANCE_POS,
            "pen_profile_id": pen_profiles.STANDARD_PROFILE_ID,
            "gradual_ramp_mm": 0.0,
            "gradual_exit_ramp_mm": 0.0,
            "gradual_tail_mm": 0.0,
            "gradual_segment_mm": 0.5,
        },
        normalize=normalize,
    )


def save_pen_settings_unlocked() -> None:
    settings_store.save_settings_unlocked(srv.PEN_SETTINGS_PATH, srv.pen_settings)


def current_pen_settings() -> dict:
    return settings_store.current_settings(srv.pen_settings, srv.pen_settings_lock)


def apply_pen_settings_to_job(job: dict, settings: dict) -> None:
    job["pen_pos_down"] = settings["pen_pos_down"]
    job["pen_pos_up"] = settings["pen_pos_up"]
    if "pause_clearance_pos" in settings:
        job["pause_clearance_pos"] = settings["pause_clearance_pos"]
    job.update(pen_profiles.job_fields_from_settings(settings))


def load_plot_settings() -> None:
    def normalize(defaults: dict, data: dict) -> dict:
        return {
            "speed_pendown": int(data.get("speed_pendown", defaults["speed_pendown"])),
            "speed_penup": int(data.get("speed_penup", defaults["speed_penup"])),
            "pen_delay_down": srv.validate_pen_delay_down(data.get("pen_delay_down", defaults["pen_delay_down"])),
            "pen_delay_up": srv.validate_pen_delay_up(data.get("pen_delay_up", defaults["pen_delay_up"])),
            "pen_rate_raise": srv.validate_pen_rate_raise(data.get("pen_rate_raise", defaults["pen_rate_raise"])),
            "soft_out_mm": srv.validate_soft_out_mm(data.get("soft_out_mm", defaults["soft_out_mm"])),
            "auto_dip_enabled": srv.resolve_auto_dip_flag(data.get("auto_dip_enabled", defaults["auto_dip_enabled"])),
            "dip_interval_s": srv.validate_dip_interval(data.get("dip_interval_s", defaults["dip_interval_s"])),
            "break_long_strokes": bool(data.get("break_long_strokes", defaults["break_long_strokes"])),
        }

    settings_store.load_settings(
        path=srv.PLOT_SETTINGS_PATH,
        target=srv.plot_settings,
        lock=srv.plot_settings_lock,
        defaults={
            "speed_pendown": srv.DEFAULT_SPEED_PENDOWN,
            "speed_penup": srv.DEFAULT_SPEED_PENUP,
            "pen_delay_down": srv.DEFAULT_PEN_DELAY_DOWN,
            "pen_delay_up": srv.DEFAULT_PEN_DELAY_UP,
            "pen_rate_raise": srv.DEFAULT_PEN_RATE_RAISE,
            "soft_out_mm": srv.DEFAULT_SOFT_OUT_MM,
            "auto_dip_enabled": False,
            "dip_interval_s": 60.0,
            "break_long_strokes": False,
        },
        normalize=normalize,
    )


def save_plot_settings_unlocked() -> None:
    settings_store.save_settings_unlocked(srv.PLOT_SETTINGS_PATH, srv.plot_settings)


def current_plot_settings() -> dict:
    return settings_store.current_settings(srv.plot_settings, srv.plot_settings_lock)


def apply_plot_settings_to_job(job: dict, settings: dict) -> None:
    for key in (
        "speed_pendown",
        "speed_penup",
        "pen_delay_down",
        "pen_delay_up",
        "pen_rate_raise",
        "soft_out_mm",
    ):
        job[key] = settings.get(key, 0.0) if key == "soft_out_mm" else settings[key]


def paper_dimensions(settings: dict) -> dict:
    return settings_utils.paper_dimensions(settings)


def validate_paper_settings(settings: dict) -> dict:
    return settings_utils.validate_paper_settings(
        settings,
        bed_width_mm=srv.BED_WIDTH_MM,
        bed_height_mm=srv.BED_HEIGHT_MM,
    )


def load_paper_settings() -> None:
    def defaults() -> dict:
        return srv.validate_paper_settings(
            {
                "state_version": 1,
                "enabled": True,
                "size": "A3",
                "orientation": "portrait",
                "top_right": None,
            }
        )

    def normalize(defaults: dict, data: dict) -> dict:
        if data.get("state_version") != 1:
            raise ValueError("unsupported state version")
        candidate = dict(defaults)
        candidate.update(data)
        return srv.validate_paper_settings(candidate)

    settings_store.load_settings(
        path=srv.PAPER_SETTINGS_PATH,
        target=srv.paper_settings,
        lock=srv.paper_settings_lock,
        defaults=defaults,
        normalize=normalize,
    )


def save_paper_settings_unlocked() -> None:
    settings_store.save_settings_unlocked(srv.PAPER_SETTINGS_PATH, srv.paper_settings)


def current_paper_settings() -> dict:
    return settings_store.current_settings(srv.paper_settings, srv.paper_settings_lock, deep=True)


def load_ink_well_settings() -> None:
    defaults = {
        "state_version": 1,
        "installed": False,
        "centre": None,
        "radius_mm": None,
        "clearance_pos": None,
        "dip_pos": None,
        "dwell_ms": 1000,
        "drip_dwell_ms": 0,
        "travel_speed_mm_s": srv.DEFAULT_INK_WELL_TRAVEL_SPEED_MM_S,
        "dip_circle_count": 3,
        "dip_circle_diameter_mm": 10.0,
        "calibration_id": None,
        "test_passed": False,
        "tested_at": None,
    }

    def normalize(defaults: dict, data: dict) -> dict:
        if data.get("state_version") != 1:
            raise ValueError("unsupported state version")
        candidate = dict(defaults)
        candidate.update(data)
        # Allow reload of a centre that fails dip-circle edge clearance so the
        # operator can fix it after recalibration without losing the saved setup.
        return srv.validate_ink_well_settings(
            candidate,
            require_ready=bool(candidate.get("installed")),
            require_dip_circles_on_bed=False,
        )

    settings_store.load_settings(
        path=srv.INK_WELL_SETTINGS_PATH,
        target=srv.ink_well_settings,
        lock=srv.ink_well_settings_lock,
        defaults=defaults,
        normalize=normalize,
    )


def save_ink_well_settings_unlocked() -> None:
    settings_store.save_settings_unlocked(srv.INK_WELL_SETTINGS_PATH, srv.ink_well_settings)


def current_ink_well_settings() -> dict:
    return settings_store.current_settings(srv.ink_well_settings, srv.ink_well_settings_lock, deep=True)


def validate_ink_well_settings(
    settings: dict,
    *,
    require_ready: bool = False,
    require_dip_circles_on_bed: bool = True,
) -> dict:
    centre = settings.get("centre")
    if centre is not None:
        if not isinstance(centre, dict) or "x_mm" not in centre or "y_mm" not in centre:
            raise ValueError("Ink well centre must contain x_mm and y_mm")
        x_mm, y_mm = srv.validate_bed_target(centre["x_mm"], centre["y_mm"])
        settings["centre"] = {"x_mm": x_mm, "y_mm": y_mm}

    radius = settings.get("radius_mm")
    if radius is not None:
        radius = float(radius)
        if not math.isfinite(radius) or not 1 <= radius <= 250:
            raise ValueError("Ink well radius_mm must be between 1 and 250")
        settings["radius_mm"] = radius

    for key in ("clearance_pos", "dip_pos"):
        value = settings.get(key)
        if value is not None:
            try:
                settings[key] = srv.validate_pen_position(value, key)
            except HTTPException as exc:
                raise ValueError(str(exc.detail)) from exc

    for key, maximum in (("dwell_ms", 30000), ("drip_dwell_ms", 30000)):
        value = int(settings.get(key, 0))
        if not 0 <= value <= maximum:
            raise ValueError(f"{key} must be between 0 and {maximum}")
        settings[key] = value

    travel_speed_value = settings.get("travel_speed_mm_s")
    travel_speed = srv.DEFAULT_INK_WELL_TRAVEL_SPEED_MM_S if travel_speed_value is None else float(travel_speed_value)
    if not math.isfinite(travel_speed) or not 1 <= travel_speed <= srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S:
        raise ValueError(f"travel_speed_mm_s must be between 1 and {srv.SAFE_MANUAL_MAX_XY_SPEED_MM_S:g}")
    settings["travel_speed_mm_s"] = travel_speed

    circle_count_value = settings.get("dip_circle_count")
    circle_count = 3 if circle_count_value is None else int(circle_count_value)
    if not 0 <= circle_count <= 10:
        raise ValueError("dip_circle_count must be between 0 and 10")
    settings["dip_circle_count"] = circle_count

    circle_diameter_value = settings.get("dip_circle_diameter_mm")
    circle_diameter = 10.0 if circle_diameter_value is None else float(circle_diameter_value)
    if not math.isfinite(circle_diameter) or not 0 <= circle_diameter <= 50:
        raise ValueError("dip_circle_diameter_mm must be between 0 and 50")
    if settings.get("radius_mm") is not None and circle_diameter > float(settings["radius_mm"]) * 2:
        raise ValueError("dip_circle_diameter_mm must fit inside the ink well radius")
    settings["dip_circle_diameter_mm"] = circle_diameter

    # Pickup circles move around the centre by diameter/2. That path must stay
    # on the bed — a centre near the edge is valid on its own but the circles are not.
    # Skip on disk load so a slightly out-of-bounds saved setup still reloads; enforce
    # on save/test so the operator gets a clear fix message.
    if (
        require_dip_circles_on_bed
        and settings.get("centre") is not None
        and circle_count > 0
        and circle_diameter > 0
    ):
        half = circle_diameter / 2.0
        cx = float(settings["centre"]["x_mm"])
        cy = float(settings["centre"]["y_mm"])
        if not (
            half <= cx <= srv.BED_WIDTH_MM - half
            and half <= cy <= srv.BED_HEIGHT_MM - half
        ):
            raise ValueError(
                f"Dip circles (diameter {circle_diameter:g} mm) need {half:g} mm clearance "
                f"from every bed edge. Centre is ({cx:g}, {cy:g}); bed is "
                f"0..{srv.BED_WIDTH_MM:g} × 0..{srv.BED_HEIGHT_MM:g} mm. "
                "Move the head further onto the bed and press Set Centre Here, "
                "or reduce Pickup circle diameter (set 0 to disable circles)."
            )

    calibration_id = settings.get("calibration_id")
    if calibration_id is not None and not isinstance(calibration_id, str):
        raise ValueError("Ink well calibration_id must be a string")

    if require_ready:
        missing = [
            key
            for key in ("centre", "radius_mm", "clearance_pos", "dip_pos")
            if settings.get(key) is None
        ]
        if missing:
            raise ValueError(f"Ink well setup is incomplete: {', '.join(missing)}")
        if not settings.get("test_passed"):
            raise ValueError("Ink well test cycle must pass before it can be marked installed")
    return settings


def require_ink_well_current_calibration(settings: dict) -> None:
    if settings.get("calibration_id") != srv.current_position_calibration_id():
        raise ValueError(
            "Ink well centre was saved under a different plotter calibration. "
            "Move the head to the ink well centre and press Set Centre Here."
        )


def ink_well_plot_snapshot(settings: dict) -> dict:
    srv.validate_ink_well_settings(settings, require_ready=True)
    srv.require_ink_well_current_calibration(settings)
    return {
        "centre": dict(settings["centre"]),
        "radius_mm": settings["radius_mm"],
        "clearance_pos": settings["clearance_pos"],
        "dip_pos": settings["dip_pos"],
        "dwell_ms": settings["dwell_ms"],
        "drip_dwell_ms": settings["drip_dwell_ms"],
        "travel_speed_mm_s": settings["travel_speed_mm_s"],
        "dip_circle_count": settings["dip_circle_count"],
        "dip_circle_diameter_mm": settings["dip_circle_diameter_mm"],
        "tested_at": settings["tested_at"],
    }


def validate_speed_setting(value: int, name: str) -> int:
    return settings_utils.validate_speed_setting(value, name)


def validate_pen_position(value: int, name: str) -> int:
    return settings_utils.validate_pen_position(value, name)


def validate_pen_delay_down(value: int) -> int:
    return settings_utils.validate_pen_delay_down(value)


def validate_pen_delay_up(value: int) -> int:
    return settings_utils.validate_pen_delay_up(value)


def validate_pen_rate_raise(value: int) -> int:
    return settings_utils.validate_pen_rate_raise(value)


def validate_soft_out_mm(value: float) -> float:
    return settings_utils.validate_soft_out_mm(value)


def axicli_for_job(job: dict) -> str:
    return (
        srv.AXICLI_SOFT_OUT
        if float(job.get("soft_out_mm", 0) or 0) > 0 or pen_profiles.gradual_enabled(job)
        else srv.AXICLI
    )


def validate_dip_interval(value: float) -> float:
    return settings_utils.validate_dip_interval(value)


def resolve_auto_dip_flag(*values) -> bool:
    return settings_utils.resolve_auto_dip_flag(*values)


def auto_dip_flag_was_provided(*values) -> bool:
    return settings_utils.auto_dip_flag_was_provided(*values)

