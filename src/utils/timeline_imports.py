"""Whether an import created the timeline it returned.

ImportTimelineFromFile can hand back a timeline that was already in the project
(api_truth: the name inside the file wins). Only a timeline whose id was absent
before the import may be renamed, relinked or deleted by the code that imported it.
"""

from typing import Any, Optional, Set, Tuple


def timeline_ids(project: Any) -> Tuple[Set[str], bool]:
    """(ids of the project's timelines, whether every one of them could be read)."""
    count = project.GetTimelineCount()
    ids, complete = set(), count is not None
    for index in range(1, int(count or 0) + 1):
        timeline = project.GetTimelineByIndex(index)
        uid = timeline.GetUniqueId() if timeline else None
        if uid:
            ids.add(str(uid))
        else:
            complete = False
    return ids, complete


def created_new(timeline: Any, before: Tuple[Set[str], bool]) -> Optional[bool]:
    """True, False, or None when the list taken before the import had gaps."""
    ids, complete = before
    uid = timeline.GetUniqueId()
    if uid and str(uid) in ids:
        return False
    return True if uid and complete else None
