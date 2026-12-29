"""Project, render, cache, cloud, and project-property tools."""

from src.granular.common import *  # noqa: F401,F403
from src.granular.compound import compound
from src.utils.page_lock import restoring_page
from src.utils import project_switch
from src.utils.project_cleanup import save_project_if_safe, stop_render_before_close
from src.utils.bool_params import coerce_bool
from src.utils.cloud_operations import load_cloud_project as open_cloud_project
from src.utils.output_paths import OutputPathRefused
from src.utils.quick_export import run_quick_export
from src.utils.render_settings import coerce_bools
from src.utils.render_start import StartRefused, TargetMissing, start_render
from src.utils.render_target import (
    TargetDirRequired,
    confine_render_output,
    missing_target_dir,
    missing_target_dir_message,
    note_preset_loaded,
    note_settings_applied,
    queue_job,
    quick_export_upload_preview,
)

resolve = ResolveProxy()


def _added(result, **kept) -> Dict[str, Any]:
    """Reply for a project import, restore or database switch."""
    if not result.ok:
        return {"success": False, "error": result.text, **kept}
    return {"success": True, **kept, **result.note()}


def _change_folder(pm, method, *args, **kept) -> Dict[str, Any]:
    """Navigate the Project Manager, and read back where it is."""
    written: Dict[str, Any] = {}

    def call():
        written.update(_write(pm, method, *args))
        return written["success"]
    answer = _added(project_switch.change_folder(pm, call), **kept)
    return {**answer, **{key: written[key] for key in ("verified", "unverified") if key in written}}


@mcp.resource("resolve://projects")
def list_projects() -> List[str]:
    """List all available projects in the current database."""
    project_manager = get_project_manager()
    if not project_manager:
        return ["Error: Failed to get Project Manager"]
    
    projects = project_manager.GetProjectListInCurrentFolder()
    
    # Filter out any empty strings that might be in the list
    return [p for p in projects if p]


@mcp.resource("resolve://current-project")
def get_current_project_name() -> str:
    """Get the name of the currently open project."""
    pm, current_project = get_current_project()
    if not current_project:
        return "No project currently open"
    
    return current_project.GetName()


@mcp.resource("resolve://project-settings")
def get_project_settings() -> Dict[str, Any]:
    """Get all project settings from the current project."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    try:
        # Get all settings
        return current_project.GetSetting('')
    except Exception as e:
        return {"error": f"Failed to get project settings: {str(e)}"}


@mcp.resource("resolve://project-setting/{setting_name}")
def get_project_setting(setting_name: str) -> Dict[str, Any]:
    """Get a specific project setting by name.
    
    Args:
        setting_name: The specific setting to retrieve.
    """
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    try:
        # Get specific setting
        value = current_project.GetSetting(setting_name)
        return {setting_name: value}
    except Exception as e:
        return {"error": f"Failed to get project setting '{setting_name}': {str(e)}"}


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def set_project_setting(setting_name: str, setting_value: Any) -> str:
    """Set a project setting to the specified value.
    
    Args:
        setting_name: The name of the setting to change
        setting_value: The new value for the setting (can be string, integer, float, or boolean)
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    try:
        # Convert setting_value to string if it's not already
        if not isinstance(setting_value, str):
            setting_value = str(setting_value)
            
        # Try to determine if this should be a numeric value
        # DaVinci Resolve sometimes expects numeric values for certain settings
        try:
            # Check if it's a number in string form
            if setting_value.isdigit() or (setting_value.startswith('-') and setting_value[1:].isdigit()):
                # It's an integer
                numeric_value = int(setting_value)
                # Try with numeric value first
                result = _write(current_project, "SetSetting", setting_name, numeric_value)
                if result["success"]:
                    return _sentence(result, f"Successfully set project setting '{setting_name}' "
                                             f"to numeric value {numeric_value}", "")
            elif '.' in setting_value and setting_value.replace('.', '', 1).replace('-', '', 1).isdigit():
                # It's a float
                numeric_value = float(setting_value)
                # Try with float value
                result = _write(current_project, "SetSetting", setting_name, numeric_value)
                if result["success"]:
                    return _sentence(result, f"Successfully set project setting '{setting_name}' "
                                             f"to numeric value {numeric_value}", "")
        except (ValueError, TypeError):
            # Not a number or conversion failed, continue with string value
            pass
            
        # Fall back to string value if numeric didn't work or wasn't applicable
        return _sentence(_write(current_project, "SetSetting", setting_name, setting_value),
                         f"Successfully set project setting '{setting_name}' to '{setting_value}'",
                         f"Failed to set project setting '{setting_name}'")
    except Exception as e:
        return f"Error setting project setting: {str(e)}"


@mcp.tool()
def open_project(name: str) -> str:
    """Open a project by name.

    Saves the open project first. Refuses, changing nothing, when it cannot be saved, is
    rendering, or is a never-saved "Untitled Project" that is not empty.

    Args:
        name: The name of the project to open
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    
    if not name:
        return "Error: Project name cannot be empty"
    
    project_manager = resolve.GetProjectManager()
    if not project_manager:
        return "Error: Failed to get Project Manager"
    
    # Check if project exists
    projects = project_manager.GetProjectListInCurrentFolder()
    if projects is None:
        return "Error: Resolve did not list its projects"
    if name not in projects:
        return f"Error: Project '{name}' not found. Available projects: {', '.join(projects)}"
    
    result = project_switch.switch_project(
        project_manager, lambda: project_manager.LoadProject(name), f"open {name!r}", name=name)
    return f"Successfully opened project '{name}'" if result.ok else f"Error: {result.text}"


@mcp.tool()
def create_project(name: str, media_location_path: Optional[str] = None) -> str:
    """Create a new project with the given name, and open it.

    Saves the open project first. Refuses, changing nothing, when it cannot be saved, is
    rendering, or is a never-saved "Untitled Project" that is not empty.

    Args:
        name: The name for the new project
        media_location_path: Optional project media location path (Resolve 20.2.2+).
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    
    if not name:
        return "Error: Project name cannot be empty"
    
    project_manager = resolve.GetProjectManager()
    if not project_manager:
        return "Error: Failed to get Project Manager"
    
    # Check if project already exists
    projects = project_manager.GetProjectListInCurrentFolder()
    if projects is None:
        return "Error: Resolve did not list its projects"
    if name in projects:
        return f"Error: Project '{name}' already exists"
    
    if media_location_path:
        version = resolve.GetVersion() or [0]
        if version[0] < 20 or (version[0] == 20 and len(version) > 2 and (version[1], version[2]) < (2, 2)):
            return "Error: ProjectManager.CreateProject media_location_path requires DaVinci Resolve 20.2.2+"
    args = (name, media_location_path) if media_location_path else (name,)
    result = project_switch.switch_project(
        project_manager, lambda: project_manager.CreateProject(*args), f"create {name!r}", name=name)
    return f"Successfully created project '{name}'" if result.ok else f"Error: {result.text}"


@mcp.tool()
def save_project() -> str:
    """Save the current project.

    Note that DaVinci Resolve typically auto-saves projects, so this may not be necessary.
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"

    project_name = current_project.GetName()

    # SaveProject() exists only on ProjectManager. The previous fallback chain
    # tried Project.SaveProject() (no such method) and then referenced an
    # undefined module-level `project_manager`, so every path raised NameError
    # and the tool never saved.
    try:
        outcome = save_project_if_safe(pm)
        if outcome["saved"]:
            logger.info(f"Project '{project_name}' saved")
            return _sentence({"success": True, "unverified": READBACKS["SaveProject"]},
                             f"Successfully saved project '{project_name}'", "")
        if outcome["skipped"]:
            return (f"Error: nothing was saved: {outcome['reason']}. If it holds work, save it by hand "
                    "in Resolve first.")
        if outcome["reason"]:
            return f"Error saving project: {outcome['reason']}"
        return (f"Error: Resolve declined to save project '{project_name}' "
                "(ProjectManager.SaveProject returned False)")
    except Exception as e:
        logger.error(f"Error saving project: {str(e)}")
        return f"Error saving project: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def close_project() -> str:
    """Save and close the current project.

    Saves the open project first. Refuses, changing nothing, when it cannot be saved, is
    rendering, or is a never-saved "Untitled Project" that is not empty.
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    pm = resolve.GetProjectManager()
    if not pm:
        return "Error: Failed to get Project Manager"
    result = project_switch.close_open_project(pm)
    if not result.ok:
        return f"Error: {result.text}"
    return f"Successfully closed project '{result.name}'"


@mcp.resource("resolve://cache/settings")
def get_cache_settings() -> Dict[str, Any]:
    """Get current cache settings from the project."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    try:
        # Get all cache-related settings
        settings = {}
        cache_keys = [
            "CacheMode", 
            "CacheClipMode",
            "OptimizedMediaMode",
            "ProxyMode", 
            "ProxyQuality",
            "TimelineCacheMode",
            "LocalCachePath",
            "NetworkCachePath"
        ]
        
        for key in cache_keys:
            value = current_project.GetSetting(key)
            settings[key] = value
            
        return settings
    except Exception as e:
        return {"error": f"Failed to get cache settings: {str(e)}"}


@mcp.tool()
@granular_destructive_op()
def set_cache_mode(mode: str) -> str:
    """Set cache mode for the current project.
    
    Args:
        mode: Cache mode to set. Options: 'auto', 'on', 'off'
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    # Validate mode
    valid_modes = ["auto", "on", "off"]
    mode = mode.lower()
    if mode not in valid_modes:
        return f"Error: Invalid cache mode. Must be one of: {', '.join(valid_modes)}"
    
    # Convert mode to API value
    mode_map = {
        "auto": "0",
        "on": "1",
        "off": "2"
    }
    
    try:
        return _sentence(_write(current_project, "SetSetting", "CacheMode", mode_map[mode]),
                         f"Successfully set cache mode to '{mode}'",
                         f"Failed to set cache mode to '{mode}'")
    except Exception as e:
        return f"Error setting cache mode: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_optimized_media_mode(mode: str) -> str:
    """Set optimized media mode for the current project.
    
    Args:
        mode: Optimized media mode to set. Options: 'auto', 'on', 'off'
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    # Validate mode
    valid_modes = ["auto", "on", "off"]
    mode = mode.lower()
    if mode not in valid_modes:
        return f"Error: Invalid optimized media mode. Must be one of: {', '.join(valid_modes)}"
    
    # Convert mode to API value
    mode_map = {
        "auto": "0",
        "on": "1",
        "off": "2"
    }
    
    try:
        return _sentence(_write(current_project, "SetSetting", "OptimizedMediaMode", mode_map[mode]),
                         f"Successfully set optimized media mode to '{mode}'",
                         f"Failed to set optimized media mode to '{mode}'")
    except Exception as e:
        return f"Error setting optimized media mode: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_proxy_mode(mode: str) -> str:
    """Set proxy media mode for the current project.
    
    Args:
        mode: Proxy mode to set. Options: 'auto', 'on', 'off'
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    # Validate mode
    valid_modes = ["auto", "on", "off"]
    mode = mode.lower()
    if mode not in valid_modes:
        return f"Error: Invalid proxy mode. Must be one of: {', '.join(valid_modes)}"
    
    # Convert mode to API value
    mode_map = {
        "auto": "0",
        "on": "1",
        "off": "2"
    }
    
    try:
        return _sentence(_write(current_project, "SetSetting", "ProxyMode", mode_map[mode]),
                         f"Successfully set proxy mode to '{mode}'",
                         f"Failed to set proxy mode to '{mode}'")
    except Exception as e:
        return f"Error setting proxy mode: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_proxy_quality(quality: str) -> str:
    """Set proxy media quality for the current project.
    
    Args:
        quality: Proxy quality to set. Options: 'quarter', 'half', 'threeQuarter', 'full'
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    # Validate quality
    valid_qualities = ["quarter", "half", "threeQuarter", "full"]
    if quality not in valid_qualities:
        return f"Error: Invalid proxy quality. Must be one of: {', '.join(valid_qualities)}"
    
    # Convert quality to API value
    quality_map = {
        "quarter": "0",
        "half": "1",
        "threeQuarter": "2",
        "full": "3"
    }
    
    try:
        return _sentence(_write(current_project, "SetSetting", "ProxyQuality", quality_map[quality]),
                         f"Successfully set proxy quality to '{quality}'",
                         f"Failed to set proxy quality to '{quality}'")
    except Exception as e:
        return f"Error setting proxy quality: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_cache_path(path_type: str, path: str) -> str:
    """Set cache file path for the current project.
    
    Args:
        path_type: Type of cache path to set. Options: 'local', 'network'
        path: File system path for the cache
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    # Validate path_type
    valid_path_types = ["local", "network"]
    path_type = path_type.lower()
    if path_type not in valid_path_types:
        return f"Error: Invalid path type. Must be one of: {', '.join(valid_path_types)}"
    
    # Check if directory exists
    if not os.path.exists(path):
        return f"Error: Path '{path}' does not exist"
    
    setting_key = "LocalCachePath" if path_type == "local" else "NetworkCachePath"
    
    try:
        return _sentence(_write(current_project, "SetSetting", setting_key, path),
                         f"Successfully set {path_type} cache path to '{path}'",
                         f"Failed to set {path_type} cache path to '{path}'")
    except Exception as e:
        return f"Error setting cache path: {str(e)}"



@mcp.tool()
def create_cloud_project_tool(
    project_name: Optional[str] = None,
    project_media_path: Optional[str] = None,
    is_collab: Optional[bool] = None,
    sync_mode: Optional[str] = None,
    is_camera_access: Optional[bool] = None,
) -> Dict[str, Any]:
    """Create a new cloud project.

    Mirrors ProjectManager.CreateCloudProject({cloudSettings}) per docs lines 138, 576-594.

    Args:
        project_name: maps to resolve.CLOUD_SETTING_PROJECT_NAME (required for create).
        project_media_path: maps to resolve.CLOUD_SETTING_PROJECT_MEDIA_PATH (required for create).
        is_collab: maps to resolve.CLOUD_SETTING_IS_COLLAB.
        sync_mode: 'none', 'proxy_only' (default), or 'proxy_and_orig' — maps to resolve.CLOUD_SYNC_*.
        is_camera_access: maps to resolve.CLOUD_SETTING_IS_CAMERA_ACCESS.
    """
    return create_cloud_project(get_resolve(), project_name=project_name,
                                project_media_path=project_media_path, is_collab=is_collab,
                                sync_mode=sync_mode, is_camera_access=is_camera_access)


@mcp.tool()
@granular_destructive_op()
def load_cloud_project_tool(
    project_name: Optional[str] = None,
    project_media_path: Optional[str] = None,
    sync_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Load a cloud project.

    Mirrors ProjectManager.LoadCloudProject({cloudSettings}). Per docs line 585,
    only project_name, project_media_path, and sync_mode are honoured.

    Args:
        project_name: required.
        project_media_path: required.
        sync_mode: 'none', 'proxy_only', or 'proxy_and_orig'.
    """
    return open_cloud_project(get_resolve(), project_name=project_name,
                              project_media_path=project_media_path, sync_mode=sync_mode)


@mcp.tool()
def import_cloud_project_tool(
    file_path: str,
    project_name: Optional[str] = None,
    project_media_path: Optional[str] = None,
    is_collab: Optional[bool] = None,
    sync_mode: Optional[str] = None,
    is_camera_access: Optional[bool] = None,
) -> Dict[str, Any]:
    """Import a cloud project from a file.

    Mirrors ProjectManager.ImportCloudProject(filePath, {cloudSettings}).

    Args:
        file_path: absolute path to the cloud project file (required).
        project_name, project_media_path, is_collab, sync_mode, is_camera_access:
            cloudSettings dict keys; same semantics as create_cloud_project_tool.
    """
    return import_cloud_project(get_resolve(), file_path=file_path,
                                project_name=project_name, project_media_path=project_media_path,
                                is_collab=is_collab, sync_mode=sync_mode,
                                is_camera_access=is_camera_access)


@mcp.tool()
def restore_cloud_project_tool(
    folder_path: str,
    project_name: Optional[str] = None,
    project_media_path: Optional[str] = None,
    is_collab: Optional[bool] = None,
    sync_mode: Optional[str] = None,
    is_camera_access: Optional[bool] = None,
) -> Dict[str, Any]:
    """Restore a cloud project from a folder.

    Mirrors ProjectManager.RestoreCloudProject(folderPath, {cloudSettings}).

    Args:
        folder_path: absolute path to the cloud project folder (required).
        project_name, project_media_path, is_collab, sync_mode, is_camera_access:
            cloudSettings dict keys; same semantics as create_cloud_project_tool.
    """
    return restore_cloud_project(get_resolve(), folder_path=folder_path,
                                 project_name=project_name, project_media_path=project_media_path,
                                 is_collab=is_collab, sync_mode=sync_mode,
                                 is_camera_access=is_camera_access)


@mcp.resource("resolve://project/properties")
def get_project_properties_endpoint() -> Dict[str, Any]:
    """Get all project properties for the current project."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    return get_all_project_properties(current_project)


@mcp.resource("resolve://project/property/{property_name}")
def get_project_property_endpoint(property_name: str) -> Dict[str, Any]:
    """Get a specific project property value.
    
    Args:
        property_name: Name of the property to get
    """
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    value = get_project_property(current_project, property_name)
    return {property_name: value}


@mcp.tool()
@granular_destructive_op()
def set_project_property_tool(property_name: str, property_value: Any) -> str:
    """Set a project property value.
    
    Args:
        property_name: Name of the property to set
        property_value: Value to set for the property
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    result = set_project_property(current_project, property_name, property_value)
    
    return _sentence(result, f"Successfully set project property '{property_name}' to '{property_value}'",
                     f"Failed to set project property '{property_name}'")


@mcp.resource("resolve://project/timeline-format")
def get_timeline_format() -> Dict[str, Any]:
    """Get timeline format settings for the current project."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    return get_timeline_format_settings(current_project)


@mcp.tool()
@granular_destructive_op()
def set_timeline_format_tool(width: int, height: int, frame_rate: float, interlaced: bool = False) -> str:
    """Set timeline format (resolution and frame rate).
    
    Args:
        width: Timeline width in pixels
        height: Timeline height in pixels
        frame_rate: Timeline frame rate
        interlaced: Whether the timeline should use interlaced processing
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    result = set_timeline_format(current_project, width, height, frame_rate, interlaced)
    
    interlace_status = "interlaced" if interlaced else "progressive"
    return _sentence(
        result["writes"].values(),
        f"Successfully set timeline format to {width}x{height} at {frame_rate} fps ({interlace_status})",
        f"Failed to set timeline format: Resolve did not set {', '.join(result['failed'])}; "
        f"changed: {', '.join(result['set']) or 'nothing'}")


@mcp.resource("resolve://project/superscale")
def get_superscale_settings_endpoint() -> Dict[str, Any]:
    """Get SuperScale settings for the current project."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    return get_superscale_settings(current_project)


@mcp.tool()
@granular_destructive_op()
def set_superscale_settings_tool(enabled: bool, quality: int = 0) -> str:
    """Set SuperScale settings for the current project.
    
    Args:
        enabled: Whether SuperScale is enabled
        quality: 0 for Auto, or 2, 3 or 4 for that multiplier
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    result = set_superscale_settings(current_project, enabled, quality)
    
    done = (f"Successfully enabled SuperScale ({'Auto' if quality == 0 else f'{quality}x'})" if enabled
            else "Successfully disabled SuperScale")
    return _sentence(result, done, "Failed to set SuperScale settings (quality is 0 for Auto, or 2, 3 or 4)")


@mcp.resource("resolve://project/color-settings")
def get_color_settings_endpoint() -> Dict[str, Any]:
    """Get color science and color space settings for the current project."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    return get_color_settings(current_project)


@mcp.tool()
@granular_destructive_op()
def set_color_science_mode_tool(mode: str) -> str:
    """Set color science mode for the current project.
    
    Args:
        mode: Color science mode ('YRGB', 'YRGB Color Managed', 'ACEScct', or numeric value)
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    result = set_color_science_mode(current_project, mode)
    
    return _sentence(result, f"Successfully set color science mode to '{mode}'",
                     f"Failed to set color science mode to '{mode}'")


@mcp.tool()
@granular_destructive_op()
def set_color_space_tool(color_space: str, gamma: Optional[str] = None) -> str:
    """Set the timeline color space.
    
    Args:
        color_space: Timeline color space, as Resolve lists it (e.g., 'Rec.709 (Scene)', 'Rec.2020')
        gamma: Refused: the name of Resolve's separate gamma setting is not known here
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    if gamma is not None:
        return ("Error: gamma cannot be set here, and nothing was changed. Leave it out, or set it "
                "in Project Settings > Color Management")

    result = set_color_space(current_project, color_space)
    
    return _sentence(result, f"Successfully set timeline color space to '{color_space}'",
                     "Failed to set timeline color space")


@mcp.resource("resolve://project/metadata")
def get_project_metadata_endpoint() -> Dict[str, Any]:
    """Get metadata for the current project."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    return get_project_metadata(current_project)


@mcp.resource("resolve://project/info")
def get_project_info_endpoint() -> Dict[str, Any]:
    """Get comprehensive information about the current project."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    return get_project_info(current_project)


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def archive_project(project_name: str, archive_path: str, archive_src_media: bool = False,
                    archive_render_cache: bool = False, archive_proxy_media: bool = False,
                    acknowledge_trap: bool = False, overwrite: bool = False) -> Dict[str, Any]:
    """Archive a project to a file. On Resolve 21.1.0.14 this never produces an archive.

    Measured: with source media and proxies off, ArchiveProject returns False and
    writes nothing, open or closed. With either on it crashes Resolve and loses
    unsaved work in the open project. So every flag defaults off, and the two
    crashing flags are refused unless acknowledge_trap is true. The result
    reports what the native call returned. See src/utils/archive_guard.py.

    Args:
        project_name: Name of the project to archive.
        archive_path: Absolute path for the archive (.dra).
        archive_src_media: Include source media. Crashes Resolve 21.1.0.14. Default: False.
        archive_render_cache: Include render cache. Default: False.
        archive_proxy_media: Include proxy media. Crashes Resolve 21.1.0.14. Default: False.
        acknowledge_trap: Must be true to send either crashing flag.
        overwrite: Replace an existing file. Default: False.
    """
    from src.utils import archive_guard
    flags, flag_err = archive_guard.read_flags({
        "src_media": archive_src_media, "render_cache": archive_render_cache,
        "proxy_media": archive_proxy_media})
    if flag_err:
        return {"error": flag_err}
    if not acknowledge_trap:
        refused = archive_guard.crash_refusal("granular", "archive_project", flags)
        if refused:
            return refused
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    archive_path, refused = confined_output(archive_path, field="archive_path", overwrite=overwrite)
    if refused:
        return refused
    os.makedirs(os.path.dirname(archive_path), exist_ok=True)
    native = pm.ArchiveProject(project_name, archive_path, flags["src_media"],
                               flags["render_cache"], flags["proxy_media"])
    return archive_guard.outcome(native, flags, project_name=project_name,
                                 archive_path=archive_path)


@mcp.tool()
@granular_destructive_op()
def delete_project(project_name: str, close_current: bool = False) -> Dict[str, Any]:
    """Delete a project from the current database. WARNING: This is irreversible.

    Args:
        project_name: Name of the project to delete.
        close_current: The open project is refused unless this is true, which saves
            it, closes it and then deletes it.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    # DeleteProject is flaky (silently returns False when the target is/was
    # current, transient first-attempt failures); route through the retry+switch
    # guard (#19).
    deleted: Dict[str, Any] = {}

    def delete():
        deleted.update(project_switch.delete_project(pm, project_name, close_current=coerce_bool(close_current)))
        return deleted.get("success")
    result = _with_error(checked_write(delete, "DeleteProject", pm, project_name), "DeleteProject")
    refused = deleted.get("refused")
    if refused:
        return {"success": False, "project_name": project_name, "error": refused.text}
    return {**result, "project_name": project_name, "delete_detail": deleted}


@mcp.tool()
def create_project_folder(folder_name: str) -> Dict[str, Any]:
    """Create a new folder in the current project folder location.

    Args:
        folder_name: Name of the folder to create.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    return _write(pm, "CreateFolder", folder_name, folder_name=folder_name)


@mcp.tool()
@granular_destructive_op()
def delete_project_folder(folder_name: str) -> Dict[str, Any]:
    """Delete a folder from the current project folder location.

    Args:
        folder_name: Name of the folder to delete.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    return _write(pm, "DeleteFolder", folder_name, folder_name=folder_name)


@mcp.tool()
def get_project_folder_list() -> Dict[str, Any]:
    """Get list of folders in the current project folder location."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    folders = pm.GetFolderListInCurrentFolder()
    return {"folders": folders if folders else []}


@mcp.tool()
def goto_root_project_folder() -> Dict[str, Any]:
    """Navigate to the root project folder."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    return _change_folder(pm, "GotoRootFolder")


@mcp.tool()
def goto_parent_project_folder() -> Dict[str, Any]:
    """Navigate up one level in the project folder hierarchy."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    return _change_folder(pm, "GotoParentFolder")


@mcp.tool()
def get_current_project_folder() -> Dict[str, Any]:
    """Get the name of the current project folder."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    folder = pm.GetCurrentFolder()
    return {"current_folder": folder}


@mcp.tool()
def open_project_folder(folder_name: str) -> Dict[str, Any]:
    """Open/navigate into a project folder.

    Args:
        folder_name: Name of the folder to open.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    return _change_folder(pm, "OpenFolder", folder_name, folder_name=folder_name)


@mcp.tool()
def import_project_from_file(file_path: str) -> Dict[str, Any]:
    """Import a project from a .drp file.

    Saves the open project first. Refuses, changing nothing, when it cannot be saved, is
    rendering, or is a never-saved "Untitled Project" that is not empty.

    Args:
        file_path: Absolute path to the .drp project file.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    result = project_switch.add_project(pm, lambda: pm.ImportProject(file_path), f"import {file_path!r}")
    return _added(result, file_path=file_path, open_project=result.name)


@mcp.tool()
def export_project_to_file(project_name: str, file_path: str, with_stills_and_luts: bool = True,
                           overwrite: bool = False) -> Dict[str, Any]:
    """Export a project to a .drp file.

    Args:
        project_name: Name of the project to export.
        file_path: Absolute path for the exported .drp file.
        with_stills_and_luts: Include stills and LUTs in export. Default: True.
        overwrite: Replace an existing file. Default: False.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    result, refused = native_export(
        file_path, lambda staged: pm.ExportProject(project_name, staged, with_stills_and_luts),
        field="file_path", overwrite=overwrite)
    return refused or {"success": result, "project_name": project_name, "file_path": file_path}


@mcp.tool()
def restore_project(file_path: str) -> Dict[str, Any]:
    """Restore a project from an archive (.dra) file.

    Saves the open project first. Refuses, changing nothing, when it cannot be saved, is
    rendering, or is a never-saved "Untitled Project" that is not empty.

    Args:
        file_path: Absolute path to the .dra archive file.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    result = project_switch.add_project(pm, lambda: pm.RestoreProject(file_path), f"restore {file_path!r}")
    return _added(result, file_path=file_path, open_project=result.name)


@mcp.tool()
def get_current_database() -> Dict[str, Any]:
    """Get information about the current database."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    db = pm.GetCurrentDatabase()
    return db if db else {"error": "Failed to get current database"}


@mcp.tool()
def get_database_list() -> Dict[str, Any]:
    """Get list of all available databases."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    dbs = pm.GetDatabaseList()
    return {"databases": dbs if dbs else []}


@mcp.tool()
@granular_destructive_op()
def set_current_database(db_info: Dict[str, str]) -> Dict[str, Any]:
    """Switch to a different database, which closes the open project.

    Saves the open project first. Refuses, changing nothing, when it cannot be saved, is
    rendering, or is a never-saved "Untitled Project" that is not empty.

    Args:
        db_info: Database info dict with keys 'DbType' and 'DbName'. Example: {"DbType": "Disk", "DbName": "Local Database"}
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    pm = resolve.GetProjectManager()
    if not pm:
        return {"error": "Failed to get ProjectManager"}
    return _added(project_switch.switch_database(pm, db_info), database=db_info)


@mcp.tool()
@granular_destructive_op()
def set_project_name(name: str) -> Dict[str, Any]:
    """Rename the current project.

    Args:
        name: New name for the project.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    return _write(project, "SetName", name, name=name)


@mcp.tool()
def get_timeline_by_index(index: int) -> Dict[str, Any]:
    """Get a timeline by its 1-based index.

    Args:
        index: 1-based timeline index.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    tl = project.GetTimelineByIndex(index)
    if tl:
        return {"name": tl.GetName(), "start_frame": tl.GetStartFrame(), "end_frame": tl.GetEndFrame(), "unique_id": tl.GetUniqueId()}
    return {"error": f"No timeline at index {index}"}


@mcp.tool()
def get_project_preset_list() -> Dict[str, Any]:
    """Get list of available project presets."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    presets = project.GetPresetList()
    return {"presets": presets if presets else []}


@mcp.tool()
@granular_destructive_op()
def set_project_preset(preset_name: str) -> Dict[str, Any]:
    """Apply a project preset to the current project.

    Args:
        preset_name: Name of the preset to apply.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    return _write(project, "SetPreset", preset_name, preset_name=preset_name)


@mcp.tool()
@granular_destructive_op()
def delete_render_job(job_id: str) -> Dict[str, Any]:
    """Delete a specific render job by its ID.

    Args:
        job_id: The unique ID of the render job to delete.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    return _write(project, "DeleteRenderJob", job_id, job_id=job_id)


@mcp.tool()
def get_render_job_list() -> Dict[str, Any]:
    """Get list of all render jobs in the queue."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    jobs = project.GetRenderJobList()
    return {"render_jobs": jobs if jobs else []}


@mcp.tool()
def start_rendering_jobs(job_ids: Optional[List[str]] = None, is_interactive_mode: bool = False,
                         all: bool = False) -> Dict[str, Any]:
    """Start rendering the named jobs, or with all=True the whole queue.

    Without either, nothing starts and the refusal lists the queued jobs.

    StartRendering is state-dependent on Resolve 21.1 (api_truth
    'Project.StartRendering'): a freshly configured job can return False and
    stay Ready while an identical later job completes. Check job status and the
    output file afterwards; this tool does not retry.

    Args:
        job_ids: The job IDs to render.
        is_interactive_mode: If True, enables interactive rendering mode.
        all: True to render every job in the queue. Not together with job_ids.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    try:
        started = start_render(project, job_ids, coerce_bool(all), coerce_bool(is_interactive_mode))
        return _unread({"success": started}, "StartRendering")
    except TargetMissing as exc:
        return {"error": str(exc)}
    except StartRefused as exc:
        return {"success": False, "error": str(exc), "queued_jobs": exc.jobs}


@mcp.tool()
@granular_destructive_op()
def stop_rendering() -> Dict[str, Any]:
    """Stop the current rendering process."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    stopped = stop_render_before_close(project)
    if not stopped["safe"]:
        return {"error": "Resolve still reports a render after StopRendering. It may still be finishing: "
                         "check is_rendering_in_progress again, then look for a dialog in Resolve."}
    if stopped["was_rendering"] is None:
        return {"success": True, "verified": None, "unverified": "Resolve did not say whether it is rendering."}
    return {"success": True, "verified": True}


@mcp.tool()
def is_rendering_in_progress() -> Dict[str, Any]:
    """Check if rendering is currently in progress."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    result = project.IsRenderingInProgress()
    return {"is_rendering": bool(result)}


@mcp.tool()
@granular_destructive_op()
def load_render_preset(preset_name: str) -> Dict[str, Any]:
    """Load a render preset by name.

    Args:
        preset_name: Name of the render preset to load.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    result = _write(project, "LoadRenderPreset", preset_name, preset_name=preset_name)
    if result["success"]:
        note_preset_loaded(project, preset_name)
    return result


@mcp.tool()
def save_as_new_render_preset(preset_name: str) -> Dict[str, Any]:
    """Save current render settings as a new preset.

    Args:
        preset_name: Name for the new render preset.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    return _write(project, "SaveAsNewRenderPreset", preset_name, preset_name=preset_name)


@mcp.tool()
@granular_destructive_op()
def delete_render_preset(preset_name: str) -> Dict[str, Any]:
    """Delete a render preset.

    Args:
        preset_name: Name of the render preset to delete.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    return _write(project, "DeleteRenderPreset", preset_name, preset_name=preset_name)


@mcp.tool()
@granular_destructive_op()
def set_render_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Set render settings for the current project.

    Mirrors Project.SetRenderSettings({settings}) per docs lines 765-799.

    Args:
        settings: Dict of render settings. All documented keys are forwarded:
            SelectAllFrames (bool), MarkIn (int), MarkOut (int),
            TargetDir (str; must be an existing directory inside the output
            folders, refused before the call otherwise), CustomName (str; a name,
            not a path), UniqueFilenameStyle (0=Prefix/1=Suffix),
            ExportVideo (bool), ExportAudio (bool), FormatWidth (int),
            FormatHeight (int), FrameRate (float), PixelAspectRatio (float),
            VideoQuality (int/str), AudioCodec (str), AudioBitDepth (int),
            AudioSampleRate (int), ColorSpaceTag (str), GammaTag (str),
            ExportAlpha (bool), EncodingProfile (str), MultiPassEncode (bool),
            AlphaMode (int), NetworkOptimization (bool), ClipStartFrame (int),
            TimelineStartTimecode (str), ReplaceExistingFilesInPlace (bool),
            ExportSubtitle (bool), SubtitleFormat ("BurnIn", "EmbeddedCaptions", "SeparateFile"),
            and the Resolve 21.1 typed keys UseUniqueFilenames (bool) and
            AudioFormat (audio file extension, e.g. "wav"; documented for
            ExportVideo false). For every bool key "true"/"false" strings are
            coerced and anything else is refused before the call. A True return means the settings were taken, not
            that a render will succeed: verify job status and the output file
            after starting (see api_truth 'Project.StartRendering').
    """
    settings, bool_errors = coerce_bools(settings)
    if bool_errors:
        return {"error": "; ".join(bool_errors)}
    missing_target = missing_target_dir(settings)
    if missing_target is not None:
        return {"error": missing_target_dir_message(missing_target)}
    try:
        settings = confine_render_output(settings)
    except OutputPathRefused as exc:
        return {"error": str(exc), "code": "OUTPUT_PATH_REFUSED"}
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    result = _write(project, "SetRenderSettings", settings)
    if result["success"]:
        note_settings_applied(project, settings)
    return result


@mcp.tool()
def get_render_job_status(job_id: str) -> Dict[str, Any]:
    """Get the status of a specific render job.

    Args:
        job_id: The unique ID of the render job.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    status = project.GetRenderJobStatus(job_id)
    return status if status else {"error": f"No render job with ID {job_id}"}


@mcp.tool()
def get_render_formats() -> Dict[str, Any]:
    """Get all available render formats."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    formats = project.GetRenderFormats()
    return {"formats": formats if formats else {}}


@mcp.tool()
def get_render_codecs(format_name: str) -> Dict[str, Any]:
    """Get available codecs for a given render format.

    Args:
        format_name: Render format id or display name (e.g. 'mov', 'QuickTime').
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    # GetRenderCodecs needs the format *id*; GetRenderFormats returns
    # {display_name: id}, so an unnormalized display name yields {} (issue #59).
    format_id = render_format_id_from_formats(project.GetRenderFormats() or {}, format_name)
    codecs = project.GetRenderCodecs(format_id)
    return {"format": format_name, "format_id": format_id, "codecs": codecs if codecs else {}}


@mcp.tool()
def get_current_render_format_and_codec() -> Dict[str, Any]:
    """Get the current render format and codec setting."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    result = project.GetCurrentRenderFormatAndCodec()
    return result if result else {"error": "Failed to get render format and codec"}


@mcp.tool()
@granular_destructive_op()
def set_current_render_format_and_codec(format_name: str, codec_name: str) -> Dict[str, Any]:
    """Set the render format and codec.

    Args:
        format_name: Render format id or display name (e.g. 'mov', 'QuickTime').
        codec_name: Codec id or display name (e.g. 'ProRes422HQ',
            'Apple ProRes 422 HQ', 'H.264').
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    # Both arguments must be *ids*. The display names Resolve shows in the UI are
    # the dict keys, not the values, so passing them through raw is silently
    # rejected for every format where label != id (QuickTime/ProRes, not mp4).
    format_id = render_format_id_from_formats(project.GetRenderFormats() or {}, format_name)
    codec_id = render_codec_id_from_codecs(project.GetRenderCodecs(format_id) or {}, codec_name)
    return {
        **_write(project, "SetCurrentRenderFormatAndCodec", format_id, codec_id),
        "format": format_name,
        "codec": codec_name,
        "format_id": format_id,
        "codec_id": codec_id,
    }


@mcp.tool()
def get_current_render_mode() -> Dict[str, Any]:
    """Get the current render mode (0=Individual Clips, 1=Single Clip)."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    # The getter itself switches Resolve to the Deliver page (api_truth
    # 'Project.GetCurrentRenderMode'); a read must not move the user.
    with restoring_page(resolve, what="a render-mode read"):
        mode = project.GetCurrentRenderMode()
    return {"render_mode": mode, "mode_name": "Individual Clips" if mode == 0 else "Single Clip"}


@mcp.tool()
@granular_destructive_op()
def set_current_render_mode(mode: int) -> Dict[str, Any]:
    """Set the render mode.

    Args:
        mode: 0 for Individual Clips, 1 for Single Clip.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    return _write(project, "SetCurrentRenderMode", mode, render_mode=mode)


@mcp.tool()
def get_render_resolutions(format_name: str, codec_name: str) -> Dict[str, Any]:
    """Get available render resolutions for a format/codec combination.

    Args:
        format_name: Render format id or display name (e.g. 'mp4', 'QuickTime').
        codec_name: Codec id or display name (e.g. 'H264', 'H.264').
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    # Ids, not the names Resolve shows; see set_current_render_format_and_codec.
    format_id = render_format_id_from_formats(project.GetRenderFormats() or {}, format_name)
    codec_id = render_codec_id_from_codecs(project.GetRenderCodecs(format_id) or {}, codec_name)
    resolutions = project.GetRenderResolutions(format_id, codec_id)
    return {"format": format_name, "codec": codec_name, "resolutions": resolutions if resolutions else []}


@mcp.tool()
def refresh_lut_list() -> Dict[str, Any]:
    """Refresh the LUT list in the project. Call after adding new LUT files."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    return _write(project, "RefreshLUTList")


@mcp.tool()
def get_project_unique_id() -> Dict[str, Any]:
    """Get the unique ID of the current project."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    uid = project.GetUniqueId()
    return {"unique_id": uid}


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def insert_audio_to_current_track(file_path: str, start_offset_in_samples: int = 0,
                                  duration_in_samples: int = 0) -> Dict[str, Any]:
    """Insert audio file to current track at playhead position.

    Args:
        file_path: Absolute path to the audio file.
        start_offset_in_samples: First sample of the file to use. Default: 0.
        duration_in_samples: How many samples to insert. Default: 0, which leaves the length to Resolve.
    """
    answer = compound("project_settings", "insert_audio", {
        "media_path": file_path, "start_offset": start_offset_in_samples, "duration": duration_in_samples})
    return {**answer, "file_path": file_path}


@mcp.tool()
@granular_destructive_op()
def load_burn_in_preset(preset_name: str) -> Dict[str, Any]:
    """Load a burn-in preset by name for the project.

    Args:
        preset_name: Name of the burn-in preset to load.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    return _write(project, "LoadBurnInPreset", preset_name, preset_name=preset_name)


@mcp.tool()
def export_current_frame_as_still(file_path: str, overwrite: bool = False) -> Dict[str, Any]:
    """Export the current frame as a still image.

    Args:
        file_path: Absolute path for the exported still image.
        overwrite: Replace an existing file. Default: False.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    result, refused = native_export(
        file_path, project.ExportCurrentFrameAsStill, field="file_path", overwrite=overwrite)
    return refused or {"success": result, "file_path": file_path}


@mcp.tool()
def get_color_groups_list() -> Dict[str, Any]:
    """Get list of all color groups in the current project."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    groups = project.GetColorGroupsList()
    if groups:
        return {"color_groups": [{"name": g.GetName()} for g in groups]}
    return {"color_groups": []}


@mcp.tool()
def add_color_group(group_name: str) -> Dict[str, Any]:
    """Create a new color group in the current project.

    Args:
        group_name: Name for the new color group.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    return _write(project, "AddColorGroup", group_name, group_name=group_name)


@mcp.tool()
@granular_destructive_op()
def delete_color_group(group_name: str) -> Dict[str, Any]:
    """Delete a color group from the current project.

    Args:
        group_name: Name of the color group to delete.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    # Find the group by name
    groups = project.GetColorGroupsList()
    target = None
    if groups:
        for g in groups:
            if g.GetName() == group_name:
                target = g
                break
    if not target:
        return {"error": f"Color group '{group_name}' not found"}
    return _write(project, "DeleteColorGroup", target, group_name=group_name)


@mcp.tool()
def rename_color_group(group_name: str, new_name: str) -> Dict[str, Any]:
    """Rename a color group.

    Mirrors ColorGroup.SetName(groupName).

    Args:
        group_name: Current name of the color group.
        new_name: New name to assign.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    groups = project.GetColorGroupsList() or []
    target = next((g for g in groups if g.GetName() == group_name), None)
    if not target:
        return {"error": f"Color group '{group_name}' not found"}
    return _write(target, "SetName", new_name, old_name=group_name, new_name=new_name)


@mcp.tool()
def apply_fairlight_preset_to_current_timeline(preset_name: str) -> Dict[str, Any]:
    """Apply a Fairlight preset to the current timeline.

    Args:
        preset_name: Name of the Fairlight preset to apply.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    missing = _requires_method(project, "ApplyFairlightPresetToCurrentTimeline", "20.2.2")
    if missing:
        return missing
    return _write(project, "ApplyFairlightPresetToCurrentTimeline", preset_name, preset_name=preset_name)


@mcp.tool()
def get_quick_export_render_presets() -> Dict[str, Any]:
    """Get list of available quick export render presets."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    presets = project.GetQuickExportRenderPresets()
    return {"presets": presets if presets else []}


def _quick_export_risk(params: Dict[str, Any]) -> Optional[str]:
    """An upload goes to an internet service: HIGH, like the compound quick_export."""
    return "high" if coerce_bool(params.get("enable_upload")) else None


# Destructive and open-world: a render replaces an existing output file of the
# same name, and EnableUpload sends the result to an internet service.
@mcp.tool(annotations=EXTERNAL_DESTRUCTIVE_TOOL)
@granular_destructive_op(risk_for=_quick_export_risk)
def render_with_quick_export(
    preset_name: str,
    target_dir: Optional[str] = None,
    custom_name: Optional[str] = None,
    video_quality: Optional[Any] = None,
    enable_upload: Optional[bool] = None,
    confirm_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Render the current timeline using a Quick Export preset.

    Mirrors Project.RenderWithQuickExport(preset_name, {param_dict}) per docs line 179.
    success is False when Resolve reports a failure or no playable file landed in
    target_dir. finished is None when Resolve did not say and there is no
    target_dir to look in.

    Args:
        preset_name: Name of the Quick Export preset (from get_quick_export_render_presets).
        target_dir: Output directory inside the output folders; maps to TargetDir in param_dict.
        custom_name: Output filename; maps to CustomName.
        video_quality: Video quality setting (int or string per render-settings spec); maps to VideoQuality.
        enable_upload: Enable direct upload for supported web presets; maps to EnableUpload.
            An upload is HIGH risk: safe mode blocks it, and the first call returns a
            preview naming the preset and a confirm_token to send back.
        confirm_token: The token from that preview.
    """
    try:
        target_dir = confine_render_output({"TargetDir": target_dir, "CustomName": custom_name})["TargetDir"]
    except OutputPathRefused as exc:
        return {"error": str(exc), "code": "OUTPUT_PATH_REFUSED"}
    if coerce_bool(enable_upload):
        gate_params = {"preset_name": preset_name, "target_dir": target_dir,
                       "custom_name": custom_name, "video_quality": video_quality,
                       "enable_upload": True}
        if confirm_token is None and CONFIRM_TOKENS.required():
            return CONFIRM_TOKENS.issue(
                action="render_with_quick_export", params=gate_params,
                preview=quick_export_upload_preview(preset_name, target_dir))
        blocked = CONFIRM_TOKENS.consume(action="render_with_quick_export",
                                         params={**gate_params, "confirm_token": confirm_token})
        if blocked:
            return blocked
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    param_dict: Dict[str, Any] = {}
    if target_dir is not None:
        param_dict["TargetDir"] = target_dir
    if custom_name is not None:
        param_dict["CustomName"] = custom_name
    if video_quality is not None:
        param_dict["VideoQuality"] = video_quality
    if enable_upload is not None:
        param_dict["EnableUpload"] = bool(enable_upload)
    return {**run_quick_export(project, preset_name, param_dict), "preset_name": preset_name}


@mcp.tool()
def add_render_job() -> Dict[str, Any]:
    """Add a render job based on current render settings to the render queue.

    Returns the unique job ID string for the new render job.
    Set an existing TargetDir with set_render_settings after loading any preset.
    If the current folder cannot be verified, no job is queued.
    Preset folders are checked before queuing and again on the queued job.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return {"error": "No project currently open"}
    try:
        queued = queue_job(project)
    except TargetDirRequired as exc:
        return {"success": False, "code": "TARGET_DIR_REQUIRED",
                "error": f"{exc} Set an existing TargetDir with set_render_settings after loading any preset, then retry."}
    except OutputPathRefused as exc:
        return {"success": False, "error": str(exc), "code": "OUTPUT_PATH_REFUSED"}
    if queued["job_id"]:
        return {"success": True, **queued}
    return {"success": False, "error": "Failed to add render job. Check render settings are configured."}


@mcp.tool()
@granular_destructive_op()
def load_cloud_project(project_name: str, project_media_path: str, sync_mode: str = "proxy") -> Dict[str, Any]:
    """Load a cloud project from DaVinci Resolve cloud.

    Saves the open project first. Refuses, changing nothing, when it cannot be saved, is
    rendering, or is a never-saved "Untitled Project" that is not empty.

    Args:
        project_name: Name of the cloud project to load.
        project_media_path: Local path for project media cache.
        sync_mode: Sync mode - 'proxy' or 'full' (default: 'proxy').
    """
    modes = {"proxy": "proxy_only", "full": "proxy_and_orig"}
    return open_cloud_project(get_resolve(), project_name=project_name, project_media_path=project_media_path,
                              sync_mode=modes.get(sync_mode, sync_mode))


@mcp.tool()
@granular_destructive_op()
def generate_speech(text_input: str, voice_model: str = "", timecode: str = "",
                    add_to_timeline: bool = False, audio_track: Optional[int] = None,
                    custom_voice_file: str = "", speed: Optional[float] = None,
                    variation: Optional[float] = None, pitch: Optional[float] = None,
                    generation_id: Optional[int] = None, filename: str = "",
                    confirm_token: Optional[str] = None, override_governance: bool = False) -> Dict[str, Any]:
    """Generate AI text-to-speech audio and add it to the media pool (Resolve 21+).

    Requires the AI Speech Generator Extra. Creates a NEW audio MediaPoolItem; if
    add_to_timeline is True it is placed on the timeline at the given timecode.

    Args:
        text_input: Text to synthesize (required).
        voice_model: Voice model name (e.g. "Female 1", "Male 1", "Custom Voice").
        timecode: Timeline timecode to place the clip at when add_to_timeline is True.
        add_to_timeline: Whether to add the generated clip to the timeline.
        audio_track: Audio track index for timeline placement.
        custom_voice_file: Full path to a custom voice file (for "Custom Voice").
        speed: Speech speed.
        variation: Voice variation.
        pitch: Voice pitch.
        generation_id: Generation ID.
        filename: Output filename.
        confirm_token: Token from this tool's own confirmation_required response.
        override_governance: Run this once even when the AI governance limits set for the server block it.
    """
    if not text_input:
        return {"error": "text_input is required"}
    settings: Dict[str, Any] = {"TextInput": text_input}
    if voice_model:
        settings["VoiceModel"] = voice_model
    if custom_voice_file:
        settings["CustomVoiceFile"] = custom_voice_file
    if speed is not None:
        settings["Speed"] = speed
    if variation is not None:
        settings["Variation"] = variation
    if pitch is not None:
        settings["Pitch"] = pitch
    if generation_id is not None:
        settings["GenerationID"] = generation_id
    if filename:
        settings["Filename"] = filename
    if add_to_timeline:
        settings["AddToTimeline"] = True
        if audio_track is not None:
            settings["AudioTrack"] = audio_track
    return compound("project_settings", "generate_speech",
                    {"settings": settings, "timecode": timecode or None,
                     "override_governance": override_governance or None}, confirm_token)


@mcp.tool()
def get_project_attributes_in_current_folder() -> Dict[str, Any]:
    """Get per-project attributes for every project in the current folder (Resolve 21.0.4+).

    Calls ProjectManager.GetProjectAttributesInCurrentFolder(). Returns a dict
    keyed by project name with 'lastModifiedDate', 'creationDate', 'notes' and
    'liveCollaborationMode' — without loading any project.
    """
    project_manager = get_project_manager()
    if not project_manager:
        return {"error": "Failed to get Project Manager"}
    missing = _requires_method(project_manager, "GetProjectAttributesInCurrentFolder", "21.0.4")
    if missing:
        return missing
    attributes = project_manager.GetProjectAttributesInCurrentFolder()
    return {"projects": attributes if attributes else {}}
