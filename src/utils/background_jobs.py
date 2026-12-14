"""In-process registry for long DaVinci Resolve operations run off-thread.

Some Resolve calls (transcription, subtitle generation, scene-cut and Dolby
analysis, timeline export/import) block for minutes — longer than an MCP
client's tool-window timeout. start_job runs such a call on a daemon thread and
returns a short id immediately; the caller polls job_status until the job
reports "done" (with its result) or "error" (with the message).

The worker takes the Resolve gate like every other call, and fn is one step
under it, so a job never runs beside a tool call or another job. A call made
meanwhile waits for its turn and then gets the "busy" answer; job_status and
list_jobs take no turn. A job that cannot get its own turn for as long as the
gate allows (RESOLVE_MCP_GATE_TIMEOUT) ends in "error" without having run.

Some calls only start the work and return (Resolve 21.1.1+). A job given `follow`
stays "running" after fn returns and gives the gate back. Each job_status /
list_jobs call then asks `follow` whether Resolve has finished, as a step of its
own under the gate. When the gate is taken, or Resolve does not answer at once,
the caller gets the last known state instead of waiting.

Finished jobs are pruned once older than MAX_JOB_AGE_SECONDS on any access, so
the registry cannot grow without bound.
"""
from __future__ import annotations

import contextvars
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.utils import change_journal
from src.utils.resolve_gate import (
    ResolveGateBusy, current_long_op, held_by_current_thread, hold, long_resolve_op,
)

# A finished job is dropped from the registry this long after it ended.
MAX_JOB_AGE_SECONDS = 60 * 60
# A followed job nobody asks about never ends by itself, so it is dropped after this.
MAX_FOLLOWED_AGE_SECONDS = 24 * 60 * 60
# How long a status call waits for Resolve's answer about a followed job.
FOLLOW_WAIT_SECONDS = 0.5

_lock = threading.Lock()
_jobs: Dict[str, Dict[str, Any]] = {}


def _prune_locked(now: float) -> None:
    stale = [
        job_id
        for job_id, job in _jobs.items()
        if (job["ended_at"] is not None and now - job["ended_at"] > MAX_JOB_AGE_SECONDS)
        or (job["following"] and now - job["started_at"] > MAX_FOLLOWED_AGE_SECONDS)
    ]
    for job_id in stale:
        del _jobs[job_id]


def _run(job_id: str, busy_label: str, fn: Callable[[], Any]) -> None:
    try:
        with hold(busy_label), long_resolve_op(busy_label):
            result = fn()
    except Exception as exc:
        with _lock:
            job = _jobs.get(job_id)
            if job is not None:
                job["status"] = "error"
                job["error"] = f"{type(exc).__name__}: {exc}"
                job["ended_at"] = time.time()
        return
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job["result"] = result
            started = isinstance(result, dict) and result.get("success")
            if job["follow"] is not None and started:
                job["following"] = True
                return
            job["status"] = "done"
            job["ended_at"] = time.time()


def _refresh(job_id: str) -> None:
    """Ask a followed job whether Resolve has finished, waiting FOLLOW_WAIT_SECONDS at most.

    Skipped while Resolve is in use, or still has the previous question; the last
    known state is returned instead.
    """
    if current_long_op() is not None:
        return
    with _lock:
        job = _jobs.get(job_id)
        if job is None or not job["following"] or job["status"] != "running" or job["asking"]:
            return
        job["asking"] = True
        follow, result = job["follow"], job["result"]
    if held_by_current_thread():
        _ask(job_id, follow, result)
        return
    asker = threading.Thread(
        target=contextvars.copy_context().run, args=(_ask, job_id, follow, result),
        name=f"bgjob-ask-{job_id}", daemon=True)
    asker.start()
    asker.join(FOLLOW_WAIT_SECONDS)


def _ask(job_id: str, follow: Callable[[Any], Tuple[bool, Any, Any]], result: Any) -> None:
    """One question to Resolve about a followed job, under the gate."""
    try:
        with hold("job status", timeout=0):
            finished, result, progress = follow(result)
    except ResolveGateBusy:
        with _lock:
            job = _jobs.get(job_id)
            if job is not None:
                job["asking"] = False
        return
    except Exception as exc:
        finished, progress = True, None
        result = {"success": False, "error": f"{type(exc).__name__}: {exc}"}
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job["status"] != "running":
            return
        job["progress"], job["result"], job["asking"] = progress, result, False
        if finished:
            job["status"], job["ended_at"], job["following"] = "done", time.time(), False


def _public(job: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in job.items() if k not in ("follow", "following", "progress", "asking")}
    if job["progress"] is not None:
        out["resolve_status"] = job["progress"]
    if job["following"]:
        out["result"] = None  # The call returned, the work did not: no result yet.
    return out


def start_job(label: str, fn: Callable[[], Any],
              follow: Optional[Callable[[Any], Tuple[bool, Any, Any]]] = None,
              busy_label: Optional[str] = None) -> str:
    """Run fn on a daemon thread; return a short job id immediately.

    follow(result) -> (finished, result, progress) is for an fn that only starts the work.
    busy_label is what a caller that finds Resolve busy is told; the label by default.
    """
    now = time.time()
    with _lock:
        _prune_locked(now)
        job_id = uuid.uuid4().hex[:8]
        while job_id in _jobs:
            job_id = uuid.uuid4().hex[:8]
        _jobs[job_id] = {
            "id": job_id,
            "label": str(label),
            "status": "running",
            "result": None,
            "error": None,
            "started_at": now,
            "ended_at": None,
            "follow": follow,
            "following": False,
            "asking": False,
            "progress": None,
        }
    threading.Thread(
        target=_run,
        args=(job_id, str(busy_label or label), change_journal.carry(fn)),
        name=f"bgjob-{job_id}",
        daemon=True,
    ).start()
    return job_id


def job_status(job_id: str) -> Optional[Dict[str, Any]]:
    """Snapshot of one job, or None when the id is unknown."""
    _refresh(job_id)
    with _lock:
        _prune_locked(time.time())
        job = _jobs.get(job_id)
        return _public(job) if job is not None else None


def list_jobs() -> List[Dict[str, Any]]:
    """Compact status of every known job."""
    with _lock:
        _prune_locked(time.time())
        followed = [job_id for job_id, job in _jobs.items() if job["following"]]
    for job_id in followed:
        _refresh(job_id)
    with _lock:
        return [
            {k: job[k] for k in ("id", "label", "status", "started_at", "ended_at")}
            for job in _jobs.values()
        ]
