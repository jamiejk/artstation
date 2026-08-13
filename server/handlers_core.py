"""Route handlers for health and the control page/config."""

from __future__ import annotations

from fastapi.responses import FileResponse
from fastapi import Request
from typing import Optional

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import pen_profiles
except ImportError:
    import pen_profiles

def health(x_plotter_token: Optional[str] = srv.Header(default=None)):
    srv.check_token(x_plotter_token)

    return {
        "ok": True,
        "name": srv.APP_NAME,
        "version": srv.APP_VERSION,
        "plotter_port": srv.PLOTTER_PORT,
        "axicli": srv.AXICLI,
        "axicli_config": str(srv.AXICLI_CONFIG) if srv.AXICLI_CONFIG.exists() else None,
        "queue_size": srv.job_queue.qsize(),
        "token_required": bool(srv.PLOTTER_TOKEN),
        "motion_spec": srv.motion_spec(),
    }


def control_page():
    return FileResponse(srv.STATIC_DIR / "control.html")


def control_config(request: Request):
    srv.require_localhost(request)
    pen_defaults = srv.current_pen_settings()
    plot_defaults = srv.current_plot_settings()
    well_defaults = srv.current_ink_well_settings()
    paper_defaults = srv.current_paper_settings()
    forwarded_proto = request.headers.get("x-forwarded-proto")
    scheme = forwarded_proto or request.url.scheme
    http_host = request.headers.get("host") or f"{request.url.hostname}:{request.url.port}"
    return {
        "token": srv.PLOTTER_TOKEN,
        "server": "local",
        "http_scheme": scheme,
        "http_host": http_host,
        "http_origin": f"{scheme}://{http_host}",
        "plotter_port": srv.PLOTTER_PORT,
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
        "paper_sizes": srv.PAPER_SIZES_MM,
        "motion_spec": srv.motion_spec(),
        "axicli_config": str(srv.AXICLI_CONFIG) if srv.AXICLI_CONFIG.exists() else None,
    }

