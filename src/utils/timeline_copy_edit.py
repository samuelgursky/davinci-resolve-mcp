"""Slip, trim and split timeline items through an edited copy of the timeline.

Resolve 19.x cannot slip, trim or split an item through the scripting API. This route exports the
timeline as a native .drt, changes only the named clips' in-points and lengths in the file
(``drt_clip_edit``), imports it as a NEW timeline, and compares every item of the new
timeline with what was planned, through Resolve's own answers (GetStart, GetEnd,
GetLeftOffset, media ids). Only then is the new timeline made current. The original timeline
is never changed, and it stays current on any refusal, failure or preview.

DRT is the only exchange format that keeps grades and grade versions (measured on Studio
19.1.3.7; FCPXML, FCP 7 XML and AAF come back ungraded), which is why the copy goes through it.

The change runs as an ``operation_spec`` operation with one route, ``edited_copy``. A copy
that does not compare is deleted (it is the timeline this call imported, never another one)
and the state is read again to report whether the project is as it was.
"""
from __future__ import annotations

import logging
import shutil
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.utils import drt_clip_edit
from src.utils.frame_math import parse_frame_rate, timecode_to_frames, timeline_drop_frame
from src.utils.operation_spec import OperationSpec, Route, run_operation
from src.utils.resolve_writes import set_current_timeline, describe_switch_failure
from src.utils.timeline_imports import created_new, timeline_ids

ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger("davinci-resolve-mcp.timeline_copy_edit")

COVERED = ["track_counts", "item_names", "item_record_bounds", "item_source_in_points", "media_ids",
           "split_links", "original_timeline_unchanged"]
NOT_COMPARED = ["grade_values", "inspector_keyframes", "fusion_compositions", "markers", "transitions",
                "subtitle_tracks"]


#: The server's error categories for this route's codes; anything else is invalid_input.
_CATEGORY = {"UNSUPPORTED_TRACK_TYPE": "unsupported", "NO_MEDIA": "unsupported", "MIXED_FRAME_RATE": "unsupported",
             "RETIMED": "unsupported", "DRT_EDIT_REFUSED": "unsupported", "ITEM_UNREADABLE": "resolve_api_failed",
             "EXPORT_FAILED": "resolve_api_failed", "EDIT_FAILED": "resolve_api_failed",
             "EDIT_CONTRADICTED": "resolve_api_failed", "EDIT_UNVERIFIED": "resolve_api_failed",
             "EDIT_REFUSED": "precondition", "NAME_TAKEN": "precondition",
             "PLAYHEAD_UNREADABLE": "resolve_api_failed", "PLAYHEAD_OUTSIDE_ITEM": "precondition",
             "SPLIT_OUTSIDE_ITEM": "precondition"}


def _fail(message: str, code: str, **extra: Any) -> Dict[str, Any]:
    """The server's error envelope, with this route's own fields beside it."""
    category = _CATEGORY.get(code, "invalid_input")
    return {"success": False, "error": {"message": message, "code": code, "category": category,
                                        "retryable": category == "resolve_api_failed" and code != "EDIT_CONTRADICTED"},
            **extra}


def _int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None



def inventory(timeline: Any) -> Dict[str, List[List[Tuple[Any, ...]]]]:
    """Every video and audio item as (name, start, end, media id, source in-point), by track."""
    result: Dict[str, List[List[Tuple[Any, ...]]]] = {}
    for kind in ("video", "audio"):
        count = timeline.GetTrackCount(kind)
        if count is None:
            raise RuntimeError(f"Resolve did not report how many {kind} tracks the timeline has")
        tracks = []
        for index in range(1, int(count) + 1):
            listed = timeline.GetItemListInTrack(kind, index)
            if listed is None:
                raise RuntimeError(f"Resolve did not list the items on {kind} {index}")
            rows = []
            for item in listed:
                media = item.GetMediaPoolItem()
                rows.append((item.GetName(), item.GetStart(), item.GetEnd(),
                             media.GetMediaId() if media else None, item.GetLeftOffset()))
            tracks.append(rows)
        result[kind] = tracks
    return result


def _find_item(timeline: Any, item_id: str) -> Optional[Any]:
    for kind in ("video", "audio"):
        for index in range(1, int(timeline.GetTrackCount(kind) or 0) + 1):
            for item in timeline.GetItemListInTrack(kind, index) or []:
                if str(item.GetUniqueId()) == str(item_id):
                    return item
    return None


def _ask(obj: Any, method: str, *args: Any) -> Any:
    """Call a method when the object has it; None when it does not (older builds, other objects)."""
    found = getattr(obj, method, None)
    return found(*args) if callable(found) else None


def _describe(item: Any, timeline_fps: Optional[float]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """(the item as the file names it, or a refusal)."""
    kind, track = _ask(item, "GetTrackTypeAndIndex") or (None, None)
    kind = str(kind).lower() if kind else None
    if kind not in ("video", "audio"):
        return None, _fail(f"'{item.GetName()}' is on a {kind} track; video and audio items are covered",
                           "UNSUPPORTED_TRACK_TYPE")
    media = item.GetMediaPoolItem()
    if media is None:
        return None, _fail(f"'{item.GetName()}' has no media (a generator, title or compound clip); "
                           "only clips of media are covered", "NO_MEDIA")
    start, duration, left = item.GetStart(), item.GetDuration(), item.GetLeftOffset()
    if None in (start, duration, left):
        return None, _fail(f"Resolve did not report where '{item.GetName()}' sits", "ITEM_UNREADABLE")
    media_fps = parse_frame_rate(media.GetClipProperty("FPS"))
    if kind == "video" and (media_fps is None or timeline_fps is None or abs(media_fps - timeline_fps) > 1e-3):
        return None, _fail(f"'{item.GetName()}' is at {media_fps} fps on a {timeline_fps} fps timeline; "
                           "a clip at another rate than its timeline is not covered yet", "MIXED_FRAME_RATE")
    source_start, source_end = _int(_ask(item, "GetSourceStartFrame")), _int(_ask(item, "GetSourceEndFrame"))
    if kind == "video" and source_start is not None and source_end is not None and source_end - source_start != duration:
        return None, _fail(f"'{item.GetName()}' plays {source_end - source_start} source frames in {duration}: "
                           "a retimed clip is not covered", "RETIMED")
    return {"kind": kind, "track": int(track), "start": int(start), "duration": int(duration),
            "in": int(left), "name": item.GetName(), "media_frames": _int(media.GetClipProperty("Frames")),
            "item": item}, None


def _playhead_frame(timeline: Any, timeline_fps: Optional[float]) -> Optional[int]:
    """The playhead as an absolute record frame, the frame space of GetStart and GetEnd."""
    if timeline_fps is None:
        return None
    return timecode_to_frames(timeline.GetCurrentTimecode(), timeline_fps,
                              drop_frame=bool(timeline_drop_frame(timeline, timeline_fps)))


def _to_playhead(item: Any, side: Any, playhead: Optional[int]) -> Tuple[int, int, Optional[Dict[str, Any]]]:
    """(trim_head, trim_tail, refusal) that bring one end of ``item`` to the playhead."""
    if side not in ("head", "tail"):
        return 0, 0, _fail("trim_to_playhead is 'head' or 'tail'", "INVALID_EDITS")
    if playhead is None:
        return 0, 0, _fail("The playhead could not be read as a frame", "PLAYHEAD_UNREADABLE")
    start, end = _int(item.GetStart()), _int(item.GetEnd())
    if start is None or end is None:
        return 0, 0, _fail(f"Resolve did not report where '{item.GetName()}' sits", "ITEM_UNREADABLE")
    if not start < playhead < end:
        return 0, 0, _fail(f"The playhead (frame {playhead}) is not inside '{item.GetName()}' ({start} to {end}); "
                           "nothing would be left to trim to", "PLAYHEAD_OUTSIDE_ITEM")
    return (playhead - start, 0, None) if side == "head" else (0, end - playhead, None)


def plan(timeline: Any, params: Dict[str, Any]) -> Tuple[Optional[List[Dict[str, Any]]], Optional[Dict[str, Any]]]:
    """(clip edits for drt_clip_edit, or a refusal). Linked items follow unless include_linked=false.

    Each edit row: ``timeline_item_id`` and any of ``slip_frames``, ``trim_head_frames``,
    ``trim_tail_frames``, or ``trim_to_playhead`` ('head' or 'tail', the frames worked out from
    where the playhead sits on that item); or, alone, ``split_frames`` (frames from the item's
    start) or ``split_at_playhead: true``. A linked item gets the same frames, and is split at
    the same record frame.
    """
    rows = params.get("edits")
    if not isinstance(rows, list) or not rows:
        return None, _fail("edits must be a list of {timeline_item_id, slip_frames?, trim_head_frames?, "
                           "trim_tail_frames?, trim_to_playhead?, split_frames?, split_at_playhead?}",
                           "INVALID_EDITS")
    timeline_fps = parse_frame_rate(timeline.GetSetting("timelineFrameRate"))
    include_linked = params.get("include_linked", True) not in (False, "false", "False", 0, "0")
    chosen: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("timeline_item_id"):
            return None, _fail("each edit needs timeline_item_id", "INVALID_EDITS")
        slip, trim = _int(row.get("slip_frames") or 0), _int(row.get("trim_tail_frames") or 0)
        head = _int(row.get("trim_head_frames") or 0)
        side = row.get("trim_to_playhead")
        split = _int(row.get("split_frames") or 0)
        split_here = row.get("split_at_playhead") in (True, "true", "True", 1, "1")
        if split is None or ((split or split_here) and (slip or trim or head or side is not None)):
            return None, _fail("a split is given alone, as a whole split_frames or split_at_playhead; slip or "
                               "trim the pieces in another call", "INVALID_EDITS")
        if split and split_here:
            return None, _fail("give split_frames or split_at_playhead, not both", "INVALID_EDITS")
        if side is not None and (head or trim):
            return None, _fail("trim_to_playhead works out the trim itself; give it without trim_head_frames "
                               "or trim_tail_frames", "INVALID_EDITS")
        if (slip is None or trim is None or head is None or trim < 0 or head < 0
                or (slip == 0 and trim == 0 and head == 0 and side is None and not split and not split_here)):
            return None, _fail("each edit needs a whole slip_frames, trim_head_frames or trim_tail_frames, "
                               "trim_to_playhead, split_frames or split_at_playhead (a trim shortens only)",
                               "INVALID_EDITS")
        item = _find_item(timeline, row["timeline_item_id"])
        if item is None:
            return None, _fail(f"No video or audio item with id {row['timeline_item_id']!r}", "ITEM_NOT_FOUND")
        if side is not None:
            head, trim, refusal = _to_playhead(item, side, _playhead_frame(timeline, timeline_fps))
            if refusal:
                return None, refusal
        split_at = None  # the absolute record frame of a split, the same for every linked item
        if split_here:
            split, _, refusal = _to_playhead(item, "head", _playhead_frame(timeline, timeline_fps))
            if refusal:
                return None, refusal
        if split:
            start = _int(item.GetStart())
            if start is None:
                return None, _fail(f"Resolve did not report where '{item.GetName()}' sits", "ITEM_UNREADABLE")
            split_at = start + split
        group = [item]
        if include_linked:
            group += list(_ask(item, "GetLinkedItems") or [])
        for member in group:
            uid = str(member.GetUniqueId())
            if uid in chosen:
                if ((chosen[uid]["slip"], chosen[uid]["trim_tail"], chosen[uid]["trim_head"], chosen[uid]["split_at"])
                        != (slip, trim, head, split_at)):
                    return None, _fail(f"'{member.GetName()}' is asked for two different edits "
                                       "(directly and as a linked item)", "CONFLICTING_EDITS")
                continue
            described, refusal = _describe(member, timeline_fps)
            if refusal:
                return None, refusal
            frames = described.pop("media_frames")
            member_split = 0
            if split_at is not None:
                member_split = split_at - described["start"]
                if not 0 < member_split < described["duration"]:
                    return None, _fail(f"'{member.GetName()}' ({described['start']} to "
                                       f"{described['start'] + described['duration']}) does not span frame "
                                       f"{split_at}, where it would be split", "SPLIT_OUTSIDE_ITEM")
            if described["in"] + slip + head < 0:
                return None, _fail(f"'{member.GetName()}': a slip of {slip} starts before the first frame "
                                   "of its media", "SLIP_OUT_OF_MEDIA")
            if frames is not None and described["in"] + slip + described["duration"] - trim > frames:
                return None, _fail(f"'{member.GetName()}': a slip of {slip} runs past the end of its "
                                   f"{frames}-frame media", "SLIP_OUT_OF_MEDIA")
            if described["duration"] - trim - head < 1:
                return None, _fail(f"'{member.GetName()}': trimming {head + trim} frames leaves nothing",
                                   "TRIM_TOO_LONG")
            chosen[uid] = {**described, "slip": slip, "trim_tail": trim, "trim_head": head, "split": member_split,
                           "split_at": split_at, "timeline_item_id": uid,
                           "linked_to": None if member is item else str(item.GetUniqueId())}
    return list(chosen.values()), None


def expected_inventory(before: Dict[str, Any], edits: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The original's inventory with each edited item's start, end and in-point moved."""
    moved = {(e["kind"], e["track"], e["start"]): e for e in edits}
    out: Dict[str, Any] = {}
    for kind, tracks in before.items():
        out[kind] = []
        for index, rows in enumerate(tracks, 1):
            new_rows = []
            for name, start, end, media, left in rows:
                edit = moved.get((kind, index, start))
                if edit and edit["name"] == name and edit.get("split"):
                    cut = start + edit["split"]
                    new_rows += [(name, start, cut, media, left), (name, cut, end, media, left + edit["split"])]
                    continue
                if edit and edit["name"] == name:
                    start, end = start + edit.get("trim_head", 0), end - edit["trim_tail"]
                    left = left + edit["slip"] + edit.get("trim_head", 0)
                new_rows.append((name, start, end, media, left))
            out[kind].append(new_rows)
    return out


def _item_at(timeline: Any, kind: str, track: int, start: int) -> Optional[Any]:
    return next((item for item in timeline.GetItemListInTrack(kind, track) or [] if item.GetStart() == start), None)


def split_links(imported: Any, edits: List[Dict[str, Any]]) -> List[str]:
    """Each piece of a split item is linked to the same piece of each item split with it, and only to those.

    Measured on Studio 19.1.3.7: a split copy whose link record was left alone came back linked to
    the first piece's partner, so the links are compared, not assumed.
    """
    found = []
    groups: Dict[Any, List[Dict[str, Any]]] = {}
    for edit in edits:
        if edit.get("split"):
            groups.setdefault((edit["linked_to"] or edit["timeline_item_id"], edit["split_at"]), []).append(edit)
    for members in groups.values():
        for piece, frame in (("first", lambda e: e["start"]), ("second", lambda e: e["split_at"])):
            places = {(e["kind"], e["track"], frame(e)) for e in members}
            for edit in members:
                where = (edit["kind"], edit["track"], frame(edit))
                item = _item_at(imported, *where)
                if item is None:
                    found.append(f"no {piece} piece of '{edit['name']}' at {where}")
                    continue
                linked = set()
                for other in _ask(item, "GetLinkedItems") or []:
                    kind, track = _ask(other, "GetTrackTypeAndIndex") or (None, None)
                    linked.add((str(kind).lower(), _int(track), _int(other.GetStart())))
                if linked != places - {where}:
                    found.append(f"the {piece} piece of '{edit['name']}' at {where} is linked to {sorted(linked)}, "
                                 f"not {sorted(places - {where})}")
    return found


def _differences(want: Dict[str, Any], got: Dict[str, Any], limit: int = 8) -> List[str]:
    found = []
    for kind in ("video", "audio"):
        a, b = want.get(kind) or [], got.get(kind) or []
        if len(a) != len(b):
            found.append(f"{kind}: {len(a)} tracks planned, {len(b)} came back")
            continue
        for index, (rows_a, rows_b) in enumerate(zip(a, b), 1):
            if rows_a != rows_b:
                found.append(f"{kind} {index}: planned {list(rows_a)}, came back {list(rows_b)}")
    return found[:limit]


def edit_as_copy(resolve: Any, project: Any, timeline: Any, params: Dict[str, Any],
                 safe_dir: Callable[[str], str]) -> Dict[str, Any]:
    """Slip, trim or split items through an edited DRT copy; the original is kept."""
    edits, refusal = plan(timeline, params)
    if refusal:
        return refusal
    name = params.get("revision_name") or f"{timeline.GetName()} - edit {uuid.uuid4().hex[:8]}"
    listed = (project.GetTimelineByIndex(index) for index in range(1, int(project.GetTimelineCount() or 0) + 1))
    if any(other and other.GetName() == name for other in listed):
        return _fail(f"A timeline named {name!r} already exists", "NAME_TAKEN")
    staging = Path(safe_dir(str(ROOT / "logs" / "timeline-copy-edit"))) / uuid.uuid4().hex
    staging.mkdir(parents=True, exist_ok=False)
    source = staging / "original.drt"
    # Resolve names an imported DRT after its file; this name is replaced right after.
    edited = staging / f"edit-{uuid.uuid4().hex[:12]}.drt"
    file_edits = [{key: e[key] for key in ("kind", "track", "start", "duration", "in", "name", "slip", "trim_tail",
                                          "trim_head", "split")} for e in edits]
    public = [{key: e[key] for key in ("timeline_item_id", "kind", "track", "start", "name", "slip",
                                         "trim_head", "trim_tail", "split", "linked_to")} for e in edits]
    ctx: Dict[str, Any] = {"imported": None, "mismatch": None}
    original_active = project.GetCurrentTimeline()
    original_timecode = timeline.GetCurrentTimecode()
    succeeded = False
    result: Dict[str, Any] = {}
    try:
        if not timeline.Export(str(source), resolve.EXPORT_DRT):
            result = _fail("Resolve did not export the timeline as .drt", "EXPORT_FAILED")
            return result
        try:
            written = drt_clip_edit.edit_clips(source, edited, file_edits)
        except drt_clip_edit.DrtEditError as exc:
            result = _fail(f"The exported timeline cannot be edited this way: {exc}", "DRT_EDIT_REFUSED")
            return result
        if params.get("dry_run"):
            result = {"success": True, "dry_run": True, "executed": False, "edits": public,
                      "file_changes": written["changes"], "revision_name": name}
            return result

        def state(_ctx: Any) -> Dict[str, Any]:
            ids, complete = timeline_ids(project)
            return {"timelines": sorted(ids), "complete": complete, "original": inventory(timeline)}

        def run(_ctx: Any) -> Dict[str, Any]:
            before = timeline_ids(project)
            imported = project.GetMediaPool().ImportTimelineFromFile(str(edited), {"importSourceClips": False})
            if not imported:
                raise RuntimeError("Resolve refused the edited timeline")
            if created_new(imported, before) is not True:
                raise RuntimeError("Resolve did not return a new timeline for the import; nothing was renamed")
            ctx["imported"] = imported
            if not imported.SetName(name) or imported.GetName() != name:
                raise RuntimeError("The edited copy could not be named")
            return {"timeline_id": str(imported.GetUniqueId()), "timeline": name}

        def check(_ctx: Any, before: Dict[str, Any], after: Dict[str, Any], _reported: Any) -> Optional[bool]:
            imported = ctx["imported"]
            mismatch = _differences(before["original"], after["original"])
            if mismatch:
                ctx["mismatch"] = ["the original timeline changed: " + line for line in mismatch]
                return False
            new_ids = set(after["timelines"]) - set(before["timelines"])
            if new_ids != {str(imported.GetUniqueId())}:
                ctx["mismatch"] = [f"timelines added by this call: {sorted(new_ids)}"]
                return False
            mismatch = (_differences(expected_inventory(before["original"], edits), inventory(imported))
                        or split_links(imported, edits))
            if mismatch:
                ctx["mismatch"] = mismatch
                return False
            return True

        def undo(_ctx: Any, _before: Any) -> None:
            imported = ctx["imported"]
            if imported is None:
                return
            # Only the timeline this call imported, never one that was there before.
            set_current_timeline(project, original_active)
            if not project.GetMediaPool().DeleteTimelines([imported]):
                raise RuntimeError(f"the copy {name!r} could not be deleted")
            ctx["imported"] = None

        spec = OperationSpec(name="timeline.edit_as_copy", state=state, check=check, undo=undo,
                             routes=[Route("edited_copy", run)])
        outcome = run_operation(spec)
        result = {"operation": outcome, "edits": public, "file_changes": written["changes"],
                  "original_timeline": timeline.GetName(), "verified_components": COVERED,
                  "unverified_components": NOT_COMPARED, "render_verified": False}
        if outcome["status"] != "done":
            reason = outcome.get("error") or outcome.get("reason") or "the copy did not compare with the plan"
            result.update(_fail(reason, f"EDIT_{outcome['status'].upper()}"), verified=False,
                          failed_revision=name if ctx["imported"] is not None else None)
            if ctx["mismatch"]:
                result["differences"] = ctx["mismatch"]
            return result
        imported = ctx["imported"]
        selected, detail = set_current_timeline(project, imported)
        warnings = []
        if not selected:
            warnings.append(describe_switch_failure(detail, "selecting the edited copy") + "; the original is current")
        elif original_timecode and (not imported.SetCurrentTimecode(original_timecode)
                                    or imported.GetCurrentTimecode() != original_timecode):
            warnings.append("The copy is current, but its playhead could not be put where the original's was")
        succeeded = selected
        result.update(success=True, verified=True, timeline=imported.GetName(),
                      timeline_id=str(imported.GetUniqueId()))
        if warnings:
            result["warnings"] = warnings
        return result
    except (OSError, RuntimeError, ValueError) as exc:
        result = _fail(str(exc), "EDIT_FAILED", failed_revision=name if ctx["imported"] is not None else None)
        return result
    finally:
        if not succeeded:
            restored, detail = set_current_timeline(project, original_active)
            if not restored:
                message = describe_switch_failure(detail, "restoring the original timeline")
                logger.error(message)
                result.setdefault("warnings", []).append(message)
        if result.get("success"):
            shutil.rmtree(staging, ignore_errors=True)
            result["staging_retained"] = False
        else:
            result["staging_retained"] = True
            result["staging_directory"] = str(staging)
