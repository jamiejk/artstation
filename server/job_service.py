"""Job record, persistence, preview, and paper-alignment helpers.

Owns the job.json lifecycle, in-memory job registry access, SVG previews, and paper-origin computation. Job state is owned by server.py.
"""

from __future__ import annotations

import shutil
import math
from pathlib import Path
from fastapi import HTTPException

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import state_store
    from server import job_model
    from server import svg_utils
    from server import timing_log
    from server import positioning
    from server import pen_profiles
except ImportError:
    import state_store
    import job_model
    import svg_utils
    import timing_log
    import positioning
    import pen_profiles

def cancel_job_record(job: dict, *, reason: str) -> bool:
    if job.get("status") not in srv.ACTIVE_CANCELLABLE_STATUSES:
        return False
    job.update(
        {
            "status": "cancelled",
            "finished_at": srv.now(),
            "operator_message": reason,
            "cancelled_at": srv.now(),
        }
    )
    return True


def delete_job_record_unlocked(job_id: str, *, keep_files: bool = True) -> dict:
    job = srv.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    status = job.get("status")
    if status in srv.JOB_DELETE_BLOCKED_STATUSES:
        raise HTTPException(status_code=400, detail=f"Job cannot be deleted from status {status!r}")

    del srv.jobs[job_id]

    if keep_files:
        state_store.delete_job_metadata(srv.JOBS_DIR, job_id)
    else:
        shutil.rmtree(srv.job_dir(job_id), ignore_errors=True)
        log_path = Path(job.get("log_path", ""))
        if log_path.exists() and log_path.is_file():
            log_path.unlink()

    return {"id": job_id, "status": status}


def job_dir(job_id: str) -> Path:
    return state_store.job_dir(srv.JOBS_DIR, job_id)


def job_meta_path(job_id: str) -> Path:
    return state_store.job_meta_path(srv.JOBS_DIR, job_id)


def save_job_unlocked(job_id: str) -> None:
    if job_id not in srv.jobs:
        return
    state_store.save_job(srv.JOBS_DIR, job_id, srv.jobs[job_id])


def load_jobs() -> bool:
    """
    Load job metadata saved on disk.

    If the server restarts while a job is active, we do NOT automatically resume it.
    We mark it interrupted and let you rerun deliberately.
    """
    position_was_uncertain = False
    with srv.jobs_lock:
        for path in state_store.iter_job_meta_paths(srv.JOBS_DIR):
            try:
                job_id, job = state_store.read_job_meta(path)
                changed = False
                previous_status = job.get("status")

                if previous_status in srv.PRE_START_JOB_STATUSES or (
                    previous_status == "interrupted"
                    and job.get("started_at") is None
                    and job.get("current_layer") is None
                    and job.get("last_completed_layer") is None
                ):
                    job["status"] = "cancelled"
                    job["finished_at"] = job.get("finished_at") or srv.now()
                    job["cancelled_at"] = job.get("cancelled_at") or srv.now()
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

                srv.jobs[job_id] = job
                if changed:
                    srv.save_job_unlocked(job_id)

            except Exception as exc:
                print(f"Could not load {path}: {exc}", flush=True)
    return position_was_uncertain


def update_job(job_id: str, **fields) -> None:
    with srv.jobs_lock:
        if job_id in srv.jobs:
            srv.jobs[job_id].update(fields)
            srv.save_job_unlocked(job_id)


def log_tail(path: Path, max_chars: int = 4000) -> str:
    return state_store.log_tail(path, max_chars=max_chars)


def job_timing_summary(job: dict) -> dict:
    log_path = job.get("log_path")
    if not log_path:
        return {}
    return timing_log.summarize_timing_text(srv.log_tail(Path(log_path), max_chars=120000), limit=6)


def active_running_job_unlocked() -> dict | None:
    for job in srv.jobs.values():
        if job.get("status") in srv.RUNNING_STATUSES:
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
        path.resolve().relative_to(srv.job_dir(job["id"]).resolve())
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Layer SVG path is outside the job directory") from exc
    return path


def job_plot_preview(job: dict) -> dict | None:
    footprint = srv.job_plot_footprint(job)
    if not footprint:
        return None

    layers = []
    for layer in job.get("layers") or []:
        metrics = layer.get("svg_metrics") or {}
        try:
            index = int(layer.get("index") or 0)
            width = float(metrics.get("width_mm"))
            height = float(metrics.get("height_mm"))
            input_path = srv._job_layer_input_path(job, layer)
        except (TypeError, ValueError, HTTPException):
            continue
        if index <= 0 or not math.isfinite(width) or not math.isfinite(height) or width <= 0 or height <= 0:
            continue
        try:
            version = input_path.stat().st_mtime_ns
        except OSError:
            version = int(srv.now() * 1000)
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
    paper = paper or srv.current_paper_settings()
    return job_model.plot_origin_for_paper(
        job,
        paper,
        validate_bed_target=srv.validate_bed_target,
    )


def apply_paper_alignment_to_job(job: dict) -> None:
    paper = srv.current_paper_settings()
    origin = srv.job_plot_origin_for_paper(job, paper)
    if origin is None:
        job["paper"] = paper
        job["plot_origin"] = None
        return
    job["paper"] = paper
    job["plot_origin"] = origin


def job_plot_start_position(job: dict) -> dict:
    try:
        start = srv.current_home_position()
    except HTTPException:
        start = job.get("plot_start_position")
    if not isinstance(start, dict):
        start = srv.current_home_position()

    x_mm, y_mm = srv.validate_bed_target(start["x_mm"], start["y_mm"])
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
    return srv.job_plot_origin_for_paper({"layers": [{"svg_metrics": svg_metrics}]}, paper)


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
        svg_metrics = srv.validate_svg_file(input_svg)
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
            analysis_origin = srv.plot_origin_for_layer_metrics(svg_metrics) or home
            analysis = srv.analyse_layer_for_ink_well(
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
                srv.prepare_auto_dip_layer(layer, analysis)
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
        "created_at": srv.now(),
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
        srv.apply_paper_alignment_to_job(job)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return job

