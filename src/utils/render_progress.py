"""Tell a render that is working from one that has hung (issue #431).

Resolve can stop rendering behind a modal while IsRenderingInProgress stays
True, so neither that flag nor one GetRenderJobStatus read shows the hang. What
does is time: no job's percentage moves and no output file grows. This keeps
the last change it saw between calls, so a caller polls instead of blocking.
In a healthy render the percentage moved only about every 11 s while the files
changed at least once a second (Studio 19.1.3.7: ProRes, H.264, DPX).

A queued job sits at 0% while another one renders, so the whole queue is
watched: movement in any job counts.
"""

from __future__ import annotations

import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_STALL_SECONDS = 120.0
MIN_STALL_SECONDS = 10.0
DEFAULT_WAIT_SECONDS = 5.0
MAX_WAIT_SECONDS = 30.0
_MAX_SCAN = 20000

STALL_GUIDANCE = (
    "Look at Resolve's window for a dialog such as 'Timeout when waiting for frame N for "
    "recording, frame dropped'. A very slow frame can look the same, so check before acting. "
    "Try render(action='stop'); it reports whether the render really stopped. If it did not, "
    "restarting Resolve was the only reported way out: save first if Resolve still responds. "
    "To avoid it, do not switch timelines during a render and leave the CPU some headroom."
)


def _output_signature(job: Dict[str, Any]) -> Optional[Tuple[int, int, int]]:
    """(folder mtime, bytes, newest file mtime) of a job's output folder, or None.

    The folder, not OutputFilename: for an image sequence that names the first
    frame only (measured on Studio 19.1.3.7), which never grows. Another program
    writing in the folder can hide a stall, never invent one. Past _MAX_SCAN
    files, the folder's own mtime still changes with every new frame.
    """
    folder = job.get("TargetDir")
    if not folder:
        return None
    try:
        size = newest = 0
        with os.scandir(str(folder)) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_SCAN:
                    break
                try:
                    if entry.is_file():
                        st = entry.stat()
                        size, newest = size + st.st_size, max(newest, st.st_mtime_ns)
                except OSError:
                    continue  # one unreadable entry must not hide the rest
        return (os.stat(str(folder)).st_mtime_ns, size, newest)
    except OSError:
        return None


class RenderWatch:
    """Remembers when the current render last moved."""

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._clock, self._sleep = clock, sleep
        self._key: Any = None
        self._signature: Any = None
        self._changed_at = 0.0

    def _read(self, project: Any, completed: Callable[[Dict[str, Any]], bool]) -> Dict[str, Any]:
        rendering = bool(project.IsRenderingInProgress())
        jobs: List[Dict[str, Any]] = []
        signature = []
        # Queued jobs often share an image sequence folder. Take one snapshot
        # per folder for this read and refresh it on the very next poll.
        by_folder: Dict[str, Optional[Tuple[int, int, int]]] = {}
        for job in project.GetRenderJobList() or []:
            job_id = job.get("JobId")
            status = dict(project.GetRenderJobStatus(job_id) or {})
            done = completed(status)
            output = None
            if not done and not status.get("Error") and job.get("TargetDir"):
                folder = str(job["TargetDir"])
                if folder not in by_folder:
                    by_folder[folder] = _output_signature(job)
                output = by_folder[folder]
            signature.append((job_id, status.get("CompletionPercentage"), str(status.get("Error") or ""), output))
            jobs.append({"job_id": job_id, "status": status, "completed": done, "output": output})
        return {"rendering": rendering, "jobs": jobs, "signature": tuple(signature)}

    def check(self, project: Any, key: Any, completed: Callable[[Dict[str, Any]], bool], *,
              job_id: Optional[str] = None, wait_seconds: float = DEFAULT_WAIT_SECONDS,
              stall_seconds: float = DEFAULT_STALL_SECONDS) -> Dict[str, Any]:
        """State of the render: progressing, quiet, stalled, completed, failed or not_rendering."""
        deadline = self._clock() + wait_seconds
        first = True
        while True:
            now = self._read(project, completed)
            at = self._clock()
            new_watch = first and (not now["rendering"] or self._key != key or self._signature is None)
            moved = not new_watch and now["signature"] != self._signature
            if new_watch or moved:
                self._changed_at = at
            self._key, self._signature = key, now["signature"] if now["rendering"] else None
            first = False
            job = next((j for j in now["jobs"] if j["job_id"] == job_id), None) if job_id else None
            if job_id and job is None:
                state = "job_not_found"
            elif job and job["completed"]:
                state = "completed"
            elif job and job["status"].get("Error"):
                state = "failed"
            elif not now["rendering"]:
                state = "not_rendering"
            elif moved:
                state = "progressing"
            else:
                state = "stalled" if at - self._changed_at >= stall_seconds else "quiet"
            if state != "quiet" or at >= deadline:
                break
            self._sleep(min(1.0, max(0.05, deadline - at)))
        watched = [job] if job else [j for j in now["jobs"] if not j["completed"]]
        return {
            "state": state,
            "rendering": now["rendering"],
            "seconds_without_progress": round(at - self._changed_at, 1) if now["rendering"] else None,
            "stall_seconds": stall_seconds,
            "jobs": [{
                "job_id": j["job_id"], "status": j["status"],
                "output_folder_bytes": j["output"][1] if j["output"] else None,
            } for j in watched],
        }
