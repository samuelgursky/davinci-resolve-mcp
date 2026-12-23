"""Rebuild timelines whose clips went offline after a Start TC change (issue #447).

An item keeps the source timecode it was cut with. When the pool clip's Start TC changes,
the item loses its Media Pool clip, and relinking does not help because the file never
moved. Measured on Studio 19.1.3.7, such an item still answers `GetLeftOffset` (its in
point, counted from the start of the file in timeline frames), its place, its grade, its
Inspector values and its Fusion comps. That is enough to cut the same frames in again.

The original timeline is never changed. Each one is duplicated, only the offline items of
the copy are replaced, and what they carried is read from the original, because
`DuplicateTimeline` drops the Fusion comps of offline items. The copy has a working name until it is done,
so a run that was cut off is never mistaken for a finished one.

`plan` only reads. `rebuild` gets the server's placement and copy helpers as `ops`.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.utils import frame_math
from src.utils.replace_item import OK, UNREAD, compare, item_id, read, read_int, unmet

SUFFIX = " (rebuilt)"
UNFINISHED = " (rebuild unfinished)"
_ARCHIVED = re.compile(r"_archived_v\d{2,}$")

NOT_CARRIED = [
    "transitions next to a replaced clip",
    "Inspector keyframes",
    "grade versions other than the active one",
    "takes",
    "audio levels and channel choices that this Resolve build does not let a script read",
]


class NotListed(RuntimeError):
    """A track could not be read, so nothing can be said about the timeline."""


def walk(timeline: Any) -> List[Tuple[str, int, Any]]:
    """Every video and audio item as (track type, track index, item)."""
    found = []
    for kind in ("video", "audio"):
        count = read_int(timeline, "GetTrackCount", kind)
        if count is None:
            raise NotListed(f"Resolve did not say how many {kind} tracks there are")
        for track in range(1, count + 1):
            items = read(timeline, "GetItemListInTrack", kind, track)
            if not isinstance(items, (list, tuple)):
                raise NotListed(f"Resolve did not list the items on {kind} track {track}")
            found.extend((kind, track, item) for item in items)
    return found


def _pool_clip(item: Any) -> Any:
    """The item's pool clip, None when it has none, UNREAD when Resolve did not answer."""
    return read(item, "GetMediaPoolItem")


def _seconds(item: Any, method: str) -> Optional[float]:
    value = read(item, method)
    try:
        return None if value in (None, UNREAD) or isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _retimed(item: Any, duration: int, timeline_fps: float) -> Optional[bool]:
    """Whether the item plays more or less source time than it fills. None: cannot tell."""
    first, last = _seconds(item, "GetSourceStartTime"), _seconds(item, "GetSourceEndTime")
    if first is None or last is None:
        return None
    # 29.97 is counted as either 30 or 30000/1001 frames a second; either one at normal speed is fine.
    rates = {float(frame_math.exact_frame_rate(timeline_fps)), float(frame_math.nominal_rate(timeline_fps))}
    return all(abs((last - first) * rate - duration) > 1.01 for rate in rates)


def _is_title(item: Any) -> bool:
    """A Fusion title answers zero for its source; a plain title or generator answers nothing."""
    return (read_int(item, "GetLeftOffset") == 0 and _seconds(item, "GetSourceStartTime") == 0
            and bool(read_int(item, "GetFusionCompCount")))


def _match(name: str, by_id: Dict[str, Any], by_name: Dict[str, List[Any]],
           clip_map: Dict[str, Any]) -> Tuple[Any, Optional[str]]:
    if name in clip_map:
        clip = by_id.get(str(clip_map[name]))
        return clip, None if clip else f"clip_map gives {clip_map[name]!r}, which is no clip id in the Media Pool"
    found = by_name.get(name) or []
    if len(found) == 1:
        return found[0], None
    if not found:
        return None, "no clip in the Media Pool has this name; name one with clip_map"
    return None, (f"{len(found)} clips have this name; narrow it with folder_path, or name one with clip_map: "
                  + ", ".join(str(item_id(clip)) for clip in found))


def _exact_start(item: Any, estimate: int, fps: float, old_start_tc: str) -> Optional[int]:
    """The in point in source frames, from the item's source time and the clip's old Start TC.

    The offset Resolve reports is rounded to timeline frames, so it only has to agree to
    within a frame. That also settles whether the time was counted at 30 or 30000/1001.
    """
    seconds, first = _seconds(item, "GetSourceStartTime"), frame_math.timecode_to_frames(old_start_tc, fps)
    if seconds is None or first is None:
        return None
    rates = (float(frame_math.exact_frame_rate(fps)), float(frame_math.nominal_rate(fps)))
    fits = {round(seconds * rate) - first for rate in rates}
    fits = {frame for frame in fits if abs(frame - estimate) <= 1}
    return fits.pop() if len(fits) == 1 else None


def _source_range(row: Dict[str, Any], clip: Any, timeline_fps: float, old_start_tc: Any) -> Optional[str]:
    """Fill in which frames of the clip the item showed, or say why that is not known."""
    fps = frame_math.parse_frame_rate(read(clip, "GetClipProperty", "FPS"))
    if not fps:
        return "the matching clip's frame rate could not be read"
    row["source_start"] = frame_math.source_offset(row["_left"], fps, timeline_fps)
    if abs(fps - timeline_fps) > 1e-3:
        if old_start_tc:
            exact = _exact_start(row["_item"], row["source_start"], fps, str(old_start_tc))
            if exact is None:
                return f"old_start_tc {old_start_tc!r} does not agree with the source time the item still reports"
            row["source_start"] = exact
        else:
            row["note"] = (f"The clip is {fps:g} fps on a {timeline_fps:g} fps timeline, so its first frame can be "
                           "one source frame out. Give the clip's old Start TC in old_start_tc to get it exactly.")
    row["source_end"] = row["source_start"] + frame_math.source_length(row["duration"], fps, timeline_fps)
    row["_ratio"] = fps / timeline_fps
    try:
        frames = int(read(clip, "GetClipProperty", "Frames"))
    except (TypeError, ValueError):
        frames = None
    if row["source_start"] < 0 or (frames and row["source_end"] > frames + 1):
        return (f"it used source frames {row['source_start']} to {row['source_end']}, and the matching clip has "
                f"{frames}: this is probably another clip with the same name")
    return None


def plan(timeline: Any, timeline_fps: float, by_id: Dict[str, Any], by_name: Dict[str, List[Any]],
         clip_map: Dict[str, Any], old_start_tc: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """What a rebuild would do: `replace` rows, `blocked` rows with a reason, and counts."""
    result: Dict[str, Any] = {"replace": [], "blocked": [], "online": 0, "titles_and_generators": 0}
    for kind, track, item in walk(timeline):
        clip = _pool_clip(item)
        if clip not in (None, UNREAD):
            result["online"] += 1
            continue
        name = str(read(item, "GetName"))
        left = read_int(item, "GetLeftOffset")
        if clip is None and left is None and _seconds(item, "GetSourceStartTime") is None:
            result["titles_and_generators"] += 1
            continue
        row = {"name": name, "track": f"{kind}:{track}", "start": read_int(item, "GetStart"),
               "duration": read_int(item, "GetDuration"), "_kind": kind, "_track": track,
               "_item": item, "_left": left}
        target, reason = _match(name, by_id, by_name, clip_map)
        if target is None and clip is None and name not in clip_map and name not in by_name and _is_title(item):
            result["titles_and_generators"] += 1
            continue
        if clip is UNREAD:
            reason = "Resolve did not say whether the item has a Media Pool clip"
        elif not reason and (left is None or row["start"] is None or not row["duration"]):
            reason = "Resolve did not report where the item sits or which frames it uses"
        elif not reason:
            retimed = _retimed(item, row["duration"], timeline_fps)
            if retimed is None:
                reason = "Resolve did not report the item's source times, so a speed change could not be ruled out"
            elif retimed:
                reason = "it has a speed change, which a new cut would not carry"
            else:
                reason = _source_range(row, target, timeline_fps, (old_start_tc or {}).get(name))
        if reason:
            result["blocked"].append({**row, "reason": reason})
        else:
            result["replace"].append({**row, "clip_id": item_id(target), "_clip": target})
    return result


def public(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{key: value for key, value in row.items() if not key.startswith("_")} for row in rows]


def skip_reason(name: str, names: Sequence[str]) -> Optional[str]:
    """Why a timeline picked up by timelines='all' is left out."""
    if _ARCHIVED.search(name):
        return "archived version"
    if name.endswith(UNFINISHED):
        return "left by a rebuild that did not finish; it is safe to delete"
    if name.endswith(SUFFIX) and name[:-len(SUFFIX)] in names:
        return "already a rebuilt copy"
    return None


def _key(kind: str, track: int, item: Any) -> Tuple[Any, ...]:
    return kind, track, read_int(item, "GetStart"), read_int(item, "GetDuration")


def _by_place(timeline: Any) -> Dict[Tuple[Any, ...], Any]:
    return {_key(kind, track, item): item for kind, track, item in walk(timeline)}


def _restore_dropped_comps(ops: Any, originals: Dict[Tuple[Any, ...], Any], copies: Dict[Tuple[Any, ...], Any],
                           replaced: set) -> List[Dict[str, Any]]:
    """Put back Fusion comps that DuplicateTimeline dropped from items this rebuild leaves alone."""
    rows = []
    for key, item in originals.items():
        wanted = 0 if key in replaced or key[0] != "video" else read_int(item, "GetFusionCompCount")
        if not wanted or key not in copies or read_int(copies[key], "GetFusionCompCount"):
            continue
        done = ops.copy_state(item, copies[key], ["fusion"])["fusion"]
        rows.append({"name": str(read(item, "GetName")), "track": f"{key[0]}:{key[1]}", "start": key[2],
                     "comps": wanted, "restored": bool(done.get("success"))})
    return rows


def _place(ops: Any, copy: Any, row: Dict[str, Any]) -> Tuple[Any, Dict[str, Any]]:
    """Cut one clip into the gap its offline item left, carry the item's state over, and check it."""
    kind = row["_kind"]
    info = {"mediaPoolItem": row["_clip"], "startFrame": row["source_start"], "endFrame": row["source_end"],
            "recordFrame": row["start"], "trackIndex": row["_track"], "mediaType": 1 if kind == "video" else 2}
    placed, _, attempts = ops.append(copy, info, duration=row["duration"], ratio=row["_ratio"], track_type=kind)
    if placed is None:
        return None, {"error": "The clip could not be placed, so there is a gap in the copy here", "attempts": attempts}
    checks = [
        compare("position", row["start"], read_int(placed, "GetStart")),
        compare("duration", row["duration"], read_int(placed, "GetDuration")),
        compare("source in point", row["_left"], read_int(placed, "GetLeftOffset")),
        compare("media", row["clip_id"], item_id(_pool_clip(placed))),
        *ops.carry(row["_item"], placed, kind),
    ]
    failed = unmet(checks)
    outcome: Dict[str, Any] = {"timeline_item_id": item_id(placed), "verified": not failed}
    if failed:
        outcome["failed_checks"] = failed
    versions = ops.other_versions(row["_item"]) if kind == "video" else []
    if versions:
        outcome["grade_versions_not_carried"] = versions
    return placed, outcome


def _relink(copy: Any, replaced: Dict[Tuple[Any, ...], Any], rows: Sequence[Dict[str, Any]],
            copies: Dict[Tuple[Any, ...], Any]) -> List[str]:
    """Link replaced items to the partners their originals had. Returns the names that did not link."""
    failed, seen = [], set()
    for row in rows:
        partners = read(row["_item"], "GetLinkedItems")
        if partners is UNREAD:
            failed.append(row["name"])
            continue
        keys = {_key(row["_kind"], row["_track"], row["_item"])}
        for partner in partners or []:
            where = read(partner, "GetTrackTypeAndIndex")
            if isinstance(where, (list, tuple)) and len(where) == 2 and str(where[0]).lower() in ("video", "audio"):
                keys.add(_key(str(where[0]).lower(), int(where[1]), partner))
        if len(keys) < 2 or frozenset(keys) in seen:
            continue
        seen.add(frozenset(keys))
        group = [replaced.get(key) or copies.get(key) for key in keys]
        if None in group or read(copy, "SetClipsLinked", group, True) is not True:
            failed.append(row["name"])
    return failed


def rebuild(ops: Any, timeline: Any, planned: Dict[str, Any], name: str) -> Dict[str, Any]:
    """Duplicate `timeline`, replace its offline items, and give the finished copy `name`."""
    rows = planned["replace"]
    originals = _by_place(timeline)
    targets = {_key(row["_kind"], row["_track"], row["_item"]): row for row in rows}
    copy = timeline.DuplicateTimeline(ops.unique_name(str(timeline.GetName()) + UNFINISHED))
    if not copy:
        return {"status": "failed", "error": "Resolve did not duplicate the timeline"}
    result: Dict[str, Any] = {"timeline_id": item_id(copy), "timeline_name": str(copy.GetName())}
    if not ops.make_current(copy):
        return {**result, "status": "failed", "error": "The copy could not be made current, so it was left as it is"}
    copies = _by_place(copy)
    if len(targets) != len(rows) or any(_pool_clip(copies.get(key)) is not None for key in targets):
        return {**result, "status": "failed",
                "error": "The copy does not have the same offline items in the same places; nothing in it was changed"}

    restored = _restore_dropped_comps(ops, originals, copies, set(targets))
    # The copy keeps the original's locks. They are read from the copy because GetIsTrackLocked
    # answers False for a timeline that is not current (measured on 19.1.3.7).
    locked = [where for where in sorted({(row["_kind"], row["_track"]) for row in rows})
              if read(copy, "GetIsTrackLocked", *where) is True]
    try:
        for kind, track in locked:
            ops.took(copy, "SetTrackLock", kind, track, False)
        if not ops.delete(copy, [copies[key] for key in targets]):
            return {**result, "status": "failed", "error": "Resolve did not remove the offline items from the copy"}
        replaced, done = {}, []
        for key, row in targets.items():
            placed, outcome = _place(ops, copy, row)
            if placed is not None:
                replaced[key] = placed
            done.append({**public([row])[0], **outcome})
        unlinked = _relink(copy, replaced, rows, copies)
    finally:
        relocked = all([ops.took(copy, "SetTrackLock", kind, track, True) for kind, track in locked])

    problems = []
    unverified = sum(1 for row in done if not row.get("verified"))
    if unverified:
        problems.append(f"{unverified} replaced clip(s) could not be placed or did not match the original")
    if any(not row["restored"] for row in restored):
        problems.append("a Fusion comp that Resolve dropped while duplicating could not be put back")
    if len(walk(copy)) != len(originals):
        problems.append("the copy does not have as many items as the original")
    result["replaced"] = done
    if restored:
        result["fusion_comps_restored"] = restored
    if unlinked:
        result["not_linked"] = unlinked
    if not relocked:
        result["warning"] = "A track that was locked in the original could not be locked again in the copy."
    result["still_offline"] = len(planned["blocked"]) + sum(1 for row in done if "error" in row)
    if problems:
        return {**result, "status": "incomplete", "error": "; ".join(problems)}
    if not ops.took(copy, "SetName", name):
        return {**result, "status": "incomplete", "error": f"The copy is finished but could not be renamed to {name!r}"}
    return {**result, "timeline_name": name, "status": "partly_rebuilt" if planned["blocked"] else "rebuilt"}


__all__ = ["NOT_CARRIED", "NotListed", "OK", "SUFFIX", "UNFINISHED", "plan", "public", "rebuild", "skip_reason", "walk"]
