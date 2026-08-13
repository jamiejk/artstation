"""Job orchestration: layer execution, auto-dip scheduling, and the worker loop.

Owns the single-worker queue consumer and the per-layer plot/dip/pause flow, delegating to plot_execution and job_runner.
"""

from __future__ import annotations

import threading
import time
import traceback
import serial
from pathlib import Path
from types import SimpleNamespace
from fastapi import HTTPException

try:
    from server import server as srv
except ImportError:
    import server as srv

try:
    from server import plot_execution
    from server import job_runner
    from server import timing_log
except ImportError:
    import plot_execution
    import job_runner
    import timing_log

def generate_plot_digest(input_svg: Path, output_svg: Path, job_settings: dict) -> None:
    plot_execution.generate_plot_digest(input_svg, output_svg, job_settings, axicli=srv.AXICLI, axicli_config=srv.AXICLI_CONFIG)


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
        axicli=srv.AXICLI,
        axicli_config=srv.AXICLI_CONFIG,
        dip_interval_s=dip_interval_s,
        generate_plot_digest_fn=srv.generate_plot_digest,
    )


def prepare_auto_dip_layer(layer: dict, analysis: dict) -> None:
    plot_execution.prepare_auto_dip_layer(layer, analysis, write_checkpoint_digest_fn=srv.write_checkpoint_digest)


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


def configure_job_auto_dip(
    job: dict,
    *,
    enabled: bool,
    dip_interval_s: float | None,
    break_long_strokes: bool | None = None,
) -> None:
    if job.get("status") not in srv.PRE_START_JOB_STATUSES:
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

    interval_s = srv.validate_dip_interval(dip_interval_s)
    plot_defaults = srv.current_plot_settings()
    if break_long_strokes is None:
        break_long_strokes = bool(job.get("break_long_strokes", plot_defaults.get("break_long_strokes", False)))
    else:
        break_long_strokes = bool(break_long_strokes)
    well_settings = srv.current_ink_well_settings()
    if not well_settings.get("installed"):
        raise HTTPException(
            status_code=409,
            detail="Complete the ink well test and mark it installed before enabling automatic dipping",
        )
    try:
        well_snapshot = srv.ink_well_plot_snapshot(well_settings)
        start_home = srv.current_home_position()
    except (ValueError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        raise HTTPException(status_code=409, detail=detail) from exc

    job_settings = {
        "speed_pendown": job.get("speed_pendown", plot_defaults["speed_pendown"]),
        "speed_penup": job.get("speed_penup", plot_defaults["speed_penup"]),
        "pen_pos_down": job.get("pen_pos_down", srv.current_pen_settings()["pen_pos_down"]),
        "pen_pos_up": job.get("pen_pos_up", srv.current_pen_settings()["pen_pos_up"]),
        "break_long_strokes": break_long_strokes,
    }

    for layer in job.get("layers") or []:
        input_svg = Path(layer["input_svg"])
        digest_svg = Path(layer.get("plot_digest_svg") or input_svg.parent / "plot_digest.svg")
        svg_metrics = layer.get("svg_metrics") or srv.validate_svg_file(input_svg)
        analysis_origin = srv.plot_origin_for_layer_metrics(svg_metrics) or start_home
        try:
            analysis = srv.analyse_layer_for_ink_well(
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
            srv.prepare_auto_dip_layer(layer, analysis)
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


def run_layer(job: dict, layer: dict, log) -> str:
    """
    Plot one SVG layer.

    Returns:
      "done"
      "paused"
      "failed"
    """
    segment_started_at = srv.now()
    srv.update_job(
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
            axicli=srv.axicli_for_job(job),
            axicli_config=srv.AXICLI_CONFIG,
            plotter_port=srv.PLOTTER_PORT,
            run_axicli_command=srv.run_axicli_command,
        )
    finally:
        finished_at = srv.now()
        srv.update_job(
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
    segment_started_at = srv.now()
    srv.update_job(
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
            axicli=srv.axicli_for_job(job),
            axicli_config=srv.AXICLI_CONFIG,
            plotter_port=srv.PLOTTER_PORT,
            run_axicli_command=srv.run_axicli_command,
        )
    finally:
        finished_at = srv.now()
        srv.update_job(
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

    pen_defaults = srv.current_pen_settings()
    plot_defaults = srv.current_plot_settings()
    with srv.hardware_lock:
        with serial.Serial(srv.PLOTTER_PORT, timeout=2) as port:
            srv.require_cached_high_resolution_motors(port)
            result = srv._run_pen_servo_on_port_locked(
                port,
                raised=False,
                up_pos=job.get("pen_pos_up", pen_defaults["pen_pos_up"]),
                down_pos=job.get("pen_pos_down", pen_defaults["pen_pos_down"]),
                raise_rate=plot_defaults.get("pen_rate_raise", srv.DEFAULT_PEN_RATE_RAISE),
                lower_rate=srv.DEFAULT_PEN_RATE_LOWER,
                delay_up_ms=job.get("pen_delay_up", plot_defaults.get("pen_delay_up", srv.DEFAULT_PEN_DELAY_UP)),
                delay_down_ms=job.get("pen_delay_down", plot_defaults.get("pen_delay_down", srv.DEFAULT_PEN_DELAY_DOWN)),
                label="Prime pen down before resuming after manual dip",
                log=log,
            )
    srv.update_job(job["id"], manual_dip_needs_pen_down=False, last_manual_dip_pen_prime=result)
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
        return srv.resume_layer(job, layer, log) if resume else srv.run_layer(job, layer, log)

    def perform_dip(phase: str) -> bool:
        dip_start = timing_log.monotonic()
        return_position = None
        srv.update_job(
            job["id"],
            status="dipping",
            dip_phase=phase,
            dip_layer=layer["index"],
        )
        try:
            if phase == "initial" and not resume:
                return_position = srv.job_plot_start_position(job)
            else:
                return_position = srv.current_hardware_bed_position_locked(allow_job_motor_enable=True, log=log)
            log.write(
                f"Auto-dip {phase} return checkpoint: "
                f"({return_position['x_mm']:.3f}, {return_position['y_mm']:.3f})\n"
            )
            log.flush()
            srv.update_job(job["id"], dip_return_position=dict(return_position))
            result = srv.execute_dip_cycle(job, log, return_position=return_position)
            srv.update_job(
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
            srv.attempt_dip_clearance_raise(job, log)
            srv.update_job(
                job["id"],
                status="dip_failed",
                dip_failure={
                    "error": repr(exc),
                    "layer": layer["index"],
                    "phase": phase,
                    "return_position": failure_return_position,
                    "created_at": srv.now(),
                },
                operator_message=(
                    "Automatic dip failed. Use Retry Dip, Skip Dip & Resume, or Cancel. "
                    "The job will not resume automatically."
                ),
            )
            srv.announce_on_linux_box(f"Job {job['id']} automatic dip failed: {exc!r}")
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

    srv.update_job(job["id"], status="running", dip_phase=None)
    if resume:
        srv.prime_pen_down_after_manual_dip(job, log)
    plot_start = timing_log.monotonic()
    plot_result = srv.resume_layer(job, layer, log) if resume else srv.run_layer(job, layer, log)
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
        plot_result = srv.resume_layer(job, layer, log)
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
        jobs=srv.jobs,
        jobs_lock=srv.jobs_lock,
        update_job=srv.update_job,
        log_tail=srv.log_tail,
        now=srv.now,
        run_layer_with_auto_dips=srv.run_layer_with_auto_dips,
        return_home=srv.return_home,
        wait_for_operator=srv.wait_for_operator,
        announce_on_linux_box=srv.announce_on_linux_box,
        execute_dip_cycle=srv.execute_dip_cycle,
        return_from_failed_dip_without_loading_ink=srv.return_from_failed_dip_without_loading_ink,
        attempt_dip_clearance_raise=srv.attempt_dip_clearance_raise,
        finalize_paused_job=srv.finalize_paused_job,
    )


def finalize_paused_job(job_id: str, layer_number: int, log) -> dict:
    with srv.jobs_lock:
        job = srv.jobs[job_id]
    clearance = srv.attempt_pause_clearance_raise(job, log)
    message = (
        f"Paused safely with pen raised to clearance {clearance['position']}."
        if clearance["ok"]
        else "Paused, but the emergency pen-clearance lift failed. Raise the pen manually before working."
    )
    srv.update_job(
        job_id,
        status="paused",
        paused_layer=layer_number,
        pause_clearance=clearance,
        operator_message=message,
        log_tail=srv.log_tail(Path(job["log_path"])),
    )
    srv.announce_on_linux_box(
        f"Job {job_id} paused during Layer {layer_number}. {message}"
    )
    return clearance


def continue_job_after_layer(job_id: str, start_layer_number: int, log) -> None:
    job_runner.continue_job_after_layer(srv.job_runner_context(), job_id, start_layer_number, log)


def resume_paused_job(job_id: str) -> None:
    job_runner.resume_paused_job(srv.job_runner_context(), job_id)


def recover_dip_failed_job(job_id: str, *, retry_dip: bool) -> None:
    job_runner.recover_dip_failed_job(srv.job_runner_context(), job_id, retry_dip=retry_dip)


def worker() -> None:
    while True:
        job_id = srv.job_queue.get()

        with srv.jobs_lock:
            job = srv.jobs.get(job_id)
            if job is None:
                srv.job_queue.task_done()
                continue
            status = job.get("status")
            if status == "cancelled":
                srv.job_queue.task_done()
                continue
            # If a job is currently paused, hold new jobs in queue until the
            # paused job is resumed, completed, or cancelled.
            if status != "queued_for_resume":
                has_paused = any(
                    j.get("status") in {"paused", "dip_failed"}
                    for j_id, j in srv.jobs.items()
                    if j_id != job_id
                )
                if has_paused:
                    srv.job_queue.put(job_id)
                    srv.job_queue.task_done()
                    time.sleep(0.5)
                    continue

        # Resume and dip-recovery go through the same queue so the
        # single-worker invariant holds (no ad-hoc threads).
        if status == "queued_for_resume":
            try:
                with srv.jobs_lock:
                    retry_dip = srv.jobs[job_id].pop("dip_recovery_retry", None)
                if retry_dip is not None:
                    srv.recover_dip_failed_job(job_id, retry_dip=retry_dip)
                else:
                    srv.resume_paused_job(job_id)
            except Exception as exc:
                srv.update_job(job_id, status="failed", error=repr(exc), finished_at=srv.now())
            finally:
                srv.job_queue.task_done()
            continue

        log_path = Path(job["log_path"])

        try:
            with log_path.open("w", encoding="utf-8", errors="replace") as log:
                srv.update_job(job_id, status="queued_for_operator")

                srv.wait_for_operator(
                    job_id,
                    (
                        f"Job {job_id} is ready. Load paper, connect motors, "
                        "check start position, check pen, then press Enter on the Linux box "
                        "to start Layer 1."
                    ),
                    action="start",
                )

                with srv.jobs_lock:
                    if srv.jobs[job_id].get("status") == "cancelled":
                        log.write("Job cancelled before hardware execution.\n")
                        log.flush()
                        continue

                srv.update_job(
                    job_id,
                    status="running",
                    started_at=srv.now(),
                    current_layer=None,
                    current_layer_name=None,
                    last_completed_layer=None,
                )

                log.write("\nEnsuring carriage is at start/home before starting new job:\n")
                log.flush()
                srv.return_home(log)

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

                    srv.update_job(
                        job_id,
                        status="running",
                        current_layer=layer_number,
                        current_layer_name=layer["name"],
                    )

                    result = srv.run_layer_with_auto_dips(job, layer, log)

                    if result == "dip_failed":
                        stop_current_job = True
                        break

                    if result == "paused":
                        srv.finalize_paused_job(job_id, layer_number, log)
                        stop_current_job = True
                        break

                    if result != "done":
                        srv.update_job(
                            job_id,
                            status="failed",
                            failed_layer=layer_number,
                            finished_at=srv.now(),
                            log_tail=srv.log_tail(log_path),
                        )
                        srv.announce_on_linux_box(
                            f"Job {job_id} failed during Layer {layer_number}. Check the log."
                        )
                        stop_current_job = True
                        break

                    srv.update_job(
                        job_id,
                        last_completed_layer=layer_number,
                        log_tail=srv.log_tail(log_path),
                    )

                    home_return_code = srv.return_home(log)

                    if home_return_code != 0:
                        srv.update_job(
                            job_id,
                            status="failed",
                            failed_layer=layer_number,
                            finished_at=srv.now(),
                            error=f"walk_home failed with return code {home_return_code}",
                            log_tail=srv.log_tail(log_path),
                        )
                        srv.announce_on_linux_box(
                            f"Layer {layer_number} plotted, but return-home failed. "
                            "Do not continue until the start position is checked."
                        )
                        stop_current_job = True
                        break

                    if layer_number < layer_count:
                        next_layer = layers[layer_number]

                        if not srv.wait_for_operator(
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

                srv.update_job(
                    job_id,
                    status="done",
                    finished_at=srv.now(),
                    current_layer=None,
                    current_layer_name=None,
                    operator_message=None,
                    log_tail=srv.log_tail(log_path),
                )

                srv.announce_on_linux_box(f"Job {job_id} complete. All layers plotted.")

        except Exception as exc:
            srv.update_job(
                job_id,
                status="failed",
                finished_at=srv.now(),
                error=repr(exc),
                log_tail=srv.log_tail(log_path),
            )
            srv.announce_on_linux_box(f"Job {job_id} failed: {exc!r}")

        finally:
            srv.job_queue.task_done()

