"""Which timeline in the project is the one that was recorded.

Timeline names are free text and need not be unique, so a name cannot say which
of two timelines a stored row means. The unique id can. A name is used only when
there is no id to go by (a row written before ids were recorded, or a build that
does not answer GetUniqueId), and only when exactly one timeline has it.
"""
from __future__ import annotations

from typing import Any, List, NamedTuple, Optional, Sequence

from src.utils.resolve_writes import unique_id


def timeline_id(timeline: Any) -> Optional[str]:
    value = unique_id(timeline)
    return str(value) if value else None


class Entry(NamedTuple):
    timeline: Any
    id: Optional[str]
    name: Optional[str]


class Match(NamedTuple):
    timeline: Any  # None when no timeline could be settled on
    by: Optional[str]  # "id" | "name"
    problem: Optional[str]


def list_timelines(project: Any) -> List[Entry]:
    out = []
    for index in range(1, int(project.GetTimelineCount() or 0) + 1):
        timeline = project.GetTimelineByIndex(index)
        if timeline is None:
            continue
        try:
            name = timeline.GetName()
        except Exception:
            name = None
        out.append(Entry(timeline, timeline_id(timeline), name))
    return out


def find_by_name(entries: Sequence[Entry], name: str) -> Match:
    named = [entry for entry in entries if entry.name == name]
    if len(named) == 1:
        return Match(named[0].timeline, "name", None)
    if not named:
        return Match(None, None, f"Timeline '{name}' not found")
    return Match(None, None, f"{len(named)} timelines are named '{name}', so the name does not say which one is meant")


def find_recorded(entries: Sequence[Entry], name: str, recorded_id: Optional[str]) -> Match:
    """The timeline a stored row means: by its id when it has one, else by its name.

    A recorded id that is gone does not fall back to the name: whatever carries
    the name now is known to be a different timeline.
    """
    if not recorded_id or not any(entry.id for entry in entries):
        return find_by_name(entries, name)
    for entry in entries:
        if entry.id == recorded_id:
            return Match(entry.timeline, "id", None)
    problem = f"Archived timeline '{name}' is no longer in the project"
    if any(entry.name == name for entry in entries):
        problem += ("; a timeline with that name exists, but its id is not the recorded one, so it may be "
                    "another timeline")
    return Match(None, None, problem)
