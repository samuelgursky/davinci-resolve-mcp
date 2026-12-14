"""Run a Quick Export and say what came of it.

RenderWithQuickExport raises nothing and returns a status dict whatever happens,
so "it returned" is not success. The failure signs read here are the ones
GetRenderJobStatus is known to use (`Error`, a percentage under 100, an English
state word) plus nothing at all; JobStatus is translated on other installs, so a
word that is not recognised counts as "Resolve did not say". Since 21.1.1 the
call may return while the export is still running. When the folder is known, the
file itself decides.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

from src.utils.render_check import decode_problem
from src.utils.render_start import file_signature
from src.utils.resolve_ai_jobs import AIJob, is_running

_FAILED_WORDS = ("fail", "error", "cancel", "abort")
_NOT_SAID = ("Resolve did not say whether the export finished. Check the Deliver page or the output file "
             "before reporting it as delivered.")
_STILL_RUNNING = ("Resolve has started the export and is still working on it; do not start it again. "
                  "Check the output file when it has ended.")

_FOLDER_NOT_READ = ("No TargetDir was given, so the export went where the preset or Resolve sends it. That folder "
                    "cannot be read and was not checked. Pass TargetDir to choose it.")


def _field(status: Dict[str, Any], *names: str) -> Any:
    return next((v for k, v in status.items() if str(k).lower() in names and v not in (None, "")), None)


def read_status(status: Any) -> Tuple[Optional[str], Optional[bool]]:
    """(failure, finished) from what RenderWithQuickExport returned. finished None: it does not say."""
    if status is True:
        return None, None
    if not status:
        return "RenderWithQuickExport returned no status", None
    if not isinstance(status, dict):
        return str(status), None
    error = _field(status, "error")
    if error:
        return str(error), None
    if _field(status, "success") is False:
        return "Resolve reported that the export did not succeed", None
    word = str(_field(status, "jobstatus", "status") or "").strip().lower()
    if word.startswith(_FAILED_WORDS):
        return f"Resolve reported the export as {word!r}", None
    if word == "complete":
        return None, True
    try:
        return None, float(_field(status, "completionpercentage")) >= 100
    except (TypeError, ValueError):
        return None, None


def _still_running(project: Any) -> bool:
    job = AIJob(project, "quick_export")
    if job.supported:
        return is_running(job.read())
    try:
        return project.IsRenderingInProgress() is True
    except Exception:
        return False


def _listing(folder: str) -> Dict[str, Any]:
    with os.scandir(folder) as entries:
        return {entry.name: file_signature(entry.path) for entry in entries if entry.is_file()}


def run_quick_export(project: Any, preset: Any, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """{success, finished, status, outputs?, error?, note?}. finished None: not known."""
    params = params or {}
    folder, name = params.get("TargetDir"), params.get("CustomName")
    unchecked = {} if folder else {"folder_note": _FOLDER_NOT_READ}
    before = None
    if isinstance(folder, str) and folder:
        try:
            before = _listing(folder)
        except OSError:
            before = None
    status = project.RenderWithQuickExport(preset, params) if params else project.RenderWithQuickExport(preset)
    failure, finished = read_status(status)
    if failure is None and finished is not True:
        if _still_running(project):
            return {"success": True, "finished": False, "status": status, "note": _STILL_RUNNING, **unchecked}
        if finished is False:
            failure = f"The export stopped at {_field(status, 'completionpercentage')}%"
    if failure is not None:
        return {"success": False, "finished": finished, "status": status, "error": failure}
    result: Dict[str, Any] = {"success": True, "finished": finished, "status": status, **unchecked}
    if before is not None:
        result.update(_judge_files(folder, name, before))
    elif finished is None:
        result["note"] = _NOT_SAID
    return result


def _judge_files(folder: str, name: Any, before: Dict[str, Any]) -> Dict[str, Any]:
    try:
        now = _listing(folder)
    except OSError as exc:
        return {"finished": None, "note": f"{_NOT_SAID} {folder} could not be read: {exc.strerror or exc}"}
    written = sorted(n for n, sig in now.items() if sig and before.get(n) != sig)
    stem = str(name).lower() if name else ""
    ours = [n for n in written if n.lower().startswith(stem)]
    outputs: List[Dict[str, Any]] = [{"path": os.path.join(folder, n), "size_bytes": now[n][1]} for n in ours]
    if not ours:
        error = (f"RenderWithQuickExport reported no failure but wrote no file to {folder}: treat the status as "
                 "unreliable and check the Deliver page.")
        if written:
            error += f" Other files appeared there, none named {name!r}: {', '.join(written[:10])}"
        return {"success": False, "outputs": [], "error": error}
    for output in outputs:
        problem = "the file is empty" if not output["size_bytes"] else decode_problem(output["path"])
        if problem:
            return {"success": False, "outputs": outputs,
                    "error": f"The exported file {output['path']} cannot be played: {problem}"}
    return {"finished": True, "outputs": outputs}
