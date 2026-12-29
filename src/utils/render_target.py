"""Render TargetDir validation shared by the compound and granular servers.

`Project.SetRenderSettings` takes a TargetDir that does not exist and answers
True. Waiting until `AddRenderJob` to find out can open a blocking dialog
(#368, #499). A partial settings update needs no folder, but queuing does.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from src.utils.render_settings import settings_were_read
from src.utils.resolve_probe import has_method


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


# Most builds have no GetRenderSettings. Remember only folders this server
# successfully set. A preset can change the folder without telling us where.
_preset_in_use: Dict[str, str] = {}
_target_dirs: Dict[str, str] = {}


def forget_targets() -> None:
    """Unsaved settings may be lost on reconnect. Keep checking preset folders."""
    _target_dirs.clear()


def _project_key(project: Any) -> str:
    try:
        uid = project.GetUniqueId()
        return uid.strip() if isinstance(uid, str) else ""
    except Exception:
        return ""


def forget_target(project: Any) -> str:
    """Discard a previous folder when a change could have replaced it."""
    key = _project_key(project)
    if key:
        _target_dirs.pop(key, None)
    else:
        # If the id lookup failed we cannot tell which record is now stale.
        _target_dirs.clear()
    return key


def note_preset_loaded(project: Any, preset: Any) -> None:
    key = forget_target(project)
    _preset_in_use[key] = str(preset)


def observe_target(project: Any, target: Any, key: Optional[str] = None) -> None:
    """A read can disprove a remembered folder, never authorize a new one."""
    if not _target_dirs:
        return
    if key is None:
        key = _project_key(project)
    if not key:
        forget_targets()
    elif target != _target_dirs.get(key):
        _target_dirs.pop(key, None)


def read_settings(project: Any, key: Optional[str] = None) -> Any:
    """Reconcile every settings read, including temporary edits and restores."""
    settings = project.GetRenderSettings()
    if settings_were_read(settings):
        observe_target(project, settings.get("TargetDir"), key)
    return settings


def note_settings_applied(project: Any, settings: Any, *, readback: Any = None) -> None:
    """A folder the caller named, and that was checked, replaced the preset's."""
    if not isinstance(settings, dict) or "TargetDir" not in settings:
        return
    key = forget_target(project)
    target = settings["TargetDir"]
    if settings_were_read(readback) and readback.get("TargetDir") != target:
        return
    if key and isinstance(target, str) and target.strip():
        _target_dirs[key] = target
        _preset_in_use.pop(key, None)


class TargetDirRequired(ValueError):
    """No job was queued. Calling AddRenderJob itself can block Resolve (#499)."""


def _preset_source(key: str) -> Optional[str]:
    if key and key in _preset_in_use:
        return f"render preset {_preset_in_use[key]!r}"
    # An id read failed when loading or queuing. Still allow approved folders,
    # but do not assume the user picked the folder on the Deliver page.
    if key not in _target_dirs and ("" in _preset_in_use or (not key and _preset_in_use)):
        return "render preset with an unknown project"
    return None


def _check_target(project: Any, key: str, preset: Optional[str]) -> None:
    """An earlier job's folder says nothing about the current Deliver settings."""
    from src.utils import output_paths
    from src.utils.resolve_connection import configured_remote_host
    from src.utils.resolve_observer import _ask_disk

    try:
        settings = read_settings(project, key) if has_method(project, "GetRenderSettings") else None
    except Exception:
        settings = None
    remembered = _target_dirs.get(key)
    target = settings.get("TargetDir") if settings_were_read(settings) else remembered
    if not isinstance(target, str) or not target.strip():
        raise TargetDirRequired("No job queued. The current render TargetDir is unset or cannot be verified.")

    # Even isdir can contact a Windows share. Check policy first and bound the
    # entire disk operation. A local folder picked in Resolve needs no approval.
    remote = configured_remote_host() is not None
    network = os.name == "nt" and target.replace("/", "\\").startswith("\\\\")
    confined = preset is not None or target == remembered or network
    if remote and not confined:
        return

    def check():
        if confined:
            try:
                output_paths.confine_output_path(target, field="TargetDir", kind="dir")
            except output_paths.OutputPathRefused as exc:
                return exc
        return remote or os.path.isdir(target)

    _, result = _ask_disk(target, check)
    if isinstance(result, output_paths.OutputPathRefused):
        source = f"The folder may come from a {preset}. " if preset else ""
        raise output_paths.OutputPathRefused(
            f"No job queued. {source}{result} Set a TargetDir with the render settings, then queue the job.") from result
    if not result:
        raise TargetDirRequired("No job queued. The render TargetDir is missing or unreachable.")


def queue_job(project: Any) -> Dict[str, Any]:
    """AddRenderJob: {job_id[, target_dir, warnings]}, with job_id empty when Resolve queued none.

    After a preset was loaded here, the job's folder is read back and checked like one the
    caller named. A job outside the output folders is removed and OutputPathRefused raised.
    """
    key = _project_key(project)
    preset = _preset_source(key)
    _check_target(project, key, preset)
    job_id = project.AddRenderJob()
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
            f"The folder this job renders to could not be read, so it was not checked. It may come from a "
            f"{preset}. Set a TargetDir and queue the job again to be sure of it."]}
    try:
        output_paths.confine_output_path(target, field="TargetDir", kind="dir")
    except output_paths.OutputPathRefused as exc:
        try:
            removed = bool(project.DeleteRenderJob(job_id))
        except Exception:
            removed = False
        raise output_paths.OutputPathRefused(
            f"The job would render to a folder from a {preset}. {exc} "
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
