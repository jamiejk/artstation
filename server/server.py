"""PEN CONTROL application entry point: runtime state, app construction, and module re-exports.

All logic lives in the service and handler modules; this module owns the single source of truth for mutable runtime state and wires everything into the FastAPI application.
"""

if __name__ == "__main__":
    # Support `python -m server.server` / `python server/server.py`:
    # runpy does not pre-import the module (only the package), so executing
    # this file directly as __main__ would re-enter the documented
    # service-module import cycle. Import under the real name first, then run.
    import sys as _sys

    from pathlib import Path as _Path

    _sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
    from server.server import main

    main()
    raise SystemExit(0)

from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException, Request, Body

from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from pathlib import Path

from typing import Optional, List

from types import SimpleNamespace

import os

import sys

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
    from server import platform_support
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
    import platform_support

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

REPO_ROOT = Path(__file__).resolve().parent.parent

# .env fills gaps; real environment variables always win.  The deployed
# layout keeps .env at ~/plotter/.env (== repo root), dev clones at the repo
# root, so both are consulted.
platform_support.load_env_file(BASE_DIR / ".env")

platform_support.load_env_file(REPO_ROOT / ".env")

# First run with no configured token: generate a random one and persist it.
platform_support.ensure_token([REPO_ROOT / ".env", BASE_DIR / ".env"])

VERSION_PATH = (
    BASE_DIR / "VERSION"
    if (BASE_DIR / "VERSION").exists()
    else REPO_ROOT / "VERSION"
)

JOBS_DIR = BASE_DIR / "jobs"

LOGS_DIR = BASE_DIR / "logs"

STATIC_DIR = platform_support.resolve_static_dir(BASE_DIR, REPO_ROOT)

POSITION_PATH = BASE_DIR / "plotter_position.json"

PEN_SETTINGS_PATH = BASE_DIR / "plotter_pen_settings.json"

PLOT_SETTINGS_PATH = BASE_DIR / "plotter_plot_settings.json"

INK_WELL_SETTINGS_PATH = BASE_DIR / "plotter_ink_well_settings.json"

PAPER_SETTINGS_PATH = BASE_DIR / "plotter_paper_settings.json"

AXICLI = platform_support.resolve_axicli(BASE_DIR, REPO_ROOT)

AXICLI_SOFT_OUT = platform_support.resolve_axicli_soft_out(BASE_DIR, REPO_ROOT)

PLOTTER_PORT = platform_support.resolve_plotter_port(
    "/dev/ttyACM0" if sys.platform.startswith("linux") else ""
)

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

PRE_START_JOB_STATUSES = {"queued", "queued_for_operator", "waiting_for_operator"}

DIP_INTERVAL_EDITABLE_STATUSES = PRE_START_JOB_STATUSES | {"paused", "dip_failed"}

# ---- module re-exports ---------------------------------------------------
# The service and handler modules own the implementation; this module keeps the
# flat, patchable namespace that the tests and routers rely on.
try:
    from server import (
        settings_service as _settings_service,
        position_service as _position_service,
        job_service as _job_service,
        hardware_service as _hardware_service,
        motion_service as _motion_service,
        execution_service as _execution_service,
        operator_service as _operator_service,
        handlers_core as _handlers_core,
        handlers_jobs as _handlers_jobs,
        handlers_plot as _handlers_plot,
        handlers_plotter_state as _handlers_plotter_state,
        handlers_plotter_pen as _handlers_plotter_pen,
        handlers_plotter_inkwell as _handlers_plotter_inkwell,
        handlers_operator as _handlers_operator,
    )
except ImportError:
    import settings_service as _settings_service
    import position_service as _position_service
    import job_service as _job_service
    import hardware_service as _hardware_service
    import motion_service as _motion_service
    import execution_service as _execution_service
    import operator_service as _operator_service
    import handlers_core as _handlers_core
    import handlers_jobs as _handlers_jobs
    import handlers_plot as _handlers_plot
    import handlers_plotter_state as _handlers_plotter_state
    import handlers_plotter_pen as _handlers_plotter_pen
    import handlers_plotter_inkwell as _handlers_plotter_inkwell
    import handlers_operator as _handlers_operator

load_pen_settings = _settings_service.load_pen_settings
save_pen_settings_unlocked = _settings_service.save_pen_settings_unlocked
current_pen_settings = _settings_service.current_pen_settings
apply_pen_settings_to_job = _settings_service.apply_pen_settings_to_job
load_plot_settings = _settings_service.load_plot_settings
save_plot_settings_unlocked = _settings_service.save_plot_settings_unlocked
current_plot_settings = _settings_service.current_plot_settings
apply_plot_settings_to_job = _settings_service.apply_plot_settings_to_job
paper_dimensions = _settings_service.paper_dimensions
validate_paper_settings = _settings_service.validate_paper_settings
load_paper_settings = _settings_service.load_paper_settings
save_paper_settings_unlocked = _settings_service.save_paper_settings_unlocked
current_paper_settings = _settings_service.current_paper_settings
load_ink_well_settings = _settings_service.load_ink_well_settings
save_ink_well_settings_unlocked = _settings_service.save_ink_well_settings_unlocked
current_ink_well_settings = _settings_service.current_ink_well_settings
validate_ink_well_settings = _settings_service.validate_ink_well_settings
require_ink_well_current_calibration = _settings_service.require_ink_well_current_calibration
ink_well_plot_snapshot = _settings_service.ink_well_plot_snapshot
validate_speed_setting = _settings_service.validate_speed_setting
validate_pen_position = _settings_service.validate_pen_position
validate_pen_delay_down = _settings_service.validate_pen_delay_down
validate_pen_delay_up = _settings_service.validate_pen_delay_up
validate_pen_rate_raise = _settings_service.validate_pen_rate_raise
validate_soft_out_mm = _settings_service.validate_soft_out_mm
axicli_for_job = _settings_service.axicli_for_job
validate_dip_interval = _settings_service.validate_dip_interval
resolve_auto_dip_flag = _settings_service.resolve_auto_dip_flag
auto_dip_flag_was_provided = _settings_service.auto_dip_flag_was_provided

load_position_offset = _position_service.load_position_offset
save_position_offset_unlocked = _position_service.save_position_offset_unlocked
renew_position_calibration_unlocked = _position_service.renew_position_calibration_unlocked
mark_position_reference_unlocked = _position_service.mark_position_reference_unlocked
current_position_calibration_id = _position_service.current_position_calibration_id
raw_xy_to_bed_xy = _position_service.raw_xy_to_bed_xy
bed_delta_to_raw_delta = _position_service.bed_delta_to_raw_delta
apply_position_offset = _position_service.apply_position_offset
current_position_estimate = _position_service.current_position_estimate
set_current_position_unlocked = _position_service.set_current_position_unlocked
snap_position_estimate_into_bed_unlocked = _position_service.snap_position_estimate_into_bed_unlocked
set_home_position_unlocked = _position_service.set_home_position_unlocked
current_home_position = _position_service.current_home_position
invalidate_position_reference_unlocked = _position_service.invalidate_position_reference_unlocked
require_software_position = _position_service.require_software_position
require_position_calibration_enabled = _position_service.require_position_calibration_enabled
validate_bed_target = _position_service.validate_bed_target
check_motion_keepout = _position_service.check_motion_keepout
current_software_position = _position_service.current_software_position

cancel_job_record = _job_service.cancel_job_record
delete_job_record_unlocked = _job_service.delete_job_record_unlocked
job_dir = _job_service.job_dir
job_meta_path = _job_service.job_meta_path
save_job_unlocked = _job_service.save_job_unlocked
load_jobs = _job_service.load_jobs
update_job = _job_service.update_job
log_tail = _job_service.log_tail
job_timing_summary = _job_service.job_timing_summary
active_running_job_unlocked = _job_service.active_running_job_unlocked
job_plot_footprint = _job_service.job_plot_footprint
_job_layer_for_index = _job_service._job_layer_for_index
_job_layer_input_path = _job_service._job_layer_input_path
job_plot_preview = _job_service.job_plot_preview
job_plot_origin_for_paper = _job_service.job_plot_origin_for_paper
apply_paper_alignment_to_job = _job_service.apply_paper_alignment_to_job
job_plot_start_position = _job_service.job_plot_start_position
layer_dip_estimates = _job_service.layer_dip_estimates
job_auto_dip_schedule_summary = _job_service.job_auto_dip_schedule_summary
plot_origin_for_layer_metrics = _job_service.plot_origin_for_layer_metrics
_build_layer_record = _job_service._build_layer_record
_build_job_record = _job_service._build_job_record

require_hardware_idle = _hardware_service.require_hardware_idle
set_active_process = _hardware_service.set_active_process
reconcile_position_after_axicli = _hardware_service.reconcile_position_after_axicli
run_axicli_command = _hardware_service.run_axicli_command
axicli_cmd = _hardware_service.axicli_cmd
serial_query = _hardware_service.serial_query
steps_to_xy_mm = _hardware_service.steps_to_xy_mm
xy_mm_to_steps = _hardware_service.xy_mm_to_steps
raw_command = _hardware_service.raw_command
read_motor_resolution = _hardware_service.read_motor_resolution
require_enabled_high_resolution_motors = _hardware_service.require_enabled_high_resolution_motors
enable_high_res_motors_preserving_bed_position = _hardware_service.enable_high_res_motors_preserving_bed_position
ensure_enabled_high_resolution_motors_for_job = _hardware_service.ensure_enabled_high_resolution_motors_for_job
require_cached_high_resolution_motors = _hardware_service.require_cached_high_resolution_motors
invalidate_motor_resolution_cache = _hardware_service.invalidate_motor_resolution_cache
wait_for_motion_idle = _hardware_service.wait_for_motion_idle
read_step_position = _hardware_service.read_step_position
ebb_command = _hardware_service.ebb_command
current_axidraw_servo_config = _hardware_service.current_axidraw_servo_config
servo_pwm_for_pen_position = _hardware_service.servo_pwm_for_pen_position
servo_rate_value = _hardware_service.servo_rate_value
servo_travel_delay_ms = _hardware_service.servo_travel_delay_ms
_run_pen_servo_on_port_locked = _hardware_service._run_pen_servo_on_port_locked
_run_dip_servo_on_port_locked = _hardware_service._run_dip_servo_on_port_locked
_run_dip_servo_locked = _hardware_service._run_dip_servo_locked
mark_manual_hardware_priority = _hardware_service.mark_manual_hardware_priority
manual_hardware_priority_active = _hardware_service.manual_hardware_priority_active
set_pen_live_height = _hardware_service.set_pen_live_height
current_pen_live_height = _hardware_service.current_pen_live_height
reconcile_software_position_from_raw = _hardware_service.reconcile_software_position_from_raw
overlay_live_hardware_fields = _hardware_service.overlay_live_hardware_fields
cached_hardware_snapshot = _hardware_service.cached_hardware_snapshot
update_cached_hardware_state = _hardware_service.update_cached_hardware_state
publish_step_position_to_cache = _hardware_service.publish_step_position_to_cache
motor_enabled_from_raw_pins = _hardware_service.motor_enabled_from_raw_pins
invalidate_position_if_motors_disabled = _hardware_service.invalidate_position_if_motors_disabled
read_hardware_state_from_device = _hardware_service.read_hardware_state_from_device
poll_hardware_state_once = _hardware_service.poll_hardware_state_once
hardware_telemetry_worker = _hardware_service.hardware_telemetry_worker
read_hardware_state = _hardware_service.read_hardware_state

run_axicli_pen_manual = _motion_service.run_axicli_pen_manual
run_pen_manual_direct_first = _motion_service.run_pen_manual_direct_first
run_control_command = _motion_service.run_control_command
run_manual_command = _motion_service.run_manual_command
manual_command_cmd = _motion_service.manual_command_cmd
try_return_home_after_abandoned_plot = _motion_service.try_return_home_after_abandoned_plot
checked_return_home = _motion_service.checked_return_home
_move_to_bed_target_on_port_locked = _motion_service._move_to_bed_target_on_port_locked
_move_to_bed_target_locked = _motion_service._move_to_bed_target_locked
current_hardware_bed_position_locked = _motion_service.current_hardware_bed_position_locked
align_job_to_plot_origin = _motion_service.align_job_to_plot_origin
_sm_bed_delta_on_port = _motion_service._sm_bed_delta_on_port
_run_bed_delta_locked = _motion_service._run_bed_delta_locked
_run_dip_circles_on_port_locked = _motion_service._run_dip_circles_on_port_locked
_run_dip_circles_locked = _motion_service._run_dip_circles_locked
execute_dip_cycle = _motion_service.execute_dip_cycle
attempt_dip_clearance_raise = _motion_service.attempt_dip_clearance_raise
attempt_pause_clearance_raise = _motion_service.attempt_pause_clearance_raise
return_from_failed_dip_without_loading_ink = _motion_service.return_from_failed_dip_without_loading_ink
return_home = _motion_service.return_home

generate_plot_digest = _execution_service.generate_plot_digest
analyse_layer_for_ink_well = _execution_service.analyse_layer_for_ink_well
prepare_auto_dip_layer = _execution_service.prepare_auto_dip_layer
reprepare_auto_dip_layer_schedule = _execution_service.reprepare_auto_dip_layer_schedule
configure_job_auto_dip = _execution_service.configure_job_auto_dip
run_layer = _execution_service.run_layer
resume_progress_output_path = _execution_service.resume_progress_output_path
finalize_resume_progress = _execution_service.finalize_resume_progress
resume_layer = _execution_service.resume_layer
prime_pen_down_after_manual_dip = _execution_service.prime_pen_down_after_manual_dip
run_layer_with_auto_dips = _execution_service.run_layer_with_auto_dips
job_runner_context = _execution_service.job_runner_context
finalize_paused_job = _execution_service.finalize_paused_job
continue_job_after_layer = _execution_service.continue_job_after_layer
resume_paused_job = _execution_service.resume_paused_job
recover_dip_failed_job = _execution_service.recover_dip_failed_job
worker = _execution_service.worker

bleep = _operator_service.bleep
announce_on_linux_box = _operator_service.announce_on_linux_box
wait_for_operator = _operator_service.wait_for_operator

health = _handlers_core.health
control_page = _handlers_core.control_page
control_config = _handlers_core.control_config

list_jobs = _handlers_jobs.list_jobs
get_job = _handlers_jobs.get_job
job_layer_preview = _handlers_jobs.job_layer_preview
cancel_job = _handlers_jobs.cancel_job
get_job_log = _handlers_jobs.get_job_log
pause_job = _handlers_jobs.pause_job
resume_job = _handlers_jobs.resume_job
recover_dip_job = _handlers_jobs.recover_dip_job
dip_paused_job_now = _handlers_jobs.dip_paused_job_now
update_job_dip_interval = _handlers_jobs.update_job_dip_interval
update_job_auto_dip = _handlers_jobs.update_job_auto_dip
clear_jobs = _handlers_jobs.clear_jobs
delete_job = _handlers_jobs.delete_job
rerun_job = _handlers_jobs.rerun_job

plot_layers = _handlers_plot.plot_layers

plotter_state = _handlers_plotter_state.plotter_state
plotter_motors = _handlers_plotter_state.plotter_motors
plotter_set_home = _handlers_plotter_state.plotter_set_home
plotter_calibrate_top_left = _handlers_plotter_state.plotter_calibrate_top_left
plotter_set_position = _handlers_plotter_state.plotter_set_position
plotter_position_calibration_toggle = _handlers_plotter_state.plotter_position_calibration_toggle
plotter_return_home = _handlers_plotter_state.plotter_return_home
plotter_move = _handlers_plotter_state.plotter_move
plotter_jog = _handlers_plotter_state.plotter_jog
plotter_move_to = _handlers_plotter_state.plotter_move_to

plotter_pen = _handlers_plotter_pen.plotter_pen
plotter_pen_jog = _handlers_plotter_pen.plotter_pen_jog
plotter_pen_settings = _handlers_plotter_pen.plotter_pen_settings
plotter_pen_go_height = _handlers_plotter_pen.plotter_pen_go_height
plotter_pen_setup_commit = _handlers_plotter_pen.plotter_pen_setup_commit
plotter_pen_setup_evaluate = _handlers_plotter_pen.plotter_pen_setup_evaluate
plotter_pen_calibrate = _handlers_plotter_pen.plotter_pen_calibrate
plotter_plot_settings = _handlers_plotter_pen.plotter_plot_settings
plotter_paper = _handlers_plotter_pen.plotter_paper
plotter_paper_update = _handlers_plotter_pen.plotter_paper_update

plotter_ink_well = _handlers_plotter_inkwell.plotter_ink_well
plotter_ink_well_update = _handlers_plotter_inkwell.plotter_ink_well_update
plotter_ink_well_test = _handlers_plotter_inkwell.plotter_ink_well_test
plotter_ink_well_confirm_test = _handlers_plotter_inkwell.plotter_ink_well_confirm_test

operator_next = _handlers_operator.operator_next
operator_continue = _handlers_operator.operator_continue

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

STATIC_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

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


def main() -> None:
    """Start the server (``pencontrol`` console script / ``python -m server``)."""
    import uvicorn

    host = os.environ.get("PLOTTER_HTTP_HOST", "0.0.0.0")
    port = int(os.environ.get("PLOTTER_HTTP_PORT", "8765"))
    uvicorn.run(app, host=host, port=port)
