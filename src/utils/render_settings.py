"""Render settings on their way to and from Project.SetRenderSettings.

Shared by the compound and granular servers. What goes back to Resolve after a
temporary change must be what was read from it: on most builds there is no
GetRenderSettings, and an error payload is not a set of settings.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from src.utils.bool_params import recognised_bool

#: Every `bool` key of the 21.1 RenderSettings stub. A client that sends "false"
#: means false, and Resolve takes any non-empty string for true.
BOOL_KEYS = (
    "SelectAllFrames", "ExportVideo", "ExportAudio", "ExportAlpha", "MultiPassEncode", "NetworkOptimization",
    "ReplaceExistingFilesInPlace", "ExportSubtitle", "UseFullExtents", "UseUniqueFilenames",
)


def coerce_bools(settings: Any, keys: Tuple[str, ...] = BOOL_KEYS) -> Tuple[Any, List[str]]:
    """(copy with the bool keys as real booleans, errors). Never a default for an unclear value."""
    if not isinstance(settings, dict):
        return settings, []
    out, errors = dict(settings), []
    for key in keys:
        if key in out:
            value = recognised_bool(out[key])
            if value is None:
                errors.append(f"{key} must be a boolean (true/false)")
            else:
                out[key] = value
    return out, errors


def settings_were_read(settings: Any) -> bool:
    """Whether a GetRenderSettings answer holds settings, not an error or nothing."""
    return isinstance(settings, dict) and bool(settings) and "error" not in settings


def restore_settings(project: Any, changed: Dict[str, Any], before: Dict[str, Any]) -> Dict[str, Any]:
    """Put back the keys in `changed` from `before`, a GetRenderSettings answer.

    {restore_success, not_restored?}. A key that was not read cannot be put back,
    and an empty CustomName makes Resolve refuse the whole payload (19.1.3.7), so
    neither is sent.
    """
    back = {k: before[k] for k in changed if before.get(k) is not None and not (k == "CustomName" and not before[k])}
    restored = bool(project.SetRenderSettings(back)) if back else False
    left = sorted(k for k in changed if not restored or k not in back)
    result: Dict[str, Any] = {"restore_success": not left}
    if left:
        result["not_restored"] = left
    return result


def missing_half(fmt: Optional[Any], codec: Optional[Any]) -> Optional[str]:
    """`format` or `codec` when only the other one was given: Resolve sets them as a pair."""
    if bool(fmt) == bool(codec):
        return None
    return "codec" if fmt else "format"
