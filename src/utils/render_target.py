"""Render TargetDir validation shared by the compound and granular servers.

`Project.SetRenderSettings` takes a TargetDir that does not exist and answers
True; the refusal only surfaces later, at `AddRenderJob` or when the job
starts (issue #368). The server runs on the machine Resolve renders on, so a
directory this process cannot see is one Resolve cannot write to either.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional


def missing_target_dir(settings: Any) -> Optional[str]:
    """The TargetDir from `settings` when it names no existing directory, else None.

    Only a non-empty string is checked; an absent key leaves the project's
    current target alone, and other types are left to Resolve to refuse.
    """
    if not isinstance(settings, dict):
        return None
    target = settings.get("TargetDir")
    if not isinstance(target, str) or not target.strip():
        return None
    return None if os.path.isdir(target) else target


def missing_target_dir_message(target: str) -> str:
    return (
        f"TargetDir does not exist: {target}. Nothing was sent to SetRenderSettings; "
        "Resolve would accept it here and refuse only at add_job or render start."
    )


def missing_target_dir_error(settings: Any) -> Optional[Dict[str, Any]]:
    """Fields for a refusal, or None when TargetDir is absent or exists."""
    target = missing_target_dir(settings)
    if target is None:
        return None
    return {
        "message": missing_target_dir_message(target),
        "code": "TARGET_DIR_NOT_FOUND",
        "category": "invalid_input",
        "remediation": "Create the directory first, or pass an existing TargetDir.",
        "state": {"TargetDir": target},
    }


def confine_render_output(settings: Any) -> Any:
    """`settings` with a TargetDir the caller named checked as an output folder.

    Raises OutputPathRefused for a folder outside the output roots, or for a
    CustomName that is a path. Settings that name no folder are left alone, so a
    project whose folder was chosen in Resolve keeps rendering there.
    """
    if not isinstance(settings, dict):
        return settings
    from src.utils import output_paths

    settings = dict(settings)
    target = settings.get("TargetDir")
    if target is not None:
        settings["TargetDir"] = output_paths.confine_output_path(target, field="TargetDir", kind="dir")
    if settings.get("CustomName"):
        output_paths.confine_file_prefix(settings["CustomName"], field="CustomName")
    return settings


# Projects whose current render settings came from a preset, and which one. The preset may
# carry a TargetDir of its own, and nothing in Resolve reports it before a job is queued.
_preset_in_use: Dict[str, str] = {}


def _project_key(project: Any) -> str:
    try:
        return str(project.GetUniqueId())
    except Exception:
        return ""


def note_preset_loaded(project: Any, preset: Any) -> None:
    _preset_in_use[_project_key(project)] = str(preset)


def note_settings_applied(project: Any, settings: Any) -> None:
    """A folder the caller named, and that was checked, replaced the preset's."""
    if isinstance(settings, dict) and settings.get("TargetDir"):
        _preset_in_use.pop(_project_key(project), None)


def queue_job(project: Any) -> Dict[str, Any]:
    """AddRenderJob: {job_id[, target_dir, warnings]}, with job_id empty when Resolve queued none.

    After a preset was loaded here, the job's folder is read back and checked like one the
    caller named. A job outside the output folders is removed and OutputPathRefused raised.
    """
    job_id = project.AddRenderJob()
    preset = _preset_in_use.get(_project_key(project))
    if not job_id or preset is None:
        return {"job_id": job_id}
    from src.utils import output_paths

    try:
        jobs = project.GetRenderJobList() or []
        target = next((j.get("TargetDir") for j in jobs if isinstance(j, dict) and j.get("JobId") == job_id), None)
    except Exception:
        target = None
    if not isinstance(target, str) or not target:
        return {"job_id": job_id, "warnings": [
            f"The folder this job renders to could not be read, so it was not checked. It may come from the preset "
            f"{preset!r}. Set a TargetDir and queue the job again to be sure of it."]}
    try:
        output_paths.confine_output_path(target, field="TargetDir", kind="dir")
    except output_paths.OutputPathRefused as exc:
        try:
            removed = bool(project.DeleteRenderJob(job_id))
        except Exception:
            removed = False
        raise output_paths.OutputPathRefused(
            f"The render preset {preset!r} was loaded, and the job would render to its folder. {exc} "
            + ("The job was taken out of the queue again." if removed else
               f"The job {job_id} is still in the render queue: delete it.")
            + " Set a TargetDir with the render settings, then queue the job.") from exc
    return {"job_id": job_id, "target_dir": target}


def quick_export_upload_preview(preset: Any, target_dir: Any = None) -> Dict[str, Any]:
    """What a confirm token for a Quick Export with EnableUpload agrees to.

    The scripting API names no upload service: the Quick Export preset decides
    it (YouTube, Vimeo, Frame.io, ...), with the account Resolve is signed in
    to. So the preview names the preset as the destination, and the token is
    bound to it.
    """
    return {
        "operation": "quick_export with EnableUpload",
        "warning": "Renders the current timeline and uploads it to an internet service.",
        "preset": preset,
        "upload_destination": (
            f"the service the Quick Export preset {preset!r} uploads to, "
            "with the account DaVinci Resolve is signed in to"
        ),
        "target_dir": target_dir,
    }
