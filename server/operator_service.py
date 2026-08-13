"""Operator console helpers: beeps, announcements, and prompt waits.
"""

from __future__ import annotations

import time

try:
    from server import server as srv
except ImportError:
    import server as srv

def bleep(times: int = 3, gap: float = 0.25) -> None:
    for _ in range(times):
        print("\a", end="", flush=True)
        time.sleep(gap)


def announce_on_linux_box(message: str) -> None:
    print("\n" + "=" * 72, flush=True)
    print(message, flush=True)
    print("=" * 72 + "\n", flush=True)
    srv.bleep()


def wait_for_operator(job_id: str, message: str, action: str = "continue") -> bool:
    """
    Block the plotter worker until the local Linux operator console calls
    /operator/continue.
    """
    

    with srv.operator_lock:
        srv.operator_event.clear()
        srv.operator_prompt = {
            "active": True,
            "job_id": job_id,
            "message": message,
            "action": action,
            "created_at": srv.now(),
        }

    srv.update_job(job_id, status="waiting_for_operator", operator_message=message)
    srv.announce_on_linux_box(message)

    srv.operator_event.wait()

    with srv.operator_lock:
        srv.operator_prompt = {
            "active": False,
            "job_id": None,
            "message": None,
            "action": None,
            "created_at": None,
        }

    with srv.jobs_lock:
        cancelled = srv.jobs.get(job_id, {}).get("status") == "cancelled"

    srv.update_job(job_id, operator_message=None)
    return not cancelled

