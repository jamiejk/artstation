"""Built-in pen motion profiles and job snapshot helpers."""

STANDARD_PROFILE_ID = "standard"
CUSTOM_PROFILE_ID = "custom"

_GRADUAL_KEYS = (
    "gradual_ramp_mm",
    "gradual_exit_ramp_mm",
    "gradual_tail_mm",
    "gradual_segment_mm",
)

_PROFILES = {
    STANDARD_PROFILE_ID: {
        "id": STANDARD_PROFILE_ID,
        "name": "Standard",
        "description": "Normal AxiDraw pen lowering and raising at stroke endpoints.",
        "gradual_ramp_mm": 0.0,
        "gradual_exit_ramp_mm": 0.0,
        "gradual_tail_mm": 0.0,
        "gradual_segment_mm": 0.0,
    },
    "staedtler_marsmatic": {
        "id": "staedtler_marsmatic",
        "name": "Staedtler Marsmatic",
        "description": (
            "Gradually lowers into and raises out of each stroke to reduce endpoint ink dots."
        ),
        "gradual_ramp_mm": 4.375,
        "gradual_exit_ramp_mm": 4.6875,
        "gradual_tail_mm": 0.4375,
        "gradual_segment_mm": 0.5,
    },
    CUSTOM_PROFILE_ID: {
        "id": CUSTOM_PROFILE_ID,
        "name": "Custom",
        "description": "Manual stroke entry/exit distances. Values are saved as entered.",
        "gradual_ramp_mm": 0.0,
        "gradual_exit_ramp_mm": 0.0,
        "gradual_tail_mm": 0.0,
        "gradual_segment_mm": 0.5,
    },
}


def profile_catalog() -> list[dict]:
    """Return independent copies suitable for API responses."""
    return [dict(profile) for profile in _PROFILES.values()]


def resolve_profile(profile_id: object) -> dict:
    key = str(profile_id or STANDARD_PROFILE_ID).strip()
    try:
        return dict(_PROFILES[key])
    except KeyError as exc:
        raise ValueError(f"Unknown pen profile: {key!r}") from exc


def job_snapshot(profile_id: object) -> dict:
    profile = resolve_profile(profile_id)
    return {
        "pen_profile_id": profile["id"],
        "pen_profile_name": profile["name"],
        "gradual_ramp_mm": profile["gradual_ramp_mm"],
        "gradual_exit_ramp_mm": profile["gradual_exit_ramp_mm"],
        "gradual_tail_mm": profile["gradual_tail_mm"],
        "gradual_segment_mm": profile["gradual_segment_mm"],
    }


def gradual_enabled(settings: dict) -> bool:
    return float(settings.get("gradual_ramp_mm", 0) or 0) > 0


def _floats_close(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(float(a) - float(b)) <= tol


def motion_matches_profile(profile: dict, motion: dict) -> bool:
    return all(
        _floats_close(motion.get(key, 0) or 0, profile.get(key, 0) or 0)
        for key in _GRADUAL_KEYS
    )


def name_for_motion(profile_id: object, motion: dict) -> str:
    profile = resolve_profile(profile_id)
    if motion_matches_profile(profile, motion):
        return profile["name"]
    if profile["id"] == CUSTOM_PROFILE_ID:
        return "Custom"
    return f"{profile['name']} (edited)"


def job_fields_from_settings(settings: dict) -> dict:
    """Build job pen-profile fields from saved settings.

    Explicit gradual_* values win when present; otherwise the named profile
    catalog entry is used. That lets the UI show and edit ramp distances while
    still supporting older settings that only stored pen_profile_id.
    """
    profile = resolve_profile(settings.get("pen_profile_id"))
    if all(key in settings for key in _GRADUAL_KEYS):
        motion = {
            "gradual_ramp_mm": float(settings.get("gradual_ramp_mm") or 0),
            "gradual_exit_ramp_mm": float(settings.get("gradual_exit_ramp_mm") or 0),
            "gradual_tail_mm": float(settings.get("gradual_tail_mm") or 0),
            "gradual_segment_mm": float(settings.get("gradual_segment_mm") or 0),
        }
        return {
            "pen_profile_id": profile["id"],
            "pen_profile_name": name_for_motion(profile["id"], motion),
            **motion,
        }
    return job_snapshot(profile["id"])


def seed_gradual_from_profile(settings: dict) -> dict:
    """Fill missing gradual keys from the selected profile preset."""
    profile = resolve_profile(settings.get("pen_profile_id"))
    seeded = dict(settings)
    for key in _GRADUAL_KEYS:
        if key not in seeded or seeded[key] is None:
            seeded[key] = profile[key]
    return seeded
