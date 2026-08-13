"""Route handlers for job management endpoints."""

from __future__ import annotations

import shutil
import uuid
import signal
from pathlib import Path
from fastapi.responses import FileResponse
from fastapi import Body, Header, HTTPException, Request
from typing import Optional

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import svg_utils
except ImportError:
    import svg_utils

def list_jobs(
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.check_token(x_plotter_token)

    with srv.jobs_lock:
        summaries = []

        for job_id, job in srv.jobs.items():
            status = job.get("status")
            plot_segment_started_at = job.get("plot_segment_started_at")
            plot_segment_elapsed_s = None
            if plot_segment_started_at is not None:
                plot_segment_elapsed_s = max(0.0, srv.now() - float(plot_segment_started_at))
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
                    "pen_delay_down": job.get("pen_delay_down", srv.DEFAULT_PEN_DELAY_DOWN),
                    "pen_delay_up": job.get("pen_delay_up", srv.DEFAULT_PEN_DELAY_UP),
                    "pen_rate_raise": job.get("pen_rate_raise", srv.DEFAULT_PEN_RATE_RAISE),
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
                    "auto_dip_schedule": srv.job_auto_dip_schedule_summary(job),
                    "dip_interval_s": job.get("dip_interval_s"),
                    "break_long_strokes": bool(job.get("break_long_strokes", False)),
                    "dip_count": job.get("dip_count", 0),
                    "dip_failure": job.get("dip_failure"),
                    "plot_footprint": srv.job_plot_footprint(job),
                    "plot_preview": srv.job_plot_preview(job) if status in srv.PLOT_PREVIEW_STATUSES else None,
                    "plot_origin": job.get("plot_origin"),
                    "paper": job.get("paper"),
                    "rotation_degrees": job.get("rotation_degrees", 0),
                    "rerun_of": job.get("rerun_of"),
                    "log_path": job.get("log_path"),
                    "timing_summary": srv.job_timing_summary(job),
                }
            )

    summaries.sort(key=lambda x: x.get("created_at") or 0, reverse=True)

    return {"jobs": summaries}


def get_job(
    job_id: str,
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.check_token(x_plotter_token)

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return job


def job_layer_preview(
    request: Request,
    job_id: str,
    layer_index: int,
):
    srv.require_localhost(request)

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        layer = srv._job_layer_for_index(job, layer_index)
        if not layer:
            raise HTTPException(status_code=404, detail="Layer not found")
        path = srv._job_layer_input_path(job, layer)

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
    srv.check_token(x_plotter_token)

    prior_status = None
    with srv.jobs_lock:
        job = srv.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        prior_status = job.get("status")
        cancelled = srv.cancel_job_record(job, reason="Cancelled by operator request.")
        if cancelled:
            srv.save_job_unlocked(job_id)

    if not cancelled:
        raise HTTPException(status_code=400, detail=f"Job cannot be cancelled from status {job.get('status')!r}")

    with srv.operator_lock:
        if srv.operator_prompt.get("active") and srv.operator_prompt.get("job_id") == job_id:
            srv.operator_event.set()

    home = srv.try_return_home_after_abandoned_plot(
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
    srv.check_token(x_plotter_token)

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    log_path = Path(job["log_path"])

    return {
        "job_id": job_id,
        "log_path": str(log_path),
        "tail": srv.log_tail(log_path, max_chars=12000),
    }


def pause_job(
    job_id: str,
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.check_token(x_plotter_token)

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.get("status") != "running":
            raise HTTPException(status_code=400, detail=f"Job is not running: {job.get('status')!r}")

    with srv.active_process_lock:
        proc = srv.active_process
        proc_job_id = srv.active_process_job_id
        if not proc or proc_job_id != job_id:
            raise HTTPException(status_code=409, detail="No active AxiCLI process is associated with this job")
        proc.send_signal(signal.SIGINT)

    return {"ok": True, "job_id": job_id, "message": "Pause signal sent to AxiCLI"}


def resume_job(
    job_id: str,
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()
    resume_plot_settings = srv.current_plot_settings()
    resume_pen_settings = srv.current_pen_settings()

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)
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
        srv.apply_plot_settings_to_job(job, resume_plot_settings)
        srv.apply_pen_settings_to_job(job, resume_pen_settings)
        job["status"] = "queued_for_resume"
        job["operator_message"] = "Resume requested."
        srv.save_job_unlocked(job_id)

    srv.job_queue.put(job_id)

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
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()
    action = str(payload.get("action", "")).strip().lower()
    if action not in {"retry", "skip"}:
        raise HTTPException(status_code=400, detail="action must be 'retry' or 'skip'")

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)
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
        srv.save_job_unlocked(job_id)

    srv.job_queue.put(job_id)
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
    srv.check_token(x_plotter_token)
    srv.require_hardware_idle()

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.get("status") != "paused":
            raise HTTPException(status_code=400, detail=f"Job is not paused: {job.get('status')!r}")
        if not job.get("auto_dip_enabled") or not job.get("ink_well"):
            raise HTTPException(status_code=400, detail="Job does not have automatic dipping configured")
        log_path = Path(job["log_path"])

    try:
        with log_path.open("a", encoding="utf-8", errors="replace") as log:
            log.write(f"\nManual Dip Now requested at {srv.now():.3f}\n")
            log.flush()
            return_position = srv.current_hardware_bed_position_locked(allow_job_motor_enable=True, log=log)
            srv.update_job(
                job_id,
                status="dipping",
                dip_phase="manual",
                operator_message="Manual dip requested while paused.",
            )
            result = srv.execute_dip_cycle(job, log, return_position=return_position)
    except Exception as exc:
        with log_path.open("a", encoding="utf-8", errors="replace") as log:
            srv.attempt_dip_clearance_raise(job, log)
        srv.update_job(
            job_id,
            status="dip_failed",
            dip_failure={
                "error": repr(exc),
                "layer": job.get("current_layer") or job.get("paused_layer") or 1,
                "phase": "manual",
                "return_position": srv.jobs.get(job_id, {}).get("dip_return_position"),
                "created_at": srv.now(),
            },
            operator_message=(
                "Manual dip failed. Use Retry Dip, Skip Dip & Resume, or Cancel. "
                "The job will not resume automatically."
            ),
        )
        raise HTTPException(status_code=500, detail={"message": "Manual dip failed", "error": repr(exc)}) from exc

    srv.update_job(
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
    srv.check_token(x_plotter_token)
    interval_s = srv.validate_dip_interval(payload.get("dip_interval_s"))
    break_long_strokes_payload = payload.get("break_long_strokes")

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if not job.get("auto_dip_enabled"):
            raise HTTPException(status_code=400, detail="Job does not have automatic dipping configured")
        if job.get("status") not in srv.DIP_INTERVAL_EDITABLE_STATUSES:
            raise HTTPException(
                status_code=400,
                detail=f"Pen-down travel before dip cannot be changed while status is {job.get('status')!r}",
            )

        if break_long_strokes_payload is None:
            break_long_strokes = bool(job.get("break_long_strokes", False))
        else:
            break_long_strokes = srv.resolve_auto_dip_flag(break_long_strokes_payload)

        speed_pendown = int(job.get("speed_pendown", srv.current_plot_settings()["speed_pendown"]))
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
                srv.reprepare_auto_dip_layer_schedule(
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
        srv.save_job_unlocked(job_id)

    return {
        "ok": True,
        "job_id": job_id,
        "dip_interval_s": interval_s,
        "break_long_strokes": bool(srv.jobs[job_id].get("break_long_strokes", False)),
        "rebuilt_layers": rebuilt_layers,
        "preserved_progress": preserved_progress,
        "message": srv.jobs[job_id]["operator_message"],
        "dip_estimates": srv.layer_dip_estimates(srv.jobs[job_id].get("layers") or []),
        "auto_dip_schedule": srv.job_auto_dip_schedule_summary(srv.jobs[job_id]),
    }


def update_job_auto_dip(
    job_id: str,
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.check_token(x_plotter_token)
    enabled = srv.resolve_auto_dip_flag(payload.get("auto_dip_enabled", payload.get("enabled", False)))
    interval_s = payload.get("dip_interval_s")
    plot_defaults = srv.current_plot_settings()
    if enabled and interval_s is None:
        interval_s = plot_defaults.get("dip_interval_s")
    break_long_strokes = payload.get("break_long_strokes")
    if break_long_strokes is None:
        break_long_strokes = plot_defaults.get("break_long_strokes", False)
    else:
        break_long_strokes = srv.resolve_auto_dip_flag(break_long_strokes)

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        srv.configure_job_auto_dip(
            job,
            enabled=enabled,
            dip_interval_s=interval_s,
            break_long_strokes=bool(break_long_strokes) if enabled else False,
        )
        srv.save_job_unlocked(job_id)
        return {
            "ok": True,
            "job_id": job_id,
            "status": job.get("status"),
            "auto_dip_enabled": job.get("auto_dip_enabled", False),
            "dip_interval_s": job.get("dip_interval_s"),
            "break_long_strokes": job.get("break_long_strokes", False),
            "dip_estimates": srv.layer_dip_estimates(job.get("layers") or []),
            "message": job.get("operator_message"),
        }


def clear_jobs(
    payload: dict = Body(default={}),
    x_plotter_token: Optional[str] = Header(default=None),
):
    srv.check_token(x_plotter_token)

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

    with srv.jobs_lock:
        for job_id, job in list(srv.jobs.items()):
            status = job.get("status")
            if status in srv.JOB_DELETE_BLOCKED_STATUSES:
                skipped.append({"id": job_id, "status": status})
                continue
            if status not in clear_statuses:
                skipped.append({"id": job_id, "status": status})
                continue

            try:
                if status in srv.ABANDONED_PLOT_HOME_STATUSES:
                    needs_home = True
                removed.append(srv.delete_job_record_unlocked(job_id, keep_files=keep_files))
            except Exception as exc:
                skipped.append({"id": job_id, "status": status, "error": repr(exc)})

    result = {"removed": removed, "skipped": skipped, "keep_files": keep_files}
    if needs_home:
        home = srv.try_return_home_after_abandoned_plot(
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
    srv.check_token(x_plotter_token)
    keep_files = bool(payload.get("keep_files", True))

    with srv.jobs_lock:
        job = srv.jobs.get(job_id)
        prior_status = job.get("status") if job else None
        removed = srv.delete_job_record_unlocked(job_id, keep_files=keep_files)

    result = {"removed": removed, "keep_files": keep_files}
    home = srv.try_return_home_after_abandoned_plot(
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
    srv.check_token(x_plotter_token)
    if not isinstance(payload, dict):
        payload = {}

    with srv.jobs_lock:
        original = srv.jobs.get(job_id)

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
    new_job_dir = srv.job_dir(new_job_id)
    new_job_dir.mkdir(parents=True, exist_ok=True)

    current_plot_defaults = srv.current_plot_settings()
    current_pen_defaults = srv.current_pen_settings()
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
    well_settings = srv.current_ink_well_settings()
    well_snapshot = None
    rerun_home = None
    if auto_dip and not well_settings.get("installed"):
        raise HTTPException(status_code=409, detail="The ink well must be tested and installed before rerunning this dip job")
    if well_settings.get("installed"):
        try:
            well_snapshot = srv.ink_well_plot_snapshot(well_settings)
            rerun_home = srv.current_home_position()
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
            srv._build_layer_record(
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

    log_path = srv.LOGS_DIR / f"{new_job_id}.log"

    new_job = srv._build_job_record(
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

    with srv.jobs_lock:
        srv.jobs[new_job_id] = new_job
        srv.save_job_unlocked(new_job_id)

    srv.job_queue.put(new_job_id)

    return {
        "job_id": new_job_id,
        "status": "queued",
        "rerun_of": job_id,
        "layer_count": len(new_layers),
        "rotation_degrees": rotation_degrees,
        "status_url": f"/jobs/{new_job_id}",
    }

