#!/usr/bin/env python3
"""
DaVinci Resolve MCP Server - Object Inspection Utilities

This module provides functions for inspecting DaVinci Resolve API objects:
- Exploring available methods and properties
- Generating structured documentation
- Inspecting nested objects
- Converting between Python and Lua objects if needed
"""

import sys
import inspect
import logging
from typing import Any, Dict, List, Optional, Union, Callable

from src.utils.resolve_probe import has_method

logger = logging.getLogger(__name__)


def get_object_members(
    obj: Any,
    include_methods: bool = True,
    include_properties: bool = True,
) -> Dict[str, Any]:
    """
    Inspect a DaVinci Resolve object's methods and/or properties in a single pass.

    DaVinci Resolve API objects are C extensions: every attribute access is a
    bridge round-trip, so we walk ``dir(obj)`` exactly once and classify each
    attribute, rather than walking it separately for methods and properties.

    Args:
        obj: A DaVinci Resolve API object
        include_methods: Collect callable attributes
        include_properties: Collect non-callable attributes

    Returns:
        A dict with ``"methods"`` and/or ``"properties"`` keys, or ``{"error": ...}``
    """
    if obj is None:
        return {"error": "Cannot inspect None object"}

    methods: Dict[str, Dict[str, Any]] = {}
    properties: Dict[str, Dict[str, Any]] = {}

    for attr_name in dir(obj):
        # Skip private/internal attributes
        if attr_name.startswith('_'):
            continue

        try:
            attr = getattr(obj, attr_name)
        except Exception as e:
            if include_methods:
                methods[attr_name] = {"error": str(e), "type": "error"}
            if include_properties:
                properties[attr_name] = {"error": str(e), "type_category": "error"}
            continue

        if callable(attr):
            if not include_methods:
                continue
            # Only real Python functions/methods carry an introspectable
            # signature. Resolve API methods are C extensions where
            # inspect.signature() is slow and almost always raises, so we skip
            # the attempt and default to "()" for them.
            if inspect.isfunction(attr) or inspect.ismethod(attr):
                try:
                    signature = str(inspect.signature(attr))
                except (ValueError, TypeError):
                    signature = "()"
            else:
                signature = "()"

            # Read __doc__ directly instead of inspect.getdoc() to avoid the
            # MRO walk for inherited docstrings (irrelevant for C-ext methods).
            doc = (getattr(attr, "__doc__", "") or "").strip()

            methods[attr_name] = {
                "signature": signature,
                "doc": doc,
                "type": "method",
            }
        else:
            if not include_properties:
                continue
            properties[attr_name] = {
                "value": str(attr),
                "type": type(attr).__name__,
                "type_category": "property",
            }

    result: Dict[str, Any] = {}
    if include_methods:
        result["methods"] = methods
    if include_properties:
        result["properties"] = properties
    return result


def get_object_methods(obj: Any) -> Dict[str, Dict[str, Any]]:
    """
    Get all methods of a DaVinci Resolve object with their documentation.

    Thin wrapper over :func:`get_object_members` kept for backwards compatibility.
    """
    res = get_object_members(obj, include_methods=True, include_properties=False)
    return res.get("methods", res)


def get_object_properties(obj: Any) -> Dict[str, Dict[str, Any]]:
    """
    Get all properties (non-callable attributes) of a DaVinci Resolve object.

    Thin wrapper over :func:`get_object_members` kept for backwards compatibility.
    """
    res = get_object_members(obj, include_methods=False, include_properties=True)
    return res.get("properties", res)


def inspect_object(obj: Any, max_depth: int = 1) -> Dict[str, Any]:
    """
    Inspect a DaVinci Resolve API object and return its methods and properties.
    
    Args:
        obj: A DaVinci Resolve API object
        max_depth: Maximum depth for nested object inspection
        
    Returns:
        A dictionary containing the object's methods and properties
    """
    if obj is None:
        return {"error": "Cannot inspect None object"}
    
    members = get_object_members(obj)
    result = {
        "type": type(obj).__name__,
        "methods": members.get("methods", {}),
        "properties": members.get("properties", {}),
    }

    # Add string representation
    try:
        result["str"] = str(obj)
    except Exception as e:
        result["str_error"] = str(e)
        
    # Add repr representation
    try:
        result["repr"] = repr(obj)
    except Exception as e:
        result["repr_error"] = str(e)
    
    return result


#: The only methods a caller-written object path may call, per Resolve class.
#: Each maps to the class it returns, or None when it returns a plain value
#: that cannot be walked further. Every entry is a documented getter that
#: takes no required argument (a test checks this against
#: docs/reference/resolve_scripting_api.txt). Getters that do real work —
#: thumbnail grabs, page switches, Fusion/UI handles — are left off.
INSPECTABLE_GETTERS: Dict[str, Dict[str, Optional[str]]] = {
    "Resolve": {
        "GetProjectManager": "ProjectManager",
        "GetMediaStorage": "MediaStorage",
        "GetCurrentPage": None,
        "GetProductName": None,
        "GetVersion": None,
        "GetVersionString": None,
        "GetLayoutPresetList": None,
        "GetBurnInPresetList": None,
        "GetUserPreferencesPresetList": None,
        "GetKeyframeMode": None,
        "GetFairlightPresets": None,
    },
    "ProjectManager": {
        "GetCurrentProject": "Project",
        "GetProjectListInCurrentFolder": None,
        "GetFolderListInCurrentFolder": None,
        "GetCurrentFolder": None,
        "GetCurrentDatabase": None,
        "GetDatabaseList": None,
    },
    "Project": {
        "GetMediaPool": "MediaPool",
        "GetCurrentTimeline": "Timeline",
        "GetGallery": "Gallery",
        "GetName": None,
        "GetUniqueId": None,
        "GetTimelineCount": None,
        "GetPresetList": None,
        "GetRenderJobList": None,
        "GetRenderPresetList": None,
        "GetQuickExportRenderPresets": None,
        "GetRenderFormats": None,
        "GetCurrentRenderFormatAndCodec": None,
        "GetCurrentRenderMode": None,
        "GetColorGroupsList": None,
        "IsRenderingInProgress": None,
    },
    "MediaStorage": {
        "GetMountedVolumeList": None,
    },
    "MediaPool": {
        "GetRootFolder": "Folder",
        "GetCurrentFolder": "Folder",
        "GetUniqueId": None,
        "GetSelectedClips": None,
    },
    "Folder": {
        "GetName": None,
        "GetUniqueId": None,
        "GetClipList": None,
        "GetSubFolderList": None,
        "GetIsFolderStale": None,
    },
    "MediaPoolItem": {
        "GetTimeline": "Timeline",
        "GetName": None,
        "GetUniqueId": None,
        "GetMediaId": None,
        "GetMetadata": None,
        "GetThirdPartyMetadata": None,
        "GetClipProperty": None,
        "GetMarkers": None,
        "GetFlagList": None,
        "GetClipColor": None,
        "GetAudioMapping": None,
        "GetMarkInOut": None,
    },
    "Timeline": {
        "GetCurrentVideoItem": "TimelineItem",
        "GetMediaPoolItem": "MediaPoolItem",
        "GetNodeGraph": "Graph",
        "GetName": None,
        "GetUniqueId": None,
        "GetStartFrame": None,
        "GetEndFrame": None,
        "GetStartTimecode": None,
        "GetCurrentTimecode": None,
        "GetSelectedClips": None,
        "GetMarkers": None,
        "GetMarkInOut": None,
    },
    "TimelineItem": {
        "GetMediaPoolItem": "MediaPoolItem",
        "GetColorGroup": "ColorGroup",
        "GetName": None,
        "GetUniqueId": None,
        "GetSourceStartFrame": None,
        "GetSourceEndFrame": None,
        "GetSourceStartTime": None,
        "GetSourceEndTime": None,
        "GetFusionCompCount": None,
        "GetFusionCompNameList": None,
        "GetMarkers": None,
        "GetFlagList": None,
        "GetClipColor": None,
        "GetCurrentVersion": None,
        "GetStereoConvergenceValues": None,
        "GetStereoLeftFloatingWindowParams": None,
        "GetStereoRightFloatingWindowParams": None,
        "GetSelectedTakeIndex": None,
        "GetTakesCount": None,
        "GetClipEnabled": None,
        "GetLinkedItems": None,
        "GetTrackTypeAndIndex": None,
        "GetSourceAudioChannelMapping": None,
        "GetIsColorOutputCacheEnabled": None,
        "GetIsFusionOutputCacheEnabled": None,
        "GetVoiceIsolationState": None,
    },
    "Gallery": {
        "GetCurrentStillAlbum": "GalleryStillAlbum",
        "GetGalleryStillAlbums": None,
        "GetGalleryPowerGradeAlbums": None,
    },
    "GalleryStillAlbum": {
        "GetStills": None,
    },
    "Graph": {
        "GetNumNodes": None,
    },
    "ColorGroup": {
        "GetPreClipNodeGraph": "Graph",
        "GetPostClipNodeGraph": "Graph",
        "GetName": None,
        "GetClipsInTimeline": None,
    },
}


def walk_getter_path(root: Any, object_path: str) -> Dict[str, Any]:
    """Follow a dotted path of allowlisted getters from the Resolve root object.

    ``object_path`` looks like ``resolve.GetProjectManager().GetCurrentProject()``;
    the leading ``resolve`` is optional. Each step must be ``Name()`` with no
    arguments and must appear in ``INSPECTABLE_GETTERS`` for the class reached so
    far. Returns ``{"object": obj, "class": name}`` or ``{"error": ..., "allowed": [...]}``;
    nothing is called on Resolve until the step it belongs to has been checked.
    """
    parts = [p.strip() for p in str(object_path or "").split(".")]
    if parts and parts[0].lower() == "resolve":
        parts = parts[1:]
    obj, cls = root, "Resolve"
    for part in parts:
        if cls is None:
            return {"error": f"'{part}' cannot be inspected: the previous step returns a plain value, "
                             "not a Resolve object", "allowed": []}
        allowed = INSPECTABLE_GETTERS[cls]
        listing = ", ".join(f"{name}()" for name in allowed)
        name = part[:-2] if part.endswith("()") else None
        if not name or name not in allowed:
            return {
                "error": (f"'{part}' is not allowed on {cls}. Only these getters, written with (), "
                          f"can be inspected: {listing}"),
                "allowed": list(allowed),
            }
        fn = getattr(obj, name, None)
        if not callable(fn):
            return {"error": f"{cls}.{name} is not available in this Resolve build", "allowed": list(allowed)}
        obj = fn()
        if obj is None:
            return {"error": f"{cls}.{name}() returned nothing", "allowed": list(allowed)}
        cls = allowed[name]
    return {"object": obj, "class": cls}


def get_lua_table_keys(lua_table: Any) -> List[str]:
    """
    Get all keys from a Lua table object (if the object supports Lua table iteration).
    
    Args:
        lua_table: A Lua table object from DaVinci Resolve API
        
    Returns:
        A list of keys from the Lua table
    """
    if lua_table is None:
        return []
        
    keys = []
    
    # Check for DaVinci-specific Lua table iteration methods
    if has_method(lua_table, 'GetKeyList'):
        try:
            # Some DaVinci Resolve objects have a GetKeyList() method
            return lua_table.GetKeyList()
        except Exception:
            logger.debug("Lua table GetKeyList() lookup failed", exc_info=True)
            
    # Try different iteration methods that might work with Lua tables
    try:
        # Some Lua tables can be iterated directly
        for key in lua_table:
            keys.append(key)
        return keys
    except Exception:
        logger.debug("Lua table direct iteration failed", exc_info=True)
        
    # Try manual iteration with pairs-like behavior (if available)
    # This is a fallback for APIs that don't support Python-style iteration
    return []


def convert_lua_to_python(lua_obj: Any) -> Any:
    """
    Convert a Lua object from DaVinci Resolve API to a Python object.
    
    Args:
        lua_obj: A Lua object from DaVinci Resolve API
        
    Returns:
        The converted Python object
    """
    # Handle None
    if lua_obj is None:
        return None
        
    # Handle primitive types
    if isinstance(lua_obj, (str, int, float, bool)):
        return lua_obj
        
    # Try to convert Lua tables to Python dicts or lists
    if has_method(lua_obj, 'GetKeyList') or hasattr(lua_obj, '__iter__'):
        keys = get_lua_table_keys(lua_obj)
        
        # If we found keys, convert to dict
        if keys:
            result = {}
            for key in keys:
                try:
                    # Get the value for this key
                    value = lua_obj[key]
                    # Recursively convert nested Lua objects
                    result[key] = convert_lua_to_python(value)
                except Exception:
                    logger.debug("Failed to convert Lua table key %r", key, exc_info=True)
                    result[key] = None
            return result
        
        # Try to convert to list if it appears numeric-indexed
        try:
            # Common Lua pattern for numeric arrays (1-indexed)
            result = []
            index = 1  # Lua arrays typically start at 1
            while True:
                try:
                    value = lua_obj[index]
                    if value is None:  # where a Lua table ends
                        break
                    result.append(convert_lua_to_python(value))
                    index += 1
                except Exception:
                    logger.debug("Lua numeric iteration stopped at index %s", index, exc_info=True)
                    break
            
            # If we found items, return as list
            if result:
                return result
        except Exception:
            logger.debug("Lua numeric-indexed conversion failed", exc_info=True)
    
    # If conversion failed, return string representation
    return str(lua_obj)


def print_object_help(obj: Any) -> str:
    """
    Generate a human-readable help string for a DaVinci Resolve API object.
    
    Args:
        obj: A DaVinci Resolve API object
        
    Returns:
        A formatted help string describing the object's methods and properties
    """
    if obj is None:
        return "Cannot provide help for None object"
    
    obj_type = type(obj).__name__
    members = get_object_members(obj)
    methods = members.get("methods", {})
    properties = members.get("properties", {})

    help_text = [f"Help for {obj_type} object:"]
    help_text.append("\n" + "=" * 40 + "\n")
    
    # Add methods
    if methods:
        help_text.append("METHODS:")
        help_text.append("-" * 40)
        for name, info in sorted(methods.items()):
            if "error" in info:
                continue
            signature = info.get("signature", "()")
            doc = info.get("doc", "").strip()
            help_text.append(f"{name}{signature}")
            if doc:
                help_text.append(f"    {doc}\n")
            else:
                help_text.append("")
    
    # Add properties
    if properties:
        help_text.append("\nPROPERTIES:")
        help_text.append("-" * 40)
        for name, info in sorted(properties.items()):
            if "error" in info:
                continue
            value = info.get("value", "")
            type_name = info.get("type", "")
            help_text.append(f"{name}: {type_name} = {value}")
    
    return "\n".join(help_text)
