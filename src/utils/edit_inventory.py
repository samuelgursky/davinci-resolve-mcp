"""What is on a timeline, read once, for planning an edit and for proving it still applies.

Two readings share one row shape. `read_state` is the small one: enough to tell
whether the timeline changed since a plan was made. `read_inventory` adds what a
planner needs to carry an item into a rebuilt timeline without changing it: its
media rate, whether it is retimed, and what Resolve says it is linked to.

A read that failed is never reported as an empty track: it is listed in
`unreadable`, and a plan is not made from it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.utils.frame_math import parse_frame_rate, timeline_drop_frame
from src.utils.resolve_probe import has_method

KINDS = ("video", "audio", "subtitle")

#: Timeline frames a source span may differ from the record span before the item
#: counts as retimed. Rounding between two rates costs up to one at each end.
RETIME_TOLERANCE_FRAMES = 2

STATE_FIELDS = ("kind", "track_index", "timeline_start_frame", "timeline_end_frame",
                "media_ref", "source_start", "source_end")


def _call(obj: Any, name: str, *args: Any) -> Any:
    if not has_method(obj, name):
        return None
    try:
        return getattr(obj, name)(*args)
    except Exception:
        return None


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return None


def _float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _walk(tl: Any) -> Tuple[List[Tuple[str, int, Any]], List[str]]:
    found: List[Tuple[str, int, Any]] = []
    unreadable: List[str] = []
    for kind in KINDS:
        count = _int(_call(tl, "GetTrackCount", kind))
        if count is None:
            unreadable.append(f"{kind} tracks")
            continue
        for index in range(1, count + 1):
            items = _call(tl, "GetItemListInTrack", kind, index)
            # {} is how an empty Lua table crosses the bridge.
            if items == {}:
                items = []
            if not isinstance(items, (list, tuple)):
                unreadable.append(f"{kind} track {index}")
                continue
            found.extend((kind, index, item) for item in items)
    return found, unreadable


def _state_row(kind: str, index: int, item: Any) -> Tuple[Dict[str, Any], Any]:
    media = _call(item, "GetMediaPoolItem")
    media_id = _call(media, "GetUniqueId")
    start = _int(_call(item, "GetSourceStartFrame"))
    origin = "GetSourceStartFrame"
    if start is None:
        start, origin = _int(_call(item, "GetLeftOffset")), "GetLeftOffset"
    return {
        "kind": kind,
        "track_index": index,
        "timeline_start_frame": _int(_call(item, "GetStart")),
        "timeline_end_frame": _int(_call(item, "GetEnd")),
        "media_ref": str(media_id) if media_id else None,
        "source_start": start,
        "source_start_origin": origin,
        # A speed change can leave the start and the record length as they were.
        "source_end": _int(_call(item, "GetSourceEndFrame")),
    }, media


def read_state(tl: Any) -> Dict[str, Any]:
    """The rows that say whether a timeline is still the one a plan was made on."""
    found, unreadable = _walk(tl)
    return {"rows": [_state_row(kind, index, item)[0] for kind, index, item in found],
            "unreadable": unreadable}


def item_speed(item: Any, record_frames: Optional[int], timeline_fps: Optional[float],
               media_fps: Optional[float]) -> str:
    """"normal", "retimed" or "unknown": does the item play its media at 100%?

    19.x reports no speed, so this compares how much source an item spans with
    how long it lasts. Both source readers answer 0 when they cannot read, which
    says nothing about the speed.
    """
    if not record_frames or not timeline_fps:
        return "unknown"
    start, end = (_float(_call(item, n)) for n in ("GetSourceStartTime", "GetSourceEndTime"))
    span = None if start is None or end is None or start == end else (end - start) * timeline_fps
    if span is None:
        start, end = (_float(_call(item, n)) for n in ("GetSourceStartFrame", "GetSourceEndFrame"))
        if start is None or end is None or start == end or not media_fps:
            return "unknown"
        span = (end - start) * timeline_fps / media_fps
    slack = RETIME_TOLERANCE_FRAMES + (timeline_fps / media_fps if media_fps else 0)
    return "normal" if abs(span - record_frames) <= slack else "retimed"


def read_inventory(tl: Any, timeline_fps: float) -> Dict[str, Any]:
    """Every item on every track, with what a planner needs to carry it."""
    found, unreadable = _walk(tl)
    rows: List[Dict[str, Any]] = []
    media_seen: Dict[str, Tuple[Optional[float], Any]] = {}
    for kind, index, item in found:
        row, media = _state_row(kind, index, item)
        media_ref = row["media_ref"]
        if media is not None and media_ref not in media_seen:
            path = _call(media, "GetClipProperty", "File Path")
            media_seen[media_ref] = (parse_frame_rate(_call(media, "GetClipProperty", "FPS")),
                                     path if isinstance(path, str) and path else None)
        fps, path = media_seen.get(media_ref, (None, None))
        start, end = row["timeline_start_frame"], row["timeline_end_frame"]
        item_id = _call(item, "GetUniqueId")
        source = row["source_start"]
        if source is not None and row["source_start_origin"] == "GetLeftOffset" and kind == "audio" and fps:
            # GetLeftOffset counts an audio item in timeline frames.
            source = int(round(source * fps / timeline_fps))
        row.update({
            "item_id": str(item_id) if item_id else None,
            "item_name": _call(item, "GetName"),
            "source_start_frame": source,
            "media_path": path,
            "clip_fps": fps,
            "speed": (item_speed(item, None if start is None or end is None else end - start,
                                 timeline_fps, fps) if media is not None else None),
        })
        if kind == "video":
            linked = _call(item, "GetLinkedItems")
            row["linked_ids"] = (
                [str(i) for i in (_call(other, "GetUniqueId") for other in linked) if i]
                if isinstance(linked, (list, tuple)) else None)
        rows.append(row)
    return {"rows": rows, "unreadable": unreadable}


# -- binding a plan to the timeline it was made on ----------------------------


def state_rows(reading: Mapping[str, Any]) -> List[List[Any]]:
    return sorted(([row.get(field) for field in STATE_FIELDS] for row in reading["rows"]),
                  key=lambda r: json.dumps(r, default=str))


def state_hash(rows: Sequence[Any]) -> str:
    return hashlib.sha256(json.dumps(list(rows), default=str).encode("utf-8")).hexdigest()[:16]


def binding(tl: Any, reading: Mapping[str, Any]) -> Dict[str, Any]:
    """The plan fields that tie it to this timeline in this state."""
    rows = state_rows(reading)
    uid = _call(tl, "GetUniqueId")
    return {"timeline_uid": str(uid) if uid else None,
            "timeline_drop_frame": bool(timeline_drop_frame(tl)),
            "timeline_state_hash": state_hash(rows),
            "timeline_state": rows}


def _describe(row: Sequence[Any]) -> Dict[str, Any]:
    return dict(zip(STATE_FIELDS, row))


def state_changes(before: Sequence[Any], after: Sequence[Any], *, sample: int = 5) -> Dict[str, Any]:
    """What a plan's timeline looked like that it no longer does, and the reverse."""
    left = [json.dumps(r, default=str) for r in before]
    right = [json.dumps(r, default=str) for r in after]
    gone, new = list(left), []
    for row in right:
        if row in gone:
            gone.remove(row)
        else:
            new.append(row)
    return {
        "items_when_planned": len(left), "items_now": len(right),
        "no_longer_there": len(gone), "not_there_when_planned": len(new),
        "no_longer_there_sample": [_describe(json.loads(r)) for r in gone[:sample]],
        "not_there_when_planned_sample": [_describe(json.loads(r)) for r in new[:sample]],
    }


def check_binding(plan: Mapping[str, Any], tl: Any, *, allow_stale: bool = False) -> Optional[Dict[str, Any]]:
    """None when the plan still fits `tl`, else {message, code, remediation, state}.

    `allow_stale` covers one case only: a plan saved before plans recorded the
    timeline they were made on. A plan that did record it and no longer matches
    is refused whatever the caller passes.
    """
    recorded = plan.get("timeline_state_hash")
    replan = "Run the plan action again on the timeline as it is now, review it, then execute that plan."
    if not recorded:
        if allow_stale:
            return None
        return {
            "message": "This plan does not say what its timeline looked like when it was made, so it "
                       "cannot be checked against the timeline as it is now. Nothing was changed.",
            "code": "PLAN_UNBOUND",
            "remediation": replan + " To run this older plan without that check, pass allow_stale=true.",
            "state": {"plan_id": plan.get("plan_id")},
        }
    reading = read_state(tl)
    rows = state_rows(reading)
    if not reading["unreadable"] and state_hash(rows) == recorded:
        return None
    state: Dict[str, Any] = {"plan_id": plan.get("plan_id")}
    if reading["unreadable"]:
        state["unreadable"] = reading["unreadable"]
        message = "The timeline could not be read in full, so the plan cannot be checked against it."
    else:
        state["changes"] = state_changes(plan.get("timeline_state") or [], rows)
        message = "The timeline has changed since this plan was made."
    return {"message": message + " Nothing was changed.", "code": "PLAN_STALE",
            "remediation": replan, "state": state}
