"""Folder-oriented tools for media pool folders."""

from src.granular.common import *  # noqa: F401,F403
from src.granular.compound import compound
from src.granular.targets import folder_by_name
from src.utils.studio_only import studio_refusal
from src.utils import slate_analysis as _slate_analysis

resolve = ResolveProxy()

@mcp.tool()
def export_folder(folder_name: str, export_path: str, export_type: str = "DRB", overwrite: bool = False) -> str:
    """Export a folder to a DRB file or other format.
    
    Args:
        folder_name: Name of the folder to export. A path from
            Master ('Master/Day 1/Cam A') when the name is not unique
        export_path: Path to save the exported file
        export_type: Export format (DRB is default and currently the only supported option)
        overwrite: Replace an existing file. Default: False.
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    media_pool = current_project.GetMediaPool()
    if not media_pool:
        return "Error: Failed to get Media Pool"
    
    target_folder, problem = folder_by_name(media_pool, folder_name)
    if problem:
        return f"Error: {problem}"
    
    # Export the folder
    try:
        result, refused = native_export(export_path, target_folder.Export, field="export_path", overwrite=overwrite)
        if refused:
            return f"Error: {refused['error']}"
        if result:
            return f"Successfully exported folder '{folder_name}' to '{export_path}'"
        else:
            return f"Failed to export folder '{folder_name}'"
    except Exception as e:
        return f"Error exporting folder: {str(e)}"


@mcp.tool()
def transcribe_folder_audio(folder_name: str, use_speaker_detection: Optional[bool] = None) -> str:
    """Transcribe audio for all clips in a folder.

    The transcription language follows the project's Speech Recognition setting
    (Project Settings > Subtitles), not a per-call argument.

    Args:
        folder_name: Name of the folder containing clips to transcribe. A path from
            Master ('Master/Day 1/Cam A') when the name is not unique
        use_speaker_detection: Optional (Resolve 21+). Enable speaker detection.
            If omitted, the project's setting is used.
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    media_pool = current_project.GetMediaPool()
    if not media_pool:
        return "Error: Failed to get Media Pool"
    
    target_folder, problem = folder_by_name(media_pool, folder_name)
    if problem:
        return f"Error: {problem}"
    
    refused = studio_refusal(resolve, "Audio transcription")
    if refused:
        return f"Error: {refused}"
    # Transcribe audio in the folder.
    # Resolve 21's signature is TranscribeAudio(useSpeakerDetection=None); pass the
    # bool only when supplied so older Resolve builds (no arg) keep working.
    try:
        speakers = () if use_speaker_detection is None else (use_speaker_detection,)
        return _sentence(_write(target_folder, "TranscribeAudio", *speakers),
                         f"Successfully started audio transcription for folder '{folder_name}'",
                         f"Failed to start audio transcription for folder '{folder_name}'")
    except Exception as e:
        return f"Error during audio transcription: {str(e)}"


@mcp.tool()
@granular_destructive_op()
def clear_folder_transcription(folder_name: str) -> str:
    """Clear audio transcription for all clips in a folder.
    
    Args:
        folder_name: Name of the folder to clear transcriptions from. A path from
            Master ('Master/Day 1/Cam A') when the name is not unique
    """
    pm, current_project = get_current_project()
    if not current_project:
        return "Error: No project currently open"
    
    media_pool = current_project.GetMediaPool()
    if not media_pool:
        return "Error: Failed to get Media Pool"
    
    target_folder, problem = folder_by_name(media_pool, folder_name)
    if problem:
        return f"Error: {problem}"
    
    # Clear transcription for the folder
    try:
        return _sentence(_write(target_folder, "ClearTranscription"),
                         f"Successfully cleared audio transcription for folder '{folder_name}'",
                         f"Failed to clear audio transcription for folder '{folder_name}'")
    except Exception as e:
        return f"Error clearing audio transcription: {str(e)}"


@mcp.tool()
def get_folder_clip_list(folder_path: str = "") -> Dict[str, Any]:
    """Get list of clips in a Media Pool folder.

    Args:
        folder_path: Path from root. Empty for current folder.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    clips = folder.GetClipList()
    if clips:
        return {"folder": folder.GetName(), "clips": [{"name": c.GetName(), "unique_id": c.GetUniqueId()} for c in clips]}
    return {"folder": folder.GetName(), "clips": []}


@mcp.tool()
def get_folder_subfolder_list(folder_path: str = "") -> Dict[str, Any]:
    """Get list of subfolders in a Media Pool folder.

    Args:
        folder_path: Path from root. Empty for current folder.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    subs = folder.GetSubFolderList()
    if subs:
        return {"folder": folder.GetName(), "subfolders": [{"name": s.GetName(), "unique_id": s.GetUniqueId()} for s in subs]}
    return {"folder": folder.GetName(), "subfolders": []}


@mcp.tool()
def get_folder_is_stale(folder_path: str = "") -> Dict[str, Any]:
    """Check if a Media Pool folder is stale (needs refresh).

    Args:
        folder_path: Path from root. Empty for current folder.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    return {"folder": folder.GetName(), "is_stale": bool(folder.GetIsFolderStale())}


@mcp.tool()
def get_folder_unique_id(folder_path: str = "") -> Dict[str, Any]:
    """Get the unique ID of a Media Pool folder.

    Args:
        folder_path: Path from root. Empty for current folder.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    return {"folder": folder.GetName(), "unique_id": folder.GetUniqueId()}


@mcp.tool()
def folder_export(file_path: str, folder_path: str = "", overwrite: bool = False) -> Dict[str, Any]:
    """Export a Media Pool folder to a file.

    Args:
        file_path: Absolute path for the export.
        folder_path: Path from root. Empty for current folder.
        overwrite: Replace an existing file. Default: False.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    result, refused = native_export(file_path, folder.Export, field="file_path", overwrite=overwrite)
    return refused or {"success": result, "file_path": file_path}


@mcp.tool()
def folder_transcribe_audio(folder_path: str = "") -> Dict[str, Any]:
    """Transcribe audio for all clips in a Media Pool folder.

    Args:
        folder_path: Path from root. Empty for current folder.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    refused = studio_refusal(resolve, "Audio transcription")
    if refused:
        return {"success": False, "error": refused, "code": "STUDIO_ONLY"}
    return _write(folder, "TranscribeAudio")


@mcp.tool()
@granular_destructive_op()
def folder_clear_transcription(folder_path: str = "") -> Dict[str, Any]:
    """Clear transcription for all clips in a Media Pool folder.

    Args:
        folder_path: Path from root. Empty for current folder.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    return _write(folder, "ClearTranscription")


def _resolve_folder(mp, folder_path):
    """Return (folder, error). Empty path -> current folder."""
    if folder_path:
        folder = _navigate_to_folder(mp, folder_path)
        if not folder:
            return None, {"error": f"Folder '{folder_path}' not found"}
        return folder, None
    folder = mp.GetCurrentFolder()
    return (folder, None) if folder else (None, {"error": "Failed to get the current Media Pool folder"})


_MARKER_COLORS = [
    "Blue", "Cyan", "Green", "Yellow", "Red", "Pink", "Purple", "Fuchsia",
    "Rose", "Lavender", "Sky", "Mint", "Lemon", "Sand", "Cocoa", "Cream",
]


@mcp.tool()
def folder_perform_audio_classification(folder_path: str = "") -> Dict[str, Any]:
    """Classify audio of all clips in a Media Pool folder into categories (Resolve 21+).

    Args:
        folder_path: Path from root. Empty for current folder.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    missing = _requires_method(folder, "PerformAudioClassification", "21.0")
    if missing:
        return missing
    return _ai_result_payload(folder.PerformAudioClassification(), "PerformAudioClassification")


@mcp.tool()
@granular_destructive_op()
def folder_clear_audio_classification(folder_path: str = "") -> Dict[str, Any]:
    """Clear audio classification for all clips in a Media Pool folder (Resolve 21+).

    Args:
        folder_path: Path from root. Empty for current folder.
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    missing = _requires_method(folder, "ClearAudioClassification", "21.0")
    if missing:
        return missing
    return _ai_result_payload(folder.ClearAudioClassification(), "ClearAudioClassification")


@mcp.tool()
def folder_analyze_for_intellisearch(folder_path: str = "", identify_faces: bool = False, is_better_mode: bool = False) -> Dict[str, Any]:
    """Run IntelliSearch analysis on all clips in a folder (Resolve 21+, requires AI IntelliSearch Extra).

    Args:
        folder_path: Path from root. Empty for current folder.
        identify_faces: Whether to identify faces.
        is_better_mode: Use Better mode (vs Faster).
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    missing = _requires_method(folder, "AnalyzeForIntellisearch", "21.0")
    if missing:
        return missing
    return _ai_result_payload(folder.AnalyzeForIntellisearch(bool(identify_faces), bool(is_better_mode)),
                              "AnalyzeForIntellisearch")


@mcp.tool()
def folder_analyze_for_slate(folder_path: str = "", marker_color: str = "Blue") -> Dict[str, Any]:
    """Run Slate analysis on all clips in a folder (Resolve 21+, requires AI Slate ID Extra).

    Args:
        folder_path: Path from root. Empty for current folder.
        marker_color: Marker color for detected slates (Blue, Cyan, Green, Yellow, Red, Pink,
            Purple, Fuchsia, Rose, Lavender, Sky, Mint, Lemon, Sand, Cocoa, Cream).
    """
    _, mp, err = _get_mp()
    if err:
        return err
    folder, err = _resolve_folder(mp, folder_path)
    if err:
        return err
    missing = _requires_method(folder, "AnalyzeForSlate", "21.0")
    if missing:
        return missing
    if marker_color not in _MARKER_COLORS:
        return {"error": f"Invalid marker_color '{marker_color}'. Valid: {', '.join(_MARKER_COLORS)}"}
    returned, details = _slate_analysis.analyze(folder, get_resolve(), marker_color)
    return {**details, **_ai_result_payload(returned, "AnalyzeForSlate")}


@mcp.tool()
@granular_destructive_op()
def folder_remove_motion_blur(folder_path: str = "", deblur_option: Optional[Dict[str, Any]] = None,
                              confirm_token: Optional[str] = None,
                              override_governance: bool = False) -> Dict[str, Any]:
    """Render motion-deblurred copies of all clips in a folder (Resolve 21+).

    Creates NEW media files; source media is not modified.

    Args:
        folder_path: Path from root. Empty for current folder.
        deblur_option: Settings dict (FileName, Format, Codec, EncodingProfile,
            UseExtremeMode, UseMarkInMarkOut, RenderAtSourceRes, UseMoreGpuMemory).
        confirm_token: Token from this tool's own confirmation_required response.
        override_governance: Run this once even when the AI governance limits set for the server block it.
    """
    return compound("folder", "remove_motion_blur",
                    {"path": folder_path or None, "deblur_option": deblur_option,
                     "override_governance": override_governance or None}, confirm_token)
