#!/usr/bin/env python3
"""
DaVinci Resolve MCP Server - Layout Presets Utilities

This module works with DaVinci Resolve UI layout preset FILES on disk:
- Listing the presets in Resolve's preset folder
- Exporting/importing preset files
- Deleting a preset file

Saving and loading the live layout are not done here. They go through
Resolve.SaveLayoutPreset / LoadLayoutPreset, which the granular tools in
src/granular/resolve_control.py call directly. Two earlier helpers here tried
Resolve.GetUIManager().SaveUILayout / LoadUILayout instead; neither method
exists on any build measured (api_truth 'Resolve.GetUIManager ...'), nothing
called them, and they were removed in v4.8.26.
"""

import os
import json
import logging
from typing import Dict, List, Any, Optional, Union

# Configure logging
logger = logging.getLogger("davinci-resolve-mcp.layout_presets")


def _validate_path_within_directory(path: str, allowed_dir: str) -> bool:
    """Validate that a resolved path is within the allowed directory.

    Prevents path traversal attacks (e.g. preset_name='../../etc/passwd').

    Args:
        path: The path to validate (will be resolved to absolute).
        allowed_dir: The directory the path must reside within.

    Returns:
        True if the path is safely within allowed_dir.
    """
    resolved = os.path.realpath(path)
    allowed = os.path.realpath(allowed_dir)
    # Ensure the resolved path starts with the allowed directory
    # (trailing sep prevents '/presets2' matching '/presets')
    return resolved.startswith(allowed + os.sep) or resolved == allowed

# Default preset locations by platform
DEFAULT_PRESET_PATHS = {
    "darwin": "~/Library/Application Support/Blackmagic Design/DaVinci Resolve/Presets/",
    "win32": "C:\\ProgramData\\Blackmagic Design\\DaVinci Resolve\\Presets\\",
    "linux": "~/.local/share/DaVinciResolve/Presets/"
}

def get_layout_preset_path(platform: str = None) -> str:
    """
    Get the path to layout presets for the current platform.
    
    Args:
        platform: Override the detected platform (darwin, win32, linux)
        
    Returns:
        Path to the layout presets directory
    """
    import platform as platform_module
    import os
    
    # Determine platform if not specified
    if platform is None:
        platform = platform_module.system().lower()
        if platform == "darwin":
            platform = "darwin"
        elif platform == "windows":
            platform = "win32"
        elif platform == "linux":
            platform = "linux"
        else:
            platform = "darwin"  # Default to macOS if unknown
    
    # Get default path for platform
    preset_path = DEFAULT_PRESET_PATHS.get(platform, DEFAULT_PRESET_PATHS["darwin"])
    
    # Expand user directory if needed
    preset_path = os.path.expanduser(preset_path)
    
    # Ensure directory exists
    if not os.path.exists(preset_path):
        os.makedirs(preset_path, exist_ok=True)
    
    return preset_path

def get_ui_layout_path(preset_path: str = None) -> str:
    """
    Get the path to UI layout presets.
    
    Args:
        preset_path: Base preset directory path (determined automatically if None)
        
    Returns:
        Path to the UI layout presets directory
    """
    if preset_path is None:
        preset_path = get_layout_preset_path()
    
    # UI layouts are in a specific subdirectory
    ui_layout_path = os.path.join(preset_path, "UILayouts")
    
    # Ensure directory exists
    if not os.path.exists(ui_layout_path):
        os.makedirs(ui_layout_path, exist_ok=True)
    
    return ui_layout_path

def list_layout_presets(layout_type: str = "ui") -> List[Dict[str, Any]]:
    """
    List available layout presets.
    
    Args:
        layout_type: Type of layout presets to list ('ui', 'window', 'workspace')
        
    Returns:
        List of preset information dictionaries
    """
    # Get appropriate preset directory
    if layout_type.lower() == "ui":
        preset_dir = get_ui_layout_path()
    else:
        # Other layout types would be handled here
        preset_dir = get_ui_layout_path()
    
    # List files in the directory
    if not os.path.exists(preset_dir):
        return []
    
    presets = []
    for filename in os.listdir(preset_dir):
        # Only include layout preset files
        if filename.endswith(".layout"):
            preset_path = os.path.join(preset_dir, filename)
            presets.append({
                "name": os.path.splitext(filename)[0],
                "path": preset_path,
                "type": layout_type,
                "size": os.path.getsize(preset_path)
            })
    
    return presets

def delete_layout_preset(preset_name: str, layout_type: str = "ui") -> bool:
    """
    Delete a layout preset.
    
    Args:
        preset_name: Name of the preset to delete
        layout_type: Type of layout to delete ('ui', 'window', 'workspace')
        
    Returns:
        True if successful, False otherwise
    """
    try:
        # Get the preset path
        if layout_type.lower() == "ui":
            preset_dir = get_ui_layout_path()
        else:
            # Other layout types would be handled here
            preset_dir = get_ui_layout_path()
        
        # Construct the preset file path and validate it stays within preset_dir
        preset_path = os.path.join(preset_dir, f"{preset_name}.layout")
        if not _validate_path_within_directory(preset_path, preset_dir):
            logger.error(f"Path traversal blocked in preset name: {preset_name}")
            return False

        # Ensure file exists
        if not os.path.exists(preset_path):
            logger.error(f"Preset file not found: {preset_path}")
            return False

        # Delete the file
        os.remove(preset_path)
        
        return True
    except Exception as e:
        logger.error(f"Error deleting layout preset: {str(e)}")
        return False 