"""Resolve control resources, inspection helpers, and app-level tools."""

from src.granular.common import *  # noqa: F401,F403
import os
from src.utils import playback_guard as _playback_guard
from src.utils import typed_api_search
from src.utils.object_inspection import walk_getter_path
from src.utils.page_lock import open_page_serialized
from src.utils.preset_files import preset_export_file
from src.utils.app_control import set_high_priority as set_resolve_high_priority

resolve = ResolveProxy()

@mcp.resource("resolve://version")
def get_resolve_version() -> str:
    """Get DaVinci Resolve version information."""
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    return f"{resolve.GetProductName()} {resolve.GetVersionString()}"


@mcp.resource("resolve://current-page")
def get_current_page() -> str:
    """Get the current page open in DaVinci Resolve (Edit, Color, Fusion, etc.)."""
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    return resolve.GetCurrentPage()


@mcp.tool(annotations=IDEMPOTENT_WRITE_TOOL)
def switch_page(page: str) -> str:
    """Switch to a specific page in DaVinci Resolve.
    
    Refuses while playback is running: switching then has hung Resolve.

    Args:
        page: The page to switch to. Options: 'media', 'cut', 'edit', 'fusion', 'color', 'fairlight', 'deliver'
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    
    valid_pages = ['media', 'cut', 'edit', 'fusion', 'color', 'fairlight', 'deliver']
    page = page.lower()
    
    if page not in valid_pages:
        return f"Error: Invalid page name. Must be one of: {', '.join(valid_pages)}"
    
    probe = _playback_guard.playhead_moving(_playback_guard.current_timeline(resolve))
    if probe["playing"]:
        return (f"Error: Playback is running in Resolve, so the {page} page was not opened. A page switch "
                "during playback can hang Resolve. Stop playback (Space or K) and try again.")
    result = open_page_serialized(resolve, page)
    if result:
        return f"Successfully switched to {page} page"
    else:
        return f"Failed to switch to {page} page"


@mcp.resource("resolve://inspect/resolve")
def inspect_resolve_object() -> Dict[str, Any]:
    """Inspect the main resolve object and return its methods and properties."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    
    return inspect_object(resolve)


@mcp.resource("resolve://inspect/project-manager")
def inspect_project_manager_object() -> Dict[str, Any]:
    """Inspect the project manager object and return its methods and properties."""
    project_manager = get_project_manager()
    if not project_manager:
        return {"error": "Failed to get Project Manager"}
    
    return inspect_object(project_manager)


@mcp.resource("resolve://inspect/current-project")
def inspect_current_project_object() -> Dict[str, Any]:
    """Inspect the current project object and return its methods and properties."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    return inspect_object(current_project)


@mcp.resource("resolve://inspect/media-pool")
def inspect_media_pool_object() -> Dict[str, Any]:
    """Inspect the media pool object and return its methods and properties."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    media_pool = current_project.GetMediaPool()
    if not media_pool:
        return {"error": "Failed to get Media Pool"}
    
    return inspect_object(media_pool)


@mcp.resource("resolve://inspect/current-timeline")
def inspect_current_timeline_object() -> Dict[str, Any]:
    """Inspect the current timeline object and return its methods and properties."""
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return {"error": "No timeline currently active"}
    
    return inspect_object(current_timeline)


@mcp.tool()
def object_help(object_type: str) -> str:
    """
    Get human-readable help for a DaVinci Resolve API object.
    
    Args:
        object_type: Type of object to get help for ('resolve', 'project_manager', 
                     'project', 'media_pool', 'timeline', 'media_storage')
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    
    # Map object type string to actual object
    obj = None
    
    if object_type == 'resolve':
        obj = resolve
    elif object_type == 'project_manager':
        obj = resolve.GetProjectManager()
    elif object_type == 'project':
        pm = resolve.GetProjectManager()
        if pm:
            obj = pm.GetCurrentProject()
    elif object_type == 'media_pool':
        pm = resolve.GetProjectManager()
        if pm:
            project = pm.GetCurrentProject()
            if project:
                obj = project.GetMediaPool()
    elif object_type == 'timeline':
        pm = resolve.GetProjectManager()
        if pm:
            project = pm.GetCurrentProject()
            if project:
                obj = project.GetCurrentTimeline()
    elif object_type == 'media_storage':
        obj = resolve.GetMediaStorage()
    else:
        return f"Error: Unknown object type '{object_type}'"
    
    if obj is None:
        return f"Error: Failed to get {object_type} object"
    
    # Generate and return help text
    return print_object_help(obj)


@mcp.tool()
def inspect_custom_object(object_path: str) -> Dict[str, Any]:
    """
    Inspect a DaVinci Resolve API object reached through a chain of getters.

    Read-only: every step must be a documented getter with no arguments, named
    for the class reached so far (the list is
    src.utils.object_inspection.INSPECTABLE_GETTERS). Methods that change
    anything (Quit, DeleteAllRenderJobs, ...), private names, plain attribute
    reads and getters with arguments are refused, and the refusal lists the
    getters allowed at that step.

    Args:
        object_path: Dotted getter chain, e.g.
            'resolve.GetProjectManager().GetCurrentProject().GetMediaPool()'.
            The leading 'resolve' is optional.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}

    try:
        walked = walk_getter_path(resolve, object_path)
        if "error" in walked:
            return walked
        return inspect_object(walked["object"])
    except Exception as e:
        return {"error": f"Error inspecting object: {str(e)}"}


@mcp.resource("resolve://layout-presets")
def get_layout_presets() -> List[Dict[str, Any]]:
    """Get all available layout presets for DaVinci Resolve."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    
    return list_layout_presets(layout_type="ui")


@mcp.tool()
def save_layout_preset_tool(preset_name: str) -> Dict[str, Any]:
    """Save the current UI layout as a preset.

    Calls Resolve.SaveLayoutPreset() to save the current UI layout.

    Args:
        preset_name: Name for the saved preset.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    result = resolve.SaveLayoutPreset(preset_name)
    return {"success": bool(result), "preset_name": preset_name}


@mcp.tool()
@granular_destructive_op()
def load_layout_preset_tool(preset_name: str) -> Dict[str, Any]:
    """Load a UI layout preset.

    Calls Resolve.LoadLayoutPreset() to load a saved UI layout.

    Args:
        preset_name: Name of the preset to load.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    result = resolve.LoadLayoutPreset(preset_name)
    return {"success": bool(result), "preset_name": preset_name}


@mcp.tool()
def export_layout_preset_tool(preset_name: str, export_path: str, overwrite: bool = False) -> Dict[str, Any]:
    """Export a layout preset to a file.

    Calls Resolve.ExportLayoutPreset() to export a preset to disk.

    Args:
        preset_name: Name of the preset to export.
        export_path: Absolute file path to export the preset to.
        overwrite: Replace an existing file. Default: False.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    result, refused = native_export(
        export_path, lambda staged: resolve.ExportLayoutPreset(preset_name, staged),
        field="export_path", overwrite=overwrite)
    return refused or {"success": result, "preset_name": preset_name, "export_path": export_path}


@mcp.tool()
def import_layout_preset_tool(import_path: str, preset_name: Optional[str] = None) -> Dict[str, Any]:
    """Import a layout preset from a file.

    Calls Resolve.ImportLayoutPreset() to import a preset from disk.

    Args:
        import_path: Absolute path to the preset file to import.
        preset_name: Name to save the imported preset as (uses filename if None).
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    if preset_name:
        result = resolve.ImportLayoutPreset(import_path, preset_name)
    else:
        result = resolve.ImportLayoutPreset(import_path)
        preset_name = os.path.splitext(os.path.basename(import_path))[0]
    return {"success": bool(result), "preset_name": preset_name, "import_path": import_path}


@mcp.tool()
@granular_destructive_op()
def delete_layout_preset_tool(preset_name: str) -> Dict[str, Any]:
    """Delete a layout preset.

    Calls Resolve.DeleteLayoutPreset() to remove a saved preset.

    Args:
        preset_name: Name of the preset to delete.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    result = resolve.DeleteLayoutPreset(preset_name)
    return {"success": bool(result), "preset_name": preset_name}


@mcp.tool()
def disable_background_tasks_for_current_session() -> Dict[str, Any]:
    """Disable all background tasks for the current Resolve session (Resolve 21+).

    Useful before heavy scripted operations so Resolve does not run background
    work that competes for resources. Resets when Resolve restarts.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "DisableBackgroundTasksForCurrentResolveSession", "21.0")
    if missing:
        return missing
    resolve.DisableBackgroundTasksForCurrentResolveSession()
    return {"success": True}


@mcp.tool()
@granular_destructive_op()
def set_high_priority(high: bool = True) -> Dict[str, Any]:
    """Set Resolve's script execution priority to high or normal.

    Granular counterpart of resolve_control set_high_priority. On Resolve
    21.1+ this calls SetHighPriority(bool) and is reversible (high=False
    restores normal; reported on Studio 21.1.0.14, where the old no-argument
    call is a no-op that returns False). Older builds take no argument and can
    only raise priority for the session, so high=False is refused there. No
    build has a getter, so nothing is read back.

    Args:
        high: True for high priority (default), False for normal. "true"/"false"
            strings are coerced; anything else is refused before the call.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    return set_resolve_high_priority(resolve, high)


@mcp.resource("resolve://app/state")
def get_app_state_endpoint() -> Dict[str, Any]:
    """Get DaVinci Resolve application state information."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve", "connected": False}
    
    return get_app_state(resolve)


@mcp.tool()
@granular_destructive_op()
def quit_app(force: bool = False, save_project: bool = True) -> str:
    """
    Quit DaVinci Resolve application and wait until it has gone.

    Refuses when the open project cannot be saved or is rendering. Never kills Resolve.

    Args:
        force: Quit even when saving fails. Unsaved changes are lost.
        save_project: Whether to save the project before quitting. False loses unsaved changes.
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    
    result = quit_resolve_app(resolve, force, save_project)
    if not result["success"]:
        return f"Error: {result['error']} {result['remediation']}".strip()
    return "DaVinci Resolve quit successfully" if result["exited"] else f"Successfully sent. {result['note']}"


@mcp.tool()
@granular_destructive_op()
def restart_app(wait_seconds: int = 5) -> str:
    """
    Save the open project, quit DaVinci Resolve and start the same install again.

    Waits until it answers. Refuses, without quitting, when the project cannot be
    saved or is rendering, or when it is unclear which Resolve to start again.

    Args:
        wait_seconds: How long Resolve may take to quit (at least 30 seconds are allowed)
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"
    
    result = restart_resolve_app(resolve, wait_seconds, _try_connect)
    if not result["success"]:
        return f"Error: {result['error']} {result['remediation']}".strip()
    return "DaVinci Resolve restarted successfully"


@mcp.tool()
def open_settings() -> str:
    """Open the Project Settings dialog in DaVinci Resolve.

    Not available on any Resolve build measured so far: the scripting API has
    no call that opens this dialog (Studio 19.1.3.7 measured; absent from the
    21.1 typed API). The reply says so by name instead of a bare failure. To
    read or change project settings use get_project_settings,
    get_project_setting and set_project_setting.
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"

    result = open_project_settings(resolve)
    if result["success"]:
        return "Project Settings dialog opened successfully"
    if not result["supported"]:
        return (
            result["message"]
            + " Use get_project_settings, get_project_setting and set_project_setting instead."
        )
    return result["message"]


@mcp.tool()
def open_app_preferences() -> str:
    """Open the Preferences dialog in DaVinci Resolve.

    Not available on any Resolve build measured so far: the scripting API has
    no call that opens this dialog (Studio 19.1.3.7 measured; absent from the
    21.1 typed API). The reply says so by name instead of a bare failure.
    """
    resolve = get_resolve()
    if resolve is None:
        return "Error: Not connected to DaVinci Resolve"

    result = open_preferences(resolve)
    if result["success"]:
        return "Preferences dialog opened successfully"
    return result["message"]


@mcp.tool()
def get_resolve_version_fields() -> Dict[str, Any]:
    """Get DaVinci Resolve version as structured fields [major, minor, patch, build, suffix]."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    version = resolve.GetVersion()
    if version:
        # Carry what this build is MISSING, not just what it is. An agent that
        # only learns the number still has to know which surfaces that number
        # rules out, and guessing that is issue #132.
        missing = gates_unavailable_on(resolve.GetVersionString())
        return {"major": version[0], "minor": version[1], "patch": version[2], "build": version[3],
                "suffix": version[4] if len(version) > 4 else "",
                "unavailable_on_this_build": missing,
                "note": ("Recorded surfaces absent here — do not offer them. An absence "
                         "from this list is not a promise a method exists; most of the "
                         "API has never been version-bisected."
                         if missing else
                         "Clears every recorded version gate. Surfaces nobody has "
                         "bisected are still unknown — probe before offering them.")}
    return {"error": "Failed to get version"}


@mcp.tool()
def get_fusion_object() -> Dict[str, Any]:
    """Get the Fusion object. Starting point for Fusion scripts."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    fusion = resolve.Fusion()
    if fusion:
        return {"success": True, "fusion_available": True}
    return {"success": False, "fusion_available": False}


@mcp.tool()
def update_layout_preset(preset_name: str) -> Dict[str, Any]:
    """Overwrite an existing layout preset with the current UI layout.

    Args:
        preset_name: Name of the preset to overwrite.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    result = resolve.UpdateLayoutPreset(preset_name)
    return {"success": bool(result), "preset_name": preset_name}


@mcp.tool()
def import_render_preset(preset_path: str) -> Dict[str, Any]:
    """Import a render preset from a file.

    Args:
        preset_path: Absolute path to the render preset file.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    result = resolve.ImportRenderPreset(preset_path)
    return {"success": bool(result), "preset_path": preset_path}


def _export_preset_folder(export, preset_name, export_path, overwrite):
    """Export a preset as `<preset_name>.xml` in a checked folder: (success, error dict or None)."""
    folder, refused = confined_output(export_path, field="export_path", kind="dir")
    if not refused:
        _, refused = confined_file_name(preset_name, field="preset_name")
    if refused:
        return False, refused
    return native_export(
        os.path.join(folder, f"{preset_name}.xml"),
        lambda staged: export(preset_name, os.path.dirname(staged)), field="export_path", overwrite=overwrite)


@mcp.tool()
def export_render_preset(preset_name: str, export_path: str, overwrite: bool = False) -> Dict[str, Any]:
    """Export a render preset as an .xml file inside a folder.

    Resolve treats ``export_path`` as a folder: it creates the folder if needed
    and writes ``<preset_name>.xml`` inside it (measured on 21.0.4.5). A path
    ending in ``.xml`` becomes a folder of that name. On success the returned
    ``export_file`` is the file to pass to the matching import tool.

    Args:
        preset_name: Name of the render preset to export.
        export_path: Absolute path of the folder the preset file is written into.
        overwrite: Replace an existing file. Default: False.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    result, refused = _export_preset_folder(resolve.ExportRenderPreset, preset_name, export_path, overwrite)
    if refused:
        return refused
    out = {"success": result, "preset_name": preset_name, "export_path": export_path}
    if result:
        out["export_file"] = preset_export_file(export_path, preset_name)
    return out


@mcp.tool()
def import_burn_in_preset(preset_path: str) -> Dict[str, Any]:
    """Import a burn-in preset from a file.

    Args:
        preset_path: Absolute path to the burn-in preset file.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    result = resolve.ImportBurnInPreset(preset_path)
    return {"success": bool(result), "preset_path": preset_path}


@mcp.tool()
def export_burn_in_preset(preset_name: str, export_path: str, overwrite: bool = False) -> Dict[str, Any]:
    """Export a burn-in preset as an .xml file inside a folder.

    Resolve treats ``export_path`` as a folder: it creates the folder if needed
    and writes ``<preset_name>.xml`` inside it (measured on 21.0.4.5). A path
    ending in ``.xml`` becomes a folder of that name. On success the returned
    ``export_file`` is the file to pass to the matching import tool.

    Args:
        preset_name: Name of the burn-in preset to export.
        export_path: Absolute path of the folder the preset file is written into.
        overwrite: Replace an existing file. Default: False.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    result, refused = _export_preset_folder(resolve.ExportBurnInPreset, preset_name, export_path, overwrite)
    if refused:
        return refused
    out = {"success": result, "preset_name": preset_name, "export_path": export_path}
    if result:
        out["export_file"] = preset_export_file(export_path, preset_name)
    return out


@mcp.tool()
def get_keyframe_mode() -> Dict[str, Any]:
    """Get the current keyframe mode in Resolve. Returns 0=ALL, 1=COLOR, 2=SIZING."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    mode = resolve.GetKeyframeMode()
    mode_names = {0: "All", 1: "Color", 2: "Sizing"}
    return {"keyframe_mode": mode, "mode_name": mode_names.get(mode, "Unknown")}


@mcp.tool()
@granular_destructive_op()
def set_keyframe_mode(mode: int) -> Dict[str, Any]:
    """Set the keyframe mode in Resolve.

    Args:
        mode: Keyframe mode - 0=All, 1=Color, 2=Sizing.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    if mode not in (0, 1, 2):
        return {"error": "Invalid mode. Must be 0 (All), 1 (Color), or 2 (Sizing)"}
    result = resolve.SetKeyframeMode(mode)
    mode_names = {0: "All", 1: "Color", 2: "Sizing"}
    return {"success": bool(result), "keyframe_mode": mode, "mode_name": mode_names[mode]}


@mcp.tool()
def get_fairlight_presets() -> Dict[str, Any]:
    """Get the available Fairlight preset names."""
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "GetFairlightPresets", "20.2.2")
    if missing:
        return missing
    presets = resolve.GetFairlightPresets()
    return {"presets": presets if presets else []}


@mcp.tool()
@granular_destructive_op()
def quit_resolve() -> Dict[str, Any]:
    """Quit DaVinci Resolve. WARNING: This will close the application.

    Saves the open project first and waits until Resolve has gone. Refuses when the
    project cannot be saved or is rendering.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    return quit_resolve_app(resolve)


@mcp.tool()
def get_layout_preset_list() -> Dict[str, Any]:
    """Get the names of all saved UI layout presets (Resolve 21.0.4+).

    Calls Resolve.GetLayoutPresetList(). These are the names accepted by
    load_layout_preset_tool, update_layout_preset, export_layout_preset_tool
    and delete_layout_preset_tool.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "GetLayoutPresetList", "21.0.4")
    if missing:
        return missing
    presets = resolve.GetLayoutPresetList()
    return {"presets": presets if presets else []}


@mcp.tool()
def get_burn_in_preset_list() -> Dict[str, Any]:
    """Get the names of all saved data burn-in presets (Resolve 21.0.4+).

    Calls Resolve.GetBurnInPresetList(). These are the names accepted by the
    'DataBurnIn' render setting, project load_burn_in_preset, and
    export_burn_in_preset.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "GetBurnInPresetList", "21.0.4")
    if missing:
        return missing
    presets = resolve.GetBurnInPresetList()
    return {"presets": presets if presets else []}


@mcp.tool()
@granular_destructive_op()
def delete_burn_in_preset(preset_name: str) -> Dict[str, Any]:
    """Delete a data burn-in preset by name (Resolve 21.0.4+).

    Args:
        preset_name: Name of the burn-in preset to delete.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "DeleteBurnInPreset", "21.0.4")
    if missing:
        return missing
    result = resolve.DeleteBurnInPreset(preset_name)
    return {"success": bool(result), "preset_name": preset_name}


@mcp.tool()
def get_user_preferences_preset_list() -> Dict[str, Any]:
    """Get the names of all saved user-preferences presets (Resolve 21.0.4+).

    Calls Resolve.GetUserPreferencesPresetList().
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "GetUserPreferencesPresetList", "21.0.4")
    if missing:
        return missing
    presets = resolve.GetUserPreferencesPresetList()
    return {"presets": presets if presets else []}


@mcp.tool()
def save_user_preferences_preset(preset_name: str) -> Dict[str, Any]:
    """Save the current user preferences as a named preset (Resolve 21.0.4+).

    Args:
        preset_name: Name for the new user-preferences preset.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "SaveUserPreferencesPreset", "21.0.4")
    if missing:
        return missing
    result = resolve.SaveUserPreferencesPreset(preset_name)
    return {"success": bool(result), "preset_name": preset_name}


@mcp.tool()
@granular_destructive_op()
def load_user_preferences_preset(preset_name: str) -> Dict[str, Any]:
    """Load a user-preferences preset (Resolve 21.0.4+).

    SESSION-WIDE: this swaps the user's global Resolve preferences, not a
    project setting. It affects every project open in this Resolve instance.
    Only call when the user explicitly asked for the switch.

    Args:
        preset_name: Name of the user-preferences preset to load.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "LoadUserPreferencesPreset", "21.0.4")
    if missing:
        return missing
    result = resolve.LoadUserPreferencesPreset(preset_name)
    return {"success": bool(result), "preset_name": preset_name}


@mcp.tool()
@granular_destructive_op()
def delete_user_preferences_preset(preset_name: str) -> Dict[str, Any]:
    """Delete a user-preferences preset by name (Resolve 21.0.4+).

    Args:
        preset_name: Name of the user-preferences preset to delete.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "DeleteUserPreferencesPreset", "21.0.4")
    if missing:
        return missing
    result = resolve.DeleteUserPreferencesPreset(preset_name)
    return {"success": bool(result), "preset_name": preset_name}


@mcp.tool()
def import_user_preferences_preset(import_path: str, preset_name: Optional[str] = None) -> Dict[str, Any]:
    """Import a user-preferences preset from a file (Resolve 21.0.4+).

    The imported preset is NOT auto-loaded; it takes its name from the file
    when preset_name is omitted (measured on Studio 21.0.4.5). Follow with
    load_user_preferences_preset to activate it.

    Args:
        import_path: Absolute path to the preset file to import.
        preset_name: Name to save the imported preset as (filename if None).
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "ImportUserPreferencesPreset", "21.0.4")
    if missing:
        return missing
    if preset_name:
        result = resolve.ImportUserPreferencesPreset(import_path, preset_name)
    else:
        result = resolve.ImportUserPreferencesPreset(import_path)
        preset_name = os.path.splitext(os.path.basename(import_path))[0]
    return {"success": bool(result), "preset_name": preset_name, "import_path": import_path,
            "note": "The imported preset is not auto-loaded; use load_user_preferences_preset to activate it."}


@mcp.tool()
def export_user_preferences_preset(preset_name: str, export_path: str, overwrite: bool = False) -> Dict[str, Any]:
    """Export a user-preferences preset to a file (Resolve 21.0.4+).

    Args:
        preset_name: Name of the user-preferences preset to export.
        export_path: Absolute path where the preset file will be saved.
        overwrite: Replace an existing file. Default: False.
    """
    resolve = get_resolve()
    if resolve is None:
        return {"error": "Not connected to DaVinci Resolve"}
    missing = _requires_method(resolve, "ExportUserPreferencesPreset", "21.0.4")
    if missing:
        return missing
    result, refused = native_export(
        export_path, lambda staged: resolve.ExportUserPreferencesPreset(preset_name, staged),
        field="export_path", overwrite=overwrite)
    return refused or {"success": result, "preset_name": preset_name, "export_path": export_path}


_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@mcp.tool(annotations=READ_ONLY_TOOL)
def search_resolve_api(pattern: str, kind: str = "all", limit: int = 50,
                       source: str = "auto") -> Dict[str, Any]:
    """Search the Resolve typed API stub. Needs no connection.

    `api_truth` answers what is broken; this answers what exists. Each hit also
    reports whether THIS server references the method and in which files, so a
    search doubles as a parity check. The reply names the stub that answered
    (`stub`, `stub_source`), because "absent" from an outdated inventory is not
    the same as absent from the running build.

    Args:
        pattern: Case-insensitive regular expression, e.g. "marker" or "(Get|Set)Setting".
        kind: 'all' (default), 'methods', or 'options' for TypedDicts only.
        limit: Maximum results per section (capped at 200).
        source: 'auto' (default) prefers the stub the installed Resolve ships and
            falls back to the shipped copy; 'shipped' forces the pinned file;
            'installed' refuses when no install is found.
    """
    try:
        return typed_api_search.search(_PROJECT_DIR, pattern, kind=kind, limit=limit,
                                       source=source)
    except typed_api_search.TypedApiError as exc:
        return {"error": str(exc)}


@mcp.tool(annotations=READ_ONLY_TOOL)
def describe_resolve_api(symbol: str, source: str = "auto") -> Dict[str, Any]:
    """Full typed detail for one Resolve API symbol. Needs no connection.

    Args:
        symbol: 'Class.Method' (e.g. "Project.GetName"), a bare method name when
            it is unambiguous, or a TypedDict name (e.g. "RenderSettings").
        source: 'auto' (default) prefers the installed build's stub; 'shipped'
            forces the pinned copy; 'installed' refuses without an install.
    """
    try:
        return typed_api_search.describe(_PROJECT_DIR, symbol, source=source)
    except typed_api_search.TypedApiError as exc:
        return {"error": str(exc)}


@mcp.tool(annotations=READ_ONLY_TOOL)
def get_resolve_api_surface(source: str = "auto") -> Dict[str, Any]:
    """Counts and object list for the typed stub. Needs no connection.

    Args:
        source: 'auto' (default) prefers the installed build's stub; 'shipped'
            forces the pinned copy; 'installed' refuses without an install.
    """
    try:
        return typed_api_search.summary(_PROJECT_DIR, source=source)
    except typed_api_search.TypedApiError as exc:
        return {"error": str(exc)}
