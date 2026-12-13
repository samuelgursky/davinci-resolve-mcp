"""Timeline item property, keyframe, and clip-level tools."""

from src.granular.common import *  # noqa: F401,F403
from src.utils.marker_moves import COLOR_HINT, empty_selector_error
from src.utils.property_values import coerce_property_value
from src.utils.replace_item import take_extents
from src.utils.clip_colors import clip_color_refusal
from src.utils import fusion_input_policy
from src.granular.targets import every_color


#: Resolve takes these properties as numbers (resolve_scripting_api.txt, TimelineItem properties).
_COMPOSITE_MODES = {
    "Normal": 0, "Add": 1, "Subtract": 2, "Difference": 3, "Multiply": 4, "Screen": 5, "Overlay": 6,
    "Hardlight": 7, "Softlight": 8, "Darken": 9, "Lighten": 10, "ColorDodge": 11, "ColorBurn": 12,
    "Exclusion": 13, "Hue": 14, "Saturation": 15, "Color": 16,
}
_RETIME_PROCESSES = {"NearestFrame": 1, "FrameBlend": 2, "OpticalFlow": 3}


def _keyframe_api_missing(timeline_item, method_name):
    """Why a TimelineItem keyframe call cannot run here, or None.

    None of these methods is in the shipped scripting README, and a live
    TimelineItem on Studio 19.1.3.7 exposes none of them: the attribute is
    None and calling it raised "'NoneType' object is not callable". Same gate
    as the compound server's KEYFRAME_API_UNAVAILABLE.
    """
    if _has_method(timeline_item, method_name):
        return None
    return (f"TimelineItem.{method_name} is not available on this Resolve build. "
            "Edit-page keyframes cannot be read, added or removed from the scripting "
            "API here (Studio 19.1.3.7 exposes no keyframe methods). Remove them in the "
            "Inspector, or rebuild the item from the Media Pool.")

resolve = ResolveProxy()


def _item_type(item, method="GetType"):
    """Normalize type values without assuming an optional API is callable.

    Resolve 21.1 documents lowercase types. Keep title-case compatibility,
    and treat missing/non-string results as unknown rather than as a clip.
    """
    getter = getattr(item, method, None)
    if not callable(getter):
        return ""
    value = getter()
    return value.lower() if isinstance(value, str) else ""


def _is_video(item):
    """True for an item found on a video track, unless Resolve says it is something else.

    GetType arrived in 21.1. Before that the track it was found on is the only answer.
    """
    return _item_type(item) == "video" or not callable(getattr(item, "GetType", None))


def _has_audio_type(item):
    return (_item_type(item) == "audio"
            or _item_type(item, "GetMediaType") == "audio")


def _copy_grade_item_summary(item, index):
    """Name a clip well enough that a caller can recognise it in a confirmation.

    Every read is guarded: Resolve fabricates a callable for ANY attribute name on
    its objects, so `getattr(item, "Whatever")` is never absent and a bad call
    raises rather than returning None. Absent detail degrades the preview; it must
    not break the gate that the preview exists to serve.
    """
    summary = {"index": index}
    for key, method in (("name", "GetName"), ("id", "GetUniqueId"), ("start", "GetStart")):
        getter = getattr(item, method, None)
        if not callable(getter):
            continue
        try:
            value = getter()
        except Exception:
            continue
        if value is not None:
            summary[key] = value
    return summary


@mcp.resource("resolve://timeline-item/{timeline_item_id}")
def get_timeline_item_properties(timeline_item_id: str) -> Dict[str, Any]:
    """Get properties of a specific timeline item by ID.
    
    Args:
        timeline_item_id: The ID of the timeline item to get properties for
    """
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return {"error": "No timeline currently active"}
    
    try:
        # Find the timeline item by ID
        # We'll need to get all items from all tracks and check their IDs
        video_track_count = current_timeline.GetTrackCount("video")
        audio_track_count = current_timeline.GetTrackCount("audio")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        on_video = timeline_item is not None
        
        # If not found, search audio tracks
        if not timeline_item:
            for track_index in range(1, audio_track_count + 1):
                items = current_timeline.GetItemListInTrack("audio", track_index)
                if items:
                    for item in items:
                        if str(item.GetUniqueId()) == timeline_item_id:
                            timeline_item = item
                            break
                if timeline_item:
                    break
        
        if not timeline_item:
            return {"error": f"Timeline item with ID '{timeline_item_id}' not found"}
        
        # Get basic properties
        properties = {
            "id": timeline_item_id,
            "name": timeline_item.GetName(),
            "type": _item_type(timeline_item) or ("video" if on_video else "audio"),
            "start_frame": timeline_item.GetStart(),
            "end_frame": timeline_item.GetEnd(),
            "duration": timeline_item.GetDuration()
        }
        
        # Get additional properties if it's a video item
        if on_video and _is_video(timeline_item):
            # Transform properties
            properties["transform"] = {
                "position": {
                    "x": timeline_item.GetProperty("Pan"),
                    "y": timeline_item.GetProperty("Tilt")
                },
                "zoom": timeline_item.GetProperty("ZoomX"),  # ZoomX/ZoomY can be different for non-uniform scaling
                "zoom_x": timeline_item.GetProperty("ZoomX"),
                "zoom_y": timeline_item.GetProperty("ZoomY"),
                "rotation": timeline_item.GetProperty("RotationAngle"),
                "anchor_point": {
                    "x": timeline_item.GetProperty("AnchorPointX"),
                    "y": timeline_item.GetProperty("AnchorPointY")
                },
                "pitch": timeline_item.GetProperty("Pitch"),
                "yaw": timeline_item.GetProperty("Yaw")
            }
            
            # Crop properties
            properties["crop"] = {
                "left": timeline_item.GetProperty("CropLeft"),
                "right": timeline_item.GetProperty("CropRight"),
                "top": timeline_item.GetProperty("CropTop"),
                "bottom": timeline_item.GetProperty("CropBottom")
            }
            
            # Composite properties
            properties["composite"] = {
                "mode": timeline_item.GetProperty("CompositeMode"),
                "opacity": timeline_item.GetProperty("Opacity")
            }
            
            # Dynamic zoom properties
            properties["dynamic_zoom"] = {
                "enabled": timeline_item.GetProperty("DynamicZoomEnable"),
                "mode": timeline_item.GetProperty("DynamicZoomMode")
            }
            
            # Retime properties
            properties["retime"] = {
                "speed": timeline_item.GetProperty("Speed"),
                "process": timeline_item.GetProperty("RetimeProcess")
            }
            
            # Stabilization properties
            properties["stabilization"] = {
                "enabled": timeline_item.GetProperty("StabilizationEnable"),
                "method": timeline_item.GetProperty("StabilizationMethod"),
                "strength": timeline_item.GetProperty("StabilizationStrength")
            }
        
        # Audio-specific properties
        if not on_video or _has_audio_type(timeline_item):
            properties["audio"] = {
                "volume": timeline_item.GetProperty("Volume"),
                "pan": timeline_item.GetProperty("Pan"),
                "eq_enabled": timeline_item.GetProperty("EQEnable"),
                "normalize_enabled": timeline_item.GetProperty("NormalizeEnable"),
                "normalize_level": timeline_item.GetProperty("NormalizeLevel")
            }
        
        return properties
        
    except Exception as e:
        return {"error": f"Error getting timeline item properties: {str(e)}"}


@mcp.resource("resolve://timeline-items")
def get_timeline_items() -> List[Dict[str, Any]]:
    """Get all items in the current timeline with their IDs and basic properties."""
    pm, current_project = get_current_project()
    if not current_project:
        return [{"error": "No project currently open"}]
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return [{"error": "No timeline currently active"}]
    
    try:
        # Get all tracks in the timeline
        video_track_count = current_timeline.GetTrackCount("video")
        audio_track_count = current_timeline.GetTrackCount("audio")
        
        items = []
        
        # Process video tracks
        for track_index in range(1, video_track_count + 1):
            track_items = current_timeline.GetItemListInTrack("video", track_index)
            if track_items:
                for item in track_items:
                    items.append({
                        "id": str(item.GetUniqueId()),
                        "name": item.GetName(),
                        "type": "video",
                        "track": track_index,
                        "start_frame": item.GetStart(),
                        "end_frame": item.GetEnd(),
                        "duration": item.GetDuration()
                    })
        
        # Process audio tracks
        for track_index in range(1, audio_track_count + 1):
            track_items = current_timeline.GetItemListInTrack("audio", track_index)
            if track_items:
                for item in track_items:
                    items.append({
                        "id": str(item.GetUniqueId()),
                        "name": item.GetName(),
                        "type": "audio",
                        "track": track_index,
                        "start_frame": item.GetStart(),
                        "end_frame": item.GetEnd(),
                        "duration": item.GetDuration()
                    })
        
        if not items:
            return [{"info": "No items found in the current timeline"}]
        
        return items
    except Exception as e:
        return [{"error": f"Error listing timeline items: {str(e)}"}]


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def set_timeline_item_transform(timeline_item_id: str, 
                               property_name: str, 
                               property_value: float) -> str:
    """Set a transform property for a timeline item.
    
    Args:
        timeline_item_id: The ID of the timeline item to modify
        property_name: The name of the property to set. Options include:
                      'Pan', 'Tilt', 'ZoomX', 'ZoomY', 'Rotation', 'AnchorPointX', 
                      'AnchorPointY', 'Pitch', 'Yaw'
        property_value: The value to set for the property
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    # Validate property name
    valid_properties = [
        'Pan', 'Tilt', 'ZoomX', 'ZoomY', 'Rotation', 
        'AnchorPointX', 'AnchorPointY', 'Pitch', 'Yaw'
    ]
    
    if property_name not in valid_properties:
        return f"Error: Invalid property name. Must be one of: {', '.join(valid_properties)}"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        if not timeline_item:
            return f"Error: Video timeline item with ID '{timeline_item_id}' not found"
        
        if not _is_video(timeline_item):
            return f"Error: Timeline item with ID '{timeline_item_id}' is not a video item"
        
        # Set the property
        # 'Rotation' is this tool's name for it; Resolve's key is 'RotationAngle'.
        key = "RotationAngle" if property_name == "Rotation" else property_name
        return _sentence(_write(timeline_item, "SetProperty", key, property_value),
                         f"Successfully set {property_name} to {property_value} for timeline item '{timeline_item.GetName()}'",
                         f"Failed to set {property_name} for timeline item '{timeline_item.GetName()}'")
    except Exception as e:
        return f"Error setting timeline item property: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_timeline_item_crop(timeline_item_id: str, 
                          crop_type: str, 
                          crop_value: float) -> str:
    """Set a crop property for a timeline item.
    
    Args:
        timeline_item_id: The ID of the timeline item to modify
        crop_type: The type of crop to set. Options: 'Left', 'Right', 'Top', 'Bottom'
        crop_value: The crop in pixels, from 0 to the width (Left, Right) or height (Top, Bottom)
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    # Validate crop type
    valid_crop_types = ['Left', 'Right', 'Top', 'Bottom']
    
    if crop_type not in valid_crop_types:
        return f"Error: Invalid crop type. Must be one of: {', '.join(valid_crop_types)}"
    
    property_name = f"Crop{crop_type}"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        if not timeline_item:
            return f"Error: Video timeline item with ID '{timeline_item_id}' not found"
        
        if not _is_video(timeline_item):
            return f"Error: Timeline item with ID '{timeline_item_id}' is not a video item"
        
        # Set the property
        return _sentence(_write(timeline_item, "SetProperty", property_name, crop_value),
                         f"Successfully set crop {crop_type.lower()} to {crop_value} for timeline item '{timeline_item.GetName()}'",
                         f"Failed to set crop {crop_type.lower()} for timeline item '{timeline_item.GetName()}'")
    except Exception as e:
        return f"Error setting timeline item crop: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_timeline_item_composite(timeline_item_id: str, 
                               composite_mode: Optional[str] = None, 
                               opacity: Optional[float] = None) -> str:
    """Set composite properties for a timeline item.
    
    Args:
        timeline_item_id: The ID of the timeline item to modify
        composite_mode: Optional composite mode to set (e.g., 'Normal', 'Add', 'Multiply')
        opacity: Optional opacity value to set (0.0 to 1.0). get_timeline_item_properties reads it back as Resolve's 0 to 100
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    # Validate inputs
    if composite_mode is None and opacity is None:
        return "Error: Must specify at least one of composite_mode or opacity"
    
    # Valid composite modes
    valid_composite_modes = [
        'Normal', 'Add', 'Subtract', 'Difference', 'Multiply', 'Screen', 
        'Overlay', 'Hardlight', 'Softlight', 'Darken', 'Lighten', 'ColorDodge', 
        'ColorBurn', 'Exclusion', 'Hue', 'Saturation', 'Color', 'Luminosity'
    ]
    
    if composite_mode and composite_mode not in valid_composite_modes:
        return f"Error: Invalid composite mode. Must be one of: {', '.join(valid_composite_modes)}"
    if composite_mode and composite_mode not in _COMPOSITE_MODES:
        return f"Error: Resolve's scripting API has no composite mode '{composite_mode}'. Nothing was changed."
    
    if opacity is not None and (opacity < 0.0 or opacity > 1.0):
        return "Error: Opacity must be between 0.0 and 1.0"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        if not timeline_item:
            return f"Error: Video timeline item with ID '{timeline_item_id}' not found"
        
        if not _is_video(timeline_item):
            return f"Error: Timeline item with ID '{timeline_item_id}' is not a video item"
        
        writes = []
        
        # Set composite mode if specified
        if composite_mode:
            writes.append(_write(timeline_item, "SetProperty", "CompositeMode", _COMPOSITE_MODES[composite_mode]))
        
        # Set opacity if specified
        if opacity is not None:
            writes.append(_write(timeline_item, "SetProperty", "Opacity", opacity * 100.0))

        changes = []
        if composite_mode:
            changes.append(f"composite mode to '{composite_mode}'")
        if opacity is not None:
            changes.append(f"opacity to {opacity}")

        return _sentence(writes, f"Successfully set {' and '.join(changes)} for timeline item '{timeline_item.GetName()}'",
                         f"Failed to set some composite properties for timeline item '{timeline_item.GetName()}'")
    except Exception as e:
        return f"Error setting timeline item composite properties: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_timeline_item_retime(timeline_item_id: str, 
                            speed: Optional[float] = None, 
                            process: Optional[str] = None) -> str:
    """Set retiming properties for a timeline item.
    
    Args:
        timeline_item_id: The ID of the timeline item to modify
        speed: Optional speed factor (e.g., 0.5 for 50%, 2.0 for 200%). Needs Resolve 21.1+
        process: Optional retime process. Options: 'NearestFrame', 'FrameBlend', 'OpticalFlow'
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    # Validate inputs
    if speed is None and process is None:
        return "Error: Must specify at least one of speed or process"
    
    if speed is not None and speed <= 0:
        return "Error: Speed must be greater than 0"
    
    valid_processes = ['NearestFrame', 'FrameBlend', 'OpticalFlow']
    if process and process not in valid_processes:
        return f"Error: Invalid retime process. Must be one of: {', '.join(valid_processes)}"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        if not timeline_item:
            return f"Error: Video timeline item with ID '{timeline_item_id}' not found"
        
        if speed is not None:
            missing = _requires_method(timeline_item, "SetSpeed", "21.1")
            if missing:
                return (f"Error: {missing['error']}. Older builds have no scripting call for clip speed. "
                        "Nothing was changed.")
        
        writes = []
        
        # Set speed if specified
        if speed is not None:
            writes.append(_write(timeline_item, "SetSpeed", {"Percentage": speed * 100.0}))
        
        # Set retime process if specified
        if process:
            writes.append(_write(timeline_item, "SetProperty", "RetimeProcess", _RETIME_PROCESSES[process]))

        changes = []
        if speed is not None:
            changes.append(f"speed to {speed}x")
        if process:
            changes.append(f"retime process to '{process}'")

        return _sentence(writes, f"Successfully set {' and '.join(changes)} for timeline item '{timeline_item.GetName()}'",
                         f"Failed to set some retime properties for timeline item '{timeline_item.GetName()}'")
    except Exception as e:
        return f"Error setting timeline item retime properties: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_timeline_item_stabilization(timeline_item_id: str, 
                                   enabled: Optional[bool] = None, 
                                   method: Optional[str] = None,
                                   strength: Optional[float] = None) -> str:
    """Set stabilization properties for a timeline item.
    
    Args:
        timeline_item_id: The ID of the timeline item to modify
        enabled: Optional boolean to enable/disable stabilization
        method: Optional stabilization method. Options: 'Perspective', 'Similarity', 'Translation'
        strength: Optional strength value (0.0 to 1.0)
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    # Validate inputs
    if enabled is None and method is None and strength is None:
        return "Error: Must specify at least one parameter to modify"
    
    valid_methods = ['Perspective', 'Similarity', 'Translation']
    if method and method not in valid_methods:
        return f"Error: Invalid stabilization method. Must be one of: {', '.join(valid_methods)}"
    
    if strength is not None and (strength < 0.0 or strength > 1.0):
        return "Error: Strength must be between 0.0 and 1.0"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        if not timeline_item:
            return f"Error: Video timeline item with ID '{timeline_item_id}' not found"
        
        if not _is_video(timeline_item):
            return f"Error: Timeline item with ID '{timeline_item_id}' is not a video item"
        
        writes = []
        
        # Set enabled if specified
        if enabled is not None:
            writes.append(_write(timeline_item, "SetProperty", "StabilizationEnable", 1 if enabled else 0))
        
        # Set method if specified
        if method:
            writes.append(_write(timeline_item, "SetProperty", "StabilizationMethod", method))
        
        # Set strength if specified
        if strength is not None:
            writes.append(_write(timeline_item, "SetProperty", "StabilizationStrength", strength))

        changes = []
        if enabled is not None:
            changes.append(f"stabilization {'enabled' if enabled else 'disabled'}")
        if method:
            changes.append(f"stabilization method to '{method}'")
        if strength is not None:
            changes.append(f"stabilization strength to {strength}")

        return _sentence(writes, f"Successfully set {' and '.join(changes)} for timeline item '{timeline_item.GetName()}'",
                         f"Failed to set some stabilization properties for timeline item '{timeline_item.GetName()}'")
    except Exception as e:
        return f"Error setting timeline item stabilization properties: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_timeline_item_audio(timeline_item_id: str, 
                           volume: Optional[float] = None, 
                           pan: Optional[float] = None,
                           eq_enabled: Optional[bool] = None) -> str:
    """Set audio properties for a timeline item.
    
    Args:
        timeline_item_id: The ID of the timeline item to modify
        volume: Optional volume level (usually 0.0 to 2.0, where 1.0 is unity gain)
        pan: Not supported -- returns an error without writing anything, because
            TimelineItem 'Pan' is the video transform pan, not audio pan
        eq_enabled: Optional boolean to enable/disable EQ
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    # Validate inputs
    if volume is None and pan is None and eq_enabled is None:
        return "Error: Must specify at least one parameter to modify"
    
    if volume is not None and volume < 0.0:
        return "Error: Volume must be greater than or equal to 0.0"
    
    if pan is not None:
        # TimelineItem "Pan" is the *video* transform pan, not audio pan. The
        # write succeeds, so forwarding an audio pan value here would silently
        # shift the picture sideways while reporting success. Refuse before
        # writing anything (including volume/EQ) so the call stays atomic.
        return (
            "Error: Audio pan cannot be set from the scripting API. "
            "TimelineItem 'Pan' is the video transform pan, so writing it would "
            "move the picture, not the audio. Set audio pan on the Fairlight "
            "page, or (Resolve 20.2.2+) save a Fairlight preset in the UI and "
            "apply it with project_settings apply_fairlight_preset."
        )
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        audio_track_count = current_timeline.GetTrackCount("audio")
        
        timeline_item = None
        is_audio = False
        
        # Search audio tracks first
        for track_index in range(1, audio_track_count + 1):
            items = current_timeline.GetItemListInTrack("audio", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        is_audio = True
                        break
            if timeline_item:
                break
        
        # If not found in audio tracks, search video tracks (might be a video clip with audio)
        if not timeline_item:
            for track_index in range(1, video_track_count + 1):
                items = current_timeline.GetItemListInTrack("video", track_index)
                if items:
                    for item in items:
                        if str(item.GetUniqueId()) == timeline_item_id:
                            timeline_item = item
                            break
                if timeline_item:
                    break
        
        if not timeline_item:
            return f"Error: Timeline item with ID '{timeline_item_id}' not found"
        
        # Check if the item has audio capabilities
        if not is_audio and not _has_audio_type(timeline_item):
            return f"Error: Timeline item with ID '{timeline_item_id}' does not have audio properties"
        
        writes = []
        
        # Set volume if specified
        if volume is not None:
            writes.append(_write(timeline_item, "SetProperty", "Volume", volume))
        
        # Set pan if specified
        if pan is not None:
            writes.append(_write(timeline_item, "SetProperty", "Pan", pan))
        
        # Set EQ enabled if specified
        if eq_enabled is not None:
            writes.append(_write(timeline_item, "SetProperty", "EQEnable", 1 if eq_enabled else 0))

        changes = []
        if volume is not None:
            changes.append(f"volume to {volume}")
        if pan is not None:
            changes.append(f"pan to {pan}")
        if eq_enabled is not None:
            changes.append(f"EQ {'enabled' if eq_enabled else 'disabled'}")

        return _sentence(writes, f"Successfully set {' and '.join(changes)} for timeline item '{timeline_item.GetName()}'",
                         (
                             f"Failed to set audio properties for timeline item "
                             f"'{timeline_item.GetName()}'. Resolve's scripting API has no "
                             "write path for audio level, pan, or EQ — SetProperty covers "
                             "the video transform only, so 'Volume'/'Gain' return False and "
                             "'Pan' moves the video transform, not the audio pan. Work "
                             "around it by baking the gain into a rendered copy of the "
                             "source (ffmpeg volume=NdB) and importing that, or (Resolve "
                             "20.2.2+) by saving a Fairlight preset in the UI and applying "
                             "it with project_settings apply_fairlight_preset."
                         ))
    except Exception as e:
        return f"Error setting timeline item audio properties: {str(e)}"


@mcp.resource("resolve://timeline-item/{timeline_item_id}/keyframes/{property_name}")
def get_timeline_item_keyframes(timeline_item_id: str, property_name: str) -> Dict[str, Any]:
    """Get keyframes for a specific timeline item by ID.
    
    Args:
        timeline_item_id: The ID of the timeline item to get keyframes for
        property_name: Optional property name to filter keyframes (e.g., 'Pan', 'ZoomX')
    """
    pm, current_project = get_current_project()
    if not current_project:
        return {"error": "No project currently open"}
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return {"error": "No timeline currently active"}
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        audio_track_count = current_timeline.GetTrackCount("audio")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        # If not found, search audio tracks
        if not timeline_item:
            for track_index in range(1, audio_track_count + 1):
                items = current_timeline.GetItemListInTrack("audio", track_index)
                if items:
                    for item in items:
                        if str(item.GetUniqueId()) == timeline_item_id:
                            timeline_item = item
                            break
                if timeline_item:
                    break
        
        if not timeline_item:
            return {"error": f"Timeline item with ID '{timeline_item_id}' not found"}
        missing = _keyframe_api_missing(timeline_item, "GetKeyframeCount")
        if missing:
            return {"error": missing}
        
        # Get all keyframeable properties for this item
        keyframeable_properties = []
        keyframes = {}
        
        # Common keyframeable properties for video items
        video_properties = [
            'Pan', 'Tilt', 'ZoomX', 'ZoomY', 'Rotation', 'AnchorPointX', 'AnchorPointY',
            'Pitch', 'Yaw', 'Opacity', 'CropLeft', 'CropRight', 'CropTop', 'CropBottom'
        ]
        
        # Audio-specific keyframeable properties
        audio_properties = ['Volume', 'Pan']
        
        # Check if it's a video item
        if _item_type(timeline_item) == "video":
            # Check each property to see if it has keyframes
            for prop in video_properties:
                if timeline_item.GetKeyframeCount(prop) > 0:
                    keyframeable_properties.append(prop)
                    
                    # Get all keyframes for this property
                    keyframes[prop] = []
                    keyframe_count = timeline_item.GetKeyframeCount(prop)
                    
                    for i in range(keyframe_count):
                        # Get the frame position and value of the keyframe
                        frame_pos = timeline_item.GetKeyframeAtIndex(prop, i)["frame"]
                        value = timeline_item.GetPropertyAtKeyframeIndex(prop, i)
                        
                        keyframes[prop].append({
                            "frame": frame_pos,
                            "value": value
                        })
        
        # Check if it has audio properties (could be video with audio or audio-only)
        if _has_audio_type(timeline_item):
            # Check each audio property for keyframes
            for prop in audio_properties:
                if timeline_item.GetKeyframeCount(prop) > 0:
                    keyframeable_properties.append(prop)
                    
                    # Get all keyframes for this property
                    keyframes[prop] = []
                    keyframe_count = timeline_item.GetKeyframeCount(prop)
                    
                    for i in range(keyframe_count):
                        # Get the frame position and value of the keyframe
                        frame_pos = timeline_item.GetKeyframeAtIndex(prop, i)["frame"]
                        value = timeline_item.GetPropertyAtKeyframeIndex(prop, i)
                        
                        keyframes[prop].append({
                            "frame": frame_pos,
                            "value": value
                        })
        
        # Filter by property_name if specified
        if property_name:
            if property_name in keyframes:
                return {
                    "item_id": timeline_item_id,
                    "item_name": timeline_item.GetName(),
                    "properties": [property_name],
                    "keyframes": {property_name: keyframes[property_name]}
                }
            else:
                return {
                    "item_id": timeline_item_id,
                    "item_name": timeline_item.GetName(),
                    "properties": [],
                    "keyframes": {}
                }
        
        # Return all keyframes
        return {
            "item_id": timeline_item_id,
            "item_name": timeline_item.GetName(),
            "properties": keyframeable_properties,
            "keyframes": keyframes
        }
        
    except Exception as e:
        return {"error": f"Error getting timeline item keyframes: {str(e)}"}


@mcp.tool()
def add_keyframe(timeline_item_id: str, property_name: str, frame: int, value: float) -> str:
    """Add a keyframe at the specified frame for a timeline item property.
    
    Args:
        timeline_item_id: The ID of the timeline item to add keyframe to
        property_name: The name of the property to keyframe (e.g., 'Pan', 'ZoomX')
        frame: Frame position for the keyframe
        value: Value to set at the keyframe
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    # Valid keyframeable properties
    video_properties = [
        'Pan', 'Tilt', 'ZoomX', 'ZoomY', 'Rotation', 'AnchorPointX', 'AnchorPointY',
        'Pitch', 'Yaw', 'Opacity', 'CropLeft', 'CropRight', 'CropTop', 'CropBottom'
    ]
    
    audio_properties = ['Volume', 'Pan']
    
    valid_properties = video_properties + audio_properties
    
    if property_name not in valid_properties:
        return f"Error: Invalid property name. Must be one of: {', '.join(valid_properties)}"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        audio_track_count = current_timeline.GetTrackCount("audio")
        
        timeline_item = None
        is_audio = False
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        # If not found, search audio tracks
        if not timeline_item:
            for track_index in range(1, audio_track_count + 1):
                items = current_timeline.GetItemListInTrack("audio", track_index)
                if items:
                    for item in items:
                        if str(item.GetUniqueId()) == timeline_item_id:
                            timeline_item = item
                            is_audio = True
                            break
                if timeline_item:
                    break
        
        if not timeline_item:
            return f"Error: Timeline item with ID '{timeline_item_id}' not found"
        missing = _keyframe_api_missing(timeline_item, "AddKeyframe")
        if missing:
            return f"Error: {missing}"
        
        # Check if the specified property is valid for this item type
        if is_audio and property_name not in audio_properties:
            return f"Error: Property '{property_name}' is not available for audio items"
        
        if not is_audio and property_name not in video_properties and _item_type(timeline_item) != "video":
            return f"Error: Property '{property_name}' is not available for this item type"
            
        # Validate frame is within the item's range
        start_frame = timeline_item.GetStart()
        end_frame = timeline_item.GetEnd()
        
        if frame < start_frame or frame > end_frame:
            return f"Error: Frame {frame} is outside the item's range ({start_frame} to {end_frame})"
        
        # Add the keyframe
        return _sentence(_write(timeline_item, "AddKeyframe", property_name, frame, value),
                         f"Successfully added keyframe for {property_name} at frame {frame} with value {value}",
                         f"Failed to add keyframe for {property_name} at frame {frame}")

    except Exception as e:
        return f"Error adding keyframe: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def modify_keyframe(timeline_item_id: str, property_name: str, frame: int, new_value: Optional[float] = None, new_frame: Optional[int] = None) -> str:
    """Modify an existing keyframe by changing its value or frame position.
    
    Args:
        timeline_item_id: The ID of the timeline item
        property_name: The name of the property with keyframe
        frame: Current frame position of the keyframe to modify
        new_value: Optional new value for the keyframe
        new_frame: Optional new frame position for the keyframe
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    if new_value is None and new_frame is None:
        return "Error: Must specify at least one of new_value or new_frame"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        audio_track_count = current_timeline.GetTrackCount("audio")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        # If not found, search audio tracks
        if not timeline_item:
            for track_index in range(1, audio_track_count + 1):
                items = current_timeline.GetItemListInTrack("audio", track_index)
                if items:
                    for item in items:
                        if str(item.GetUniqueId()) == timeline_item_id:
                            timeline_item = item
                            break
                if timeline_item:
                    break
        
        if not timeline_item:
            return f"Error: Timeline item with ID '{timeline_item_id}' not found"
        missing = _keyframe_api_missing(timeline_item, "ModifyKeyframe")
        if missing:
            return f"Error: {missing}"
        
        # Check if the property has keyframes
        keyframe_count = timeline_item.GetKeyframeCount(property_name)
        if keyframe_count == 0:
            return f"Error: No keyframes found for property '{property_name}'"
        
        # Find the keyframe at the specified frame
        keyframe_index = -1
        for i in range(keyframe_count):
            kf = timeline_item.GetKeyframeAtIndex(property_name, i)
            if kf["frame"] == frame:
                keyframe_index = i
                break
        
        if keyframe_index == -1:
            return f"Error: No keyframe found at frame {frame} for property '{property_name}'"
        
        if new_frame is not None:
            # Check if new frame is within the item's range
            start_frame = timeline_item.GetStart()
            end_frame = timeline_item.GetEnd()
            
            if new_frame < start_frame or new_frame > end_frame:
                return f"Error: New frame {new_frame} is outside the item's range ({start_frame} to {end_frame})"
                
            # Delete the keyframe at the current frame. A discarded False here
            # leaves the ORIGINAL keyframe in place; the AddKeyframe below then
            # succeeds at the new frame and the tool reports "moved" for what is
            # actually a copy.
            current_value = timeline_item.GetPropertyAtKeyframeIndex(property_name, keyframe_index)
            if not _write(timeline_item, "DeleteKeyframe", property_name, frame)["success"]:
                return (f"Failed to move keyframe for {property_name}: DeleteKeyframe did not "
                        f"remove frame {frame}, so the original is still there and "
                        f"nothing was moved")
            
            # Add a new keyframe at the new frame position with the current value (or new value if specified)
            value = new_value if new_value is not None else current_value
            return _sentence(
                _write(timeline_item, "AddKeyframe", property_name, new_frame, value),
                f"Successfully moved keyframe for {property_name} from frame {frame} to frame {new_frame}",
                f"Failed to move keyframe for {property_name}: the one at frame {frame} was deleted "
                f"and none was added at frame {new_frame}")
        else:
            # Only changing the value, not the frame position: delete and
            # re-add. A discarded False leaves the OLD value in place and
            # AddKeyframe on an occupied frame is not a value update.
            if not _write(timeline_item, "DeleteKeyframe", property_name, frame)["success"]:
                return (f"Failed to update keyframe value for {property_name} at frame "
                        f"{frame}: DeleteKeyframe did not remove it, so the old value is still "
                        f"there and nothing was changed")
            result = _write(timeline_item, "AddKeyframe", property_name, frame, new_value)
            if result["success"]:
                result["unverified"] = "The keyframe's value was not read back."
            return _sentence(
                result, f"Successfully updated keyframe value for {property_name} at frame {frame} to {new_value}",
                f"Failed to update keyframe value for {property_name} at frame {frame}: "
                f"the old keyframe was deleted and no new one was added")
        
    except Exception as e:
        return f"Error modifying keyframe: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def delete_keyframe(timeline_item_id: str, property_name: str, frame: int) -> str:
    """Delete a keyframe at the specified frame for a timeline item property.
    
    Args:
        timeline_item_id: The ID of the timeline item
        property_name: The name of the property with keyframe to delete
        frame: Frame position of the keyframe to delete
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        audio_track_count = current_timeline.GetTrackCount("audio")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        # If not found, search audio tracks
        if not timeline_item:
            for track_index in range(1, audio_track_count + 1):
                items = current_timeline.GetItemListInTrack("audio", track_index)
                if items:
                    for item in items:
                        if str(item.GetUniqueId()) == timeline_item_id:
                            timeline_item = item
                            break
                if timeline_item:
                    break
        
        if not timeline_item:
            return f"Error: Timeline item with ID '{timeline_item_id}' not found"
        missing = _keyframe_api_missing(timeline_item, "DeleteKeyframe")
        if missing:
            return f"Error: {missing}"
        
        # Check if the property has keyframes
        keyframe_count = timeline_item.GetKeyframeCount(property_name)
        if keyframe_count == 0:
            return f"Error: No keyframes found for property '{property_name}'"
        
        # Check if there's a keyframe at the specified frame
        keyframe_exists = False
        for i in range(keyframe_count):
            kf = timeline_item.GetKeyframeAtIndex(property_name, i)
            if kf["frame"] == frame:
                keyframe_exists = True
                break
        
        if not keyframe_exists:
            return f"Error: No keyframe found at frame {frame} for property '{property_name}'"
        
        # Delete the keyframe
        return _sentence(_write(timeline_item, "DeleteKeyframe", property_name, frame),
                         f"Successfully deleted keyframe for {property_name} at frame {frame}",
                         f"Failed to delete keyframe for {property_name} at frame {frame}")

    except Exception as e:
        return f"Error deleting keyframe: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def set_keyframe_interpolation(timeline_item_id: str, property_name: str, frame: int, interpolation_type: str) -> str:
    """Set the interpolation type for a keyframe.
    
    Args:
        timeline_item_id: The ID of the timeline item
        property_name: The name of the property with keyframe
        frame: Frame position of the keyframe
        interpolation_type: Type of interpolation. Options: 'Linear', 'Bezier', 'Ease-In', 'Ease-Out'
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    # Validate interpolation type
    valid_interpolation_types = ['Linear', 'Bezier', 'Ease-In', 'Ease-Out']
    if interpolation_type not in valid_interpolation_types:
        return f"Error: Invalid interpolation type. Must be one of: {', '.join(valid_interpolation_types)}"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        audio_track_count = current_timeline.GetTrackCount("audio")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        # If not found, search audio tracks
        if not timeline_item:
            for track_index in range(1, audio_track_count + 1):
                items = current_timeline.GetItemListInTrack("audio", track_index)
                if items:
                    for item in items:
                        if str(item.GetUniqueId()) == timeline_item_id:
                            timeline_item = item
                            break
                if timeline_item:
                    break
        
        if not timeline_item:
            return f"Error: Timeline item with ID '{timeline_item_id}' not found"
        missing = _keyframe_api_missing(timeline_item, "SetKeyframeInterpolation")
        if missing:
            return f"Error: {missing}"
        
        # Check if the property has keyframes
        keyframe_count = timeline_item.GetKeyframeCount(property_name)
        if keyframe_count == 0:
            return f"Error: No keyframes found for property '{property_name}'"
        
        # Check if there's a keyframe at the specified frame
        keyframe_exists = False
        for i in range(keyframe_count):
            kf = timeline_item.GetKeyframeAtIndex(property_name, i)
            if kf["frame"] == frame:
                keyframe_exists = True
                break
        
        if not keyframe_exists:
            return f"Error: No keyframe found at frame {frame} for property '{property_name}'"
        
        # Set the interpolation type
        interpolation_map = {
            'Linear': 0,
            'Bezier': 1,
            'Ease-In': 2,
            'Ease-Out': 3
        }
        
        # Get current keyframe value
        value = None
        for i in range(keyframe_count):
            kf = timeline_item.GetKeyframeAtIndex(property_name, i)
            if kf["frame"] == frame:
                value = timeline_item.GetPropertyAtKeyframeIndex(property_name, i)
                break
        
        # Delete the old keyframe. A discarded False leaves the original
        # interpolation in place and the tool still reports success.
        if not _write(timeline_item, "DeleteKeyframe", property_name, frame)["success"]:
            return (f"Failed to set interpolation for {property_name} at frame {frame}: "
                    f"DeleteKeyframe did not remove it, so the original keyframe and its "
                    f"interpolation are unchanged")
        
        # Add a new keyframe with the same value but different interpolation
        result = _write(timeline_item, "AddKeyframe", property_name, frame, value,
                        interpolation_map[interpolation_type])
        return _sentence(
            _unread(result, "SetKeyframeInterpolation"),
            f"Successfully set interpolation for {property_name} keyframe at frame {frame} to {interpolation_type}",
            f"Failed to set interpolation for {property_name} keyframe at frame {frame}: "
            f"the old keyframe was deleted and no new one was added")

    except Exception as e:
        return f"Error setting keyframe interpolation: {str(e)}"


@mcp.tool()
def enable_keyframes(timeline_item_id: str, keyframe_mode: str = "All") -> str:
    """Enable keyframe mode for a timeline item.
    
    Args:
        timeline_item_id: The ID of the timeline item
        keyframe_mode: Keyframe mode to enable. Options: 'All', 'Color', 'Sizing'
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    current_timeline = current_project.GetCurrentTimeline()
    if not current_timeline:
        return "Error: No timeline currently active"
    
    # Validate keyframe mode
    valid_keyframe_modes = ['All', 'Color', 'Sizing']
    if keyframe_mode not in valid_keyframe_modes:
        return f"Error: Invalid keyframe mode. Must be one of: {', '.join(valid_keyframe_modes)}"
    
    try:
        # Find the timeline item by ID
        video_track_count = current_timeline.GetTrackCount("video")
        
        timeline_item = None
        
        # Search video tracks
        for track_index in range(1, video_track_count + 1):
            items = current_timeline.GetItemListInTrack("video", track_index)
            if items:
                for item in items:
                    if str(item.GetUniqueId()) == timeline_item_id:
                        timeline_item = item
                        break
            if timeline_item:
                break
        
        if not timeline_item:
            return f"Error: Video timeline item with ID '{timeline_item_id}' not found"
        
        if not _is_video(timeline_item):
            return f"Error: Timeline item with ID '{timeline_item_id}' is not a video item"
        
        # Set the keyframe mode
        keyframe_mode_map = {
            'All': 0,
            'Color': 1,
            'Sizing': 2
        }
        
        return _sentence(_write(timeline_item, "SetProperty", "KeyframeMode", keyframe_mode_map[keyframe_mode]),
                         f"Successfully enabled {keyframe_mode} keyframe mode for timeline item '{timeline_item.GetName()}'",
                         f"Failed to enable {keyframe_mode} keyframe mode for timeline item '{timeline_item.GetName()}'")

    except Exception as e:
        return f"Error enabling keyframe mode: {str(e)}"


@mcp.tool()
def ti_get_info(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get comprehensive info about a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {
        "name": item.GetName(), "duration": item.GetDuration(),
        "start": item.GetStart(), "end": item.GetEnd(),
        "left_offset": item.GetLeftOffset(), "right_offset": item.GetRightOffset(),
        "source_start_frame": item.GetSourceStartFrame(), "source_end_frame": item.GetSourceEndFrame(),
        "unique_id": item.GetUniqueId(), "clip_enabled": item.GetClipEnabled()
    }


@mcp.tool()
@granular_destructive_op()
def ti_set_name(name: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Rename a timeline item.

    Args:
        name: New timeline item name.
        item_index: 0-based item index. Default: 0.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    missing = _requires_method(item, "SetName", "20.2")
    if missing:
        return missing
    return _write(item, "SetName", name, name=name)


@mcp.tool()
def ti_get_source_start_time(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get source start time of a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {"source_start_time": item.GetSourceStartTime(), "source_end_time": item.GetSourceEndTime()}


@mcp.tool()
@granular_destructive_op()
def ti_set_property(property_name: str, property_value: Any, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Set a property on a timeline item.

    Args:
        property_name: Property name (Pan, Tilt, ZoomX, ZoomY, RotationAngle, Opacity, CropLeft, CropRight, CropTop, CropBottom, etc.).
        property_value: Value to set.
        item_index: 0-based item index. Default: 0.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    if track_type == "subtitle":
        return {"success": False, "error": "SetProperty is unsupported on subtitle items. "
                "For effects use live timeline_ai set_subtitle_preset with Resolve open. "
                "For caption text/timing use the live UI, or advanced project_db write_captions on a fully quit project."}
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "SetProperty", property_name, coerce_property_value(property_value))


@mcp.tool()
def ti_get_property(property_name: str = "", item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get property of a timeline item.

    Args:
        property_name: Property name, or empty for all. Default: ''.
        item_index: 0-based item index. Default: 0.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    if property_name:
        result = item.GetProperty(property_name)
    else:
        result = item.GetProperty()
    return {"property": result}


@mcp.tool()
def ti_add_marker(frame_id: int, color: str, name: str, note: str = "", duration: int = 1, custom_data: str = "", item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Add a marker to a timeline item.

    Args:
        frame_id: Frame offset within the item.
        color: Marker color.
        name: Marker name.
        note: Marker note. Default: ''.
        duration: Duration in frames. Default: 1.
        custom_data: Custom data. Default: ''.
        item_index: 0-based item index. Default: 0.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "AddMarker", frame_id, color, name, note, duration, custom_data)


@mcp.tool()
def ti_get_markers(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get all markers on a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {"markers": item.GetMarkers() or {}}


@mcp.tool()
@granular_destructive_op()
def ti_delete_markers_by_color(color: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Delete markers by color on a timeline item.

    Args:
        color: Color to delete. 'All' for every marker.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    refusal = empty_selector_error(color, "color", hint=COLOR_HINT)
    if refusal:
        return {"error": refusal}
    return _write(item, "DeleteMarkersByColor", color)


@mcp.tool()
@granular_destructive_op()
def ti_delete_marker_at_frame(frame_id: int, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Delete a marker at a frame on a timeline item.

    Args:
        frame_id: Frame number.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "DeleteMarkerAtFrame", frame_id)


@mcp.tool()
@granular_destructive_op()
def ti_delete_marker_by_custom_data(custom_data: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Delete a marker by custom data on a timeline item.

    Args:
        custom_data: Custom data of the marker.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    refusal = empty_selector_error(custom_data, "custom_data")
    if refusal:
        return {"error": refusal}
    return _write(item, "DeleteMarkerByCustomData", custom_data)


@mcp.tool()
def ti_get_marker_by_custom_data(custom_data: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Find marker by custom data.

    Args:
        custom_data: Custom data to search for.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {"marker": item.GetMarkerByCustomData(custom_data) or {}}


@mcp.tool()
def ti_update_marker_custom_data(frame_id: int, custom_data: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Update marker custom data.

    Args:
        frame_id: Frame number.
        custom_data: New custom data.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "UpdateMarkerCustomData", frame_id, custom_data)


@mcp.tool()
def ti_get_marker_custom_data(frame_id: int, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get marker custom data.

    Args:
        frame_id: Frame number.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {"custom_data": item.GetMarkerCustomData(frame_id) or ""}


@mcp.tool()
def ti_add_flag(color: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Add a flag to a timeline item.

    Args:
        color: Flag color.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "AddFlag", color)


@mcp.tool()
def ti_get_flag_list(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get flags on a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {"flags": item.GetFlagList() or []}


@mcp.tool()
@granular_destructive_op()
def ti_clear_flags(color: str = "", item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Clear flags from a timeline item.

    Args:
        color: Color to clear, or 'All' for every flag.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "ClearFlags", every_color(color))


@mcp.tool()
def ti_get_clip_color(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get clip color of a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {"clip_color": item.GetClipColor() or ""}


@mcp.tool()
@granular_destructive_op()
def ti_set_clip_color(color: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Set clip color of a timeline item.

    Args:
        color: Color name.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    result = _write(item, "SetClipColor", color)
    readback = item.GetClipColor() or ""
    if not result["success"] and "verified" not in result:
        refusal = clip_color_refusal(color)
        return {
            "success": False,
            "color": color,
            "error": f"SetClipColor refused '{color}'",
            "reason": refusal["reason"],
            "remediation": refusal["remediation"],
            "valid_colors": refusal["state"]["valid_colors"],
        }
    if readback != color:
        # Generator and title items take the call, return True, and drop the
        # colour (issue #124, Studio 19.1.3.7). Media-backed items persist.
        return {
            "success": False,
            "color": color,
            "readback": readback,
            "verified": False,
            "error": "SetClipColor returned True but the colour did not persist",
            "remediation": (
                "Generator and title items accept and discard clip colours; colour "
                "a media-backed item, or use a timeline marker instead."
            ),
        }
    return {"success": True, "verified": True, "color": color, "readback": readback}


@mcp.tool()
@granular_destructive_op()
def ti_clear_clip_color(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Clear clip color from a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "ClearClipColor")


@mcp.tool()
def ti_add_fusion_comp(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Add a new Fusion composition to a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "AddFusionComp")


@mcp.tool()
def ti_import_fusion_comp(file_path: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Import a Fusion composition from file.

    The file must be plain data: a comp carrying Lua calls, render or button
    script text, Saver/uSaver/RunCommand/ExporterFBX tools, or expressions
    outside fusion_comp's expression language is refused
    (FUSION_CALLER_CODE_REFUSED). Fuse.<name> and ofx.<id> tools are fine.

    Args:
        file_path: Path to the .comp file.
        item_index: 0-based item index. Default: 0.
    """
    refusal = fusion_input_policy.settings_file_refusal(file_path)
    if refusal:
        return {"success": False, "error": {
            "message": fusion_input_policy.describe(refusal), "code": fusion_input_policy.REFUSAL_CODE,
            "category": "invalid_input", "retryable": False}}
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "ImportFusionComp", file_path)


@mcp.tool()
def ti_export_fusion_comp(file_path: str, comp_index: int = 1, item_index: int = 0, track_type: str = "video", track_index: int = 1, overwrite: bool = False) -> Dict[str, Any]:
    """Export a Fusion composition to file.

    Args:
        file_path: Output path for the .comp file.
        comp_index: 1-based Fusion comp index. Default: 1.
        item_index: 0-based item index. Default: 0.
        overwrite: Replace an existing file. Default: False.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    comp = item.GetFusionCompByIndex(comp_index)
    if not comp:
        return {"error": f"No Fusion comp at index {comp_index}"}
    result, refused = native_export(
        file_path, lambda staged: item.ExportFusionComp(staged, comp_index), field="file_path", overwrite=overwrite)
    return refused or {"success": result}


@mcp.tool()
@granular_destructive_op()
def ti_delete_fusion_comp(comp_name: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Delete a Fusion composition by name.

    Args:
        comp_name: Name of the Fusion composition.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "DeleteFusionCompByName", comp_name)


@mcp.tool()
@granular_destructive_op()
def ti_load_fusion_comp(comp_name: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Load a Fusion composition by name.

    Args:
        comp_name: Name of the Fusion composition.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "LoadFusionCompByName", comp_name)


@mcp.tool()
def ti_rename_fusion_comp(old_name: str, new_name: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Rename a Fusion composition.

    Args:
        old_name: Current name.
        new_name: New name.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "RenameFusionCompByName", old_name, new_name)


@mcp.tool()
def ti_get_fusion_comp_info(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get Fusion composition info for a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {
        "comp_count": item.GetFusionCompCount(),
        "comp_names": item.GetFusionCompNameList() or {}
    }


@mcp.tool()
@granular_destructive_op()
def ti_add_version(version_name: str, version_type: int = 0, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Add a new color version to a timeline item.

    Args:
        version_name: Name for the new version.
        version_type: 0=Local, 1=Remote. Default: 0.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "AddVersion", version_name, version_type)


@mcp.tool()
def ti_get_current_version(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get the current color version of a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {"version": item.GetCurrentVersion() or {}}


@mcp.tool()
@granular_destructive_op()
def ti_delete_version(version_name: str, version_type: int = 0, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Delete a color version.

    Args:
        version_name: Name of the version.
        version_type: 0=Local, 1=Remote. Default: 0.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "DeleteVersionByName", version_name, version_type)


@mcp.tool()
@granular_destructive_op()
def ti_load_version(version_name: str, version_type: int = 0, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Load a color version.

    Args:
        version_name: Name of the version.
        version_type: 0=Local, 1=Remote. Default: 0.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "LoadVersionByName", version_name, version_type)


@mcp.tool()
def ti_rename_version(old_name: str, new_name: str, version_type: int = 0, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Rename a color version.

    Args:
        old_name: Current version name.
        new_name: New version name.
        version_type: 0=Local, 1=Remote. Default: 0.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "RenameVersionByName", old_name, new_name, version_type)


@mcp.tool()
def ti_get_version_name_list(version_type: int = 0, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get list of version names.

    Args:
        version_type: 0=Local, 1=Remote. Default: 0.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {"versions": item.GetVersionNameList(version_type) or []}


@mcp.tool()
@granular_destructive_op()
def ti_set_cdl(cdl: Dict[str, Any], item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Set CDL (Color Decision List) values on a timeline item.

    Args:
        cdl: Dict with CDL values: {'NodeIndex': str, 'Slope': str, 'Offset': str, 'Power': str, 'Saturation': str}.
            A null or a value that is not a finite number is refused; leave a key out to keep it neutral.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    errors, _ = check_cdl_payload(cdl)
    if errors:
        return {"error": "Invalid CDL: " + "; ".join(errors)}
    return _write(item, "SetCDL", _normalize_cdl(cdl))


@mcp.tool()
def ti_add_take(media_pool_item_id: str, start_frame: Optional[int] = None, end_frame: Optional[int] = None, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Add a take to a timeline item.

    Args:
        media_pool_item_id: Unique ID of the MediaPoolItem to use as take.
        start_frame: First source frame. Give both frames or neither.
        end_frame: Last source frame. Leave both out, or both at 0, for the whole clip.
        item_index: 0-based item index. Default: 0.
    """
    extents, refusal = take_extents(start_frame, end_frame)
    if refusal:
        return {"error": refusal}
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    _, mp, mp_err = _get_mp()
    if mp_err:
        return mp_err
    mpi = _find_clip_by_id(mp.GetRootFolder(), media_pool_item_id)
    if not mpi:
        return {"error": f"MediaPoolItem {media_pool_item_id} not found"}
    return _write(item, "AddTake", mpi, *extents)


@mcp.tool()
def ti_get_takes_info(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get takes info for a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    count = item.GetTakesCount()
    selected = item.GetSelectedTakeIndex()
    takes = []
    for i in range(count or 0):
        take = dict(item.GetTakeByIndex(i + 1) or {})
        clip = take.get("mediaPoolItem")
        if clip is not None:
            take["mediaPoolItem"] = {"name": clip.GetName(), "unique_id": clip.GetUniqueId()}
        takes.append(take)
    return {"takes_count": count, "selected_take_index": selected, "takes": takes}


@mcp.tool()
def ti_select_take(take_index: int, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Select a take by index.

    Args:
        take_index: 1-based take index.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "SelectTakeByIndex", take_index)


@mcp.tool()
@granular_destructive_op()
def ti_delete_take(take_index: int, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Delete a take by index.

    Args:
        take_index: 1-based take index.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "DeleteTakeByIndex", take_index)


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def ti_finalize_take(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Finalize the selected take.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "FinalizeTake")


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def ti_copy_grades(
    target_item_indices: List[int],
    track_type: str = "video",
    track_index: int = 1,
    source_item_index: int = 0,
    acknowledge_trap: bool = False,
    confirm_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Copy grades from one timeline item to others. DESTRUCTIVE — gated.

    `TimelineItem.CopyGrades` replaces each target's ENTIRE node graph with the
    source's and creates no version to go back to, so a target's hand grade is gone
    with no way to recover it. Two acknowledgements are required, in order:
    `acknowledge_trap=true` (you know what the API does), then `confirm_token` from
    the preview this returns (you have seen which clips it resolved).

    Args:
        target_item_indices: List of 0-based indices of target items.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
        source_item_index: 0-based source item index. Default: 0.
        acknowledge_trap: Must be true — confirms you accept that target grades are
            replaced unrecoverably.
        confirm_token: Token from this tool's own confirmation_required response.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    items = tl.GetItemListInTrack(track_type, track_index) or []
    if not items:
        return {"error": "No items in track"}
    if not isinstance(target_item_indices, list) or not target_item_indices:
        return {"error": "target_item_indices must be a non-empty list of 0-based indices"}

    # A negative index is a real Python index: `items[-1]` silently grades the LAST
    # clip in the track. The old bounds check (`i < len(items)`) let every negative
    # through, so an off-by-one produced a confident success on the wrong clip.
    out_of_range = sorted({i for i in target_item_indices
                           if not isinstance(i, int) or isinstance(i, bool)
                           or i < 0 or i >= len(items)})
    if out_of_range:
        return {"error": f"target_item_indices out of range for {len(items)} items in "
                         f"{track_type} track {track_index}: {out_of_range}",
                "track_item_count": len(items)}
    if not isinstance(source_item_index, int) or isinstance(source_item_index, bool) \
            or source_item_index < 0 or source_item_index >= len(items):
        return {"error": f"source_item_index {source_item_index} out of range for "
                         f"{len(items)} items in {track_type} track {track_index}",
                "track_item_count": len(items)}

    source = items[source_item_index]
    # De-duplicate while keeping caller order: grading one clip twice is never what
    # was meant, and it would double-count the preview the caller confirms against.
    seen = set()
    ordered = [i for i in target_item_indices if not (i in seen or seen.add(i))]
    if source_item_index in seen:
        return {"error": "source_item_index is also listed in target_item_indices; "
                         "copying a grade onto its own source is a no-op that would "
                         "still consume a confirmation"}
    targets = [items[i] for i in ordered]

    gate_params = {
        "target_item_indices": ordered,
        "track_type": track_type,
        "track_index": track_index,
        "source_item_index": source_item_index,
    }
    if not acknowledge_trap:
        return {
            "success": False,
            "error": "'ti_copy_grades' is refused: TimelineItem.CopyGrades replaces "
                     "each target's entire node graph and leaves no version to "
                     "restore. Re-send with acknowledge_trap=true if that is "
                     "genuinely what you want.",
            "known_limitation": [
                "TimelineItem.CopyGrades replaces the target grade wholesale and "
                "creates no recovery version (measured on Studio 19.1.3.7; "
                "reconfirmed on Studio 21.1.0.14, issue #207)."
            ],
            "retry_with": {"acknowledge_trap": True},
        }
    from src.utils.confirm_tokens import timeline_ref as _timeline_ref
    tl_ref = _timeline_ref(tl)
    # Positions shift when the timeline is edited, so the token holds for these clips only.
    from src.utils import confirm_targets
    clips = confirm_targets.frozen([confirm_targets.timeline_item(source, role="source"),
                                    *(confirm_targets.timeline_item(item) for item in targets)])
    if confirm_token is None and CONFIRM_TOKENS.required():
        return CONFIRM_TOKENS.issue(
            action="ti_copy_grades",
            params=gate_params,
            target_timeline=tl_ref,
            bound_state=clips,
            preview={
                "operation": "ti_copy_grades",
                "warning": "Replaces the entire node graph on every target item.",
                "source": _copy_grade_item_summary(items[source_item_index], source_item_index),
                "target_count": len(targets),
                "targets": [_copy_grade_item_summary(items[i], i) for i in ordered],
            },
        )
    blocked = CONFIRM_TOKENS.consume(action="ti_copy_grades", params={
        **gate_params, "confirm_token": confirm_token}, target_timeline=tl_ref, bound_state=clips)
    if blocked:
        return blocked
    return _write(source, "CopyGrades", targets, target_count=len(targets))


@mcp.tool()
@granular_destructive_op()
def ti_set_clip_enabled(enabled: bool, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Enable or disable a timeline item.

    Args:
        enabled: True to enable, False to disable.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "SetClipEnabled", enabled)


@mcp.tool(annotations=DESTRUCTIVE_TOOL)
@granular_destructive_op()
def ti_update_sidecar(
    item_index: int = 0,
    track_type: str = "video",
    track_index: int = 1,
    confirm_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Rewrite the RAW sidecar file (.braw sidecar, R3D .RMD) for a timeline item. Gated.

    The write lands next to the camera original, outside the project: no Resolve
    undo restores it. The first call returns a preview naming the item and its
    media file plus a `confirm_token`; call again with that token to write.

    Args:
        item_index: 0-based item index. Default: 0.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
        confirm_token: Token from this tool's own confirmation_required response.
    """
    _, tl, err = _get_timeline()
    if err:
        return err
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    from src.utils.confirm_tokens import sidecar_target, timeline_ref as _timeline_ref
    target = sidecar_target(item)
    gate_params = {"item_index": item_index, "track_type": track_type, "track_index": track_index}
    tl_ref = _timeline_ref(tl)
    if confirm_token is None and CONFIRM_TOKENS.required():
        return CONFIRM_TOKENS.issue(
            action="ti_update_sidecar",
            params=gate_params,
            target_timeline=tl_ref,
            bound_state=target,
            preview={
                "operation": "ti_update_sidecar",
                "warning": "Rewrites the RAW sidecar file next to this camera original; "
                           "no Resolve undo restores it.",
                "item": target,
            },
        )
    blocked = CONFIRM_TOKENS.consume(
        action="ti_update_sidecar",
        params={**gate_params, "confirm_token": confirm_token},
        target_timeline=tl_ref,
        bound_state=target,
    )
    if blocked:
        return blocked
    return _write(item, "UpdateSidecar", item=target)


@mcp.tool()
@granular_destructive_op()
def ti_load_burn_in_preset(preset_name: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Load a burn-in preset for a timeline item.

    Args:
        preset_name: Burn-in preset name.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "LoadBurnInPreset", preset_name)


@mcp.tool()
@granular_destructive_op()
def ti_create_magic_mask(mode: str = "F", item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Create a Magic Mask on a timeline item.

    Magic Mask v2 needs operator CLICKS on the subject (Color page > Magic Mask
    palette > click subject > Track Forward); the API cannot place them, so with
    no clicks present Resolve returns False and no isolation exists.

    Args:
        mode: 'F' (forward), 'B' (backward), or 'BI' (bidirection) per the
            scripting README ('Forward'/'Backward' are accepted as aliases).
        item_index: 0-based item index. Default: 0.
    """
    aliases = {"F": "F", "FORWARD": "F", "B": "B", "BACKWARD": "B",
               "BI": "BI", "BIDIRECTION": "BI", "BIDIRECTIONAL": "BI"}
    normalized = aliases.get(str(mode).strip().upper())
    if not normalized:
        return {"error": "mode must be 'F', 'B', or 'BI'"}
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    if bool(item.CreateMagicMask(normalized)):
        return _unread({"success": True, "mode": normalized}, "CreateMagicMask")
    return {
        "success": False,
        "needs_hitl": True,
        "hitl": "No Magic Mask clicks on this item — a human must click the subject "
                "on the Color page Magic Mask palette, then press Track Forward.",
    }


@mcp.tool()
@granular_destructive_op()
def ti_regenerate_magic_mask(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Regenerate Magic Mask on a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "RegenerateMagicMask")


@mcp.tool()
@granular_destructive_op()
def ti_stabilize(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Stabilize a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "Stabilize")


@mcp.tool()
@granular_destructive_op()
def ti_smart_reframe(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Apply Smart Reframe to a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "SmartReframe")


@mcp.tool()
def ti_get_voice_isolation_state(item_index: int = 0, track_type: str = "audio", track_index: int = 1) -> Dict[str, Any]:
    """Get voice isolation state for a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
        track_type: 'audio' or 'video'. Default: 'audio'.
        track_index: 1-based track index. Default: 1.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    missing = _requires_method(item, "GetVoiceIsolationState", "20.1")
    if missing:
        return missing
    state = item.GetVoiceIsolationState()
    return {"state": state if state else {"isEnabled": False, "amount": 0}}


@mcp.tool()
@granular_destructive_op()
def ti_set_voice_isolation_state(state: Dict[str, Any], item_index: int = 0, track_type: str = "audio", track_index: int = 1) -> Dict[str, Any]:
    """Set voice isolation state for a timeline item.

    Args:
        state: Dict with isEnabled (bool) and amount (0-100).
        item_index: 0-based item index. Default: 0.
        track_type: 'audio' or 'video'. Default: 'audio'.
        track_index: 1-based track index. Default: 1.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    missing = _requires_method(item, "SetVoiceIsolationState", "20.1")
    if missing:
        return missing
    return _write(item, "SetVoiceIsolationState", state)


@mcp.tool()
@granular_destructive_op()
def ti_reset_all_node_colors(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Reset node colors for all nodes in the active clip version.

    Args:
        item_index: 0-based item index. Default: 0.
        track_type: 'video' or 'audio'. Default: 'video'.
        track_index: 1-based track index. Default: 1.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    missing = _requires_method(item, "ResetAllNodeColors", "20.2")
    if missing:
        return missing
    return _write(item, "ResetAllNodeColors")


@mcp.tool()
def ti_get_node_graph(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get the color node graph for a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    graph = item.GetNodeGraph()
    if graph:
        return {"has_graph": True, "num_nodes": graph.GetNumNodes()}
    return {"has_graph": False}


@mcp.tool()
def ti_get_color_group(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get the color group for a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    group = item.GetColorGroup()
    if group:
        return {"group_name": group.GetName()}
    return {"group_name": None}


@mcp.tool()
def ti_assign_to_color_group(group_name: str, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Assign a timeline item to a color group.

    Args:
        group_name: Name of the color group.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    pm = resolve.GetProjectManager()
    project = pm.GetCurrentProject() if pm else None
    if not project:
        return {"error": "No project currently open"}
    groups = project.GetColorGroupsList()
    target = None
    if groups:
        for g in groups:
            if g.GetName() == group_name:
                target = g
                break
    if not target:
        return {"error": f"Color group '{group_name}' not found"}
    return _write(item, "AssignToColorGroup", target)


@mcp.tool()
@granular_destructive_op()
def ti_remove_from_color_group(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Remove a timeline item from its color group.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "RemoveFromColorGroup")


@mcp.tool()
def ti_export_lut(export_type: str, path: str, item_index: int = 0, track_type: str = "video", track_index: int = 1, overwrite: bool = False) -> Dict[str, Any]:
    """Export LUT from a timeline item.

    Args:
        export_type: LUT type ('EXPORT_LUT_17PTCUBE', 'EXPORT_LUT_33PTCUBE', 'EXPORT_LUT_65PTCUBE', 'EXPORT_LUT_PANASONICVLUT').
        path: Output file path.
        item_index: 0-based item index. Default: 0.
        overwrite: Replace an existing file. Default: False.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    try:
        etype = _api_constant(resolve, export_type, export_type)
    except Exception:
        etype = export_type
    result, refused = native_export(
        path, lambda staged: item.ExportLUT(etype, staged), field="path", overwrite=overwrite)
    return refused or {"success": result}


@mcp.tool()
def ti_get_linked_items(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get items linked to a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    linked = item.GetLinkedItems()
    if linked:
        return {"linked_items": [{"name": li.GetName(), "unique_id": li.GetUniqueId()} for li in linked]}
    return {"linked_items": []}


@mcp.tool()
def ti_get_track_type_and_index(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get the track type and index for a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    result = item.GetTrackTypeAndIndex()
    return {"track_type": result[0] if result else "", "track_index": result[1] if result and len(result) > 1 else 0}


@mcp.tool()
def ti_get_source_audio_channel_mapping(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get source audio channel mapping for a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    mapping = item.GetSourceAudioChannelMapping()
    return {"audio_channel_mapping": mapping if mapping else ""}


@mcp.tool()
def ti_get_stereo_convergence_values(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get stereo convergence values for a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return {"convergence": item.GetStereoConvergenceValues() or {}}


@mcp.tool()
def ti_get_stereo_floating_window_params(eye: str = "left", item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get stereo floating window parameters.

    Args:
        eye: 'left' or 'right'. Default: 'left'.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    if eye == "left":
        return {"params": item.GetStereoLeftFloatingWindowParams() or {}}
    else:
        return {"params": item.GetStereoRightFloatingWindowParams() or {}}


@mcp.tool()
def ti_get_media_pool_item(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get the MediaPoolItem associated with a timeline item.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    mpi = item.GetMediaPoolItem()
    if mpi:
        return {"name": mpi.GetName(), "unique_id": mpi.GetUniqueId()}
    return {"media_pool_item": None}


def _fusion_cache_state(value) -> str:
    """'enabled', 'disabled', 'auto' or 'unknown', from the text or number Resolve gives."""
    if isinstance(value, bool):
        return "enabled" if value else "disabled"
    states = {"1": "enabled", "on": "enabled", "enabled": "enabled", "0": "disabled", "off": "disabled",
              "disabled": "disabled", "-1": "auto", "auto": "auto"}
    return states.get(str(value).strip().lower(), "unknown")


@mcp.tool()
def ti_get_cache_status(item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Get cache status for a timeline item.

    `fusion_output_cache` is 'enabled', 'disabled', 'auto' or 'unknown'; the boolean beside it
    is true only for 'enabled'.

    Args:
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    fusion = _fusion_cache_state(item.GetIsFusionOutputCacheEnabled())
    return {
        "color_output_cache_enabled": bool(item.GetIsColorOutputCacheEnabled()),
        "fusion_output_cache_enabled": fusion == "enabled",
        "fusion_output_cache": fusion,
    }


@mcp.tool()
@granular_destructive_op()
def ti_set_color_output_cache(enabled: bool, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Enable/disable color output cache for a timeline item.

    Args:
        enabled: True to enable, False to disable.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "SetColorOutputCache", enabled)


@mcp.tool()
@granular_destructive_op()
def ti_set_fusion_output_cache(enabled: bool, item_index: int = 0, track_type: str = "video", track_index: int = 1) -> Dict[str, Any]:
    """Enable/disable Fusion output cache for a timeline item.

    Args:
        enabled: True to enable, False to disable.
        item_index: 0-based item index. Default: 0.
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    return _write(item, "SetFusionOutputCache", enabled)


@mcp.tool()
def get_fusion_comp_by_name(comp_name: str, track_type: str = "video", track_index: int = 1, item_index: int = 0) -> Dict[str, Any]:
    """Get a Fusion composition from a timeline item by name.

    Args:
        comp_name: Name of the Fusion composition to retrieve.
        track_type: Track type ('video', 'audio', 'subtitle').
        track_index: Track index (1-based).
        item_index: Item index on the track (0-based).
    """
    item, err = _get_timeline_item(track_type, track_index, item_index)
    if err:
        return err
    comp = item.GetFusionCompByName(comp_name)
    if comp:
        return {"success": True, "comp_name": comp_name, "comp_available": True}
    return {"success": False, "error": f"Fusion composition '{comp_name}' not found on this timeline item"}
