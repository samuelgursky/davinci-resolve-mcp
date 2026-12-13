"""Follow a Resolve job that keeps running after the call that started it returns.

Since 21.1.1 transcription, slate analysis, subtitles, scene cuts, Smart Reframe and
Quick Export return as soon as the job has started, so the return value says nothing
about the end of it (issue #446, reported on Studio 21.2.1.7). 21.2 added a status
call for each on Project. Reported states are Inactive, Initializing, Analyzing and
Complete, and an idle Project keeps answering Complete for its previous job.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional, Tuple

from src.utils.resolve_probe import has_method

STATUS_METHODS: Dict[str, str] = {
    "reframe": "GetSmartReframeStatus",
    "transcribe": "GetTranscribeAudioStatus",
    "subtitles": "GetCreateSubtitlesFromAudioStatus",
    "scene_cuts": "GetDetectSceneCutsStatus",
    "slate": "GetAnalyzeForSlateStatus",
    "quick_export": "GetRenderWithQuickExportStatus",
}

# Only the end states are listed. Every other word means the job is still going, so a
# stage Resolve has not been seen to report yet is not mistaken for the end.
_ENDED = ("complete", "inactive", "idle", "none", "fail", "error", "cancel", "abort", "stop",
          "success", "done", "finish")
# How long a status that has not changed since before the start may be the previous job's.
STALE_SECONDS = 5.0
_MAX_UNREADABLE = 3


def state_of(status: Any) -> str:
    """The state word in a status answer, lower case; '' when there is none."""
    if isinstance(status, dict):
        status = status.get("JobStatus") or status.get("Status") or ""
    return status.strip().lower() if isinstance(status, str) else ""


def is_running(status: Any) -> bool:
    if isinstance(status, dict) and (status.get("InProgress") is True or status.get("isInProgress") is True):
        return True
    state = state_of(status)
    return bool(state) and not state.startswith(_ENDED)


class AIJob:
    """One started job, read through its Project's status call."""

    def __init__(self, project: Any, key: str,
                 finish: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None):
        self._project, self._method, self._finish = project, STATUS_METHODS[key], finish
        self.supported = has_method(project, self._method)
        self._before: Any = None
        self._started_at = 0.0
        self._seen_running = False
        self._unreadable = 0

    def read(self) -> Any:
        if not self.supported:
            return None
        try:
            return getattr(self._project, self._method)()
        except Exception:
            return None

    def start(self, call: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        self._before = self.read()
        result = call()
        self._started_at = time.monotonic()
        return result

    def poll(self, result: Dict[str, Any]) -> Tuple[bool, Dict[str, Any], Any]:
        """(finished, result, status). Call it from the thread that answers the caller."""
        status = self.read()
        if not state_of(status) and not is_running(status):
            self._unreadable += 1
            if self._unreadable < _MAX_UNREADABLE:
                return False, result, status
            return True, {**result, "finished": None,
                          "warning": "Resolve started the job, but its status could not be read, "
                                     "so it is not known whether it has finished."}, status
        self._unreadable = 0
        if is_running(status):
            self._seen_running = True
            return False, result, status
        if (not self._seen_running and status == self._before
                and time.monotonic() - self._started_at < STALE_SECONDS):
            return False, result, status
        result = {**result, "finished": True, "resolve_status": status}
        if self._finish is not None:
            result = self._finish(result)
        if not state_of(status).startswith(("complete", "success", "done", "finish")):
            result = {**result, "success": False,
                      "error": f"Resolve did not report the job as complete. Its last status was {state_of(status)!r}."}
        return True, result, status

    def describe_unfinished(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """For a caller that did not ask for a background job: say so if it still runs."""
        status = self.read()
        if not is_running(status):
            return result
        return {**result, "finished": False, "resolve_status": status,
                "note": "Resolve has started this job and is still working on it; do not start it again. "
                        "`davinci-resolve-cli ai-status` shows its progress. Next time, background=true "
                        "returns a job_id that reports done when Resolve does."}


def running_jobs(project: Any) -> Dict[str, Any]:
    """Status of each job Resolve says is running now; {} before 21.2."""
    found = {}
    for key in STATUS_METHODS:
        status = AIJob(project, key).read()
        if is_running(status):
            found[key] = status
    return found


def transcription_counts(folder: Any) -> Dict[str, int]:
    """Clips per `Transcription Status` in a folder and its subfolders."""
    counts: Dict[str, int] = {}
    stack = [folder]
    while stack:
        current = stack.pop()
        for clip in current.GetClipList() or []:
            try:
                label = str(clip.GetClipProperty("Transcription Status") or "").strip() or "(none)"
            except Exception:
                label = "(unreadable)"
            counts[label] = counts.get(label, 0) + 1
        stack.extend(current.GetSubFolderList() or [])
    return counts
