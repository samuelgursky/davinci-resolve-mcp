"""Ask before changing the Start TC of a clip that is already in use.

A timeline item keeps the source timecode range it was cut with. Changing the pool
clip's Start TC afterwards takes those items offline (measured on 19.1.3.7), with nothing a
relink can fix because the file never moved (issue #447, Studio 21.2.1.7).

`Usage` decides whether to ask: one property read, and on a 19.1.3.7 project of 2,168
clips and 52 timelines it was above zero for every clip a timeline scan found. The
scan only fills in the preview. It is slow on a large project, so it has a time limit.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

START_TC_KEY = "Start TC"
SCAN_SECONDS = 10.0

WARNING = (
    "This clip is already in use. Timeline items keep the source timecode they were cut "
    "with, so changing Start TC can take them offline, and relinking does not repair that. "
    "Setting the old Start TC again brings them back."
)


def is_start_tc(key: Any) -> bool:
    return isinstance(key, str) and key.strip().lower() == START_TC_KEY.lower()


def _read(clip: Any, key: str) -> Any:
    try:
        return clip.GetClipProperty(key)
    except Exception:
        return None


def current_start_tc(clip: Any) -> Any:
    return _read(clip, START_TC_KEY)


def usage_count(clip: Any) -> Optional[int]:
    """How many times Resolve says the clip is used; None when it cannot be read."""
    try:
        return int(str(_read(clip, "Usage")).strip())
    except (TypeError, ValueError):
        return None


def needs_confirmation(clip: Any, value: Any) -> bool:
    """True when the write changes Start TC and the clip is used, or may be."""
    current = current_start_tc(clip)
    if current and str(current).strip() == str(value).strip():
        return False
    return usage_count(clip) != 0


def find_timeline_uses(project: Any, clip_id: Any, *, seconds: float = SCAN_SECONDS) -> Dict[str, Any]:
    """Timelines whose items point straight at the clip. `complete` is False when the
    time limit ran out or a timeline could not be read."""
    deadline = time.monotonic() + seconds
    found: List[Dict[str, Any]] = []
    scanned, complete = 0, True
    try:
        total = int(project.GetTimelineCount() or 0)
    except Exception:
        return {"timelines": [], "scanned": 0, "total": None, "complete": False}
    for index in range(1, total + 1):
        if time.monotonic() > deadline:
            complete = False
            break
        try:
            timeline = project.GetTimelineByIndex(index)
            items = 0
            for kind in ("video", "audio"):
                for track in range(1, int(timeline.GetTrackCount(kind) or 0) + 1):
                    for item in timeline.GetItemListInTrack(kind, track) or []:
                        pool_item = item.GetMediaPoolItem()
                        if pool_item and pool_item.GetUniqueId() == clip_id:
                            items += 1
            scanned += 1
            if items:
                found.append({"name": timeline.GetName(), "id": timeline.GetUniqueId(), "items": items})
        except Exception:
            complete = False
    return {"timelines": found, "scanned": scanned, "total": total, "complete": complete}


def build_preview(operation: str, project: Any, clip: Any, value: Any) -> Dict[str, Any]:
    clip_id = clip.GetUniqueId()
    usage = usage_count(clip)
    uses = find_timeline_uses(project, clip_id)
    preview: Dict[str, Any] = {
        "operation": operation,
        "warning": WARNING,
        "clip": {"clip_id": clip_id, "name": clip.GetName()},
        "start_tc": {"current": current_start_tc(clip), "new": value},
        "usage": usage,
        "used_in": uses,
    }
    notes = []
    if usage is None:
        notes.append("Resolve did not report whether the clip is in use, so it is treated as used.")
    if not uses["complete"]:
        notes.append("Not every timeline was checked, so the list may be incomplete.")
    if usage and not uses["timelines"]:
        notes.append("No checked timeline uses the clip directly. It may be used inside a compound or multicam clip.")
    if notes:
        preview["notes"] = notes
    return preview
