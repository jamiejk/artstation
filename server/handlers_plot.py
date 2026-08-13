"""Route handler for SVG layer upload."""

from __future__ import annotations

import shutil
import uuid
from fastapi import UploadFile, File, Form, Header, HTTPException
from typing import Optional, List

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import svg_utils
    from server import pen_profiles
except ImportError:
    import svg_utils
    import pen_profiles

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
    srv.check_token(x_plotter_token)
    try:
        rotation_degrees = svg_utils.validate_rotation_degrees(rotation_degrees)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    pen_defaults = srv.current_pen_settings()
    plot_defaults = srv.current_plot_settings()
    well_settings = srv.current_ink_well_settings()
    auto_dip_values = (auto_dip, auto_dip_enabled, ink_dip, ink_dipping, automatic_ink_dipping, autoDip)
    auto_dip = (
        srv.resolve_auto_dip_flag(*auto_dip_values)
        if srv.auto_dip_flag_was_provided(*auto_dip_values)
        else bool(plot_defaults.get("auto_dip_enabled")) and bool(well_settings.get("installed"))
    )
    if dip_interval_s is None and auto_dip:
        dip_interval_s = plot_defaults.get("dip_interval_s")
    if speed_pendown is None:
        speed_pendown = plot_defaults["speed_pendown"]
    if speed_penup is None:
        speed_penup = plot_defaults["speed_penup"]
    speed_pendown = srv.validate_speed_setting(speed_pendown, "speed_pendown")
    speed_penup = srv.validate_speed_setting(speed_penup, "speed_penup")
    if pen_delay_down is None:
        pen_delay_down = plot_defaults["pen_delay_down"]
    pen_delay_down = srv.validate_pen_delay_down(pen_delay_down)
    if pen_delay_up is None:
        pen_delay_up = plot_defaults["pen_delay_up"]
    pen_delay_up = srv.validate_pen_delay_up(pen_delay_up)
    if pen_rate_raise is None:
        pen_rate_raise = plot_defaults["pen_rate_raise"]
    pen_rate_raise = srv.validate_pen_rate_raise(pen_rate_raise)
    # Direct internal/test callers do not pass FastAPI's Form sentinel.
    if soft_out_mm is None or not isinstance(soft_out_mm, (int, float, str)):
        soft_out_mm = plot_defaults["soft_out_mm"]
    soft_out_mm = srv.validate_soft_out_mm(soft_out_mm)
    if pen_pos_down is None:
        pen_pos_down = pen_defaults["pen_pos_down"]
    if pen_pos_up is None:
        pen_pos_up = pen_defaults["pen_pos_up"]
    pen_pos_down = srv.validate_pen_position(pen_pos_down, "pen_pos_down")
    pen_pos_up = srv.validate_pen_position(pen_pos_up, "pen_pos_up")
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
        break_long_strokes = srv.resolve_auto_dip_flag(break_long_strokes)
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
        dip_interval_s = srv.validate_dip_interval(dip_interval_s)
    if well_settings.get("installed"):
        try:
            well_snapshot = srv.ink_well_plot_snapshot(well_settings)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            upload_home = srv.current_home_position()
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
    this_job_dir = srv.job_dir(job_id)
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
            srv._build_layer_record(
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

    log_path = srv.LOGS_DIR / f"{job_id}.log"

    job = srv._build_job_record(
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
        "dip_estimates": srv.layer_dip_estimates(layers),
        "status_url": f"/jobs/{job_id}",
    }

    with srv.jobs_lock:
        srv.jobs[job_id] = job
        srv.save_job_unlocked(job_id)

    srv.job_queue.put(job_id)

    return response_payload

