#!/usr/bin/env python3
"""
DaVinci Resolve MCP Server - Project Properties Utilities

This module provides functions for working with DaVinci Resolve project properties:
- Getting and setting project settings
- Managing project metadata
- Handling project-specific configurations
"""

import os
import logging
import json
from typing import Dict, List, Any, Optional, Union

from src.utils.resolve_probe import has_method
from src.utils.timeline_identity import timeline_id
from src.utils.verified_write import verified_write

# Configure logging
logger = logging.getLogger("davinci-resolve-mcp.project_properties")

# Common project properties with their types
PROJECT_PROPERTY_TYPES = {
    # Timeline settings
    "timelineFrameRate": "float",
    "timelineResolutionWidth": "int",
    "timelineResolutionHeight": "int",
    "timelineOutputResolutionWidth": "int", 
    "timelineOutputResolutionHeight": "int",
    "timelineInterlaceProcessing": "int",
    
    # Color settings
    "colorScienceMode": "string",
    "colorSpaceInput": "string",
    "colorSpaceTimeline": "string",
    "colorSpaceOutput": "string",
    
    # Image processing
    "superScale": "int",
    "noiseReductionEnabled": "bool",
    "noiseReductionMode": "int",
    "noiseReductionValue": "float",
    
    # Format settings
    "timelineAudioSampleRate": "int",
    "timelineAudioBitDepth": "int",
    "mediaPoolRelativePath": "bool",
    
    # Cache settings
    "CacheMode": "int",
    "CacheClipMode": "int",
    "OptimizedMediaMode": "int",
    "ProxyMode": "int",
    "ProxyQuality": "int",
    "TimelineCacheMode": "int",
}

# superScale is one number, not a switch and a quality (resolve_scripting_api.txt).
SUPERSCALE_NAMES = {0: "Auto", 1: "No scaling", 2: "2x", 3: "3x", 4: "4x"}

COLOR_SCIENCE_NAMES = {
    "davinciYRGB": "DaVinci YRGB",
    "davinciYRGBColorManagedv2": "DaVinci YRGB Color Managed",
    "acescct": "ACEScct",
}

#: Rates that have no drop-frame form.
_NEVER_DROP_FRAME = frozenset({"16", "18", "23.976", "24", "24.0", "25", "25.0", "47.952", "48", "48.0", "50", "50.0"})


def get_all_project_properties(project_obj) -> Dict[str, Any]:
    """
    Get all project properties and their values.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        
    Returns:
        Dictionary of all available project properties and their values
    """
    if project_obj is None:
        return {"error": "Invalid project object"}
    
    try:
        # Get all settings using empty string as key
        all_settings = project_obj.GetSetting('')
        
        # Check if we got a valid response
        if all_settings is None or not isinstance(all_settings, dict):
            logger.warning("GetSetting('') did not return expected dictionary")
            
            # Fall back to getting known properties individually
            properties = {}
            for prop_name in PROJECT_PROPERTY_TYPES.keys():
                try:
                    value = project_obj.GetSetting(prop_name)
                    properties[prop_name] = value
                except Exception as e:
                    logger.debug(f"Error getting property {prop_name}: {str(e)}")
            
            return properties
        else:
            # Return all settings
            return all_settings
            
    except Exception as e:
        logger.error(f"Error getting project properties: {str(e)}")
        return {"error": f"Error getting project properties: {str(e)}"}

def get_project_property(project_obj, property_name: str) -> Any:
    """
    Get a specific project property value.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        property_name: Name of the property to get
        
    Returns:
        Value of the specified property or error information
    """
    if project_obj is None:
        return {"error": "Invalid project object"}
    
    try:
        # Get the specified property
        value = project_obj.GetSetting(property_name)
        
        # Properly convert the value based on expected type
        if property_name in PROJECT_PROPERTY_TYPES:
            property_type = PROJECT_PROPERTY_TYPES[property_name]
            
            if property_type == "int" and not isinstance(value, int):
                try:
                    value = int(value)
                except (ValueError, TypeError):
                    # Keep Resolve's raw value when it cannot be safely coerced.
                    pass
            elif property_type == "float" and not isinstance(value, float):
                try:
                    value = float(value)
                except (ValueError, TypeError):
                    # Keep Resolve's raw value when it cannot be safely coerced.
                    pass
            elif property_type == "bool" and not isinstance(value, bool):
                # Convert string representations of boolean
                if isinstance(value, str):
                    value = value.lower() in ("true", "yes", "1", "on")
        
        return value
    except Exception as e:
        logger.error(f"Error getting project property {property_name}: {str(e)}")
        return {"error": f"Error getting project property: {str(e)}"}

def set_project_property(project_obj, property_name: str, property_value: Any) -> Dict[str, Any]:
    """
    Set a project property value.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        property_name: Name of the property to set
        property_value: Value to set for the property
        
    Returns:
        `verified_write`'s answer: `success`, and whether it was read back
    """
    if project_obj is None:
        return {"success": False}
    
    try:
        # Handle type conversion based on expected property type
        if property_name in PROJECT_PROPERTY_TYPES:
            property_type = PROJECT_PROPERTY_TYPES[property_name]
            
            if property_type == "int":
                try:
                    property_value = int(property_value)
                except (ValueError, TypeError):
                    logger.warning(f"Invalid integer value for property {property_name}: {property_value}")
            
            elif property_type == "float":
                try:
                    property_value = float(property_value)
                except (ValueError, TypeError):
                    logger.warning(f"Invalid float value for property {property_name}: {property_value}")
            
            elif property_type == "bool":
                if isinstance(property_value, str):
                    property_value = property_value.lower() in ("true", "yes", "1", "on")
                property_value = bool(property_value)
        
        # Resolve takes settings as strings: 25 for 25.0, 1 and 0 for true and false.
        if isinstance(property_value, bool):
            property_value = int(property_value)
        elif isinstance(property_value, float) and property_value.is_integer():
            property_value = int(property_value)
        return verified_write(project_obj, "SetSetting", property_name, str(property_value))
        
    except Exception as e:
        logger.error(f"Error setting project property {property_name}: {str(e)}")
        return {"success": False}

def get_timeline_format_settings(project_obj) -> Dict[str, Any]:
    """
    Get timeline format settings for the project.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        
    Returns:
        Dictionary of timeline format settings
    """
    if project_obj is None:
        return {"error": "Invalid project object"}
    
    try:
        # Get relevant timeline format settings
        settings = {}
        format_properties = [
            "timelineFrameRate", 
            "timelineResolutionWidth", 
            "timelineResolutionHeight",
            "timelineOutputResolutionWidth",
            "timelineOutputResolutionHeight",
            "timelineInterlaceProcessing"
        ]
        
        for prop in format_properties:
            settings[prop] = get_project_property(project_obj, prop)
        
        # 29.97 and 59.94 both exist in drop and non-drop form. Resolve marks drop frame on the rate
        # itself ("29.97 DF") or in its own setting; without either the answer is unknown.
        fps = settings.get("timelineFrameRate")
        drop = str(project_obj.GetSetting("timelineDropFrameTimecode") or "").strip().lower()
        settings["isDropFrame"] = (True if isinstance(fps, str) and fps.strip().upper().endswith("DF")
                                   else {"1": True, "true": True, "0": False, "false": False}.get(drop))
        if settings["isDropFrame"] is None and str(fps).strip() in _NEVER_DROP_FRAME:
            settings["isDropFrame"] = False
        
        # Add resolution name if standard
        if "timelineResolutionWidth" in settings and "timelineResolutionHeight" in settings:
            width = settings["timelineResolutionWidth"]
            height = settings["timelineResolutionHeight"]
            
            # Determine common resolution names
            resolution_name = None
            if width == 3840 and height == 2160:
                resolution_name = "UHD 4K"
            elif width == 1920 and height == 1080:
                resolution_name = "FHD 1080p"
            elif width == 1280 and height == 720:
                resolution_name = "HD 720p"
            elif width == 4096 and height in [2160, 2304]:
                resolution_name = "DCI 4K"
            elif width == 2048 and height in [1080, 1152]:
                resolution_name = "DCI 2K"
            
            if resolution_name:
                settings["resolutionName"] = resolution_name
        
        return settings
        
    except Exception as e:
        logger.error(f"Error getting timeline format settings: {str(e)}")
        return {"error": f"Error getting timeline format settings: {str(e)}"}

def set_timeline_format(project_obj, width: int, height: int, frame_rate: float, 
                       interlaced: bool = False) -> Dict[str, Any]:
    """
    Set timeline format (resolution and frame rate).
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        width: Timeline width in pixels
        height: Timeline height in pixels
        frame_rate: Timeline frame rate
        interlaced: Whether the timeline should use interlaced processing
        
    Returns:
        `set` and `failed`: the settings Resolve took and those it did not. `writes`: the answer for each
    """
    
    wanted = {
        "timelineResolutionWidth": width,
        "timelineResolutionHeight": height,
        "timelineFrameRate": frame_rate,
        "timelineInterlaceProcessing": 1 if interlaced else 0,
    }
    writes = {name: set_project_property(project_obj, name, value) for name, value in wanted.items()}
    return {"set": [name for name, write in writes.items() if write["success"]],
            "failed": [name for name, write in writes.items() if not write["success"]], "writes": writes}

def get_superscale_settings(project_obj) -> Dict[str, Any]:
    """
    Get SuperScale settings for the project.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        
    Returns:
        Dictionary of SuperScale settings
    """
    if project_obj is None:
        return {"error": "Invalid project object"}
    
    try:
        value = get_project_property(project_obj, "superScale")
        name = SUPERSCALE_NAMES.get(value) if isinstance(value, int) else None
        # None when Resolve did not say: an error is not "enabled".
        return {"enabled": None if name is None else value != 1, "quality": value, "qualityName": name}
        
    except Exception as e:
        logger.error(f"Error getting SuperScale settings: {str(e)}")
        return {"error": f"Error getting SuperScale settings: {str(e)}"}

def set_superscale_settings(project_obj, enabled: bool, quality: int = 0) -> Dict[str, Any]:
    """
    Set SuperScale settings for the project.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        enabled: Whether SuperScale is enabled
        quality: 0 for Auto, or 2, 3 or 4 for that multiplier
        
    Returns:
        `verified_write`'s answer: `success`, and whether it was read back
    """
    if project_obj is None:
        return {"success": False}
    
    value = quality if enabled else 1
    if value not in SUPERSCALE_NAMES or (enabled and value == 1):
        logger.error(f"Invalid SuperScale quality: {quality}")
        return {"success": False}

    try:
        return verified_write(project_obj, "SetSetting", "superScale", value)
        
    except Exception as e:
        logger.error(f"Error setting SuperScale settings: {str(e)}")
        return {"success": False}

def get_color_settings(project_obj) -> Dict[str, Any]:
    """
    Get color science and color space settings for the project.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        
    Returns:
        Dictionary of color settings
    """
    if project_obj is None:
        return {"error": "Invalid project object"}
    
    try:
        # Get color-related settings
        settings = {}
        color_properties = [
            "colorScienceMode",
            "colorSpaceInput",
            "colorSpaceTimeline",
            "colorSpaceOutput"
        ]
        
        for prop in color_properties:
            value = get_project_property(project_obj, prop)
            if value not in (None, ""):
                settings[prop] = value
        
        # Translate colorScienceMode to descriptive name
        if "colorScienceMode" in settings:
            mode = settings["colorScienceMode"]
            if mode in COLOR_SCIENCE_NAMES:
                settings["colorScienceName"] = COLOR_SCIENCE_NAMES[mode]
        
        return settings
        
    except Exception as e:
        logger.error(f"Error getting color settings: {str(e)}")
        return {"error": f"Error getting color settings: {str(e)}"}

def set_color_science_mode(project_obj, mode: str) -> Dict[str, Any]:
    """
    Set color science mode for the project.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        mode: Color science mode ('YRGB', 'YRGB Color Managed', 'ACEScct', or numeric value)
        
    Returns:
        `verified_write`'s answer: `success`, and whether it was read back
    """
    if project_obj is None:
        return {"success": False}
    
    try:
        managed = "davinciYRGBColorManagedv2"
        mode_values = {
            "YRGB": "davinciYRGB",
            "DaVinci YRGB": "davinciYRGB",
            "YRGB Color Managed": managed,
            "DaVinci YRGB Color Managed": managed,
            "ACEScct": "acescct",
            "ACES": "acescct",
            # The numbers this tool has always taken.
            "0": "davinciYRGB",
            "1": managed,
            "2": "acescct",
            **{name: name for name in COLOR_SCIENCE_NAMES},
        }
        mode_value = mode_values.get(str(mode))
        
        if mode_value is None:
            logger.error(f"Invalid color science mode: {mode}")
            return {"success": False}
        
        # Set the color science mode
        return set_project_property(project_obj, "colorScienceMode", mode_value)
        
    except Exception as e:
        logger.error(f"Error setting color science mode: {str(e)}")
        return {"success": False}

def set_color_space(project_obj, color_space: str) -> Dict[str, Any]:
    """
    Set the timeline color space.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        color_space: Timeline color space, as Resolve lists it (e.g., 'Rec.709 (Scene)', 'Rec.2020')
        
    Returns:
        `verified_write`'s answer: `success`, and whether it was read back
    """
    if project_obj is None:
        return {"success": False}
    return set_project_property(project_obj, "colorSpaceTimeline", color_space)

def get_project_metadata(project_obj) -> Dict[str, Any]:
    """
    Get project metadata.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        
    Returns:
        Dictionary of project metadata
    """
    if project_obj is None:
        return {"error": "Invalid project object"}
    
    try:
        metadata = {}
        
        # Add basic project info
        metadata["name"] = project_obj.GetName()
        
        # Add project path if available
        if has_method(project_obj, "GetPath"):
            metadata["path"] = project_obj.GetPath()
        
        # Get current timeline
        current_timeline = project_obj.GetCurrentTimeline()
        if current_timeline:
            metadata["currentTimeline"] = current_timeline.GetName()
            
            # Add timeline count
            timeline_count = project_obj.GetTimelineCount()
            metadata["timelineCount"] = timeline_count
        
        # Add frame rate and resolution
        format_settings = get_timeline_format_settings(project_obj)
        if "error" not in format_settings:
            metadata.update(format_settings)
        
        # Add color settings
        color_settings = get_color_settings(project_obj)
        if "error" not in color_settings:
            metadata["colorSettings"] = color_settings
        
        # Add SuperScale settings
        superscale_settings = get_superscale_settings(project_obj)
        if "error" not in superscale_settings:
            metadata["superScale"] = superscale_settings
        
        return metadata
        
    except Exception as e:
        logger.error(f"Error getting project metadata: {str(e)}")
        return {"error": f"Error getting project metadata: {str(e)}"}

def get_project_info(project_obj) -> Dict[str, Any]:
    """
    Get comprehensive project information including settings and metadata.
    
    Args:
        project_obj: Project object from DaVinci Resolve API
        
    Returns:
        Dictionary with project information
    """
    if project_obj is None:
        return {"error": "Invalid project object"}
    
    try:
        # Get project name
        project_name = project_obj.GetName()
        
        # Combine all project information
        project_info = {
            "name": project_name,
            "metadata": get_project_metadata(project_obj),
            "settings": get_all_project_properties(project_obj),
            "timelines": []
        }
        
        # Add timeline information
        timeline_count = project_obj.GetTimelineCount()
        current_timeline = project_obj.GetCurrentTimeline()
        current_id = timeline_id(current_timeline) if current_timeline else None
        
        for i in range(1, timeline_count + 1):
            timeline = project_obj.GetTimelineByIndex(i)
            if timeline:
                timeline_info = {
                    "name": timeline.GetName(),
                    "isCurrent": current_id is not None and timeline_id(timeline) == current_id,
                    "duration": timeline.GetEndFrame() - timeline.GetStartFrame()
                }
                project_info["timelines"].append(timeline_info)
        
        return project_info
        
    except Exception as e:
        logger.error(f"Error getting project info: {str(e)}")
        return {"error": f"Error getting project info: {str(e)}"}
