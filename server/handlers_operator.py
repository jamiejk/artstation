"""Route handlers for the operator console poll/continue endpoints."""

from __future__ import annotations

from fastapi import Body, HTTPException, Request

try:
    from server import server as srv
except ImportError:
    import server as srv

def operator_next(request: Request):
    srv.require_localhost(request)

    with srv.operator_lock:
        return dict(srv.operator_prompt)


def operator_continue(request: Request, payload: dict = Body(default={})):
    srv.require_localhost(request)

    with srv.operator_lock:
        if not srv.operator_prompt["active"]:
            return {"ok": True, "message": "No operator prompt is active."}
        prompt = dict(srv.operator_prompt)

    if prompt.get("action") == "start":
        plot_defaults = srv.current_plot_settings()
        if "auto_dip_enabled" in payload or "enabled" in payload:
            auto_dip_enabled = srv.resolve_auto_dip_flag(payload.get("auto_dip_enabled", payload.get("enabled")))
        else:
            well_settings = srv.current_ink_well_settings()
            auto_dip_enabled = bool(plot_defaults.get("auto_dip_enabled")) and bool(well_settings.get("installed"))
        dip_interval_s = payload.get("dip_interval_s")
        if auto_dip_enabled and dip_interval_s is None:
            dip_interval_s = plot_defaults.get("dip_interval_s")
        break_long_strokes = payload.get("break_long_strokes")
        if break_long_strokes is None:
            break_long_strokes = plot_defaults.get("break_long_strokes", False)
        else:
            break_long_strokes = srv.resolve_auto_dip_flag(break_long_strokes)

        with srv.jobs_lock:
            job = srv.jobs.get(prompt.get("job_id"))
            if job is None:
                raise HTTPException(status_code=404, detail="Job not found")
            srv.configure_job_auto_dip(
                job,
                enabled=auto_dip_enabled,
                dip_interval_s=dip_interval_s,
                break_long_strokes=bool(break_long_strokes) if auto_dip_enabled else False,
            )
            srv.save_job_unlocked(job["id"])

    srv.operator_event.set()

    return {"ok": True, "message": "Continuing.", "operator_prompt": prompt}

