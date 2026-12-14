"""DaVinci Resolve cloud project helpers.

Mirrors the four documented ProjectManager cloud methods at docs lines 138-145
and the {cloudSettings} dict spec at lines 576-594. Maps user-friendly snake_case
arguments to the resolve.CLOUD_SETTING_* / CLOUD_SYNC_* constants required by
the Resolve scripting API. Each one saves the open project first (project_switch).
"""

import logging
from typing import Any, Dict, Optional

from src.utils import project_switch
from src.utils.bool_params import recognised_bool
from src.utils.enum_settings import Constant, enum_settings
from src.utils.resolve_probe import has_method

logger = logging.getLogger("davinci-resolve-mcp.cloud_operations")


_SYNC_MODE_SUFFIXES = {
    "none": "NONE",
    "proxy_only": "PROXY_ONLY",
    "proxy-only": "PROXY_ONLY",
    "proxy_and_orig": "PROXY_AND_ORIG",
    "proxy-and-orig": "PROXY_AND_ORIG",
}


def _build_cloud_settings(
    resolve_obj,
    project_name: Optional[str] = None,
    project_media_path: Optional[str] = None,
    is_collab: Optional[bool] = None,
    sync_mode: Optional[str] = None,
    is_camera_access: Optional[bool] = None,
):
    """Build the {cloudSettings} dict for ProjectManager cloud methods.

    Returns (settings_dict, None) on success or (None, error_dict) on validation
    failure. Per docs lines 576-594, all keys default on the Resolve side; we only
    include keys the caller explicitly set.
    """
    settings: Dict[Any, Any] = {}
    for name, value in (("is_collab", is_collab), ("is_camera_access", is_camera_access)):
        if value is not None and recognised_bool(value) is None:
            return None, {"error": f"{name} must be true or false, got {value!r}"}
    if project_name is not None:
        settings["CLOUD_SETTING_PROJECT_NAME"] = project_name
    if project_media_path is not None:
        settings["CLOUD_SETTING_PROJECT_MEDIA_PATH"] = project_media_path
    if is_collab is not None:
        settings["CLOUD_SETTING_IS_COLLAB"] = recognised_bool(is_collab)
    if sync_mode is not None:
        suffix = _SYNC_MODE_SUFFIXES.get(str(sync_mode).strip().lower())
        if not suffix:
            valid = sorted(set(_SYNC_MODE_SUFFIXES.keys()))
            return None, {"error": f"Unknown sync_mode '{sync_mode}'. Valid: {valid}"}
        settings["CLOUD_SETTING_SYNC_MODE"] = Constant(f"CLOUD_SYNC_{suffix}")
    if is_camera_access is not None:
        settings["CLOUD_SETTING_IS_CAMERA_ACCESS"] = recognised_bool(is_camera_access)
    return enum_settings(resolve_obj, settings)


def _project_manager(resolve_obj, method_name: str):
    """Look up the project manager and confirm a Resolve method exists.

    Returns (pm, None) on success or (None, error_dict) on failure.
    """
    if resolve_obj is None:
        return None, {"success": False, "error": "Not connected to DaVinci Resolve"}
    pm = resolve_obj.GetProjectManager()
    if not pm:
        return None, {"success": False, "error": "Failed to get Project Manager"}
    if not has_method(pm, method_name):
        return None, {
            "success": False,
            "error": f"{method_name} not available in this version of DaVinci Resolve",
        }
    return pm, None


def _refused(result) -> Dict[str, Any]:
    logger.error("%s", result.message)
    return {"success": False, "error": result.text}


def _opened(result) -> Dict[str, Any]:
    if not result.ok:
        return _refused(result)
    return {"success": True, "project_name": result.name, "project_id": result.uid, **result.note()}


def create_cloud_project(
    resolve_obj,
    project_name: Optional[str] = None,
    project_media_path: Optional[str] = None,
    is_collab: Optional[bool] = None,
    sync_mode: Optional[str] = None,
    is_camera_access: Optional[bool] = None,
) -> Dict[str, Any]:
    """Create a cloud project. Mirrors ProjectManager.CreateCloudProject({cloudSettings})."""
    pm, err = _project_manager(resolve_obj, "CreateCloudProject")
    if err:
        return err
    settings, settings_err = _build_cloud_settings(
        resolve_obj, project_name, project_media_path, is_collab, sync_mode, is_camera_access,
    )
    if settings_err:
        return settings_err
    return _opened(project_switch.switch_project(
        pm, lambda: pm.CreateCloudProject(settings), "create the cloud project"))


def load_cloud_project(
    resolve_obj,
    project_name: Optional[str] = None,
    project_media_path: Optional[str] = None,
    sync_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Load a cloud project. Mirrors ProjectManager.LoadCloudProject({cloudSettings}).

    Per docs line 585, only PROJECT_NAME, PROJECT_MEDIA_PATH, and SYNC_MODE are
    honoured; subsequent loads on the same system honour only PROJECT_NAME.
    """
    pm, err = _project_manager(resolve_obj, "LoadCloudProject")
    if err:
        return err
    settings, settings_err = _build_cloud_settings(
        resolve_obj, project_name=project_name,
        project_media_path=project_media_path, sync_mode=sync_mode,
    )
    if settings_err:
        return settings_err
    return _opened(project_switch.switch_project(
        pm, lambda: pm.LoadCloudProject(settings), "load the cloud project"))


def import_cloud_project(
    resolve_obj,
    file_path: str,
    project_name: Optional[str] = None,
    project_media_path: Optional[str] = None,
    is_collab: Optional[bool] = None,
    sync_mode: Optional[str] = None,
    is_camera_access: Optional[bool] = None,
) -> Dict[str, Any]:
    """Import a cloud project. Mirrors ProjectManager.ImportCloudProject(filePath, {cloudSettings})."""
    pm, err = _project_manager(resolve_obj, "ImportCloudProject")
    if err:
        return err
    if not file_path:
        return {"success": False, "error": "file_path is required"}
    settings, settings_err = _build_cloud_settings(
        resolve_obj, project_name, project_media_path, is_collab, sync_mode, is_camera_access,
    )
    if settings_err:
        return settings_err
    done = project_switch.add_project(
        pm, lambda: pm.ImportCloudProject(file_path, settings), "import the cloud project")
    if not done.ok:
        return _refused(done)
    return {"success": True, "open_project": done.name, **done.note()}


def restore_cloud_project(
    resolve_obj,
    folder_path: str,
    project_name: Optional[str] = None,
    project_media_path: Optional[str] = None,
    is_collab: Optional[bool] = None,
    sync_mode: Optional[str] = None,
    is_camera_access: Optional[bool] = None,
) -> Dict[str, Any]:
    """Restore a cloud project. Mirrors ProjectManager.RestoreCloudProject(folderPath, {cloudSettings})."""
    pm, err = _project_manager(resolve_obj, "RestoreCloudProject")
    if err:
        return err
    if not folder_path:
        return {"success": False, "error": "folder_path is required"}
    settings, settings_err = _build_cloud_settings(
        resolve_obj, project_name, project_media_path, is_collab, sync_mode, is_camera_access,
    )
    if settings_err:
        return settings_err
    done = project_switch.add_project(
        pm, lambda: pm.RestoreCloudProject(folder_path, settings), "restore the cloud project")
    if not done.ok:
        return _refused(done)
    return {"success": True, "open_project": done.name, **done.note()}
