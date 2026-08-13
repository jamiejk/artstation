from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException, Request, Body
from fastapi.responses import FileResponse
from pathlib import Path
from typing import Optional, List
from types import SimpleNamespace
import os
import time
import uuid
import shutil
import queue
import threading
import subprocess
import signal
import secrets
import json
import math
import serial
import traceback

try:
    from server import hardware
    from server import job_model
    from server import job_runner
    from server import plot_execution
    from server import positioning
    from server import state_store
    from server import settings_store
    from server import settings as settings_utils
    from server import svg_utils
    from server import timing_log
    from server import auth
    from server import pen_calibration
    from server import pen_profiles
except ImportError:
    import hardware
    import job_model
    import job_runner
    import plot_execution
    import positioning
    import state_store
    import settings_store
    import settings as settings_utils
    import svg_utils
    import timing_log
    import auth
    import pen_calibration
    import pen_profiles

try:
    from server.ink_dip import (
        estimate_checkpoint_schedule,
        find_keepout_collision,
        parse_plob_polylines,
        segment_intersects_keepout,
        write_checkpoint_digest,
    )
except ModuleNotFoundError:
    from ink_dip import (
        estimate_checkpoint_schedule,
        find_keepout_collision,
        parse_plob_polylines,
        segment_intersects_keepout,
        write_checkpoint_digest,
    )

APP_NAME = "ArtStation Layer Plotter Server"

BASE_DIR = Path.home() / "plotter"
VERSION_PATH = BASE_DIR / "VERSION"
JOBS_DIR = BASE_DIR / "jobs"
LOGS_DIR = BASE_DIR / "logs"
STATIC_DIR = BASE_DIR / "server" / "static"
POSITION_PATH = BASE_DIR / "plotter_position.json"
PEN_SETTINGS_PATH = BASE_DIR / "plotter_pen_settings.json"
PLOT_SETTINGS_PATH = BASE_DIR / "plotter_plot_settings.json"
INK_WELL_SETTINGS_PATH = BASE_DIR / "plotter_ink_well_settings.json"
PAPER_SETTINGS_PATH = BASE_DIR / "plotter_paper_settings.json"

AXICLI = os.environ.get("AXICLI", str(BASE_DIR / "venv" / "bin" / "axicli"))
AXICLI_SOFT_OUT = os.environ.get(
    "AXICLI_SOFT_OUT",
    str(BASE_DIR / "scripts" / "axicli-softout"),
)
PLOTTER_PORT = os.environ.get("PLOTTER_PORT", "/dev/ttyACM0")
AXICLI_CONFIG = Path(os.environ.get("AXICLI_CONFIG", str(BASE_DIR / "axidraw_servo_conf.py")))

JOBS_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title=APP_NAME)

job_queue: queue.Queue[str] = queue.Queue()
jobs: dict[str, dict] = {}
jobs_lock = threading.RLock()
hardware_lock = threading.RLock()
active_process_lock = threading.RLock()
active_process: subprocess.Popen | None = None
active_process_job_id: str | None = None
motor_resolution_cache_lock = threading.RLock()
motor_resolution_cache = {"value": None, "checked_at": 0.0}
hardware_state_lock = threading.RLock()
cached_hardware_state: dict = {
    "busy": False,
    "connected": False,
    "port": PLOTTER_PORT,
    "message": "Hardware telemetry has not been read yet",
    "telemetry_stale": True,
    "telemetry_updated_at": None,
}
manual_hardware_priority_lock = threading.RLock()
manual_hardware_priority_until = 0.0
position_lock = threading.RLock()
position_offset = {"x_mm": 0.0, "y_mm": 0.0}
position_current: dict | None = None
home_position: dict | None = None
position_calibration_id = uuid.uuid4().hex
position_calibration_enabled = True
position_bed_calibrated = False
position_reference_reason = "not_calibrated"
position_reference_updated_at = time.time()
pen_settings_lock = threading.RLock()
pen_settings = {
    "pen_pos_up": 65,
    "pen_pos_down": 35,
    "pause_clearance_pos": 100,
    "pen_profile_id": pen_profiles.STANDARD_PROFILE_ID,
    "gradual_ramp_mm": 0.0,
    "gradual_exit_ramp_mm": 0.0,
    "gradual_tail_mm": 0.0,
    "gradual_segment_mm": 0.5,
}
# Live absolute pen height on the 0–100 software map (for Shift+arrow Z jog).
# None until first pen command / jog; then tracked in process memory only.
pen_live_height_lock = threading.RLock()
pen_live_height: float | None = None
AXIDRAW_PEN_POSITION_MIN = settings_utils.AXIDRAW_PEN_POSITION_MIN
AXIDRAW_PEN_POSITION_MAX = settings_utils.AXIDRAW_PEN_POSITION_MAX
plot_settings_lock = threading.RLock()
plot_settings = {
    "speed_pendown": 15,
    "speed_penup": 40,
    "pen_delay_down": 0,
    "pen_delay_up": 0,
    "pen_rate_raise": 75,
    "soft_out_mm": 0.0,
    "auto_dip_enabled": False,
    "dip_interval_s": 60.0,
    "break_long_strokes": False,
}
ink_well_settings_lock = threading.RLock()
ink_well_settings = {
    "state_version": 1,
    "installed": False,
    "centre": None,
    "radius_mm": None,
    "clearance_pos": None,
    "dip_pos": None,
    "dwell_ms": 1000,
    "drip_dwell_ms": 0,
    "dip_circle_count": 3,
    "dip_circle_diameter_mm": 10.0,
    "test_passed": False,
    "tested_at": None,
}
PAPER_SIZES_MM = settings_utils.PAPER_SIZES_MM
paper_settings_lock = threading.RLock()
paper_settings = {
    "state_version": 1,
    "enabled": True,
    "size": "A3",
    "orientation": "portrait",
    "top_right": None,
}
POSITION_STATE_VERSION = 2

operator_event = threading.Event()
operator_lock = threading.Lock()
operator_prompt: dict = {
    "active": False,
    "job_id": None,
    "message": None,
    "action": None,
    "created_at": None,
}


ACTIVE_CANCELLABLE_STATUSES = {
    "queued",
    "queued_for_operator",
    "waiting_for_operator",
    "paused",
    "dip_failed",
}

# Statuses that leave the carriage mid-plot when abandoned; cancel/delete/clear
# of these jobs best-effort returns Home so the head is not stranded.
ABANDONED_PLOT_HOME_STATUSES = {
    "paused",
}

RUNNING_STATUSES = {
    "running",
    "queued_for_resume",
    "dipping",
}

PLOT_PREVIEW_STATUSES = {
    "queued",
    "queued_for_operator",
    "waiting_for_operator",
    "queued_for_resume",
    "running",
    "paused",
    "dipping",
    "dip_failed",
}

JOB_DELETE_BLOCKED_STATUSES = {
    "queued",
    "queued_for_operator",
    "waiting_for_operator",
    "queued_for_resume",
    "running",
    "dipping",
}


def cancel_job_record(job: dict, *, reason: str) -> bool:
    if job.get("status") not in ACTIVE_CANCELLABLE_STATUSES:
        return False
    job.update(
        {
            "status": "cancelled",
            "finished_at": now(),
            "operator_message": reason,
            "cancelled_at": now(),
        }
    )
    return True


def delete_job_record_unlocked(job_id: str, *, keep_files: bool = True) -> dict:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    status = job.get("status")
    if status in JOB_DELETE_BLOCKED_STATUSES:
        raise HTTPException(status_code=400, detail=f"Job cannot be deleted from status {status!r}")

    del jobs[job_id]

    if keep_files:
        state_store.delete_job_metadata(JOBS_DIR, job_id)
    else:
        shutil.rmtree(job_dir(job_id), ignore_errors=True)
        log_path = Path(job.get("log_path", ""))
        if log_path.exists() and log_path.is_file():
            log_path.unlink()

    return {"id": job_id, "status": status}


validate_svg_text = svg_utils.validate_svg_text


def validate_svg_file(path: Path) -> dict:
    return svg_utils.validate_svg_file(
        path,
        max_width_mm=MAX_PLOTTER_WIDTH_MM,
        max_height_mm=MAX_PLOTTER_HEIGHT_MM,
    )


PLOTTER_TOKEN = auth.required_plotter_token()
auth.configure(PLOTTER_TOKEN)
check_token = auth.check_token
require_localhost = auth.require_localhost
MAX_PLOTTER_WIDTH_MM = float(os.environ.get("MAX_PLOTTER_WIDTH_MM", "609.6"))
MAX_PLOTTER_HEIGHT_MM = float(os.environ.get("MAX_PLOTTER_HEIGHT_MM", "914.4"))
BED_WIDTH_MM = float(os.environ.get("PLOTTER_BED_WIDTH_MM", "609.6"))
BED_HEIGHT_MM = float(os.environ.get("PLOTTER_BED_HEIGHT_MM", "914.4"))
DEFAULT_PEN_POS_DOWN = int(os.environ.get("PLOTTER_PEN_POS_DOWN", "35"))
DEFAULT_PEN_POS_UP = int(os.environ.get("PLOTTER_PEN_POS_UP", "65"))
DEFAULT_PAUSE_CLEARANCE_POS = int(os.environ.get("PLOTTER_PAUSE_CLEARANCE_POS", "100"))
DEFAULT_SPEED_PENDOWN = int(os.environ.get("PLOTTER_SPEED_PENDOWN", "15"))
DEFAULT_SPEED_PENUP = int(os.environ.get("PLOTTER_SPEED_PENUP", "40"))
DEFAULT_PEN_DELAY_DOWN = int(os.environ.get("PLOTTER_PEN_DELAY_DOWN", "0"))
DEFAULT_PEN_DELAY_UP = int(os.environ.get("PLOTTER_PEN_DELAY_UP", "0"))
DEFAULT_PEN_RATE_RAISE = int(os.environ.get("PLOTTER_PEN_RATE_RAISE", "75"))
DEFAULT_SOFT_OUT_MM = float(os.environ.get("PLOTTER_SOFT_OUT_MM", "0"))
DEFAULT_PEN_RATE_LOWER = int(os.environ.get("PLOTTER_PEN_RATE_LOWER", "50"))
THEORETICAL_MAX_XY_SPEED_MM_S = float(os.environ.get("PLOTTER_MAX_XY_SPEED_MM_S", "280"))
SAFE_MANUAL_MAX_XY_SPEED_MM_S = float(os.environ.get("PLOTTER_SAFE_MANUAL_MAX_XY_SPEED_MM_S", "200"))
# Tested-safe ceiling for freehand / blue-@ moves; above this is experimental.
SAFE_MANUAL_RECOMMENDED_XY_SPEED_MM_S = float(
    os.environ.get("PLOTTER_SAFE_MANUAL_RECOMMENDED_XY_SPEED_MM_S", "165")
)
DEFAULT_INK_WELL_TRAVEL_SPEED_MM_S = float(os.environ.get("PLOTTER_INK_WELL_TRAVEL_SPEED_MM_S", "120"))
MOTOR_RESOLUTION_CACHE_TTL_S = float(os.environ.get("PLOTTER_MOTOR_RESOLUTION_CACHE_TTL_S", "10"))
TELEMETRY_POLL_INTERVAL_S = float(os.environ.get("PLOTTER_TELEMETRY_POLL_INTERVAL_S", "0.5"))
TELEMETRY_SERIAL_TIMEOUT_S = float(os.environ.get("PLOTTER_TELEMETRY_SERIAL_TIMEOUT_S", "0.15"))
TELEMETRY_FULL_POLL_INTERVAL_S = float(os.environ.get("PLOTTER_TELEMETRY_FULL_POLL_INTERVAL_S", "10"))
MANUAL_HARDWARE_PRIORITY_GRACE_S = float(os.environ.get("PLOTTER_MANUAL_HARDWARE_PRIORITY_GRACE_S", "0.25"))
DIP_CIRCLE_SPEED_MM_S = float(os.environ.get("PLOTTER_DIP_CIRCLE_SPEED_MM_S", "60"))
DIP_CIRCLE_SEGMENTS = int(os.environ.get("PLOTTER_DIP_CIRCLE_SEGMENTS", "12"))
DIP_SERVO_RATE_LOWER = int(os.environ.get("PLOTTER_DIP_SERVO_RATE_LOWER", "200"))
DIP_SERVO_RATE_RAISE = int(os.environ.get("PLOTTER_DIP_SERVO_RATE_RAISE", "200"))
DIP_SERVO_EXTRA_SETTLE_MS = int(os.environ.get("PLOTTER_DIP_SERVO_EXTRA_SETTLE_MS", "0"))
NATIVE_XY_RESOLUTION_STEPS_PER_INCH = float(os.environ.get("PLOTTER_NATIVE_XY_RESOLUTION_STEPS_PER_INCH", "2032"))
NATIVE_XY_RESOLUTION_STEPS_PER_MM = float(os.environ.get("PLOTTER_NATIVE_XY_RESOLUTION_STEPS_PER_MM", "80"))
MIN_MOTION_RESOLUTION_MM = float(os.environ.get("PLOTTER_MIN_MOTION_RESOLUTION_MM", "0.0125"))
MECHANICAL_PRECISION_XY_MM = float(os.environ.get("PLOTTER_MECHANICAL_PRECISION_XY_MM", "0.1"))
LOW_SPEED_REPRODUCIBILITY_XY_MM = float(os.environ.get("PLOTTER_LOW_SPEED_REPRODUCIBILITY_XY_MM", "0.1"))
VERTICAL_PEN_TRAVEL_MM = float(os.environ.get("PLOTTER_VERTICAL_PEN_TRAVEL_MM", "10"))
APP_VERSION = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.exists() else "development"


def motion_spec() -> dict:
    return {
        "max_xy_speed_mm_s": THEORETICAL_MAX_XY_SPEED_MM_S,
        "safe_manual_max_xy_speed_mm_s": SAFE_MANUAL_MAX_XY_SPEED_MM_S,
        "safe_manual_recommended_xy_speed_mm_s": SAFE_MANUAL_RECOMMENDED_XY_SPEED_MM_S,
        "native_xy_resolution_steps_per_inch": NATIVE_XY_RESOLUTION_STEPS_PER_INCH,
        "native_xy_resolution_steps_per_mm": NATIVE_XY_RESOLUTION_STEPS_PER_MM,
        "min_motion_resolution_mm": MIN_MOTION_RESOLUTION_MM,
        "mechanical_precision_xy_mm": MECHANICAL_PRECISION_XY_MM,
        "low_speed_reproducibility_xy_mm": LOW_SPEED_REPRODUCIBILITY_XY_MM,
        "vertical_pen_travel_mm": VERTICAL_PEN_TRAVEL_MM,
    }


def now() -> float:
    return time.time()


def load_position_offset() -> None:
    global position_offset, position_current, home_position, position_calibration_id, position_calibration_enabled, position_bed_calibrated
    global position_reference_reason, position_reference_updated_at
    try:
        data = state_store.read_json(POSITION_PATH)
        if data is None:
            return
        if data.get("state_version") != POSITION_STATE_VERSION:
            print("Ignoring legacy position state; recalibration is required", flush=True)
            return
        position_offset = {
            "x_mm": float(data.get("x_mm", 0.0)),
            "y_mm": float(data.get("y_mm", 0.0)),
        }
        has_calibration_id = False
        if isinstance(data.get("calibration_id"), str) and data["calibration_id"]:
            position_calibration_id = data["calibration_id"]
            has_calibration_id = True
        position_calibration_enabled = bool(data.get("calibration_enabled", True))
        position_bed_calibrated = bool(data.get("bed_calibrated", False))
        position_reference_reason = str(
            data.get("position_reference_reason")
            or ("restored" if position_bed_calibrated else "not_calibrated")
        )
        position_reference_updated_at = float(data.get("position_reference_updated_at") or now())
        current = data.get("current_position")
        if isinstance(current, dict):
            position_current = {
                "x_mm": float(current.get("x_mm", 0.0)),
                "y_mm": float(current.get("y_mm", 0.0)),
            }
        home = data.get("home_position")
        if isinstance(home, dict):
            home_position = {
                "x_mm": float(home.get("x_mm", 0.0)),
                "y_mm": float(home.get("y_mm", 0.0)),
            }
        if not has_calibration_id:
            save_position_offset_unlocked()
    except Exception as exc:
        print(f"Could not load {POSITION_PATH}: {exc}", flush=True)


def save_position_offset_unlocked() -> None:
    data = {
        "state_version": POSITION_STATE_VERSION,
        "x_mm": position_offset["x_mm"],
        "y_mm": position_offset["y_mm"],
        "calibration_id": position_calibration_id,
        "calibration_enabled": position_calibration_enabled,
        "bed_calibrated": position_bed_calibrated,
        "position_reference_reason": position_reference_reason,
        "position_reference_updated_at": position_reference_updated_at,
    }
    if position_current is not None:
        data["current_position"] = dict(position_current)
    if home_position is not None:
        data["home_position"] = dict(home_position)
    state_store.write_json(POSITION_PATH, data)


def renew_position_calibration_unlocked() -> None:
    global position_calibration_id
    position_calibration_id = uuid.uuid4().hex


def mark_position_reference_unlocked(reason: str) -> None:
    global position_reference_reason, position_reference_updated_at
    position_reference_reason = str(reason)
    position_reference_updated_at = now()


def current_position_calibration_id() -> str:
    with position_lock:
        return position_calibration_id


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
        path=PEN_SETTINGS_PATH,
        target=pen_settings,
        lock=pen_settings_lock,
        defaults={
            "pen_pos_up": DEFAULT_PEN_POS_UP,
            "pen_pos_down": DEFAULT_PEN_POS_DOWN,
            "pause_clearance_pos": DEFAULT_PAUSE_CLEARANCE_POS,
            "pen_profile_id": pen_profiles.STANDARD_PROFILE_ID,
            "gradual_ramp_mm": 0.0,
            "gradual_exit_ramp_mm": 0.0,
            "gradual_tail_mm": 0.0,
            "gradual_segment_mm": 0.5,
        },
        normalize=normalize,
    )


def save_pen_settings_unlocked() -> None:
    settings_store.save_settings_unlocked(PEN_SETTINGS_PATH, pen_settings)


def current_pen_settings() -> dict:
    return settings_store.current_settings(pen_settings, pen_settings_lock)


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
            "pen_delay_down": validate_pen_delay_down(data.get("pen_delay_down", defaults["pen_delay_down"])),
            "pen_delay_up": validate_pen_delay_up(data.get("pen_delay_up", defaults["pen_delay_up"])),
            "pen_rate_raise": validate_pen_rate_raise(data.get("pen_rate_raise", defaults["pen_rate_raise"])),
            "soft_out_mm": validate_soft_out_mm(data.get("soft_out_mm", defaults["soft_out_mm"])),
            "auto_dip_enabled": resolve_auto_dip_flag(data.get("auto_dip_enabled", defaults["auto_dip_enabled"])),
            "dip_interval_s": validate_dip_interval(data.get("dip_interval_s", defaults["dip_interval_s"])),
            "break_long_strokes": bool(data.get("break_long_strokes", defaults["break_long_strokes"])),
        }

    settings_store.load_settings(
        path=PLOT_SETTINGS_PATH,
        target=plot_settings,
        lock=plot_settings_lock,
        defaults={
            "speed_pendown": DEFAULT_SPEED_PENDOWN,
            "speed_penup": DEFAULT_SPEED_PENUP,
            "pen_delay_down": DEFAULT_PEN_DELAY_DOWN,
            "pen_delay_up": DEFAULT_PEN_DELAY_UP,
            "pen_rate_raise": DEFAULT_PEN_RATE_RAISE,
            "soft_out_mm": DEFAULT_SOFT_OUT_MM,
            "auto_dip_enabled": False,
            "dip_interval_s": 60.0,
            "break_long_strokes": False,
        },
        normalize=normalize,
    )


def save_plot_settings_unlocked() -> None:
    settings_store.save_settings_unlocked(PLOT_SETTINGS_PATH, plot_settings)


def current_plot_settings() -> dict:
    return settings_store.current_settings(plot_settings, plot_settings_lock)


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
        bed_width_mm=BED_WIDTH_MM,
        bed_height_mm=BED_HEIGHT_MM,
    )


def load_paper_settings() -> None:
    def defaults() -> dict:
        return validate_paper_settings(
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
        return validate_paper_settings(candidate)

    settings_store.load_settings(
        path=PAPER_SETTINGS_PATH,
        target=paper_settings,
        lock=paper_settings_lock,
        defaults=defaults,
        normalize=normalize,
    )


def save_paper_settings_unlocked() -> None:
    settings_store.save_settings_unlocked(PAPER_SETTINGS_PATH, paper_settings)


def current_paper_settings() -> dict:
    return settings_store.current_settings(paper_settings, paper_settings_lock, deep=True)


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
        "travel_speed_mm_s": DEFAULT_INK_WELL_TRAVEL_SPEED_MM_S,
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
        return validate_ink_well_settings(
            candidate,
            require_ready=bool(candidate.get("installed")),
            require_dip_circles_on_bed=False,
        )

    settings_store.load_settings(
        path=INK_WELL_SETTINGS_PATH,
        target=ink_well_settings,
        lock=ink_well_settings_lock,
        defaults=defaults,
        normalize=normalize,
    )


def save_ink_well_settings_unlocked() -> None:
    settings_store.save_settings_unlocked(INK_WELL_SETTINGS_PATH, ink_well_settings)


def current_ink_well_settings() -> dict:
    return settings_store.current_settings(ink_well_settings, ink_well_settings_lock, deep=True)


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
        x_mm, y_mm = validate_bed_target(centre["x_mm"], centre["y_mm"])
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
                settings[key] = validate_pen_position(value, key)
            except HTTPException as exc:
                raise ValueError(str(exc.detail)) from exc

    for key, maximum in (("dwell_ms", 30000), ("drip_dwell_ms", 30000)):
        value = int(settings.get(key, 0))
        if not 0 <= value <= maximum:
            raise ValueError(f"{key} must be between 0 and {maximum}")
        settings[key] = value

    travel_speed_value = settings.get("travel_speed_mm_s")
    travel_speed = DEFAULT_INK_WELL_TRAVEL_SPEED_MM_S if travel_speed_value is None else float(travel_speed_value)
    if not math.isfinite(travel_speed) or not 1 <= travel_speed <= SAFE_MANUAL_MAX_XY_SPEED_MM_S:
        raise ValueError(f"travel_speed_mm_s must be between 1 and {SAFE_MANUAL_MAX_XY_SPEED_MM_S:g}")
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
            half <= cx <= BED_WIDTH_MM - half
            and half <= cy <= BED_HEIGHT_MM - half
        ):
            raise ValueError(
                f"Dip circles (diameter {circle_diameter:g} mm) need {half:g} mm clearance "
                f"from every bed edge. Centre is ({cx:g}, {cy:g}); bed is "
                f"0..{BED_WIDTH_MM:g} × 0..{BED_HEIGHT_MM:g} mm. "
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
    if settings.get("calibration_id") != current_position_calibration_id():
        raise ValueError(
            "Ink well centre was saved under a different plotter calibration. "
            "Move the head to the ink well centre and press Set Centre Here."
        )


def ink_well_plot_snapshot(settings: dict) -> dict:
    validate_ink_well_settings(settings, require_ready=True)
    require_ink_well_current_calibration(settings)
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
        AXICLI_SOFT_OUT
        if float(job.get("soft_out_mm", 0) or 0) > 0 or pen_profiles.gradual_enabled(job)
        else AXICLI
    )


def validate_dip_interval(value: float) -> float:
    return settings_utils.validate_dip_interval(value)


def resolve_auto_dip_flag(*values) -> bool:
    return settings_utils.resolve_auto_dip_flag(*values)


def auto_dip_flag_was_provided(*values) -> bool:
    return settings_utils.auto_dip_flag_was_provided(*values)


def raw_xy_to_bed_xy(raw_xy: dict | None) -> dict | None:
    return positioning.raw_xy_to_bed_xy(raw_xy)


def bed_delta_to_raw_delta(x_mm: float, y_mm: float) -> dict:
    return positioning.bed_delta_to_raw_delta(x_mm, y_mm)


def apply_position_offset(raw_xy: dict | None) -> dict | None:
    bed_xy = raw_xy_to_bed_xy(raw_xy)
    if bed_xy is None:
        return None
    with position_lock:
        return {
            "x_mm": bed_xy["x_mm"] + position_offset["x_mm"],
            "y_mm": bed_xy["y_mm"] + position_offset["y_mm"],
        }


def current_position_estimate(raw_xy: dict | None) -> dict | None:
    if raw_xy is not None:
        return apply_position_offset(raw_xy)
    with position_lock:
        if position_current is not None:
            return dict(position_current)
    return None


def set_current_position_unlocked(x_mm: float, y_mm: float) -> None:
    """Record the live head coordinate.

    Do **not** clamp to the bed here. Clamping software XY while QS/offset stay
    unclamped makes the blue @ disagree with the controller: a short drag "right"
    still targets left of the true head and the motors grind against each other
    or a hard stop. Bed limits are enforced on *targets* (validate_bed_target).
    """
    global position_current
    position_current = {"x_mm": float(x_mm), "y_mm": float(y_mm)}


def snap_position_estimate_into_bed_unlocked(raw_xy: dict | None) -> dict | None:
    """If QS+offset is outside the bed, shift the offset so the live point maps inside.

    Used after rail crashes / desync so absolute moves do not always aim left of a
    phantom X past the right edge (or similar).
    """
    estimated = apply_position_offset(raw_xy)
    if estimated is None:
        return None
    clamped = positioning.clamp_bed_position(
        estimated["x_mm"],
        estimated["y_mm"],
        bed_width_mm=BED_WIDTH_MM,
        bed_height_mm=BED_HEIGHT_MM,
    )
    dx = clamped["x_mm"] - estimated["x_mm"]
    dy = clamped["y_mm"] - estimated["y_mm"]
    if abs(dx) < 1e-9 and abs(dy) < 1e-9:
        set_current_position_unlocked(estimated["x_mm"], estimated["y_mm"])
        return estimated
    position_offset["x_mm"] = float(position_offset["x_mm"]) + dx
    position_offset["y_mm"] = float(position_offset["y_mm"]) + dy
    set_current_position_unlocked(clamped["x_mm"], clamped["y_mm"])
    mark_position_reference_unlocked("bed_frame_snapped")
    save_position_offset_unlocked()
    return dict(clamped)


def set_home_position_unlocked(x_mm: float, y_mm: float) -> None:
    global home_position
    home_position = positioning.clamp_bed_position(
        x_mm,
        y_mm,
        bed_width_mm=BED_WIDTH_MM,
        bed_height_mm=BED_HEIGHT_MM,
    )


def current_home_position() -> dict:
    with position_lock:
        if home_position is None:
            raise HTTPException(status_code=409, detail="Calibrate the plotter before returning home")
        return dict(home_position)


def invalidate_position_reference_unlocked(reason: str = "position_unverified") -> None:
    global position_current, home_position, position_bed_calibrated
    position_current = None
    home_position = None
    position_bed_calibrated = False
    position_offset["x_mm"] = 0.0
    position_offset["y_mm"] = 0.0
    renew_position_calibration_unlocked()
    mark_position_reference_unlocked(reason)
    save_position_offset_unlocked()


def require_software_position() -> None:
    with position_lock:
        calibrated = position_current is not None
    if not calibrated:
        raise HTTPException(
            status_code=409,
            detail="Calibrate the current position first with Set X/Y before jogging or dragging.",
        )


def require_position_calibration_enabled(action: str) -> None:
    with position_lock:
        enabled = position_calibration_enabled
        calibrated = position_bed_calibrated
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
    if not (0 <= x_mm <= BED_WIDTH_MM and 0 <= y_mm <= BED_HEIGHT_MM):
        raise HTTPException(
            status_code=400,
            detail=f"Target must be within 0..{BED_WIDTH_MM:g}mm X and 0..{BED_HEIGHT_MM:g}mm Y",
        )
    return x_mm, y_mm


def check_motion_keepout(current: dict, target_x: float, target_y: float) -> None:
    """Block manual motion that crosses an installed ink well keep-out zone.

    Only checks when bed calibration is active and the ink well is marked
    installed. Raises HTTPException(400) on collision.
    """
    with position_lock:
        calibration_enabled = position_calibration_enabled
        bed_calibrated = position_bed_calibrated
    if not calibration_enabled or not bed_calibrated:
        return
    well = current_ink_well_settings()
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
    with position_lock:
        if position_current is None:
            raise HTTPException(status_code=409, detail="Software position is not calibrated")
        return dict(position_current)


def job_dir(job_id: str) -> Path:
    return state_store.job_dir(JOBS_DIR, job_id)


def job_meta_path(job_id: str) -> Path:
    return state_store.job_meta_path(JOBS_DIR, job_id)


def save_job_unlocked(job_id: str) -> None:
    if job_id not in jobs:
        return
    state_store.save_job(JOBS_DIR, job_id, jobs[job_id])


def load_jobs() -> bool:
    """
    Load job metadata saved on disk.

    If the server restarts while a job is active, we do NOT automatically resume it.
    We mark it interrupted and let you rerun deliberately.
    """
    position_was_uncertain = False
    with jobs_lock:
        for path in state_store.iter_job_meta_paths(JOBS_DIR):
            try:
                job_id, job = state_store.read_job_meta(path)
                changed = False
                previous_status = job.get("status")

                if previous_status in PRE_START_JOB_STATUSES or (
                    previous_status == "interrupted"
                    and job.get("started_at") is None
                    and job.get("current_layer") is None
                    and job.get("last_completed_layer") is None
                ):
                    job["status"] = "cancelled"
                    job["finished_at"] = job.get("finished_at") or now()
                    job["cancelled_at"] = job.get("cancelled_at") or now()
                    job["operator_message"] = (
                        "Server restarted before this job began, so the pending job was cancelled."
                    )
                    changed = True
                elif previous_status in {
                    "queued_for_resume",
                    "running",
                    "dipping",
                }:
                    job["status"] = "interrupted"
                    job["operator_message"] = (
                        "Server restarted while this job was active. "
                        "Use rerun to start it again from the beginning."
                    )
                    changed = True
                    position_was_uncertain = True

                jobs[job_id] = job
                if changed:
                    save_job_unlocked(job_id)

            except Exception as exc:
                print(f"Could not load {path}: {exc}", flush=True)
    return position_was_uncertain


def update_job(job_id: str, **fields) -> None:
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(fields)
            save_job_unlocked(job_id)


def log_tail(path: Path, max_chars: int = 4000) -> str:
    return state_store.log_tail(path, max_chars=max_chars)


def job_timing_summary(job: dict) -> dict:
    log_path = job.get("log_path")
    if not log_path:
        return {}
    return timing_log.summarize_timing_text(log_tail(Path(log_path), max_chars=120000), limit=6)


def active_running_job_unlocked() -> dict | None:
    for job in jobs.values():
        if job.get("status") in RUNNING_STATUSES:
            return job
    return None


def job_plot_footprint(job: dict) -> dict | None:
    return job_model.plot_footprint(job)


def _job_layer_for_index(job: dict, layer_index: int) -> dict | None:
    return next((layer for layer in job.get("layers") or [] if int(layer.get("index") or 0) == layer_index), None)


def _job_layer_input_path(job: dict, layer: dict) -> Path:
    path = Path(layer.get("input_svg") or "")
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Layer SVG not found")
    try:
        path.resolve().relative_to(job_dir(job["id"]).resolve())
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Layer SVG path is outside the job directory") from exc
    return path


def job_plot_preview(job: dict) -> dict | None:
    footprint = job_plot_footprint(job)
    if not footprint:
        return None

    layers = []
    for layer in job.get("layers") or []:
        metrics = layer.get("svg_metrics") or {}
        try:
            index = int(layer.get("index") or 0)
            width = float(metrics.get("width_mm"))
            height = float(metrics.get("height_mm"))
            input_path = _job_layer_input_path(job, layer)
        except (TypeError, ValueError, HTTPException):
            continue
        if index <= 0 or not math.isfinite(width) or not math.isfinite(height) or width <= 0 or height <= 0:
            continue
        try:
            version = input_path.stat().st_mtime_ns
        except OSError:
            version = int(now() * 1000)
        layers.append(
            {
                "index": index,
                "name": layer.get("name") or f"Layer {index}",
                "width_mm": round(width, 4),
                "height_mm": round(height, 4),
                "url": f"/jobs/{job['id']}/layers/{index}/preview.svg?v={version}",
            }
        )

    if not layers:
        return None
    return {
        "footprint": footprint,
        "origin": job.get("plot_origin"),
        "layers": sorted(layers, key=lambda item: item["index"]),
    }


def job_plot_origin_for_paper(job: dict, paper: dict | None = None) -> dict | None:
    paper = paper or current_paper_settings()
    return job_model.plot_origin_for_paper(
        job,
        paper,
        validate_bed_target=validate_bed_target,
    )


def apply_paper_alignment_to_job(job: dict) -> None:
    paper = current_paper_settings()
    origin = job_plot_origin_for_paper(job, paper)
    if origin is None:
        job["paper"] = paper
        job["plot_origin"] = None
        return
    job["paper"] = paper
    job["plot_origin"] = origin


def job_plot_start_position(job: dict) -> dict:
    try:
        start = current_home_position()
    except HTTPException:
        start = job.get("plot_start_position")
    if not isinstance(start, dict):
        start = current_home_position()

    x_mm, y_mm = validate_bed_target(start["x_mm"], start["y_mm"])
    return {"x_mm": x_mm, "y_mm": y_mm}


def layer_dip_estimates(layers: list[dict]) -> list[dict]:
    return job_model.layer_dip_estimates(layers)


def job_auto_dip_schedule_summary(job: dict) -> dict | None:
    layer = next((item for item in job.get("layers") or [] if item.get("ink_analysis")), None)
    if not layer:
        return None
    schedule = (layer.get("ink_analysis") or {}).get("dip_schedule")
    if not isinstance(schedule, dict):
        return None
    checkpoints = schedule.get("checkpoint_after_strokes") or []
    return {
        "checkpoint_count": len(checkpoints),
        "first_checkpoint_after_stroke": checkpoints[0] if checkpoints else None,
        "estimated_speed_mm_s": schedule.get("estimated_speed_mm_s"),
        "nominal_speed_mm_s": schedule.get("nominal_speed_mm_s"),
        "max_effective_speed_mm_s": schedule.get("max_effective_speed_mm_s"),
        "stroke_overhead_s": schedule.get("stroke_overhead_s"),
        "break_long_strokes": bool(schedule.get("break_long_strokes", job.get("break_long_strokes", False))),
        "split_stroke_count": schedule.get("split_stroke_count"),
        "longest_stroke_time_s": schedule.get("longest_stroke_time_s"),
        "original_stroke_count": schedule.get("original_stroke_count"),
        "stroke_count": schedule.get("stroke_count"),
    }


def plot_origin_for_layer_metrics(svg_metrics: dict, paper: dict | None = None) -> dict | None:
    return job_plot_origin_for_paper({"layers": [{"svg_metrics": svg_metrics}]}, paper)


def require_hardware_idle() -> None:
    with jobs_lock:
        active = active_running_job_unlocked()
    if active:
        raise HTTPException(
            status_code=409,
            detail=f"Plotter is busy with running job {active.get('id')}",
        )


def set_active_process(proc: subprocess.Popen | None, job_id: str | None = None) -> None:
    global active_process, active_process_job_id
    with active_process_lock:
        active_process = proc
        active_process_job_id = job_id


def reconcile_position_after_axicli(job_id: str | None, log) -> dict | None:
    """Refresh the software cursor from EBB counters after AxiCLI releases serial."""
    last_error: Exception | None = None
    for _attempt in range(3):
        try:
            with hardware_lock:
                with serial.Serial(PLOTTER_PORT, timeout=1) as port:
                    _axis_1, _axis_2, raw_current = read_step_position(port)
            actual = current_position_estimate(raw_current)
            if actual is None:
                raise RuntimeError("Controller returned no usable XY position")
            with position_lock:
                set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
                mark_position_reference_unlocked("plotter_reconciled")
                save_position_offset_unlocked()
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

    with position_lock:
        invalidate_position_reference_unlocked("plot_position_unverified")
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
    with hardware_lock:
        with active_process_lock:
            proc = subprocess.Popen(
                cmd,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
            )
            set_active_process(proc, job_id)
    try:
        returncode = proc.wait()
    finally:
        set_active_process(None, None)
    reconcile_position_after_axicli(job_id, log)
    return returncode


def axicli_cmd() -> list[str]:
    return plot_execution.axicli_cmd(AXICLI, AXICLI_CONFIG)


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
    cmd = axicli_cmd() + [
        "--mode",
        "manual",
        "--manual_cmd",
        "raise_pen" if raised else "lower_pen",
        "--port",
        PLOTTER_PORT,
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
        with serial.Serial(PLOTTER_PORT, timeout=2) as port:
            return _run_pen_servo_on_port_locked(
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
        fallback = run_axicli_pen_manual(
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


def generate_plot_digest(input_svg: Path, output_svg: Path, job_settings: dict) -> None:
    plot_execution.generate_plot_digest(input_svg, output_svg, job_settings, axicli=AXICLI, axicli_config=AXICLI_CONFIG)


def analyse_layer_for_ink_well(
    input_svg: Path,
    digest_svg: Path,
    *,
    job_settings: dict,
    home: dict,
    well: dict,
    dip_interval_s: float | None = None,
) -> dict:
    return plot_execution.analyse_layer_for_ink_well(
        input_svg,
        digest_svg,
        job_settings=job_settings,
        home=home,
        well=well,
        axicli=AXICLI,
        axicli_config=AXICLI_CONFIG,
        dip_interval_s=dip_interval_s,
        generate_plot_digest_fn=generate_plot_digest,
    )


def prepare_auto_dip_layer(layer: dict, analysis: dict) -> None:
    plot_execution.prepare_auto_dip_layer(layer, analysis, write_checkpoint_digest_fn=write_checkpoint_digest)


def reprepare_auto_dip_layer_schedule(
    layer: dict,
    *,
    speed_pendown: int,
    interval_s: float,
    break_long_strokes: bool = False,
    preserve_progress: bool = False,
) -> dict:
    return plot_execution.reprepare_auto_dip_layer_schedule(
        layer,
        speed_pendown=speed_pendown,
        interval_s=interval_s,
        break_long_strokes=break_long_strokes,
        preserve_progress=preserve_progress,
    )


PRE_START_JOB_STATUSES = {"queued", "queued_for_operator", "waiting_for_operator"}
DIP_INTERVAL_EDITABLE_STATUSES = PRE_START_JOB_STATUSES | {"paused", "dip_failed"}


def configure_job_auto_dip(
    job: dict,
    *,
    enabled: bool,
    dip_interval_s: float | None,
    break_long_strokes: bool | None = None,
) -> None:
    if job.get("status") not in PRE_START_JOB_STATUSES:
        raise HTTPException(status_code=400, detail=f"Job auto-dip can only be changed before plotting starts; status is {job.get('status')!r}")

    if not enabled:
        for layer in job.get("layers") or []:
            layer["plot_svg"] = None
            layer["auto_dip_checkpoint_count"] = 0
            layer["break_long_strokes"] = False
        job["auto_dip_enabled"] = False
        job["dip_interval_s"] = None
        job["break_long_strokes"] = False
        job["dip_failure"] = None
        job["operator_message"] = "Automatic ink dipping disabled before plot start."
        return

    interval_s = validate_dip_interval(dip_interval_s)
    plot_defaults = current_plot_settings()
    if break_long_strokes is None:
        break_long_strokes = bool(job.get("break_long_strokes", plot_defaults.get("break_long_strokes", False)))
    else:
        break_long_strokes = bool(break_long_strokes)
    well_settings = current_ink_well_settings()
    if not well_settings.get("installed"):
        raise HTTPException(
            status_code=409,
            detail="Complete the ink well test and mark it installed before enabling automatic dipping",
        )
    try:
        well_snapshot = ink_well_plot_snapshot(well_settings)
        start_home = current_home_position()
    except (ValueError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        raise HTTPException(status_code=409, detail=detail) from exc

    job_settings = {
        "speed_pendown": job.get("speed_pendown", plot_defaults["speed_pendown"]),
        "speed_penup": job.get("speed_penup", plot_defaults["speed_penup"]),
        "pen_pos_down": job.get("pen_pos_down", current_pen_settings()["pen_pos_down"]),
        "pen_pos_up": job.get("pen_pos_up", current_pen_settings()["pen_pos_up"]),
        "break_long_strokes": break_long_strokes,
    }

    for layer in job.get("layers") or []:
        input_svg = Path(layer["input_svg"])
        digest_svg = Path(layer.get("plot_digest_svg") or input_svg.parent / "plot_digest.svg")
        svg_metrics = layer.get("svg_metrics") or validate_svg_file(input_svg)
        analysis_origin = plot_origin_for_layer_metrics(svg_metrics) or start_home
        try:
            analysis = analyse_layer_for_ink_well(
                input_svg,
                digest_svg,
                job_settings=job_settings,
                home=analysis_origin,
                well=well_snapshot,
                dip_interval_s=interval_s,
            )
            layer["svg_metrics"] = svg_metrics
            layer["plot_digest_svg"] = str(digest_svg)
            layer["ink_analysis"] = analysis
            prepare_auto_dip_layer(layer, analysis)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    job["ink_well"] = well_snapshot
    job["plot_start_position"] = start_home
    job["auto_dip_enabled"] = True
    job["dip_interval_s"] = interval_s
    job["break_long_strokes"] = break_long_strokes
    job["dip_count"] = 0
    job["dip_failure"] = None
    break_note = " long strokes may be cut so dips can hit the interval." if break_long_strokes else ""
    job["operator_message"] = (
        "Automatic ink dipping enabled before plot start; "
        f"dip after about {interval_s:g}s of pen-down XY travel.{break_note}"
    )


def run_control_command(cmd: list[str]) -> dict:
    require_hardware_idle()
    with hardware_lock:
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
    cmd = manual_command_cmd(manual_cmd, extra)
    result = run_control_command(cmd)
    if not result["ok"]:
        raise HTTPException(status_code=500, detail=result)
    return result


def manual_command_cmd(manual_cmd: str, extra: list[str] | None = None) -> list[str]:
    cmd = axicli_cmd() + [
        "--mode",
        "manual",
        "--manual_cmd",
        manual_cmd,
        "--port",
        PLOTTER_PORT,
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
    if prior_status not in ABANDONED_PLOT_HOME_STATUSES:
        return None
    try:
        result = checked_return_home()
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
    require_hardware_idle()
    home = current_home_position()

    actions = []
    pen_defaults = current_pen_settings()
    plot_defaults = current_plot_settings()
    # Keep the telemetry poller off the port for the whole home move so it
    # cannot clobber a mid-move QS read, and so the post-move cache publish
    # remains authoritative until the grace window ends.
    mark_manual_hardware_priority(8.0 + MANUAL_HARDWARE_PRIORITY_GRACE_S)

    with hardware_lock:
        try:
            with serial.Serial(PLOTTER_PORT, timeout=2) as port:
                require_cached_high_resolution_motors(port)
                pen_up, pen_ack = serial_query(port, "QP\r")
                actions.append(
                    {
                        "action": "check_pen",
                        "pen_up": pen_up == "1",
                        "raw": pen_up,
                        "ack": pen_ack,
                    }
                )

                if pen_up != "1":
                    raise_result = _run_pen_servo_on_port_locked(
                        port,
                        raised=True,
                        up_pos=pen_defaults["pen_pos_up"],
                        down_pos=pen_defaults["pen_pos_down"],
                        raise_rate=plot_defaults.get("pen_rate_raise", DEFAULT_PEN_RATE_RAISE),
                        lower_rate=DEFAULT_PEN_RATE_LOWER,
                        delay_up_ms=plot_defaults.get("pen_delay_up", DEFAULT_PEN_DELAY_UP),
                        delay_down_ms=plot_defaults.get("pen_delay_down", DEFAULT_PEN_DELAY_DOWN),
                    )
                    raise_result["action"] = "raise_pen"
                    actions.append(raise_result)

                actual = _move_to_bed_target_on_port_locked(
                    port,
                    home,
                    speed_mm_s=min(SAFE_MANUAL_MAX_XY_SPEED_MM_S, 120.0),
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

    mark_manual_hardware_priority(MANUAL_HARDWARE_PRIORITY_GRACE_S)
    return {
        "ok": True,
        "pen_was_up": actions[0]["pen_up"],
        "raised_pen": any(action["action"] == "raise_pen" for action in actions),
        "position_estimate": actual,
        "home_position": home,
        "home_error_mm": round(home_error_mm, 4),
        "actions": actions,
    }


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
    resolution = read_motor_resolution(port)
    with motor_resolution_cache_lock:
        motor_resolution_cache["value"] = resolution
        motor_resolution_cache["checked_at"] = time.monotonic()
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
    _a1, _a2, raw_before = read_step_position(port)
    bed_before = current_position_estimate(raw_before)

    response = raw_command(port, "EM,1,1\r")
    if not response.startswith("OK"):
        raise RuntimeError(f"Could not enable motors: {response!r}")

    # Counters are now zero at the same physical location.
    with position_lock:
        if bed_before is not None and position_bed_calibrated:
            position_offset["x_mm"] = float(bed_before["x_mm"])
            position_offset["y_mm"] = float(bed_before["y_mm"])
            set_current_position_unlocked(bed_before["x_mm"], bed_before["y_mm"])
            save_position_offset_unlocked()
            preserved = dict(bed_before)
        else:
            preserved = None

    invalidate_motor_resolution_cache()
    resolution = read_motor_resolution(port)
    with motor_resolution_cache_lock:
        motor_resolution_cache["value"] = resolution
        motor_resolution_cache["checked_at"] = time.monotonic()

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
    resolution = read_motor_resolution(port)
    with motor_resolution_cache_lock:
        motor_resolution_cache["value"] = resolution
        motor_resolution_cache["checked_at"] = time.monotonic()
    if resolution == (1, 1):
        return

    if log:
        log.write(f"Motors were not enabled in high-resolution mode ({resolution}); enabling for job recovery.\n")
        log.flush()
    result = enable_high_res_motors_preserving_bed_position(port, log=log)
    if result["resolution"] != (1, 1):
        raise RuntimeError(f"Motors did not enter high-resolution mode: {result['resolution']}")


def require_cached_high_resolution_motors(port: serial.Serial) -> None:
    with motor_resolution_cache_lock:
        cached_value = motor_resolution_cache["value"]
        checked_at = motor_resolution_cache["checked_at"]
    if cached_value == (1, 1) and time.monotonic() - checked_at <= MOTOR_RESOLUTION_CACHE_TTL_S:
        return
    require_enabled_high_resolution_motors(port)


def invalidate_motor_resolution_cache() -> None:
    with motor_resolution_cache_lock:
        motor_resolution_cache["value"] = None
        motor_resolution_cache["checked_at"] = 0.0


def wait_for_motion_idle(port: serial.Serial, timeout_s: float) -> None:
    hardware.wait_for_motion_idle(port, timeout_s)


def read_step_position(port: serial.Serial) -> tuple[int, int, dict]:
    return hardware.read_step_position(port)


def ebb_command(port: serial.Serial, command: str) -> str:
    return hardware.ebb_command(port, command)


def current_axidraw_servo_config() -> dict:
    return hardware.current_axidraw_servo_config(AXICLI_CONFIG)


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
        axicli_config=AXICLI_CONFIG,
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
    _run_pen_servo_on_port_locked(
        port,
        raised=raised,
        up_pos=well["clearance_pos"],
        down_pos=well["dip_pos"],
        raise_rate=DIP_SERVO_RATE_RAISE,
        lower_rate=DIP_SERVO_RATE_LOWER,
        extra_settle_ms=DIP_SERVO_EXTRA_SETTLE_MS,
        label="Raise to clearance" if raised else "Lower into ink",
        log=log,
    )


def _run_dip_servo_locked(job: dict, *, raised: bool, log) -> None:
    with serial.Serial(PLOTTER_PORT, timeout=2) as port:
        _run_dip_servo_on_port_locked(port, job, raised=raised, log=log)


def _move_to_bed_target_on_port_locked(
    port: serial.Serial,
    target: dict,
    *,
    speed_mm_s: float,
    log=None,
) -> dict:
    _axis_1, _axis_2, raw_current = read_step_position(port)
    current = current_position_estimate(raw_current)
    if current is None:
        raise RuntimeError("Could not calculate current position")

    def update_position(axis_1: int, axis_2: int, raw_after: dict) -> dict:
        actual = current_position_estimate(raw_after)
        if actual is None:
            raise RuntimeError("Could not calculate position after movement")
        with position_lock:
            set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
            save_position_offset_unlocked()
        # Push QS into the telemetry cache immediately. Home / paper-align /
        # ink-well paths hold the serial port, so the poller would otherwise
        # keep serving pre-move step counters and the blue @ would freeze.
        publish_step_position_to_cache(axis_1, axis_2, raw_after)
        return actual

    return hardware.move_to_bed_target_on_port(
        port,
        target,
        current_position=current,
        bed_delta_to_raw_delta=bed_delta_to_raw_delta,
        validate_bed_target=validate_bed_target,
        update_position=update_position,
        speed_mm_s=speed_mm_s,
        log=log,
    )


def _move_to_bed_target_locked(target: dict, *, speed_mm_s: float, log) -> dict:
    with serial.Serial(PLOTTER_PORT, timeout=2) as port:
        require_enabled_high_resolution_motors(port)
        return _move_to_bed_target_on_port_locked(port, target, speed_mm_s=speed_mm_s, log=log)


def current_hardware_bed_position_locked(*, allow_job_motor_enable: bool = False, log=None) -> dict:
    with serial.Serial(PLOTTER_PORT, timeout=2) as port:
        if allow_job_motor_enable:
            ensure_enabled_high_resolution_motors_for_job(port, log=log)
        else:
            require_enabled_high_resolution_motors(port)
        _axis_1, _axis_2, raw_current = read_step_position(port)
    current = current_position_estimate(raw_current)
    if current is None:
        raise RuntimeError("Could not calculate current hardware position")
    with position_lock:
        set_current_position_unlocked(current["x_mm"], current["y_mm"])
        save_position_offset_unlocked()
    return current


def align_job_to_plot_origin(job: dict, log) -> dict | None:
    origin = job.get("plot_origin")
    if not isinstance(origin, dict):
        return None
    target_x, target_y = validate_bed_target(origin["x_mm"], origin["y_mm"])
    pen_defaults = current_pen_settings()
    plot_defaults = current_plot_settings()
    log.write(
        f"\nAligning job origin to paper: ({target_x:.3f}, {target_y:.3f}) "
        f"anchor={origin.get('anchor', '-')}\n"
    )
    log.flush()

    with hardware_lock:
        with serial.Serial(PLOTTER_PORT, timeout=2) as port:
            require_cached_high_resolution_motors(port)
            _run_pen_servo_on_port_locked(
                port,
                raised=True,
                up_pos=pen_defaults["pen_pos_up"],
                down_pos=pen_defaults["pen_pos_down"],
                raise_rate=plot_defaults.get("pen_rate_raise", DEFAULT_PEN_RATE_RAISE),
                lower_rate=DEFAULT_PEN_RATE_LOWER,
                delay_up_ms=plot_defaults.get("pen_delay_up", DEFAULT_PEN_DELAY_UP),
                delay_down_ms=plot_defaults.get("pen_delay_down", DEFAULT_PEN_DELAY_DOWN),
                label="Raise pen before paper-origin alignment",
                log=log,
            )
            actual = _move_to_bed_target_on_port_locked(
                port,
                {"x_mm": target_x, "y_mm": target_y},
                speed_mm_s=min(SAFE_MANUAL_MAX_XY_SPEED_MM_S, 120.0),
                log=log,
            )
            response = raw_command(port, "CS\r")
            if not response.startswith("OK"):
                raise RuntimeError(f"Unexpected CS response while aligning job origin: {response!r}")

    with position_lock:
        position_offset["x_mm"] = target_x
        position_offset["y_mm"] = target_y
        set_home_position_unlocked(target_x, target_y)
        set_current_position_unlocked(target_x, target_y)
        save_position_offset_unlocked()

    result = {
        "requested_position": {"x_mm": target_x, "y_mm": target_y},
        "actual_before_zero": actual,
        "controller_zero_response": response,
    }
    update_job(job["id"], last_origin_alignment=result)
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
    _a1_before, _a2_before, raw_before = read_step_position(port)
    if distance < 0.001:
        return raw_before

    raw_delta = bed_delta_to_raw_delta(delta_x, delta_y)
    axis_1_delta, axis_2_delta = xy_mm_to_steps(raw_delta["x_mm"], raw_delta["y_mm"])
    duration_ms = hardware.plan_sm_duration_ms(
        axis_1_delta,
        axis_2_delta,
        distance_mm=distance,
        speed_mm_s=speed_mm_s,
    )
    response = raw_command(port, f"SM,{duration_ms},{axis_1_delta},{axis_2_delta}\r")
    if not response.startswith("OK"):
        raise RuntimeError(f"EBB move failed: {response!r}")
    wait_for_motion_idle(port, max(2.0, duration_ms / 1000.0 + 1.0))
    axis_1_after, axis_2_after, raw_after = read_step_position(port)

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
    _sm_bed_delta_on_port(port, delta_x, delta_y, speed_mm_s=speed_mm_s)


def _run_dip_circles_on_port_locked(port: serial.Serial, job: dict, log) -> dict:
    well = job["ink_well"]
    count = int(well.get("dip_circle_count", 0) or 0)
    diameter_mm = float(well.get("dip_circle_diameter_mm", 0.0) or 0.0)
    if count <= 0 or diameter_mm <= 0:
        return {"count": 0, "diameter_mm": diameter_mm}

    centre = well["centre"]
    centre_x, centre_y = validate_bed_target(centre["x_mm"], centre["y_mm"])
    radius_mm = diameter_mm / 2.0
    segments = max(8, int(DIP_CIRCLE_SEGMENTS))
    speed_mm_s = min(SAFE_MANUAL_MAX_XY_SPEED_MM_S, max(1.0, DIP_CIRCLE_SPEED_MM_S))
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
        validate_bed_target(target_x, target_y)

    log.write(
        f"Dip circle agitation: {count} circle(s), diameter={diameter_mm:.1f} mm, "
        f"speed={speed_mm_s:.1f} mm/s\n"
    )
    log.flush()

    for target_x, target_y in targets:
        # Re-read QS each leg so any shortfall cannot compound across the circle.
        _a1, _a2, raw_now = read_step_position(port)
        here = current_position_estimate(raw_now)
        if here is None:
            raise RuntimeError("Could not read position during dip circles")
        _run_bed_delta_locked(
            port,
            target_x - here["x_mm"],
            target_y - here["y_mm"],
            speed_mm_s=speed_mm_s,
        )
    axis_1_after, axis_2_after, raw_after = read_step_position(port)

    actual = current_position_estimate(raw_after)
    if actual is None:
        actual = {"x_mm": centre_x, "y_mm": centre_y}
    with position_lock:
        set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
        save_position_offset_unlocked()
    publish_step_position_to_cache(axis_1_after, axis_2_after, raw_after)
    return {
        "count": count,
        "diameter_mm": diameter_mm,
        "actual_position": actual,
    }


def _run_dip_circles_locked(job: dict, log) -> dict:
    with serial.Serial(PLOTTER_PORT, timeout=2) as port:
        require_enabled_high_resolution_motors(port)
        return _run_dip_circles_on_port_locked(port, job, log)


def execute_dip_cycle(job: dict, log, *, return_position: dict | None = None) -> dict:
    cycle_start = timing_log.monotonic()
    well = job.get("ink_well")
    if not job.get("auto_dip_enabled") or not well:
        raise RuntimeError("Automatic dipping is not configured for this job")

    if return_position is None:
        return_position = current_software_position()

    speed_mm_s = min(
        SAFE_MANUAL_MAX_XY_SPEED_MM_S,
        float(well.get("travel_speed_mm_s", DEFAULT_INK_WELL_TRAVEL_SPEED_MM_S)),
    )
    with hardware_lock:
        with serial.Serial(PLOTTER_PORT, timeout=2) as port:
            phase_start = timing_log.monotonic()
            ensure_enabled_high_resolution_motors_for_job(port, log=log)
            _run_dip_servo_on_port_locked(port, job, raised=True, log=log)
            timing_log.write_timing(log, "dip_clearance_raise", phase_start, job_id=job.get("id"))
            update_job(job["id"], dip_return_position=dict(return_position))
            phase_start = timing_log.monotonic()
            _move_to_bed_target_on_port_locked(port, well["centre"], speed_mm_s=speed_mm_s, log=log)
            timing_log.write_timing(log, "dip_travel_to_well", phase_start, job_id=job.get("id"))
            phase_start = timing_log.monotonic()
            _run_dip_servo_on_port_locked(port, job, raised=False, log=log)
            circle_result = _run_dip_circles_on_port_locked(port, job, log)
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
            _run_dip_servo_on_port_locked(port, job, raised=True, log=log)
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
            actual = _move_to_bed_target_on_port_locked(port, return_position, speed_mm_s=speed_mm_s, log=log)
            timing_log.write_timing(log, "dip_return_to_plot", phase_start, job_id=job.get("id"))
            # Final QS snapshot so the blue @ matches the metal after the cycle.
            axis_1_end, axis_2_end, raw_end = read_step_position(port)
            actual = current_position_estimate(raw_end) or actual
            with position_lock:
                set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
                save_position_offset_unlocked()
            publish_step_position_to_cache(axis_1_end, axis_2_end, raw_end)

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
        with hardware_lock:
            _run_dip_servo_locked(job, raised=True, log=log)
    except Exception as exc:
        log.write(f"Emergency clearance raise also failed: {exc!r}\n")
        log.flush()


def attempt_pause_clearance_raise(job: dict, log) -> dict:
    """Raise to the dedicated pause clearance after AxiDraw releases the port."""
    pen_defaults = current_pen_settings()
    plot_defaults = current_plot_settings()
    clearance_pos = validate_pen_position(
        pen_defaults.get("pause_clearance_pos", DEFAULT_PAUSE_CLEARANCE_POS),
        "pause_clearance_pos",
    )
    try:
        with hardware_lock:
            result = run_pen_manual_direct_first(
                raised=True,
                up_pos=clearance_pos,
                down_pos=int(job.get("pen_pos_down", pen_defaults["pen_pos_down"])),
                raise_rate=int(job.get("pen_rate_raise", plot_defaults["pen_rate_raise"])),
                lower_rate=DEFAULT_PEN_RATE_LOWER,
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
    with hardware_lock:
        well = job.get("ink_well") or {}
        speed_mm_s = min(
            SAFE_MANUAL_MAX_XY_SPEED_MM_S,
            float(well.get("travel_speed_mm_s", DEFAULT_INK_WELL_TRAVEL_SPEED_MM_S)),
        )
        with serial.Serial(PLOTTER_PORT, timeout=2) as port:
            ensure_enabled_high_resolution_motors_for_job(port, log=log)
            _run_dip_servo_on_port_locked(port, job, raised=True, log=log)
            actual = _move_to_bed_target_on_port_locked(port, return_position, speed_mm_s=speed_mm_s, log=log)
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


def mark_manual_hardware_priority(duration_s: float | None = None) -> None:
    global manual_hardware_priority_until
    duration = MANUAL_HARDWARE_PRIORITY_GRACE_S if duration_s is None else float(duration_s)
    with manual_hardware_priority_lock:
        manual_hardware_priority_until = max(manual_hardware_priority_until, time.monotonic() + max(0.0, duration))


def manual_hardware_priority_active() -> bool:
    with manual_hardware_priority_lock:
        return time.monotonic() < manual_hardware_priority_until


def set_pen_live_height(height: float | None) -> None:
    global pen_live_height
    with pen_live_height_lock:
        if height is None:
            pen_live_height = None
        else:
            pen_live_height = max(0.0, min(100.0, float(height)))


def current_pen_live_height() -> float | None:
    with pen_live_height_lock:
        return pen_live_height


def reconcile_software_position_from_raw(raw_xy_mm: dict | None) -> dict | None:
    """Pull the software cursor onto the live step-counter bed estimate.

    Absolute UI moves (blue head marker) target bed coordinates. If the on-screen
    cursor is dead-reckoned and drifts from QS, the user draws a short diagonal
    from the wrong start and the machine makes a long absolute move instead —
    often into a hard stop (grinding). Prefer the controller whenever we have QS.
    """
    if raw_xy_mm is None:
        return None
    estimated = apply_position_offset(raw_xy_mm)
    if estimated is None:
        return None
    with position_lock:
        if not position_bed_calibrated:
            return estimated
        set_current_position_unlocked(estimated["x_mm"], estimated["y_mm"])
        return dict(position_current) if position_current is not None else estimated


def overlay_live_hardware_fields(state: dict) -> dict:
    result = dict(state)
    with active_process_lock:
        active_pid = active_process.pid if active_process else None
        active_job = active_process_job_id
    with position_lock:
        raw_xy_mm = result.get("raw_position_estimate")
        result["position_offset"] = dict(position_offset)
        result["position_calibration_id"] = position_calibration_id
        result["position_calibration_enabled"] = position_calibration_enabled
        result["position_bed_calibrated"] = position_bed_calibrated
        result["position_reference_reason"] = position_reference_reason
        result["position_reference_updated_at"] = position_reference_updated_at
        result["home_position"] = dict(home_position) if home_position is not None else None
        # Prefer live step counters over dead-reckoned software whenever QS is present.
        step_estimate = apply_position_offset(raw_xy_mm) if raw_xy_mm is not None else None
        if step_estimate is not None:
            result["position_estimate"] = step_estimate
            result["position_source"] = "step_counter"
            result["software_position_estimate"] = (
                dict(position_current) if position_current is not None else None
            )
        elif position_current is not None:
            result["position_estimate"] = dict(position_current)
            result["position_source"] = "software"
        else:
            result["position_estimate"] = None
            result["position_source"] = "none"
    result["active_process"] = {"pid": active_pid, "job_id": active_job}
    result["paper"] = current_paper_settings()
    live = current_pen_live_height()
    result["pen_live_height"] = live
    pen_defaults = current_pen_settings()
    result["pen_pos_up"] = pen_defaults.get("pen_pos_up")
    result["pen_pos_down"] = pen_defaults.get("pen_pos_down")
    return result


def cached_hardware_snapshot() -> dict:
    with hardware_state_lock:
        state = json.loads(json.dumps(cached_hardware_state))
    state = overlay_live_hardware_fields(state)
    updated_at = state.get("telemetry_updated_at")
    state["telemetry_age_s"] = round(now() - updated_at, 3) if updated_at else None
    return state


def update_cached_hardware_state(fields: dict) -> None:
    with hardware_state_lock:
        cached_hardware_state.clear()
        cached_hardware_state.update(fields)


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
    with hardware_state_lock:
        cached_hardware_state["steps"] = {
            "axis_1": int(axis_1),
            "axis_2": int(axis_2),
            "raw": f"{int(axis_1)},{int(axis_2)}",
        }
        cached_hardware_state["raw_position_estimate"] = dict(raw_xy_mm)
        cached_hardware_state["bed_position_unoffset"] = raw_xy_to_bed_xy(raw_xy_mm)
        cached_hardware_state["telemetry_stale"] = False
        cached_hardware_state["telemetry_updated_at"] = now()
        cached_hardware_state["busy"] = False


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
    if motor_enabled_from_raw_pins(raw) is not False:
        return False
    with position_lock:
        if position_current is None and home_position is None and not position_bed_calibrated:
            return False
        invalidate_position_reference_unlocked("motors_disabled")
    return True


def read_hardware_state_from_device(previous: dict | None = None, *, full: bool = False) -> dict:
    previous = previous or {}
    try:
        with serial.Serial(PLOTTER_PORT, timeout=TELEMETRY_SERIAL_TIMEOUT_S) as port:
            version = previous.get("firmware")
            motor_enable_raw = previous.get("motor_enable_raw")
            if full or not version:
                version, _ = serial_query(port, "v\r", ack=False)

            pen_up, pen_ack = serial_query(port, "QP\r")
            button, button_ack = serial_query(port, "QB\r")
            steps, steps_ack = serial_query(port, "QS\r")

            axis_1 = axis_2 = None
            raw_xy_mm = None
            try:
                axis_1_text, axis_2_text = steps.split(",", 1)
                axis_1 = int(axis_1_text)
                axis_2 = int(axis_2_text)
                raw_xy_mm = steps_to_xy_mm(axis_1, axis_2)
            except ValueError:
                pass

            if full or not motor_enable_raw:
                motor_1_raw, _ = serial_query(port, "PI,E,0\r", ack=False)
                motor_2_raw, _ = serial_query(port, "PI,C,1\r", ack=False)
                motor_enable_raw = {"axis_1": motor_1_raw, "axis_2": motor_2_raw}
    except serial.SerialException as exc:
        return {
            "busy": False,
            "connected": False,
            "port": PLOTTER_PORT,
            "error": str(exc),
            "telemetry_stale": False,
            "telemetry_updated_at": now(),
        }

    invalidate_position_if_motors_disabled(motor_enable_raw)
    # Keep dead-reckoned software cursor aligned with QS so absolute marker
    # drags start from the real head location.
    if motor_enabled_from_raw_pins(motor_enable_raw) is not False:
        reconcile_software_position_from_raw(raw_xy_mm)
    return overlay_live_hardware_fields(
        {
            "busy": False,
            "connected": True,
            "port": PLOTTER_PORT,
            "firmware": version,
            "pen_up": pen_up == "1",
            "button_pressed": button == "1",
            "steps": {"axis_1": axis_1, "axis_2": axis_2, "raw": steps},
            "raw_position_estimate": raw_xy_mm,
            "bed_position_unoffset": raw_xy_to_bed_xy(raw_xy_mm),
            "motor_enable_raw": motor_enable_raw,
            "acks": {"pen": pen_ack, "button": button_ack, "steps": steps_ack},
            "telemetry_stale": False,
            "telemetry_updated_at": now(),
        }
    )


def poll_hardware_state_once(*, full: bool = False) -> bool:
    if manual_hardware_priority_active():
        return False
    # While an axicli subprocess owns the serial port, do not attempt to read
    # the device.  Mark the cache as busy/stale so the UI shows a meaningful
    # state instead of frozen telemetry.
    with active_process_lock:
        has_active_process = active_process is not None
    if has_active_process:
        with hardware_state_lock:
            cached_hardware_state["busy"] = True
            cached_hardware_state["telemetry_stale"] = True
            cached_hardware_state["telemetry_updated_at"] = now()
        return True
    if not hardware_lock.acquire(blocking=False):
        return False
    try:
        previous = cached_hardware_snapshot()
        update_cached_hardware_state(read_hardware_state_from_device(previous, full=full))
        return True
    finally:
        hardware_lock.release()


def hardware_telemetry_worker() -> None:
    last_full_poll = 0.0
    while True:
        try:
            monotonic_now = time.monotonic()
            full = monotonic_now - last_full_poll >= TELEMETRY_FULL_POLL_INTERVAL_S
            if poll_hardware_state_once(full=full):
                if full:
                    last_full_poll = monotonic_now
        except Exception as exc:
            snapshot = cached_hardware_snapshot()
            snapshot.update(
                {
                    "busy": False,
                    "connected": False,
                    "port": PLOTTER_PORT,
                    "error": repr(exc),
                    "telemetry_stale": True,
                    "telemetry_updated_at": now(),
                }
            )
            update_cached_hardware_state(snapshot)
        time.sleep(max(0.05, TELEMETRY_POLL_INTERVAL_S))


def read_hardware_state() -> dict:
    return cached_hardware_snapshot()


def bleep(times: int = 3, gap: float = 0.25) -> None:
    for _ in range(times):
        print("\a", end="", flush=True)
        time.sleep(gap)


def announce_on_linux_box(message: str) -> None:
    print("\n" + "=" * 72, flush=True)
    print(message, flush=True)
    print("=" * 72 + "\n", flush=True)
    bleep()


def wait_for_operator(job_id: str, message: str, action: str = "continue") -> bool:
    """
    Block the plotter worker until the local Linux operator console calls
    /operator/continue.
    """
    global operator_prompt

    with operator_lock:
        operator_event.clear()
        operator_prompt = {
            "active": True,
            "job_id": job_id,
            "message": message,
            "action": action,
            "created_at": now(),
        }

    update_job(job_id, status="waiting_for_operator", operator_message=message)
    announce_on_linux_box(message)

    operator_event.wait()

    with operator_lock:
        operator_prompt = {
            "active": False,
            "job_id": None,
            "message": None,
            "action": None,
            "created_at": None,
        }

    with jobs_lock:
        cancelled = jobs.get(job_id, {}).get("status") == "cancelled"

    update_job(job_id, operator_message=None)
    return not cancelled


def return_home(log) -> int:
    """
    Return to the start/home position after a layer.

    This uses the direct EBB motion path so job cleanup follows the same
    calibrated bed-coordinate model as browser Home and ink-well movement.
    """
    with position_lock:
        home = dict(home_position) if home_position is not None else None
    if home is None:
        log.write("Cannot return home: calibrate the plotter first.\n")
        log.flush()
        return 1

    log.write("\nReturning to start/home:\n")
    log.flush()

    with hardware_lock:
        try:
            with serial.Serial(PLOTTER_PORT, timeout=2) as port:
                require_cached_high_resolution_motors(port)
                pen_up, pen_ack = serial_query(port, "QP\r")

                log.write(f"Pen state before homing: {'up' if pen_up == '1' else 'down'}")
                if pen_ack:
                    log.write(f" ({pen_ack})")
                log.write("\n")

                if pen_up != "1":
                    pen_defaults = current_pen_settings()
                    plot_defaults = current_plot_settings()
                    _run_pen_servo_on_port_locked(
                        port,
                        raised=True,
                        up_pos=pen_defaults["pen_pos_up"],
                        down_pos=pen_defaults["pen_pos_down"],
                        raise_rate=plot_defaults.get("pen_rate_raise", DEFAULT_PEN_RATE_RAISE),
                        lower_rate=DEFAULT_PEN_RATE_LOWER,
                        delay_up_ms=plot_defaults.get("pen_delay_up", DEFAULT_PEN_DELAY_UP),
                        delay_down_ms=plot_defaults.get("pen_delay_down", DEFAULT_PEN_DELAY_DOWN),
                        label="Raise pen before homing",
                        log=log,
                    )

                actual = _move_to_bed_target_on_port_locked(
                    port,
                    home,
                    speed_mm_s=min(SAFE_MANUAL_MAX_XY_SPEED_MM_S, 120.0),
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


def run_layer(job: dict, layer: dict, log) -> str:
    """
    Plot one SVG layer.

    Returns:
      "done"
      "paused"
      "failed"
    """
    segment_started_at = now()
    update_job(
        job["id"],
        plot_segment_started_at=segment_started_at,
        plot_segment_mode="plot",
        plot_segment_layer=layer.get("index"),
        plot_segment_layer_name=layer.get("name"),
        plot_segment_dip_interval_s=job.get("dip_interval_s"),
    )
    try:
        return plot_execution.run_layer(
            job,
            layer,
            log,
            axicli=axicli_for_job(job),
            axicli_config=AXICLI_CONFIG,
            plotter_port=PLOTTER_PORT,
            run_axicli_command=run_axicli_command,
        )
    finally:
        finished_at = now()
        update_job(
            job["id"],
            plot_segment_started_at=None,
            plot_segment_mode=None,
            plot_segment_layer=None,
            plot_segment_layer_name=None,
            plot_segment_dip_interval_s=None,
            last_plot_segment={
                "mode": "plot",
                "layer": layer.get("index"),
                "layer_name": layer.get("name"),
                "started_at": segment_started_at,
                "finished_at": finished_at,
                "elapsed_s": round(finished_at - segment_started_at, 3),
            },
        )


def resume_progress_output_path(progress_svg: Path) -> Path:
    return plot_execution.resume_progress_output_path(progress_svg)


def finalize_resume_progress(progress_svg: Path, resumed_svg: Path) -> bool:
    return plot_execution.finalize_resume_progress(progress_svg, resumed_svg)


def resume_layer(job: dict, layer: dict, log) -> str:
    """
    Resume a layer from its AxiDraw progress SVG.

    Returns:
      "done"
      "paused"
      "failed"
    """
    segment_started_at = now()
    update_job(
        job["id"],
        plot_segment_started_at=segment_started_at,
        plot_segment_mode="resume",
        plot_segment_layer=layer.get("index"),
        plot_segment_layer_name=layer.get("name"),
        plot_segment_dip_interval_s=job.get("dip_interval_s"),
    )
    try:
        return plot_execution.resume_layer(
            job,
            layer,
            log,
            axicli=axicli_for_job(job),
            axicli_config=AXICLI_CONFIG,
            plotter_port=PLOTTER_PORT,
            run_axicli_command=run_axicli_command,
        )
    finally:
        finished_at = now()
        update_job(
            job["id"],
            plot_segment_started_at=None,
            plot_segment_mode=None,
            plot_segment_layer=None,
            plot_segment_layer_name=None,
            plot_segment_dip_interval_s=None,
            last_plot_segment={
                "mode": "resume",
                "layer": layer.get("index"),
                "layer_name": layer.get("name"),
                "started_at": segment_started_at,
                "finished_at": finished_at,
                "elapsed_s": round(finished_at - segment_started_at, 3),
            },
        )


def prime_pen_down_after_manual_dip(job: dict, log) -> dict | None:
    pending = job.get("manual_dip_needs_pen_down")
    if not pending:
        return None

    pen_defaults = current_pen_settings()
    plot_defaults = current_plot_settings()
    with hardware_lock:
        with serial.Serial(PLOTTER_PORT, timeout=2) as port:
            require_cached_high_resolution_motors(port)
            result = _run_pen_servo_on_port_locked(
                port,
                raised=False,
                up_pos=job.get("pen_pos_up", pen_defaults["pen_pos_up"]),
                down_pos=job.get("pen_pos_down", pen_defaults["pen_pos_down"]),
                raise_rate=plot_defaults.get("pen_rate_raise", DEFAULT_PEN_RATE_RAISE),
                lower_rate=DEFAULT_PEN_RATE_LOWER,
                delay_up_ms=job.get("pen_delay_up", plot_defaults.get("pen_delay_up", DEFAULT_PEN_DELAY_UP)),
                delay_down_ms=job.get("pen_delay_down", plot_defaults.get("pen_delay_down", DEFAULT_PEN_DELAY_DOWN)),
                label="Prime pen down before resuming after manual dip",
                log=log,
            )
    update_job(job["id"], manual_dip_needs_pen_down=False, last_manual_dip_pen_prime=result)
    return result


def run_layer_with_auto_dips(
    job: dict,
    layer: dict,
    log,
    *,
    resume: bool = False,
    perform_initial_dip: bool = True,
) -> str:
    if not job.get("auto_dip_enabled"):
        return resume_layer(job, layer, log) if resume else run_layer(job, layer, log)

    def perform_dip(phase: str) -> bool:
        dip_start = timing_log.monotonic()
        return_position = None
        update_job(
            job["id"],
            status="dipping",
            dip_phase=phase,
            dip_layer=layer["index"],
        )
        try:
            if phase == "initial" and not resume:
                return_position = job_plot_start_position(job)
            else:
                return_position = current_hardware_bed_position_locked(allow_job_motor_enable=True, log=log)
            log.write(
                f"Auto-dip {phase} return checkpoint: "
                f"({return_position['x_mm']:.3f}, {return_position['y_mm']:.3f})\n"
            )
            log.flush()
            update_job(job["id"], dip_return_position=dict(return_position))
            result = execute_dip_cycle(job, log, return_position=return_position)
            update_job(
                job["id"],
                dip_count=int(job.get("dip_count", 0)) + 1,
                last_dip=result,
                status="running",
                dip_phase=None,
            )
            timing_log.write_timing(
                log,
                "auto_dip_phase_complete",
                dip_start,
                job_id=job.get("id"),
                layer=layer.get("index"),
                phase=phase,
            )
            return True
        except Exception as exc:
            failure_return_position = dict(return_position) if isinstance(return_position, dict) else None
            log.write(f"Automatic dip {phase} failed: {exc!r}\n")
            log.write(traceback.format_exc())
            log.flush()
            attempt_dip_clearance_raise(job, log)
            update_job(
                job["id"],
                status="dip_failed",
                dip_failure={
                    "error": repr(exc),
                    "layer": layer["index"],
                    "phase": phase,
                    "return_position": failure_return_position,
                    "created_at": now(),
                },
                operator_message=(
                    "Automatic dip failed. Use Retry Dip, Skip Dip & Resume, or Cancel. "
                    "The job will not resume automatically."
                ),
            )
            announce_on_linux_box(f"Job {job['id']} automatic dip failed: {exc!r}")
            timing_log.write_timing(
                log,
                "auto_dip_phase_failed",
                dip_start,
                job_id=job.get("id"),
                layer=layer.get("index"),
                phase=phase,
            )
            return False

    if not resume and perform_initial_dip and not perform_dip("initial"):
        return "dip_failed"

    update_job(job["id"], status="running", dip_phase=None)
    if resume:
        prime_pen_down_after_manual_dip(job, log)
    plot_start = timing_log.monotonic()
    plot_result = resume_layer(job, layer, log) if resume else run_layer(job, layer, log)
    timing_log.write_timing(
        log,
        "auto_dip_plot_segment",
        plot_start,
        job_id=job.get("id"),
        layer=layer.get("index"),
        result=plot_result,
        resume=resume,
    )
    while plot_result == "auto_dip_pause":
        checkpoint_start = timing_log.monotonic()
        if not perform_dip("checkpoint"):
            return "dip_failed"
        resume_start = timing_log.monotonic()
        plot_result = resume_layer(job, layer, log)
        timing_log.write_timing(
            log,
            "auto_dip_resume_after_checkpoint",
            resume_start,
            job_id=job.get("id"),
            layer=layer.get("index"),
            result=plot_result,
        )
        timing_log.write_timing(
            log,
            "auto_dip_checkpoint_round_trip",
            checkpoint_start,
            job_id=job.get("id"),
            layer=layer.get("index"),
            result=plot_result,
        )
    return plot_result


def job_runner_context() -> SimpleNamespace:
    return SimpleNamespace(
        jobs=jobs,
        jobs_lock=jobs_lock,
        update_job=update_job,
        log_tail=log_tail,
        now=now,
        run_layer_with_auto_dips=run_layer_with_auto_dips,
        return_home=return_home,
        wait_for_operator=wait_for_operator,
        announce_on_linux_box=announce_on_linux_box,
        execute_dip_cycle=execute_dip_cycle,
        return_from_failed_dip_without_loading_ink=return_from_failed_dip_without_loading_ink,
        attempt_dip_clearance_raise=attempt_dip_clearance_raise,
        finalize_paused_job=finalize_paused_job,
    )


def finalize_paused_job(job_id: str, layer_number: int, log) -> dict:
    with jobs_lock:
        job = jobs[job_id]
    clearance = attempt_pause_clearance_raise(job, log)
    message = (
        f"Paused safely with pen raised to clearance {clearance['position']}."
        if clearance["ok"]
        else "Paused, but the emergency pen-clearance lift failed. Raise the pen manually before working."
    )
    update_job(
        job_id,
        status="paused",
        paused_layer=layer_number,
        pause_clearance=clearance,
        operator_message=message,
        log_tail=log_tail(Path(job["log_path"])),
    )
    announce_on_linux_box(
        f"Job {job_id} paused during Layer {layer_number}. {message}"
    )
    return clearance


def continue_job_after_layer(job_id: str, start_layer_number: int, log) -> None:
    job_runner.continue_job_after_layer(job_runner_context(), job_id, start_layer_number, log)


def resume_paused_job(job_id: str) -> None:
    job_runner.resume_paused_job(job_runner_context(), job_id)


def recover_dip_failed_job(job_id: str, *, retry_dip: bool) -> None:
    job_runner.recover_dip_failed_job(job_runner_context(), job_id, retry_dip=retry_dip)


def worker() -> None:
    while True:
        job_id = job_queue.get()

        with jobs_lock:
            job = jobs.get(job_id)
            if job is None:
                job_queue.task_done()
                continue
            status = job.get("status")
            if status == "cancelled":
                job_queue.task_done()
                continue
            # If a job is currently paused, hold new jobs in queue until the
            # paused job is resumed, completed, or cancelled.
            if status != "queued_for_resume":
                has_paused = any(
                    j.get("status") in {"paused", "dip_failed"}
                    for j_id, j in jobs.items()
                    if j_id != job_id
                )
                if has_paused:
                    job_queue.put(job_id)
                    job_queue.task_done()
                    time.sleep(0.5)
                    continue

        # Resume and dip-recovery go through the same queue so the
        # single-worker invariant holds (no ad-hoc threads).
        if status == "queued_for_resume":
            try:
                with jobs_lock:
                    retry_dip = jobs[job_id].pop("dip_recovery_retry", None)
                if retry_dip is not None:
                    recover_dip_failed_job(job_id, retry_dip=retry_dip)
                else:
                    resume_paused_job(job_id)
            except Exception as exc:
                update_job(job_id, status="failed", error=repr(exc), finished_at=now())
            finally:
                job_queue.task_done()
            continue

        log_path = Path(job["log_path"])

        try:
            with log_path.open("w", encoding="utf-8", errors="replace") as log:
                update_job(job_id, status="queued_for_operator")

                wait_for_operator(
                    job_id,
                    (
                        f"Job {job_id} is ready. Load paper, connect motors, "
                        "check start position, check pen, then press Enter on the Linux box "
                        "to start Layer 1."
                    ),
                    action="start",
                )

                with jobs_lock:
                    if jobs[job_id].get("status") == "cancelled":
                        log.write("Job cancelled before hardware execution.\n")
                        log.flush()
                        continue

                update_job(
                    job_id,
                    status="running",
                    started_at=now(),
                    current_layer=None,
                    current_layer_name=None,
                    last_completed_layer=None,
                )

                log.write("\nEnsuring carriage is at start/home before starting new job:\n")
                log.flush()
                return_home(log)

                if job.get("plot_origin"):
                    origin = job["plot_origin"]
                    log.write(
                        "\nPaper origin is recorded for the UI only; "
                        "automatic pre-plot alignment is disabled for safety. "
                        f"origin=({float(origin.get('x_mm', 0.0)):.3f}, "
                        f"{float(origin.get('y_mm', 0.0)):.3f}) "
                        f"anchor={origin.get('anchor', '-')}\n"
                    )
                    log.flush()

                layers = job["layers"]
                stop_current_job = False

                for layer in layers:
                    layer_number = layer["index"]
                    layer_count = len(layers)

                    update_job(
                        job_id,
                        status="running",
                        current_layer=layer_number,
                        current_layer_name=layer["name"],
                    )

                    result = run_layer_with_auto_dips(job, layer, log)

                    if result == "dip_failed":
                        stop_current_job = True
                        break

                    if result == "paused":
                        finalize_paused_job(job_id, layer_number, log)
                        stop_current_job = True
                        break

                    if result != "done":
                        update_job(
                            job_id,
                            status="failed",
                            failed_layer=layer_number,
                            finished_at=now(),
                            log_tail=log_tail(log_path),
                        )
                        announce_on_linux_box(
                            f"Job {job_id} failed during Layer {layer_number}. Check the log."
                        )
                        stop_current_job = True
                        break

                    update_job(
                        job_id,
                        last_completed_layer=layer_number,
                        log_tail=log_tail(log_path),
                    )

                    home_return_code = return_home(log)

                    if home_return_code != 0:
                        update_job(
                            job_id,
                            status="failed",
                            failed_layer=layer_number,
                            finished_at=now(),
                            error=f"walk_home failed with return code {home_return_code}",
                            log_tail=log_tail(log_path),
                        )
                        announce_on_linux_box(
                            f"Layer {layer_number} plotted, but return-home failed. "
                            "Do not continue until the start position is checked."
                        )
                        stop_current_job = True
                        break

                    if layer_number < layer_count:
                        next_layer = layers[layer_number]

                        if not wait_for_operator(
                            job_id,
                            (
                                f"Layer {layer_number} complete. "
                                f"Change pen for Layer {next_layer['index']}: {next_layer['name']}. "
                                "Check paper and start position. Then press Enter on the Linux box."
                            ),
                        ):
                            stop_current_job = True
                            break

                if stop_current_job:
                    continue

                update_job(
                    job_id,
                    status="done",
                    finished_at=now(),
                    current_layer=None,
                    current_layer_name=None,
                    operator_message=None,
                    log_tail=log_tail(log_path),
                )

                announce_on_linux_box(f"Job {job_id} complete. All layers plotted.")

        except Exception as exc:
            update_job(
                job_id,
                status="failed",
                finished_at=now(),
                error=repr(exc),
                log_tail=log_tail(log_path),
            )
            announce_on_linux_box(f"Job {job_id} failed: {exc!r}")

        finally:
            job_queue.task_done()


load_position_offset()
load_pen_settings()
load_plot_settings()
load_paper_settings()
load_ink_well_settings()
if load_jobs():
    with position_lock:
        invalidate_position_reference_unlocked("server_restarted_during_plot")
if os.environ.get("PLOTTER_DISABLE_WORKER") != "1":
    threading.Thread(target=hardware_telemetry_worker, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()


def health(x_plotter_token: Optional[str] = Header(default=None)):
    check_token(x_plotter_token)

    return {
        "ok": True,
        "name": APP_NAME,
        "version": APP_VERSION,
        "plotter_port": PLOTTER_PORT,
        "axicli": AXICLI,
        "axicli_config": str(AXICLI_CONFIG) if AXICLI_CONFIG.exists() else None,
        "queue_size": job_queue.qsize(),
        "token_required": bool(PLOTTER_TOKEN),
        "motion_spec": motion_spec(),
    }


def control_page():
    return FileResponse(STATIC_DIR / "control.html")


def control_config(request: Request):
    require_localhost(request)
    pen_defaults = current_pen_settings()
    plot_defaults = current_plot_settings()
    well_defaults = current_ink_well_settings()
    paper_defaults = current_paper_settings()
    forwarded_proto = request.headers.get("x-forwarded-proto")
    scheme = forwarded_proto or request.url.scheme
    http_host = request.headers.get("host") or f"{request.url.hostname}:{request.url.port}"
    return {
        "token": PLOTTER_TOKEN,
        "server": "local",
        "http_scheme": scheme,
        "http_host": http_host,
        "http_origin": f"{scheme}://{http_host}",
        "plotter_port": PLOTTER_PORT,
        "pen_pos_up": pen_defaults["pen_pos_up"],
        "pen_pos_down": pen_defaults["pen_pos_down"],
        "pause_clearance_pos": pen_defaults["pause_clearance_pos"],
        "pen_profile_id": pen_defaults["pen_profile_id"],
        "pen_profiles": pen_profiles.profile_catalog(),
        "gradual_ramp_mm": pen_defaults.get("gradual_ramp_mm", 0.0),
        "gradual_exit_ramp_mm": pen_defaults.get("gradual_exit_ramp_mm", 0.0),
        "gradual_tail_mm": pen_defaults.get("gradual_tail_mm", 0.0),
        "gradual_segment_mm": pen_defaults.get("gradual_segment_mm", 0.5),
        "speed_pendown": plot_defaults["speed_pendown"],
        "speed_penup": plot_defaults["speed_penup"],
        "pen_delay_down": plot_defaults["pen_delay_down"],
        "pen_delay_up": plot_defaults["pen_delay_up"],
        "pen_rate_raise": plot_defaults["pen_rate_raise"],
        "soft_out_mm": plot_defaults["soft_out_mm"],
        "auto_dip_enabled": plot_defaults["auto_dip_enabled"],
        "dip_interval_s": plot_defaults["dip_interval_s"],
        "break_long_strokes": plot_defaults.get("break_long_strokes", False),
        "job_rotation_supported": True,
        "job_rerun_rotation_supported": True,
        "ink_well": well_defaults,
        "paper": paper_defaults,
        "paper_sizes": PAPER_SIZES_MM,
        "motion_spec": motion_spec(),
        "axicli_config": str(AXICLI_CONFIG) if AXICLI_CONFIG.exists() else None,
    }


def _build_layer_record(
    *,
    job_dir: Path,
    index: int,
    name: str,
    original_filename: str,
    input_svg: Path,
    settings: dict,
    well_snapshot: dict | None,
    home: dict | None,
    auto_dip: bool,
    dip_interval_s: float | None,
) -> dict:
    """Build a single layer dict with SVG validation and optional ink-well analysis."""
    layer_dir = job_dir / f"layer_{index:02d}"
    layer_dir.mkdir(parents=True, exist_ok=True)
    progress_svg = layer_dir / "progress.svg"
    digest_svg = layer_dir / "plot_digest.svg"

    try:
        svg_metrics = validate_svg_file(input_svg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    layer: dict = {
        "index": index,
        "name": name,
        "original_filename": original_filename,
        "input_svg": str(input_svg),
        "progress_svg": str(progress_svg),
        "svg_metrics": svg_metrics,
        "plot_digest_svg": None,
        "plot_svg": None,
        "ink_analysis": None,
    }

    if well_snapshot is not None:
        try:
            analysis_origin = plot_origin_for_layer_metrics(svg_metrics) or home
            analysis = analyse_layer_for_ink_well(
                input_svg,
                digest_svg,
                job_settings=settings,
                home=analysis_origin,
                well=well_snapshot,
                dip_interval_s=dip_interval_s if auto_dip else None,
            )
            layer["plot_digest_svg"] = str(digest_svg)
            layer["ink_analysis"] = analysis
            if auto_dip:
                prepare_auto_dip_layer(layer, analysis)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return layer


def _build_job_record(
    *,
    job_id: str,
    layers: list[dict],
    log_path: Path,
    settings: dict,
    well_snapshot: dict | None,
    auto_dip: bool,
    dip_interval_s: float | None,
    home: dict | None,
    extra_fields: dict | None = None,
) -> dict:
    """Assemble a queued job dict and apply paper alignment."""
    job = {
        "id": job_id,
        "status": "queued",
        "created_at": now(),
        "layer_count": len(layers),
        "layers": layers,
        "log_path": str(log_path),
        "speed_pendown": settings["speed_pendown"],
        "speed_penup": settings["speed_penup"],
        "pen_delay_down": settings["pen_delay_down"],
        "pen_delay_up": settings["pen_delay_up"],
        "pen_rate_raise": settings["pen_rate_raise"],
        "soft_out_mm": settings.get("soft_out_mm", 0.0),
        "pen_pos_down": settings["pen_pos_down"],
        "pen_pos_up": settings["pen_pos_up"],
        **pen_profiles.job_fields_from_settings(settings),
        "ink_well": well_snapshot,
        "auto_dip_enabled": auto_dip,
        "dip_interval_s": dip_interval_s if auto_dip else None,
        "break_long_strokes": bool(settings.get("break_long_strokes", False)) if auto_dip else False,
        "dip_count": 0,
        "dip_failure": None,
        "current_layer": None,
        "current_layer_name": None,
        "last_completed_layer": None,
        "operator_message": None,
        "plot_start_position": home,
    }
    if extra_fields:
        job.update(extra_fields)
    try:
        apply_paper_alignment_to_job(job)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return job


async def plot_layers(
    files: List[UploadFile] = File(...),
    layer_names: Optional[str] = Form(None),
    speed_pendown: Optional[int] = Form(None),
    speed_penup: Optional[int] = Form(None),
    pen_delay_down: Optional[int] = Form(None),
    pen_delay_up: Optional[int] = Form(None),
    pen_rate_raise: Optional[int] = Form(None),
    soft_out_mm: Optional[float] = Form(None),
    pen_profile_id: Optional[str] = Form(None),
    pen_pos_down: Optional[int] = Form(None),
    pen_pos_up: Optional[int] = Form(None),
    auto_dip: Optional[bool] = Form(None),
    auto_dip_enabled: Optional[bool] = Form(None),
    ink_dip: Optional[bool] = Form(None),
    ink_dipping: Optional[bool] = Form(None),
    automatic_ink_dipping: Optional[bool] = Form(None),
    autoDip: Optional[bool] = Form(None),
    dip_interval_s: Optional[float] = Form(None),
    break_long_strokes: Optional[bool] = Form(None),
    rotation_degrees: int = Form(0),
    x_plotter_token: Optional[str] = Header(default=None),
):
    """
    Upload a multi-layer plot.

    Files are plotted in the order they are sent:
      layer 1, layer 2, layer 3, etc.

    Optional layer_names is comma-separated:
      "Light blue,Dark blue,Black,White"
    """
    check_token(x_plotter_token)
    try:
        rotation_degrees = svg_utils.validate_rotation_degrees(rotation_degrees)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    pen_defaults = current_pen_settings()
    plot_defaults = current_plot_settings()
    well_settings = current_ink_well_settings()
    auto_dip_values = (auto_dip, auto_dip_enabled, ink_dip, ink_dipping, automatic_ink_dipping, autoDip)
    auto_dip = (
        resolve_auto_dip_flag(*auto_dip_values)
        if auto_dip_flag_was_provided(*auto_dip_values)
        else bool(plot_defaults.get("auto_dip_enabled")) and bool(well_settings.get("installed"))
    )
    if dip_interval_s is None and auto_dip:
        dip_interval_s = plot_defaults.get("dip_interval_s")
    if speed_pendown is None:
        speed_pendown = plot_defaults["speed_pendown"]
    if speed_penup is None:
        speed_penup = plot_defaults["speed_penup"]
    speed_pendown = validate_speed_setting(speed_pendown, "speed_pendown")
    speed_penup = validate_speed_setting(speed_penup, "speed_penup")
    if pen_delay_down is None:
        pen_delay_down = plot_defaults["pen_delay_down"]
    pen_delay_down = validate_pen_delay_down(pen_delay_down)
    if pen_delay_up is None:
        pen_delay_up = plot_defaults["pen_delay_up"]
    pen_delay_up = validate_pen_delay_up(pen_delay_up)
    if pen_rate_raise is None:
        pen_rate_raise = plot_defaults["pen_rate_raise"]
    pen_rate_raise = validate_pen_rate_raise(pen_rate_raise)
    # Direct internal/test callers do not pass FastAPI's Form sentinel.
    if soft_out_mm is None or not isinstance(soft_out_mm, (int, float, str)):
        soft_out_mm = plot_defaults["soft_out_mm"]
    soft_out_mm = validate_soft_out_mm(soft_out_mm)
    if pen_pos_down is None:
        pen_pos_down = pen_defaults["pen_pos_down"]
    if pen_pos_up is None:
        pen_pos_up = pen_defaults["pen_pos_up"]
    pen_pos_down = validate_pen_position(pen_pos_down, "pen_pos_down")
    pen_pos_up = validate_pen_position(pen_pos_up, "pen_pos_up")
    if pen_profile_id is None or not isinstance(pen_profile_id, str):
        pen_profile_id = pen_defaults["pen_profile_id"]
    try:
        pen_profile_id = pen_profiles.resolve_profile(pen_profile_id)["id"]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if break_long_strokes is None:
        break_long_strokes = bool(plot_defaults.get("break_long_strokes", False))
    else:
        # Form values may arrive as bool or truthy/falsey strings.
        break_long_strokes = resolve_auto_dip_flag(break_long_strokes)
    # Prefer saved (possibly custom-edited) gradual distances over catalog-only
    # profile defaults so the Pen panel fields are what new jobs actually use.
    pen_motion = pen_profiles.job_fields_from_settings(pen_defaults)
    if pen_defaults.get("pen_profile_id") == pen_profile_id:
        gradual_fields = {
            "gradual_ramp_mm": pen_motion["gradual_ramp_mm"],
            "gradual_exit_ramp_mm": pen_motion["gradual_exit_ramp_mm"],
            "gradual_tail_mm": pen_motion["gradual_tail_mm"],
            "gradual_segment_mm": pen_motion["gradual_segment_mm"],
        }
    else:
        gradual_fields = {
            key: pen_profiles.resolve_profile(pen_profile_id)[key]
            for key in (
                "gradual_ramp_mm",
                "gradual_exit_ramp_mm",
                "gradual_tail_mm",
                "gradual_segment_mm",
            )
        }
    if float(gradual_fields["gradual_ramp_mm"] or 0) > 0:
        soft_out_mm = 0.0
    upload_settings = {
        "speed_pendown": speed_pendown,
        "speed_penup": speed_penup,
        "pen_delay_down": pen_delay_down,
        "pen_delay_up": pen_delay_up,
        "pen_rate_raise": pen_rate_raise,
        "soft_out_mm": soft_out_mm,
        "pen_pos_down": pen_pos_down,
        "pen_pos_up": pen_pos_up,
        "pen_profile_id": pen_profile_id,
        **gradual_fields,
        "break_long_strokes": break_long_strokes if auto_dip else False,
    }
    well_snapshot = None
    upload_home = None
    if auto_dip:
        if not well_settings.get("installed"):
            raise HTTPException(
                status_code=409,
                detail="Complete the ink well test and mark it installed before enabling automatic dipping",
            )
        if dip_interval_s is None:
            raise HTTPException(
                status_code=400,
                detail="Pen-down travel before dip is required when auto_dip is enabled",
            )
        dip_interval_s = validate_dip_interval(dip_interval_s)
    if well_settings.get("installed"):
        try:
            well_snapshot = ink_well_plot_snapshot(well_settings)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            upload_home = current_home_position()
        except HTTPException as exc:
            raise HTTPException(
                status_code=409,
                detail="Calibrate and save Home before uploading while the ink well is installed",
            ) from exc

    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded")

    if len(files) > 8:
        raise HTTPException(status_code=400, detail="Too many layers for one job")

    names = []
    if layer_names:
        names = [x.strip() for x in layer_names.split(",")]

    job_id = uuid.uuid4().hex[:12]
    this_job_dir = job_dir(job_id)
    this_job_dir.mkdir(parents=True, exist_ok=True)

    layers = []

    for idx, uploaded in enumerate(files, start=1):
        if not uploaded.filename.lower().endswith(".svg"):
            raise HTTPException(
                status_code=400,
                detail=f"Only .svg files are accepted: {uploaded.filename}",
            )

        layer_dir = this_job_dir / f"layer_{idx:02d}"
        input_svg = layer_dir / "input.svg"
        layer_dir.mkdir(parents=True, exist_ok=True)

        with input_svg.open("wb") as out:
            shutil.copyfileobj(uploaded.file, out)

        if rotation_degrees:
            try:
                svg_utils.rotate_svg_file(input_svg, rotation_degrees)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        name = (
            names[idx - 1]
            if idx - 1 < len(names) and names[idx - 1]
            else uploaded.filename
        )

        layers.append(
            _build_layer_record(
                job_dir=this_job_dir,
                index=idx,
                name=name,
                original_filename=uploaded.filename,
                input_svg=input_svg,
                settings=upload_settings,
                well_snapshot=well_snapshot,
                home=upload_home,
                auto_dip=auto_dip,
                dip_interval_s=dip_interval_s,
            )
        )
        layers[-1]["rotation_degrees"] = rotation_degrees

    log_path = LOGS_DIR / f"{job_id}.log"

    job = _build_job_record(
        job_id=job_id,
        layers=layers,
        log_path=log_path,
        settings=upload_settings,
        well_snapshot=well_snapshot,
        auto_dip=auto_dip,
        dip_interval_s=dip_interval_s,
        home=upload_home,
        extra_fields={"rotation_degrees": rotation_degrees},
    )

    response_payload = {
        "job_id": job_id,
        "status": "queued",
        "layer_count": len(layers),
        "rotation_degrees": rotation_degrees,
        "auto_dip_enabled": auto_dip,
        "dip_estimates": layer_dip_estimates(layers),
        "status_url": f"/jobs/{job_id}",
    }

    with jobs_lock:
        jobs[job_id] = job
        save_job_unlocked(job_id)

    job_queue.put(job_id)

    return response_payload


def list_jobs(
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)

    with jobs_lock:
        summaries = []

        for job_id, job in jobs.items():
            status = job.get("status")
            plot_segment_started_at = job.get("plot_segment_started_at")
            plot_segment_elapsed_s = None
            if plot_segment_started_at is not None:
                plot_segment_elapsed_s = max(0.0, now() - float(plot_segment_started_at))
            summaries.append(
                {
                    "id": job_id,
                    "status": status,
                    "created_at": job.get("created_at"),
                    "started_at": job.get("started_at"),
                    "finished_at": job.get("finished_at"),
                    "layer_count": job.get("layer_count"),
                    "current_layer": job.get("current_layer"),
                    "current_layer_name": job.get("current_layer_name"),
                    "last_completed_layer": job.get("last_completed_layer"),
                    "speed_pendown": job.get("speed_pendown"),
                    "speed_penup": job.get("speed_penup"),
                    "pen_delay_down": job.get("pen_delay_down", DEFAULT_PEN_DELAY_DOWN),
                    "pen_delay_up": job.get("pen_delay_up", DEFAULT_PEN_DELAY_UP),
                    "pen_rate_raise": job.get("pen_rate_raise", DEFAULT_PEN_RATE_RAISE),
                    "soft_out_mm": job.get("soft_out_mm", 0.0),
                    "pen_pos_down": job.get("pen_pos_down"),
                    "pen_pos_up": job.get("pen_pos_up"),
                    "operator_message": job.get("operator_message"),
                    "plot_segment_started_at": plot_segment_started_at,
                    "plot_segment_elapsed_s": round(plot_segment_elapsed_s, 3) if plot_segment_elapsed_s is not None else None,
                    "plot_segment_mode": job.get("plot_segment_mode"),
                    "plot_segment_layer": job.get("plot_segment_layer"),
                    "plot_segment_layer_name": job.get("plot_segment_layer_name"),
                    "plot_segment_dip_interval_s": job.get("plot_segment_dip_interval_s"),
                    "last_plot_segment": job.get("last_plot_segment"),
                    "auto_dip_enabled": job.get("auto_dip_enabled", False),
                    "auto_dip_schedule": job_auto_dip_schedule_summary(job),
                    "dip_interval_s": job.get("dip_interval_s"),
                    "break_long_strokes": bool(job.get("break_long_strokes", False)),
                    "dip_count": job.get("dip_count", 0),
                    "dip_failure": job.get("dip_failure"),
                    "plot_footprint": job_plot_footprint(job),
                    "plot_preview": job_plot_preview(job) if status in PLOT_PREVIEW_STATUSES else None,
                    "plot_origin": job.get("plot_origin"),
                    "paper": job.get("paper"),
                    "rotation_degrees": job.get("rotation_degrees", 0),
                    "rerun_of": job.get("rerun_of"),
                    "log_path": job.get("log_path"),
                    "timing_summary": job_timing_summary(job),
                }
            )

    summaries.sort(key=lambda x: x.get("created_at") or 0, reverse=True)

    return {"jobs": summaries}


def get_job(
    job_id: str,
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)

    with jobs_lock:
        job = jobs.get(job_id)

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return job


def job_layer_preview(
    request: Request,
    job_id: str,
    layer_index: int,
):
    require_localhost(request)

    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        layer = _job_layer_for_index(job, layer_index)
        if not layer:
            raise HTTPException(status_code=404, detail="Layer not found")
        path = _job_layer_input_path(job, layer)

    return FileResponse(
        path,
        media_type="image/svg+xml",
        headers={
            "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
        },
    )


def cancel_job(
    job_id: str,
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)

    prior_status = None
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        prior_status = job.get("status")
        cancelled = cancel_job_record(job, reason="Cancelled by operator request.")
        if cancelled:
            save_job_unlocked(job_id)

    if not cancelled:
        raise HTTPException(status_code=400, detail=f"Job cannot be cancelled from status {job.get('status')!r}")

    with operator_lock:
        if operator_prompt.get("active") and operator_prompt.get("job_id") == job_id:
            operator_event.set()

    home = try_return_home_after_abandoned_plot(
        reason="cancel_paused_job",
        prior_status=prior_status,
    )
    result = {"job_id": job_id, "status": "cancelled"}
    if home is not None:
        result["home"] = home
    return result


def get_job_log(
    job_id: str,
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)

    with jobs_lock:
        job = jobs.get(job_id)

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    log_path = Path(job["log_path"])

    return {
        "job_id": job_id,
        "log_path": str(log_path),
        "tail": log_tail(log_path, max_chars=12000),
    }


def pause_job(
    job_id: str,
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)

    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.get("status") != "running":
            raise HTTPException(status_code=400, detail=f"Job is not running: {job.get('status')!r}")

    with active_process_lock:
        proc = active_process
        proc_job_id = active_process_job_id
        if not proc or proc_job_id != job_id:
            raise HTTPException(status_code=409, detail="No active AxiCLI process is associated with this job")
        proc.send_signal(signal.SIGINT)

    return {"ok": True, "job_id": job_id, "message": "Pause signal sent to AxiCLI"}


def resume_job(
    job_id: str,
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)
    require_hardware_idle()
    resume_plot_settings = current_plot_settings()
    resume_pen_settings = current_pen_settings()

    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.get("status") != "paused":
            raise HTTPException(status_code=400, detail=f"Job is not paused: {job.get('status')!r}")
        paused_layer_number = int(job.get("paused_layer") or job.get("current_layer") or 1)
        layer = next((item for item in job.get("layers", []) if item["index"] == paused_layer_number), None)
        if not layer:
            raise HTTPException(status_code=400, detail=f"Paused layer not found: {paused_layer_number}")
        if not Path(layer["progress_svg"]).exists():
            raise HTTPException(status_code=400, detail=f"Progress SVG not found: {layer['progress_svg']}")
        apply_plot_settings_to_job(job, resume_plot_settings)
        apply_pen_settings_to_job(job, resume_pen_settings)
        job["status"] = "queued_for_resume"
        job["operator_message"] = "Resume requested."
        save_job_unlocked(job_id)

    job_queue.put(job_id)

    return {
        "ok": True,
        "job_id": job_id,
        "status": "queued_for_resume",
        "paused_layer": paused_layer_number,
        "plot_settings": resume_plot_settings,
        "pen_settings": resume_pen_settings,
        "message": "Resume queued.",
    }


def recover_dip_job(
    job_id: str,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)
    require_hardware_idle()
    action = str(payload.get("action", "")).strip().lower()
    if action not in {"retry", "skip"}:
        raise HTTPException(status_code=400, detail="action must be 'retry' or 'skip'")

    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.get("status") != "dip_failed":
            raise HTTPException(status_code=400, detail=f"Job is not dip_failed: {job.get('status')!r}")
        failure = job.get("dip_failure") or {}
        if not isinstance(failure.get("return_position") or job.get("dip_return_position"), dict):
            raise HTTPException(
                status_code=409,
                detail="No verified return position is available; cancel and rerun after recalibration",
            )
        job["status"] = "queued_for_resume"
        job["dip_recovery_retry"] = action == "retry"
        job["operator_message"] = f"Dip recovery requested: {action}."
        save_job_unlocked(job_id)

    job_queue.put(job_id)
    return {
        "ok": True,
        "job_id": job_id,
        "status": "queued_for_resume",
        "action": action,
    }


def dip_paused_job_now(
    job_id: str,
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)
    require_hardware_idle()

    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.get("status") != "paused":
            raise HTTPException(status_code=400, detail=f"Job is not paused: {job.get('status')!r}")
        if not job.get("auto_dip_enabled") or not job.get("ink_well"):
            raise HTTPException(status_code=400, detail="Job does not have automatic dipping configured")
        log_path = Path(job["log_path"])

    try:
        with log_path.open("a", encoding="utf-8", errors="replace") as log:
            log.write(f"\nManual Dip Now requested at {now():.3f}\n")
            log.flush()
            return_position = current_hardware_bed_position_locked(allow_job_motor_enable=True, log=log)
            update_job(
                job_id,
                status="dipping",
                dip_phase="manual",
                operator_message="Manual dip requested while paused.",
            )
            result = execute_dip_cycle(job, log, return_position=return_position)
    except Exception as exc:
        with log_path.open("a", encoding="utf-8", errors="replace") as log:
            attempt_dip_clearance_raise(job, log)
        update_job(
            job_id,
            status="dip_failed",
            dip_failure={
                "error": repr(exc),
                "layer": job.get("current_layer") or job.get("paused_layer") or 1,
                "phase": "manual",
                "return_position": jobs.get(job_id, {}).get("dip_return_position"),
                "created_at": now(),
            },
            operator_message=(
                "Manual dip failed. Use Retry Dip, Skip Dip & Resume, or Cancel. "
                "The job will not resume automatically."
            ),
        )
        raise HTTPException(status_code=500, detail={"message": "Manual dip failed", "error": repr(exc)}) from exc

    update_job(
        job_id,
        status="paused",
        dip_count=int(job.get("dip_count", 0)) + 1,
        last_dip=result,
        dip_phase=None,
        manual_dip_needs_pen_down=True,
        operator_message="Manual dip completed; job remains paused.",
    )
    return {
        "ok": True,
        "job_id": job_id,
        "status": "paused",
        "message": "Manual dip completed; job remains paused.",
        "result": result,
    }


def update_job_dip_interval(
    job_id: str,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)
    interval_s = validate_dip_interval(payload.get("dip_interval_s"))
    break_long_strokes_payload = payload.get("break_long_strokes")

    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if not job.get("auto_dip_enabled"):
            raise HTTPException(status_code=400, detail="Job does not have automatic dipping configured")
        if job.get("status") not in DIP_INTERVAL_EDITABLE_STATUSES:
            raise HTTPException(
                status_code=400,
                detail=f"Pen-down travel before dip cannot be changed while status is {job.get('status')!r}",
            )

        if break_long_strokes_payload is None:
            break_long_strokes = bool(job.get("break_long_strokes", False))
        else:
            break_long_strokes = resolve_auto_dip_flag(break_long_strokes_payload)

        speed_pendown = int(job.get("speed_pendown", current_plot_settings()["speed_pendown"]))
        status = job.get("status")
        in_progress = status in {"paused", "dip_failed"}
        paused_layer_number = None
        if in_progress:
            paused_layer_number = int(job.get("paused_layer") or job.get("current_layer") or 1)

        rebuilt_layers: list[int] = []
        preserved_progress = False
        try:
            try:
                from ink_dip import read_plotdata as read_resume_plotdata
            except ImportError:
                from server.ink_dip import read_plotdata as read_resume_plotdata

            for layer in job.get("layers") or []:
                layer_index = int(layer.get("index") or 0)
                if in_progress and paused_layer_number is not None and layer_index < paused_layer_number:
                    # Already finished layers keep their prepared files.
                    continue
                preserve = bool(
                    in_progress
                    and paused_layer_number is not None
                    and layer_index == paused_layer_number
                )
                reprepare_auto_dip_layer_schedule(
                    layer,
                    speed_pendown=speed_pendown,
                    interval_s=interval_s,
                    break_long_strokes=break_long_strokes,
                    preserve_progress=preserve,
                )
                rebuilt_layers.append(layer_index)
                if preserve:
                    progress_path = Path(layer.get("progress_svg") or "")
                    if progress_path.is_file() and read_resume_plotdata(progress_path) is not None:
                        preserved_progress = True
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job["dip_interval_s"] = interval_s
        job["break_long_strokes"] = break_long_strokes
        if preserved_progress:
            job["operator_message"] = (
                f"Pen-down travel before dip set to {interval_s:g}s. "
                "Auto-dip checkpoints for the remaining plot were rebuilt; "
                "resume continues from the current position."
            )
        elif in_progress:
            job["operator_message"] = (
                f"Pen-down travel before dip set to {interval_s:g}s. "
                "Auto-dip checkpoints were rebuilt for the current layer."
            )
        else:
            job["operator_message"] = (
                f"Pen-down travel before dip set to {interval_s:g}s. "
                "Auto-dip checkpoints were rebuilt before plot start."
            )
        save_job_unlocked(job_id)

    return {
        "ok": True,
        "job_id": job_id,
        "dip_interval_s": interval_s,
        "break_long_strokes": bool(jobs[job_id].get("break_long_strokes", False)),
        "rebuilt_layers": rebuilt_layers,
        "preserved_progress": preserved_progress,
        "message": jobs[job_id]["operator_message"],
        "dip_estimates": layer_dip_estimates(jobs[job_id].get("layers") or []),
        "auto_dip_schedule": job_auto_dip_schedule_summary(jobs[job_id]),
    }


def update_job_auto_dip(
    job_id: str,
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)
    enabled = resolve_auto_dip_flag(payload.get("auto_dip_enabled", payload.get("enabled", False)))
    interval_s = payload.get("dip_interval_s")
    plot_defaults = current_plot_settings()
    if enabled and interval_s is None:
        interval_s = plot_defaults.get("dip_interval_s")
    break_long_strokes = payload.get("break_long_strokes")
    if break_long_strokes is None:
        break_long_strokes = plot_defaults.get("break_long_strokes", False)
    else:
        break_long_strokes = resolve_auto_dip_flag(break_long_strokes)

    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        configure_job_auto_dip(
            job,
            enabled=enabled,
            dip_interval_s=interval_s,
            break_long_strokes=bool(break_long_strokes) if enabled else False,
        )
        save_job_unlocked(job_id)
        return {
            "ok": True,
            "job_id": job_id,
            "status": job.get("status"),
            "auto_dip_enabled": job.get("auto_dip_enabled", False),
            "dip_interval_s": job.get("dip_interval_s"),
            "break_long_strokes": job.get("break_long_strokes", False),
            "dip_estimates": layer_dip_estimates(job.get("layers") or []),
            "message": job.get("operator_message"),
        }


def clear_jobs(
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)

    keep_files = bool(payload.get("keep_files", True))
    clear_statuses = set(
        payload.get(
            "statuses",
            ["done", "failed", "cancelled", "interrupted", "paused", "dip_failed"],
        )
    )

    removed = []
    skipped = []
    needs_home = False

    with jobs_lock:
        for job_id, job in list(jobs.items()):
            status = job.get("status")
            if status in JOB_DELETE_BLOCKED_STATUSES:
                skipped.append({"id": job_id, "status": status})
                continue
            if status not in clear_statuses:
                skipped.append({"id": job_id, "status": status})
                continue

            try:
                if status in ABANDONED_PLOT_HOME_STATUSES:
                    needs_home = True
                removed.append(delete_job_record_unlocked(job_id, keep_files=keep_files))
            except Exception as exc:
                skipped.append({"id": job_id, "status": status, "error": repr(exc)})

    result = {"removed": removed, "skipped": skipped, "keep_files": keep_files}
    if needs_home:
        home = try_return_home_after_abandoned_plot(
            reason="clear_paused_jobs",
            prior_status="paused",
        )
        if home is not None:
            result["home"] = home
    return result


def delete_job(
    job_id: str,
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)
    keep_files = bool(payload.get("keep_files", True))

    with jobs_lock:
        job = jobs.get(job_id)
        prior_status = job.get("status") if job else None
        removed = delete_job_record_unlocked(job_id, keep_files=keep_files)

    result = {"removed": removed, "keep_files": keep_files}
    home = try_return_home_after_abandoned_plot(
        reason="delete_paused_job",
        prior_status=prior_status,
    )
    if home is not None:
        result["home"] = home
    return result


def rerun_job(
    job_id: str,
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    """
    Requeue the same uploaded layer files from the beginning.

    Use this if the plotter was not physically ready:
      motors unplugged,
      wrong pen,
      bad origin,
      paper not loaded, etc.
    """
    check_token(x_plotter_token)
    if not isinstance(payload, dict):
        payload = {}

    with jobs_lock:
        original = jobs.get(job_id)

    if not original:
        raise HTTPException(status_code=404, detail="Original job not found")

    if original.get("status") in {
        "queued",
        "queued_for_operator",
        "waiting_for_operator",
        "queued_for_resume",
        "running",
        "dipping",
    }:
        raise HTTPException(
            status_code=400,
            detail="Original job is active. Wait until it stops before rerunning.",
        )

    new_job_id = uuid.uuid4().hex[:12]
    new_job_dir = job_dir(new_job_id)
    new_job_dir.mkdir(parents=True, exist_ok=True)

    current_plot_defaults = current_plot_settings()
    current_pen_defaults = current_pen_settings()
    auto_dip = bool(original.get("auto_dip_enabled"))
    dip_interval_s = original.get("dip_interval_s")
    # Prefer the current auto-dip default so Save + Restart picks up break mode.
    break_long_strokes = bool(
        current_plot_defaults.get(
            "break_long_strokes",
            original.get("break_long_strokes", False),
        )
    ) if auto_dip else False
    try:
        original_rotation_degrees = svg_utils.validate_rotation_degrees(original.get("rotation_degrees", 0))
        rotation_degrees = svg_utils.validate_rotation_degrees(
            payload.get("rotation_degrees", original_rotation_degrees)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    additional_rotation_degrees = (rotation_degrees - original_rotation_degrees) % 360
    well_settings = current_ink_well_settings()
    well_snapshot = None
    rerun_home = None
    if auto_dip and not well_settings.get("installed"):
        raise HTTPException(status_code=409, detail="The ink well must be tested and installed before rerunning this dip job")
    if well_settings.get("installed"):
        try:
            well_snapshot = ink_well_plot_snapshot(well_settings)
            rerun_home = current_home_position()
        except (ValueError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            raise HTTPException(status_code=409, detail=detail) from exc

    rerun_settings = {
        "speed_pendown": current_plot_defaults["speed_pendown"],
        "speed_penup": current_plot_defaults["speed_penup"],
        "pen_delay_down": current_plot_defaults["pen_delay_down"],
        "pen_delay_up": current_plot_defaults["pen_delay_up"],
        "pen_rate_raise": current_plot_defaults["pen_rate_raise"],
        "soft_out_mm": current_plot_defaults["soft_out_mm"],
        "pen_pos_down": original.get("pen_pos_down", 35),
        "pen_pos_up": original.get("pen_pos_up", 65),
        "pen_profile_id": current_pen_defaults["pen_profile_id"],
        "break_long_strokes": break_long_strokes,
    }

    new_layers = []

    for layer in original["layers"]:
        idx = layer["index"]
        old_input = Path(layer["input_svg"])
        if not old_input.exists():
            raise HTTPException(
                status_code=400,
                detail=f"Original layer file missing: {old_input}",
            )

        layer_dir = new_job_dir / f"layer_{idx:02d}"
        new_input = layer_dir / "input.svg"
        layer_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(old_input, new_input)
        if additional_rotation_degrees:
            try:
                svg_utils.rotate_svg_file(new_input, additional_rotation_degrees)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        new_layers.append(
            _build_layer_record(
                job_dir=new_job_dir,
                index=idx,
                name=layer["name"],
                original_filename=layer.get("original_filename", f"layer_{idx:02d}.svg"),
                input_svg=new_input,
                settings=rerun_settings,
                well_snapshot=well_snapshot,
                home=rerun_home,
                auto_dip=auto_dip,
                dip_interval_s=dip_interval_s,
            )
        )
        new_layers[-1]["rotation_degrees"] = rotation_degrees

    log_path = LOGS_DIR / f"{new_job_id}.log"

    new_job = _build_job_record(
        job_id=new_job_id,
        layers=new_layers,
        log_path=log_path,
        settings=rerun_settings,
        well_snapshot=well_snapshot,
        auto_dip=auto_dip,
        dip_interval_s=dip_interval_s,
        home=rerun_home,
        extra_fields={
            "rerun_of": job_id,
            "rotation_degrees": rotation_degrees,
        },
    )

    with jobs_lock:
        jobs[new_job_id] = new_job
        save_job_unlocked(new_job_id)

    job_queue.put(new_job_id)

    return {
        "job_id": new_job_id,
        "status": "queued",
        "rerun_of": job_id,
        "layer_count": len(new_layers),
        "rotation_degrees": rotation_degrees,
        "status_url": f"/jobs/{new_job_id}",
    }


def plotter_state(
    x_plotter_token: Optional[str] = Header(default=None),
):
    check_token(x_plotter_token)

    with jobs_lock:
        latest_jobs = [
            {
                "id": job.get("id"),
                "status": job.get("status"),
                "current_layer": job.get("current_layer"),
                "current_layer_name": job.get("current_layer_name"),
                "operator_message": job.get("operator_message"),
                "plot_footprint": job_plot_footprint(job),
                "plot_origin": job.get("plot_origin"),
                "paper": job.get("paper"),
                "plot_preview": job_plot_preview(job) if job.get("status") in PLOT_PREVIEW_STATUSES else None,
            }
            for job in sorted(jobs.values(), key=lambda item: item.get("created_at") or 0, reverse=True)[:5]
        ]

    return {
        "server": {
            "ok": True,
            "queue_size": job_queue.qsize(),
            "operator_prompt": dict(operator_prompt),
        },
        "hardware": read_hardware_state(),
        "jobs": latest_jobs,
    }


def plotter_pen(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)

    position = str(payload.get("position", "")).lower()
    if position not in {"up", "down"}:
        raise HTTPException(status_code=400, detail="position must be 'up' or 'down'")

    saved_pen_settings = current_pen_settings()
    if "pen_pos_down" in payload:
        payload["pen_pos_down"] = validate_pen_position(payload["pen_pos_down"], "pen_pos_down")
    if "pen_pos_up" in payload:
        payload["pen_pos_up"] = validate_pen_position(payload["pen_pos_up"], "pen_pos_up")
    up_pos = int(payload.get("pen_pos_up", saved_pen_settings["pen_pos_up"]))
    down_pos = int(payload.get("pen_pos_down", saved_pen_settings["pen_pos_down"]))
    plot_defaults = current_plot_settings()

    # Allow per-command override of pen delays; fall back to global plot settings.
    if "pen_delay_up" in payload:
        payload["pen_delay_up"] = validate_pen_delay_up(payload["pen_delay_up"])
    if "pen_delay_down" in payload:
        payload["pen_delay_down"] = validate_pen_delay_down(payload["pen_delay_down"])
    delay_up_ms = int(payload.get("pen_delay_up", plot_defaults.get("pen_delay_up", DEFAULT_PEN_DELAY_UP)))
    delay_down_ms = int(payload.get("pen_delay_down", plot_defaults.get("pen_delay_down", DEFAULT_PEN_DELAY_DOWN)))

    require_hardware_idle()
    try:
        with hardware_lock:
            result = run_pen_manual_direct_first(
                raised=position == "up",
                up_pos=up_pos,
                down_pos=down_pos,
                raise_rate=plot_defaults.get("pen_rate_raise", DEFAULT_PEN_RATE_RAISE),
                lower_rate=DEFAULT_PEN_RATE_LOWER,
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
        with pen_settings_lock:
            if "pen_pos_down" in payload:
                pen_settings["pen_pos_down"] = int(payload["pen_pos_down"])
            if "pen_pos_up" in payload:
                pen_settings["pen_pos_up"] = int(payload["pen_pos_up"])
            save_pen_settings_unlocked()
            result["pen_settings"] = dict(pen_settings)
    else:
        result["pen_settings"] = saved_pen_settings

    # Track live height for Shift+arrow Z jog (absolute map position).
    set_pen_live_height(up_pos if position == "up" else down_pos)
    result["pen_live_height"] = current_pen_live_height()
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
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()

    payload = payload or {}
    plot_defaults = current_plot_settings()
    pen_defaults = current_pen_settings()

    if "position" in payload and payload["position"] is not None:
        target = float(payload["position"])
    else:
        try:
            delta = float(payload.get("delta", 0))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="delta must be a number") from exc
        live = current_pen_live_height()
        if live is None:
            # Start from mid-band between saved up/down so first jog is sane.
            live = (float(pen_defaults["pen_pos_up"]) + float(pen_defaults["pen_pos_down"])) / 2.0
        target = live + delta

    if not math.isfinite(target):
        raise HTTPException(status_code=400, detail="position must be finite")
    target = max(0.0, min(100.0, target))
    from_height = current_pen_live_height()
    rate = int(plot_defaults.get("pen_rate_raise", DEFAULT_PEN_RATE_RAISE))

    mark_manual_hardware_priority(2.0)
    try:
        with hardware_lock:
            with serial.Serial(PLOTTER_PORT, timeout=2) as port:
                result = hardware.run_pen_to_height_on_port(
                    port,
                    axicli_config=AXICLI_CONFIG,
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
        mark_manual_hardware_priority(0.5)

    set_pen_live_height(target)
    return {
        "ok": True,
        "pen_live_height": current_pen_live_height(),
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
    require_localhost(request)
    check_token(x_plotter_token)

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

    with pen_settings_lock:
        if "pen_pos_down" in payload:
            pen_settings["pen_pos_down"] = validate_pen_position(payload["pen_pos_down"], "pen_pos_down")
        if "pen_pos_up" in payload:
            pen_settings["pen_pos_up"] = validate_pen_position(payload["pen_pos_up"], "pen_pos_up")
        if "pause_clearance_pos" in payload:
            pen_settings["pause_clearance_pos"] = validate_pen_position(
                payload["pause_clearance_pos"],
                "pause_clearance_pos",
            )
        if resolved_profile_id is not None:
            pen_settings["pen_profile_id"] = resolved_profile_id
        pen_settings.update(gradual_updates)
        save_pen_settings_unlocked()
        return {"ok": True, "pen_settings": dict(pen_settings)}


def plotter_pen_go_height(
    request: Request,
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    """Drive Z to an absolute map height (used by the pen-setup wizard)."""
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()

    payload = payload or {}
    plot_defaults = current_plot_settings()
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
    from_height = current_pen_live_height()
    rate = int(plot_defaults.get("pen_rate_raise", DEFAULT_PEN_RATE_RAISE))

    mark_manual_hardware_priority(15.0)
    try:
        with hardware_lock:
            with serial.Serial(PLOTTER_PORT, timeout=2) as port:
                result = hardware.run_pen_to_height_on_port(
                    port,
                    axicli_config=AXICLI_CONFIG,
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
        mark_manual_hardware_priority(2.0)

    if not result.get("ok"):
        raise HTTPException(status_code=500, detail=result)

    set_pen_live_height(target)
    return {
        "ok": True,
        "pen_live_height": current_pen_live_height(),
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
    require_localhost(request)
    check_token(x_plotter_token)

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
    with pen_settings_lock:
        pen_settings["pen_pos_up"] = finalized["pen_pos_up"]
        pen_settings["pen_pos_down"] = finalized["pen_pos_down"]
        pen_settings["pause_clearance_pos"] = finalized["pause_clearance_pos"]
        save_pen_settings_unlocked()
        saved = dict(pen_settings)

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
    require_localhost(request)
    check_token(x_plotter_token)
    payload = payload or {}
    pen_defaults = current_pen_settings()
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
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()
    require_software_position()
    require_position_calibration_enabled("pen calibration")

    payload = payload or {}
    pen_defaults = current_pen_settings()
    plot_defaults = current_plot_settings()

    if "pen_pos_down" in payload:
        down_pos = validate_pen_position(payload["pen_pos_down"], "pen_pos_down")
    else:
        down_pos = int(pen_defaults["pen_pos_down"])
    if "pen_pos_up" in payload:
        up_pos = validate_pen_position(payload["pen_pos_up"], "pen_pos_up")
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
    with pen_settings_lock:
        pen_settings["pen_pos_down"] = down_pos
        pen_settings["pen_pos_up"] = up_pos
        save_pen_settings_unlocked()
        saved_pen = dict(pen_settings)

    footprint = pen_calibration.calibration_footprint(
        pen_up=up_pos,
        pen_down=down_pos,
        contact_step=contact_step,
        extra_deep=extra_deep,
    )
    start = current_software_position()
    try:
        actions = pen_calibration.build_calibration_actions(
            start,
            pen_up=up_pos,
            pen_down=down_pos,
            contact_step=contact_step,
            extra_deep=extra_deep,
            validate_bed_target=validate_bed_target,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    raise_rate = int(plot_defaults.get("pen_rate_raise", DEFAULT_PEN_RATE_RAISE))
    lower_rate = int(DEFAULT_PEN_RATE_LOWER)
    delay_up_ms = int(plot_defaults.get("pen_delay_up", DEFAULT_PEN_DELAY_UP))
    delay_down_ms = int(plot_defaults.get("pen_delay_down", DEFAULT_PEN_DELAY_DOWN))

    test_log_path = LOGS_DIR / "pen-calibration.log"
    end_position = None
    mark_manual_hardware_priority(60.0)
    try:
        with hardware_lock:
            with serial.Serial(PLOTTER_PORT, timeout=2) as port:
                require_enabled_high_resolution_motors(port)
                with test_log_path.open("a", encoding="utf-8", errors="replace") as log:
                    log.write(
                        f"\nPen calibration at {now():.3f} "
                        f"start=({start['x_mm']:.3f},{start['y_mm']:.3f}) "
                        f"up={up_pos} down={down_pos} "
                        f"contact={footprint['contact_heights']}\n"
                    )
                    log.flush()
                    live_h = current_pen_live_height()
                    for action in actions:
                        kind = action["type"]
                        if kind == "pen":
                            action_down_delay = delay_down_ms
                            if not action["raised"] and delay_down_ms < 50:
                                action_down_delay = 50
                            _run_pen_servo_on_port_locked(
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
                            set_pen_live_height(up_pos if action["raised"] else down_pos)
                            live_h = current_pen_live_height()
                        elif kind == "height":
                            h = float(action["height"])
                            hardware.run_pen_to_height_on_port(
                                port,
                                axicli_config=AXICLI_CONFIG,
                                height=h,
                                from_height=live_h,
                                rate_percent=raise_rate,
                                label=action.get("label"),
                                log=log,
                            )
                            set_pen_live_height(h)
                            live_h = h
                        elif kind == "move":
                            end_position = _move_to_bed_target_on_port_locked(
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
                    _run_pen_servo_on_port_locked(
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
        mark_manual_hardware_priority(2.0)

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
    require_localhost(request)
    check_token(x_plotter_token)

    with plot_settings_lock:
        if "speed_pendown" in payload:
            plot_settings["speed_pendown"] = validate_speed_setting(payload["speed_pendown"], "speed_pendown")
        if "speed_penup" in payload:
            plot_settings["speed_penup"] = validate_speed_setting(payload["speed_penup"], "speed_penup")
        if "pen_delay_down" in payload:
            plot_settings["pen_delay_down"] = validate_pen_delay_down(payload["pen_delay_down"])
        if "pen_delay_up" in payload:
            plot_settings["pen_delay_up"] = validate_pen_delay_up(payload["pen_delay_up"])
        if "pen_rate_raise" in payload:
            plot_settings["pen_rate_raise"] = validate_pen_rate_raise(payload["pen_rate_raise"])
        if "soft_out_mm" in payload:
            plot_settings["soft_out_mm"] = validate_soft_out_mm(payload["soft_out_mm"])
        if "auto_dip_enabled" in payload:
            plot_settings["auto_dip_enabled"] = resolve_auto_dip_flag(payload["auto_dip_enabled"])
        if "dip_interval_s" in payload:
            plot_settings["dip_interval_s"] = validate_dip_interval(payload["dip_interval_s"])
        if "break_long_strokes" in payload:
            plot_settings["break_long_strokes"] = resolve_auto_dip_flag(payload["break_long_strokes"])
        save_plot_settings_unlocked()
        return {"ok": True, "plot_settings": dict(plot_settings)}


def plotter_paper(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)
    return {"paper": current_paper_settings(), "paper_sizes": PAPER_SIZES_MM}


def plotter_paper_update(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)

    editable = {"enabled", "size", "orientation", "top_right"}
    unknown = set(payload) - editable - {"top_right_from_current"}
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown paper fields: {', '.join(sorted(unknown))}")

    with paper_settings_lock:
        candidate = current_paper_settings()
        if payload.get("top_right_from_current"):
            candidate["top_right"] = current_software_position()
        for key in editable:
            if key in payload:
                candidate[key] = payload[key]
        try:
            validated = validate_paper_settings(candidate)
        except (ValueError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            raise HTTPException(status_code=400, detail=detail) from exc
        paper_settings.clear()
        paper_settings.update(validated)
        save_paper_settings_unlocked()
        return {"ok": True, "paper": current_paper_settings(), "paper_sizes": PAPER_SIZES_MM}


def plotter_ink_well(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)
    return {"ink_well": current_ink_well_settings()}


def plotter_ink_well_update(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)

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

    with ink_well_settings_lock:
        candidate = current_ink_well_settings()
        if payload.get("centre_from_current"):
            candidate["centre"] = current_software_position()
            candidate["calibration_id"] = current_position_calibration_id()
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
            candidate.get(key) != ink_well_settings.get(key)
            for key in calibration_keys
        )
        if calibration_changed:
            candidate["test_passed"] = False
            candidate["tested_at"] = None
            candidate["installed"] = False

        try:
            validate_ink_well_settings(
                candidate,
                require_ready=bool(candidate.get("installed")),
            )
            if candidate.get("installed"):
                require_ink_well_current_calibration(candidate)
        except (ValueError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            raise HTTPException(status_code=400, detail=detail) from exc

        ink_well_settings.clear()
        ink_well_settings.update(candidate)
        save_ink_well_settings_unlocked()
        return {
            "ok": True,
            "ink_well": current_ink_well_settings(),
            "test_required": not bool(ink_well_settings.get("test_passed")),
        }


def plotter_ink_well_test(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()
    require_software_position()

    settings = current_ink_well_settings()
    try:
        validate_ink_well_settings(settings, require_ready=False)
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
        require_ink_well_current_calibration(settings)
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"{exc} Run the test again after re-setting the centre.",
        ) from exc

    test_job = {
        "id": "__ink_well_test__",
        "auto_dip_enabled": True,
        "ink_well": ink_well_plot_snapshot({**settings, "test_passed": True}),
    }
    test_log_path = LOGS_DIR / "ink-well-test.log"
    try:
        with test_log_path.open("a", encoding="utf-8", errors="replace") as log:
            log.write(f"\nInk well test at {now():.3f}\n")
            result = execute_dip_cycle(test_job, log)
    except HTTPException:
        with test_log_path.open("a", encoding="utf-8", errors="replace") as log:
            attempt_dip_clearance_raise(test_job, log)
        raise
    except Exception as exc:
        with test_log_path.open("a", encoding="utf-8", errors="replace") as log:
            attempt_dip_clearance_raise(test_job, log)
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        raise HTTPException(
            status_code=500,
            detail={"message": "Ink well test failed", "error": detail},
        ) from exc

    with ink_well_settings_lock:
        ink_well_settings["test_passed"] = False
        ink_well_settings["tested_at"] = now()
        ink_well_settings["installed"] = False
        save_ink_well_settings_unlocked()
        saved = current_ink_well_settings()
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
    require_localhost(request)
    check_token(x_plotter_token)

    with ink_well_settings_lock:
        candidate = current_ink_well_settings()
        if candidate.get("tested_at") is None:
            raise HTTPException(status_code=400, detail="Run the ink well test cycle before confirming it passed")
        candidate["test_passed"] = True
        candidate["installed"] = True
        try:
            validate_ink_well_settings(candidate, require_ready=True)
            require_ink_well_current_calibration(candidate)
        except (ValueError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            raise HTTPException(status_code=400, detail=detail) from exc
        ink_well_settings.clear()
        ink_well_settings.update(candidate)
        save_ink_well_settings_unlocked()
        saved = current_ink_well_settings()
    return {
        "ok": True,
        "message": "Ink well test confirmed and ink well check enabled.",
        "ink_well": saved,
    }


def plotter_motors(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)

    enabled = bool(payload.get("enabled"))
    preserved = None
    with hardware_lock:
        try:
            with serial.Serial(PLOTTER_PORT, timeout=1) as port:
                if enabled:
                    motor_1, motor_2 = read_motor_resolution(port)
                    if (motor_1, motor_2) == (1, 1):
                        return {
                            "ok": True,
                            "message": "Motors already enabled; position calibration preserved.",
                            "position_invalidated": False,
                        }
                    # EM clears step counters — re-anchor offset to the current bed point.
                    enable_result = enable_high_res_motors_preserving_bed_position(port)
                    response = enable_result["response"]
                    preserved = enable_result["preserved_bed_position"]
                else:
                    response = raw_command(port, "EM,0,0\r")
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

    invalidate_motor_resolution_cache()
    with hardware_state_lock:
        cached_hardware_state.pop("motor_enable_raw", None)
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
        with position_lock:
            invalidate_position_reference_unlocked("motors_disabled")
        result["position_invalidated"] = True
        result["message"] = "Motors disabled; recalibrate after re-enabling before moving."
    return result


def plotter_set_home(
    request: Request,
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()

    with position_lock:
        if position_calibration_enabled and not position_bed_calibrated:
            raise HTTPException(
                status_code=409,
                detail="Set Bed Top Left successfully before setting Home while Plot Bed Calibration is ON.",
            )

    with hardware_lock:
        with serial.Serial(PLOTTER_PORT, timeout=1) as port:
            require_enabled_high_resolution_motors(port)
            _axis_1, _axis_2, raw_current = read_step_position(port)
            with position_lock:
                calibration_enabled = position_calibration_enabled
            if calibration_enabled:
                current = current_position_estimate(raw_current)
                if current is None:
                    raise HTTPException(status_code=500, detail="Could not calculate current hardware position")
            else:
                current = {"x_mm": 0.0, "y_mm": 0.0}
            port.write(b"CS\r")
            response = port.readline().decode("ascii", errors="replace").strip()

    if not response.startswith("OK"):
        raise HTTPException(status_code=500, detail=f"Unexpected CS response: {response!r}")

    with position_lock:
        # CS makes the current physical point the controller origin. Preserve
        # its calibrated bed coordinate by making raw zero map to that point.
        position_offset["x_mm"] = current["x_mm"]
        position_offset["y_mm"] = current["y_mm"]
        set_current_position_unlocked(current["x_mm"], current["y_mm"])
        set_home_position_unlocked(current["x_mm"], current["y_mm"])
        mark_position_reference_unlocked(
            "home_set" if calibration_enabled else "local_home_set"
        )
        save_position_offset_unlocked()

    return {
        "ok": True,
        "message": (
            "Current calibrated position is now Home"
            if calibration_enabled
            else "Current physical position is now local Home (0, 0)"
        ),
        "response": response,
        "position_offset": dict(position_offset),
        "position_estimate": current,
        "home_position": current,
        "bed_calibrated": position_bed_calibrated,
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
    global position_bed_calibrated
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()

    top_left = {"x_mm": 0.0, "y_mm": BED_HEIGHT_MM}

    with hardware_lock:
        try:
            with serial.Serial(PLOTTER_PORT, timeout=2) as port:
                # EM,1,1 enables high-res and clears QS to 0 at the current point.
                response = raw_command(port, "EM,1,1\r")
                if not response.startswith("OK"):
                    raise HTTPException(status_code=500, detail=f"Could not enable motors: {response!r}")
                # CS keeps controller origin aligned with the cleared counters.
                port.write(b"CS\r")
                cs_response = port.readline().decode("ascii", errors="replace").strip()
                if not cs_response.startswith("OK"):
                    raise HTTPException(status_code=500, detail=f"Unexpected CS response: {cs_response!r}")
                _a1, _a2, raw_after = read_step_position(port)
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    invalidate_motor_resolution_cache()
    with motor_resolution_cache_lock:
        motor_resolution_cache["value"] = (1, 1)
        motor_resolution_cache["checked_at"] = time.monotonic()
    with hardware_state_lock:
        cached_hardware_state.pop("motor_enable_raw", None)

    global position_calibration_enabled
    with position_lock:
        # New calibration identity invalidates ink-well centre / paper anchors
        # tied to the previous frame.
        renew_position_calibration_unlocked()
        position_calibration_enabled = True
        position_offset["x_mm"] = top_left["x_mm"]
        position_offset["y_mm"] = top_left["y_mm"]
        position_bed_calibrated = True
        set_current_position_unlocked(top_left["x_mm"], top_left["y_mm"])
        set_home_position_unlocked(top_left["x_mm"], top_left["y_mm"])
        mark_position_reference_unlocked("bed_calibrated")
        save_position_offset_unlocked()
        offset = dict(position_offset)
        current = dict(position_current) if position_current is not None else dict(top_left)
        home = dict(home_position) if home_position is not None else dict(top_left)
        cal_id = position_calibration_id

    publish_step_position_to_cache(_a1, _a2, raw_after)

    return {
        "ok": True,
        "message": (
            f"Bed top-left calibrated at (0, {BED_HEIGHT_MM:g}) mm. "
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
    global position_bed_calibrated
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()

    if "x_mm" not in payload and "y_mm" not in payload:
        raise HTTPException(status_code=400, detail="Provide x_mm, y_mm, or both")

    reset_home = bool(payload.get("reset_home", False))

    with hardware_lock:
        try:
            with serial.Serial(PLOTTER_PORT, timeout=1) as port:
                motor_1, motor_2 = read_motor_resolution(port)
                if reset_home and (motor_1, motor_2) != (1, 1):
                    # Calibrate path issues CS next, which redefines origin; still
                    # avoid a bare EM that would desync offset if CS were skipped.
                    enable_result = enable_high_res_motors_preserving_bed_position(port)
                    enable_response = enable_result["response"]
                    if not enable_response.startswith("OK"):
                        raise HTTPException(status_code=500, detail=f"Could not enable motors: {enable_response!r}")
                _axis_1, _axis_2, raw_current = read_step_position(port)
                bed_current = raw_xy_to_bed_xy(raw_current)
                if bed_current is None:
                    raise HTTPException(status_code=500, detail="Could not transform current position")
                with position_lock:
                    current = current_position_estimate(raw_current) or {"x_mm": 0.0, "y_mm": 0.0}
                    next_x = float(payload["x_mm"]) if "x_mm" in payload else current["x_mm"]
                    next_y = float(payload["y_mm"]) if "y_mm" in payload else current["y_mm"]
                    next_x, next_y = validate_bed_target(next_x, next_y)
                calibration_response = None
                if reset_home:
                    port.write(b"CS\r")
                    calibration_response = port.readline().decode("ascii", errors="replace").strip()
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=f"Could not read current position: {exc}") from exc

    with position_lock:
        renew_position_calibration_unlocked()
        if reset_home:
            if not calibration_response or not calibration_response.startswith("OK"):
                raise HTTPException(status_code=500, detail=f"Unexpected CS response: {calibration_response!r}")
            position_offset["x_mm"] = next_x
            position_offset["y_mm"] = next_y
            set_home_position_unlocked(next_x, next_y)
        else:
            if "x_mm" in payload:
                position_offset["x_mm"] = next_x - bed_current["x_mm"]
            if "y_mm" in payload:
                position_offset["y_mm"] = next_y - bed_current["y_mm"]
        position_bed_calibrated = True
        set_current_position_unlocked(next_x, next_y)
        mark_position_reference_unlocked("bed_calibrated")
        save_position_offset_unlocked()
        offset = dict(position_offset)
        current = dict(position_current)

    return {
        "ok": True,
        "raw_position": raw_current,
        "bed_position_unoffset": bed_current,
        "position_offset": offset,
        "position_estimate": current,
        "home_position": dict(home_position) if home_position is not None else None,
        "home_reset": reset_home,
        "position_source": "software",
        "bed_calibrated": position_bed_calibrated,
    }


def plotter_position_calibration_toggle(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)
    enabled = bool(payload.get("enabled"))
    acknowledged = bool(payload.get("acknowledge_unsafe"))
    if not enabled and not acknowledged:
        raise HTTPException(
            status_code=400,
            detail="Disabling plot-bed calibration may make absolute moves unsafe; acknowledge_unsafe is required.",
        )
    global position_calibration_enabled
    with position_lock:
        position_calibration_enabled = enabled
        mark_position_reference_unlocked(
            "calibration_enabled" if enabled else "calibration_disabled"
        )
        save_position_offset_unlocked()
        return {
            "ok": True,
            "calibration_enabled": position_calibration_enabled,
            "bed_calibrated": position_bed_calibrated,
            "position_calibration_id": position_calibration_id,
            "position_estimate": dict(position_current) if position_current is not None else None,
            "home_position": dict(home_position) if home_position is not None else None,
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
    require_localhost(request)
    check_token(x_plotter_token)

    return checked_return_home()


def plotter_move(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()
    require_software_position()

    x_value = payload.get("x_mm")
    y_value = payload.get("y_mm")
    if x_value is None and y_value is None:
        raise HTTPException(status_code=400, detail="Provide x_mm, y_mm, or both")

    absolute = bool(payload.get("absolute", False))
    x_delta = float(x_value) if x_value is not None else 0.0
    y_delta = float(y_value) if y_value is not None else 0.0

    current = current_software_position()
    target_x = float(x_value) if absolute and x_value is not None else current["x_mm"] + x_delta
    target_y = float(y_value) if absolute and y_value is not None else current["y_mm"] + y_delta
    target_x, target_y = validate_bed_target(target_x, target_y)
    check_motion_keepout(current, target_x, target_y)

    results = []
    with hardware_lock:
        with serial.Serial(PLOTTER_PORT, timeout=1) as port:
            require_enabled_high_resolution_motors(port)
            if absolute:
                steps, _ = serial_query(port, "QS\r")
                try:
                    axis_1_text, axis_2_text = steps.split(",", 1)
                    raw_current = steps_to_xy_mm(int(axis_1_text), int(axis_2_text))
                    current = current_position_estimate(raw_current)
                    if current is None:
                        raise ValueError("No current position available")
                except ValueError as exc:
                    raise HTTPException(status_code=500, detail=f"Could not parse current position: {steps!r}") from exc

                x_delta = (float(x_value) - current["x_mm"]) if x_value is not None else 0.0
                y_delta = (float(y_value) - current["y_mm"]) if y_value is not None else 0.0

        raw_delta = bed_delta_to_raw_delta(x_delta, y_delta)

        for manual_cmd, delta in (("walk_mmx", raw_delta["x_mm"]), ("walk_mmy", raw_delta["y_mm"])):
            if abs(delta) < 0.001:
                continue
            cmd = axicli_cmd() + [
                "--mode",
                "manual",
                "--manual_cmd",
                manual_cmd,
                "--dist",
                f"{delta:.4f}",
                "--port",
                PLOTTER_PORT,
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

        with position_lock:
            current = current_position_estimate(None) or {"x_mm": 0.0, "y_mm": 0.0}
            set_current_position_unlocked(current["x_mm"] + x_delta, current["y_mm"] + y_delta)
            save_position_offset_unlocked()
            current = dict(position_current)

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
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()

    x_mm = float(payload.get("x_mm", 0.0) or 0.0)
    y_mm = float(payload.get("y_mm", 0.0) or 0.0)
    speed_mm_s = float(payload.get("speed_mm_s", 25.0) or 25.0)

    if abs(x_mm) < 0.001 and abs(y_mm) < 0.001:
        raise HTTPException(status_code=400, detail="Jog distance is zero")
    if speed_mm_s <= 0:
        raise HTTPException(status_code=400, detail="speed_mm_s must be positive")
    if speed_mm_s > SAFE_MANUAL_MAX_XY_SPEED_MM_S:
        raise HTTPException(
            status_code=400,
            detail=f"speed_mm_s must be <= {SAFE_MANUAL_MAX_XY_SPEED_MM_S:g}",
        )
    if max(abs(x_mm), abs(y_mm)) > 50:
        raise HTTPException(status_code=400, detail="Jog distance must be <= 50 mm per command")

    distance = (x_mm * x_mm + y_mm * y_mm) ** 0.5
    # Priority window: two segments if diagonal.
    mark_manual_hardware_priority(max(2.0, distance / max(speed_mm_s, 1e-6) * 2) + MANUAL_HARDWARE_PRIORITY_GRACE_S)

    with hardware_lock:
        try:
            with serial.Serial(PLOTTER_PORT, timeout=2) as port:
                require_cached_high_resolution_motors(port)
                _axis_1_before, _axis_2_before, raw_before = read_step_position(port)
                current = current_position_estimate(raw_before)
                if current is None:
                    raise HTTPException(status_code=500, detail="Could not calculate current hardware position")
                target_x = current["x_mm"] + x_mm
                target_y = current["y_mm"] + y_mm
                with position_lock:
                    calibration_enabled = position_calibration_enabled
                    bed_calibrated = position_bed_calibrated
                if calibration_enabled and bed_calibrated:
                    target_x, target_y = validate_bed_target(target_x, target_y)
                    # Recompute deltas after clamp so we don't SM past the bed.
                    x_mm = target_x - current["x_mm"]
                    y_mm = target_y - current["y_mm"]
                    check_motion_keepout(current, target_x, target_y)
                elif not (math.isfinite(target_x) and math.isfinite(target_y)):
                    raise HTTPException(status_code=400, detail="Jog target must be finite")
                raw_after = _sm_bed_delta_on_port(port, x_mm, y_mm, speed_mm_s=speed_mm_s)
                axis_1_after, axis_2_after, raw_after = read_step_position(port)
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    with position_lock:
        actual = current_position_estimate(raw_after) or {"x_mm": target_x, "y_mm": target_y}
        set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
        save_position_offset_unlocked()
        current = dict(position_current)
    publish_step_position_to_cache(axis_1_after, axis_2_after, raw_after)

    return {
        "ok": True,
        "x_mm": x_mm,
        "y_mm": y_mm,
        "target": {"x_mm": target_x, "y_mm": target_y},
        "raw_delta_mm": bed_delta_to_raw_delta(x_mm, y_mm),
        "position_estimate": current,
        "motion": "direct_sm",
    }


def plotter_move_to(
    request: Request,
    payload: dict = Body(...),
    x_plotter_token: Optional[str] = Header(default=None),
):
    require_localhost(request)
    check_token(x_plotter_token)
    require_hardware_idle()
    require_position_calibration_enabled("Absolute movement")
    require_software_position()

    if "x_mm" not in payload or "y_mm" not in payload:
        raise HTTPException(status_code=400, detail="Provide both x_mm and y_mm")
    target_x, target_y = validate_bed_target(payload["x_mm"], payload["y_mm"])
    current_pos = current_software_position()
    check_motion_keepout(current_pos, target_x, target_y)
    speed_mm_s = float(payload.get("speed_mm_s", 60.0) or 60.0)
    client_x = payload.get("client_x_mm")
    client_y = payload.get("client_y_mm")

    if speed_mm_s <= 0:
        raise HTTPException(status_code=400, detail="speed_mm_s must be positive")
    if speed_mm_s > SAFE_MANUAL_MAX_XY_SPEED_MM_S:
        raise HTTPException(
            status_code=400,
            detail=f"speed_mm_s must be <= {SAFE_MANUAL_MAX_XY_SPEED_MM_S:g}",
        )

    mark_manual_hardware_priority(2.0 + MANUAL_HARDWARE_PRIORITY_GRACE_S)
    client_position_error_mm = None
    frame_snapped = False

    with hardware_lock:
        try:
            with serial.Serial(PLOTTER_PORT, timeout=2) as port:
                require_enabled_high_resolution_motors(port)
                _axis_1_now, _axis_2_now, raw_current = read_step_position(port)
                with position_lock:
                    before = apply_position_offset(raw_current)
                    current = snap_position_estimate_into_bed_unlocked(raw_current)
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
                mark_manual_hardware_priority(
                    max(2.0, distance / max(speed_mm_s, 1e-6) * 2) + MANUAL_HARDWARE_PRIORITY_GRACE_S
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
                raw_after = _sm_bed_delta_on_port(port, delta_x, delta_y, speed_mm_s=speed_mm_s)
                axis_1_after, axis_2_after, raw_after = read_step_position(port)
        except serial.SerialException as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=f"Could not read current position: {exc}") from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    with position_lock:
        actual = current_position_estimate(raw_after)
        if actual is None:
            raise HTTPException(status_code=500, detail="Could not calculate position after movement")
        set_current_position_unlocked(actual["x_mm"], actual["y_mm"])
        save_position_offset_unlocked()
        end = dict(position_current)
    publish_step_position_to_cache(axis_1_after, axis_2_after, raw_after)

    return {
        "ok": True,
        "target": {"x_mm": target_x, "y_mm": target_y},
        "start": current,
        "end": end,
        "delta": {"x_mm": delta_x, "y_mm": delta_y},
        "raw_delta_mm": bed_delta_to_raw_delta(delta_x, delta_y),
        "motion": "direct_sm",
        "client_position_error_mm": client_position_error_mm,
        "bed_frame_snapped": frame_snapped,
    }


def operator_next(request: Request):
    require_localhost(request)

    with operator_lock:
        return dict(operator_prompt)


def operator_continue(request: Request, payload: dict = Body(default={})):
    require_localhost(request)

    with operator_lock:
        if not operator_prompt["active"]:
            return {"ok": True, "message": "No operator prompt is active."}
        prompt = dict(operator_prompt)

    if prompt.get("action") == "start":
        plot_defaults = current_plot_settings()
        if "auto_dip_enabled" in payload or "enabled" in payload:
            auto_dip_enabled = resolve_auto_dip_flag(payload.get("auto_dip_enabled", payload.get("enabled")))
        else:
            well_settings = current_ink_well_settings()
            auto_dip_enabled = bool(plot_defaults.get("auto_dip_enabled")) and bool(well_settings.get("installed"))
        dip_interval_s = payload.get("dip_interval_s")
        if auto_dip_enabled and dip_interval_s is None:
            dip_interval_s = plot_defaults.get("dip_interval_s")
        break_long_strokes = payload.get("break_long_strokes")
        if break_long_strokes is None:
            break_long_strokes = plot_defaults.get("break_long_strokes", False)
        else:
            break_long_strokes = resolve_auto_dip_flag(break_long_strokes)

        with jobs_lock:
            job = jobs.get(prompt.get("job_id"))
            if job is None:
                raise HTTPException(status_code=404, detail="Job not found")
            configure_job_auto_dip(
                job,
                enabled=auto_dip_enabled,
                dip_interval_s=dip_interval_s,
                break_long_strokes=bool(break_long_strokes) if auto_dip_enabled else False,
            )
            save_job_unlocked(job["id"])

    operator_event.set()

    return {"ok": True, "message": "Continuing.", "operator_prompt": prompt}


try:
    from server.routes_core import router as core_router
    from server.routes_jobs import router as jobs_router
    from server.routes_operator import router as operator_router
    from server.routes_plot import router as plot_router
    from server.routes_plotter import router as plotter_router
except ImportError:
    from routes_core import router as core_router
    from routes_jobs import router as jobs_router
    from routes_operator import router as operator_router
    from routes_plot import router as plot_router
    from routes_plotter import router as plotter_router

app.include_router(core_router)
app.include_router(plot_router)
app.include_router(jobs_router)
app.include_router(plotter_router)
app.include_router(operator_router)
