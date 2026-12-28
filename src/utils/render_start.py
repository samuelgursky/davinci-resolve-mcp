"""Start render jobs, and remember what their output looked like beforehand.

`Project.StartRendering` without job ids renders the WHOLE queue. A missing or
empty id list reads the same as that, so `start_render` refuses it and wants
"everything" said in words. It is the only place that calls that form.

What sits at a job's output path before the start is what later tells its file
from an older one of the same name, and nothing in Resolve reports it. The
records go to one small file, so another process (a second CLI call, a restarted
server) can still verify the render. Starts happen under the Resolve gate, so
writers do not overlap.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

from src.utils.private_state import private_state_dir, write_private_json

logger = logging.getLogger("resolve-mcp.render-start")

_MAX_JOBS = 500
_MAX_STARTS = 5
_MAX_SCAN = 20000
_LISTED_JOBS = 50

# What the last write could not put on disk is still known to this process.
_memory: Dict[str, Dict[str, Any]] = {}


class TargetMissing(ValueError):
    """Nothing was started: a render target's volume is not there."""


class StartRefused(ValueError):
    """Nothing was started. `jobs` is the queue, for the caller to pick from."""

    def __init__(self, message: str, jobs: List[Dict[str, Any]]):
        super().__init__(message)
        self.jobs = jobs


def job_output_path(job: Dict[str, Any]) -> Optional[str]:
    folder, name = job.get("TargetDir"), job.get("OutputFilename")
    if not (isinstance(folder, str) and folder and isinstance(name, str) and name):
        return None
    return os.path.join(folder, name)


def _queue(project: Any) -> List[Dict[str, Any]]:
    jobs = project.GetRenderJobList()
    return [job for job in jobs if isinstance(job, dict)] if isinstance(jobs, (list, tuple)) else []


def _refusal(project: Any, reason: str) -> StartRefused:
    jobs = _queue(project)
    listed = [{"job_id": j.get("JobId"), "timeline": j.get("TimelineName"), "output_path": job_output_path(j)}
              for j in jobs[:_LISTED_JOBS]]
    return StartRefused(
        f"{reason} Nothing was started. Pass job_ids with the jobs to render, or all: true to render "
        f"the whole queue ({len(jobs)} job(s)).", listed)


def _missing_volumes(jobs: List[Dict[str, Any]]) -> List[str]:
    """Volumes the jobs render to that are certainly not there. One that does not answer is not listed."""
    from src.utils import resolve_observer  # it imports this module
    from src.utils.resolve_connection import configured_remote_host

    if configured_remote_host():
        return []  # the folders are on the other computer
    gone = set()
    for folder in {job.get("TargetDir") for job in jobs}:
        if isinstance(folder, str) and folder:
            _, facts = resolve_observer._ask_disk(folder, lambda folder=folder: resolve_observer._volume(folder))
            if facts and facts[1] is False:
                gone.add(facts[0])
    return sorted(gone)


def start_render(project: Any, job_ids: Any = None, render_all: bool = False,
                 interactive: bool = False) -> bool:
    """StartRendering for the named jobs, or for all of them when asked; StartRefused otherwise."""
    if isinstance(job_ids, str):
        job_ids = [job_ids]
    if job_ids and render_all:
        raise _refusal(project, "job_ids and all: true contradict each other.")
    if not render_all:
        if not job_ids:
            raise _refusal(project, "No job was named.")
        if not isinstance(job_ids, (list, tuple)) or not all(isinstance(i, str) and i.strip() for i in job_ids):
            raise _refusal(project, "job_ids must be a list of render job ids.")
    jobs = _queue(project)
    if not render_all:
        jobs = [job for job in jobs if job.get("JobId") in job_ids]
    gone = _missing_volumes(jobs)
    if gone:
        raise TargetMissing(f"Nothing was started: the render target's volume is not there ({', '.join(gone)}). "
                            "Connect it, or add the job again with another target folder.")
    before = _snapshot(jobs)
    if render_all:
        started = bool(project.StartRendering(interactive))
    else:
        started = bool(project.StartRendering(list(job_ids), interactive))
    if started:
        _remember(before)
    return started


# ── What was there before the start ─────────────────────────────────────────


def file_signature(path: str) -> Optional[List[int]]:
    """[mtime_ns, size] of a file, None when there is none. Other errors are raised."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [st.st_mtime_ns, st.st_size]


def _newest(folder: str, ext: str) -> Dict[str, Any]:
    """The newest file of this type in the folder. Compared with other files on the
    same volume only, so a file server whose clock is off does not matter."""
    newest = directory_id = None
    try:
        # Record this once per output folder. Later verification must not
        # resolve the paths of other jobs to detect two names for one folder.
        info = os.stat(folder)
        if info.st_ino:
            directory_id = [info.st_dev, info.st_ino]
        with os.scandir(folder) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_SCAN:
                    return {"scanned": False}
                if entry.name.lower().endswith(ext) and entry.is_file():
                    # Not entry.stat(): Windows answers that from a listing that can lag.
                    newest = max(newest or 0, (file_signature(entry.path) or [0])[0])
    except FileNotFoundError:
        pass
    except OSError:
        return {"scanned": False}
    return {"scanned": True, "newest": newest, "directory_id": directory_id}


def _snapshot(jobs: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    at, folders, out = time.time(), {}, {}
    for job in jobs:
        path, job_id = job_output_path(job), job.get("JobId")
        if not path or not isinstance(job_id, str):
            continue
        ext = os.path.splitext(path)[1].lower()
        key = (os.path.dirname(path), ext)
        if key not in folders:
            folders[key] = _newest(*key)
        entry: Dict[str, Any] = {"at": at, "path": path, **folders[key]}
        try:
            entry["file"] = file_signature(path)
        except OSError:
            entry["unreadable"] = True
        out[job_id] = entry
    return out


# ── The record ──────────────────────────────────────────────────────────────


def _store_path() -> str:
    return (os.environ.get("RESOLVE_MCP_RENDER_STARTS")
            or os.path.join(private_state_dir(), "render-starts.json"))


def all_starts() -> Dict[str, List[Dict[str, Any]]]:
    """{job id: its starts, oldest first}."""
    stored: Dict[str, Any] = {}
    try:
        with open(_store_path(), "r", encoding="utf-8") as handle:
            stored = json.load(handle)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        logger.warning("could not read the render start record: %s", exc)
    starts = {k: [s for s in v if isinstance(s, dict)] for k, v in stored.items()
              if isinstance(v, list)} if isinstance(stored, dict) else {}
    for job_id, entry in _memory.items():
        if entry not in starts.setdefault(job_id, []):
            starts[job_id].append(entry)
    return starts


def _remember(entries: Dict[str, Dict[str, Any]]) -> None:
    if not entries:
        return
    _memory.update(entries)
    starts = all_starts()
    for job_id in entries:
        starts[job_id] = starts[job_id][-_MAX_STARTS:]
    newest = sorted(starts, key=lambda k: starts[k][-1].get("at") or 0 if starts[k] else 0)[-_MAX_JOBS:]
    try:
        write_private_json(_store_path(), {k: starts[k] for k in newest})
    except OSError as exc:
        logger.warning("could not save the render start record: %s", exc)
        return
    for job_id in entries:
        _memory.pop(job_id, None)
