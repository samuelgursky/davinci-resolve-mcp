"""How long a call over the in-app bridge may take, and whether it may be repeated.

A read answers at once or Resolve is stuck, so it gets a short limit. A change can
legitimately take minutes, and giving up on one early is worse than waiting: it
goes on inside Resolve and the caller no longer learns how it ended.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Tuple

READ_SECONDS = 30.0
CHANGE_SECONDS = 300.0
#: Speech and image analysis, project archives and renders that block: as long as the media.
LONG_SECONDS = 3600.0

#: Whole words: `IsolateVoice` would not be a question.
_READ_METHOD = re.compile(r"(Get|Is|Has|Find)(?![a-z])")
_LONG_METHODS = (
    "Analyze", "ArchiveProject", "AutoSyncAudio", "CreateMagicMask", "CreateSubtitlesFromAudio",
    "DetectSceneCuts", "GenerateSpeech", "PerformAudioClassification", "RegenerateMagicMask",
    "RemoveMotionBlur", "Render", "RestoreCloudProject", "RestoreProject", "SmartReframe",
    "Stabilize", "TranscribeAudio",
)
_READ_OPERATIONS = frozenset({
    "health", "list_projects", "get_project", "list_timelines", "get_timeline", "list_media",
    "get_render_formats", "list_methods", "get_attribute", "get_item", "release_handles",
})
#: They act on the bridge, not on the project, and nothing is lost by asking twice.
LIFECYCLE_OPERATIONS = frozenset({"shutdown", "reload"})


def is_read(method: str) -> bool:
    """Does this Resolve method only look? Anything not known to is taken as a change."""
    return _READ_METHOD.match(method) is not None


def policy(operation: str, arguments: Dict[str, Any]) -> Tuple[float, bool]:
    """(seconds to wait, does it change something)."""
    if operation == "call":
        method = str(arguments.get("method") or "")
        if is_read(method):
            return READ_SECONDS, False
        return (LONG_SECONDS if method.startswith(_LONG_METHODS) else CHANGE_SECONDS), True
    if operation in _READ_OPERATIONS:
        return READ_SECONDS, False
    return (READ_SECONDS if operation in LIFECYCLE_OPERATIONS else CHANGE_SECONDS), True
