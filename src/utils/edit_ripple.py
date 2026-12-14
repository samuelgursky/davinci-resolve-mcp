"""Turn proposed lifts into a rebuilt timeline that loses only what was proposed.

A tightened variant is a ripple: take a span of time out and close the gap, on
every track at once. A lift is found by listening to one item, so on its own it
says nothing about what else plays in that span. This module holds every lift
to one rule: it may not shorten an item nobody analysed and the caller did not
name. Where it would, the lift is trimmed back to the part that is clear, or
dropped, and the plan says which item held it.

Everything left is carried from its OWN media at its own source frames, with
its place on the rebuilt timeline stated outright, so gaps, overlaps between
tracks and external sound survive. What the scripting API cannot place again
(titles, generators, subtitles, retimed clips) stops the plan with a list.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src.utils.multicam import exact_frame_rate

Span = Tuple[int, int]

#: A trimmed lift shorter than this is not worth a join.
MIN_TRIMMED_LIFT_SECONDS = 0.2


def rate(fps: Any) -> Fraction:
    return Fraction(exact_frame_rate(float(fps))).limit_denominator(1001)


def timeline_length(source_frames: int, source_fps: Any, timeline_fps: Any) -> int:
    """Timeline frames a source range fills. Resolve rounds down."""
    return int(source_frames * rate(timeline_fps) / rate(source_fps))


def source_length(timeline_frames: int, source_fps: Any, timeline_fps: Any) -> int:
    """Source frames that fill a slot without running past it.

    Exact when the source has at least as many frames per second as the
    timeline. A slower source can land short of the slot, never over it: an
    item one frame too long makes Resolve drop the next one silently.
    """
    step = rate(source_fps) / rate(timeline_fps)
    count = -int(-((timeline_frames + 1) * step) // 1) - 1  # ceil - 1
    exact = timeline_frames * step
    if exact.denominator == 1:
        return int(exact)
    # The smallest count that fills the slot, when one does not overshoot.
    least = int(exact) + 1
    return least if least <= count else count


def merge(spans: Iterable[Span]) -> List[Span]:
    out: List[Span] = []
    for start, end in sorted(s for s in spans if s[1] > s[0]):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def subtract(spans: Iterable[Span], holes: Iterable[Span]) -> List[Span]:
    out = merge(spans)
    for h_start, h_end in merge(holes):
        out = [piece for start, end in out
               for piece in ((start, min(end, h_start)), (max(start, h_end), end)) if piece[1] > piece[0]]
    return out


def intersect(left: Iterable[Span], right: Iterable[Span]) -> List[Span]:
    right = merge(right)
    return [(max(a, c), min(b, d)) for a, b in merge(left) for c, d in right if min(b, d) > max(a, c)]


def track_label(row: Mapping[str, Any]) -> str:
    return f"{str(row.get('kind') or 'video')[0].upper()}{int(row.get('track_index') or 1)}"


def parse_tracks(value: Any, name: str) -> Tuple[List[str], Optional[str]]:
    """["A2", "S1"] or "A2,S1" -> labels, or an error naming what was wrong."""
    if value in (None, "", []):
        return [], None
    parts = value.split(",") if isinstance(value, str) else value
    if not isinstance(parts, (list, tuple)):
        return [], f"{name} must be a list of tracks such as [\"A2\", \"S1\"]"
    labels = [str(p).strip().upper() for p in parts]
    bad = [label for label in labels if label[:1] not in "VAS" or not label[1:].isdigit() or int(label[1:]) < 1]
    if bad:
        return [], f"{name} must name tracks such as \"V2\", \"A1\" or \"S1\"; got {', '.join(bad)}"
    return [f"{label[0]}{int(label[1:])}" for label in labels], None


def _span(row: Mapping[str, Any]) -> Span:
    return int(row["timeline_start_frame"]), int(row["timeline_end_frame"])


def _in_sync(a: Mapping[str, Any], b: Mapping[str, Any], fps: float) -> bool:
    """Same media, and both show the same source moment at the same timeline frame."""
    if not a.get("media_ref") or a.get("media_ref") != b.get("media_ref"):
        return False
    if a.get("source_start_frame") is None or b.get("source_start_frame") is None:
        return False
    step = float(a.get("clip_fps") or b.get("clip_fps") or fps) / fps
    origin_a = a["source_start_frame"] - _span(a)[0] * step
    origin_b = b["source_start_frame"] - _span(b)[0] * step
    return abs(origin_a - origin_b) <= max(1.0, step) + 1e-6


def partners(item: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], fps: float) -> List[int]:
    """Audio rows that belong to a video item: linked by Resolve, or in sync from the same media.

    Media alone is not enough. The same clip cut in elsewhere on the timeline
    is a different piece of sound.
    """
    linked = item.get("linked_ids")
    found = []
    for i, row in enumerate(rows):
        if row.get("kind") != "audio" or row.get("timeline_start_frame") is None:
            continue
        if not intersect([_span(item)], [_span(row)]):
            continue
        if linked and row.get("item_id") in linked:
            found.append(i)
        elif row.get("_mirrors") is not None and row["_mirrors"] == item.get("_mirrors"):
            found.append(i)
        elif _in_sync(item, row, fps):
            found.append(i)
    return found


def evidence_rows(item: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], fps: float) -> List[Mapping[str, Any]]:
    """What has to be listened to before a pause in `item` may be cut.

    The item itself, plus any linked sound that comes from other media or sits
    out of sync with it. With external sound the camera's own track is only
    listened to when it is on the timeline too.
    """
    audio = [rows[i] for i in partners(item, rows, fps)]
    apart = [row for row in audio if not _in_sync(item, row, fps)]
    if apart and len(apart) == len(audio):
        return apart
    return [item, *apart]


def trim_lift(lift: Mapping[str, Any], start: int, end: int, fps: float) -> Dict[str, Any]:
    """The part of a lift between two timeline frames, with its source seconds moved to match."""
    whole = (lift["timeline_start_frame"], lift["timeline_end_frame"])
    if (start, end) == whole:
        return dict(lift)
    piece = {**lift, "timeline_start_frame": start, "timeline_end_frame": end,
             "duration_seconds": round((end - start) / fps, 3), "trimmed": True}
    source = lift.get("source_lift_seconds")
    if source:
        begin = source[0] + (start - whole[0]) / fps
        piece["source_lift_seconds"] = [round(begin, 3), round(begin + (end - start) / fps, 3)]
    return piece


def quiet_in_both(first: Sequence[Mapping[str, Any]], second: Sequence[Mapping[str, Any]],
                  fps: float) -> List[Dict[str, Any]]:
    """Lifts found in one sound, cut back to where the other sound is quiet too."""
    quiet = [(l["timeline_start_frame"], l["timeline_end_frame"]) for l in second]
    return [trim_lift(lift, start, end, fps) for lift in first
            for start, end in intersect([(lift["timeline_start_frame"], lift["timeline_end_frame"])], quiet)
            if (end - start) / fps >= MIN_TRIMMED_LIFT_SECONDS]


def _unsupported(row: Mapping[str, Any]) -> Optional[str]:
    if row.get("kind") == "subtitle":
        return "subtitles cannot be placed on the new timeline by this tool"
    if row.get("timeline_start_frame") is None or row.get("timeline_end_frame") is None:
        return "its timeline frames could not be read"
    if not (row.get("media_ref") or row.get("clip_id")):
        return "it has no Media Pool clip (a title, generator or adjustment clip)"
    if row.get("source_start_frame") is None:
        return "its source frames could not be read"
    if row.get("speed") == "retimed":
        return "it is retimed, and Resolve's append cannot carry a speed change"
    return None


def _where(row: Mapping[str, Any]) -> Dict[str, Any]:
    return {"track": track_label(row), "item_name": row.get("item_name"),
            "timeline_start_frame": row.get("timeline_start_frame"),
            "timeline_end_frame": row.get("timeline_end_frame")}


def build(
    *,
    lifts: Sequence[Dict[str, Any]],
    items: Sequence[Mapping[str, Any]],
    rows: Sequence[Dict[str, Any]],
    fps: float,
    timeline_start: int,
    leave_out: Sequence[str] = (),
    cut_through: Sequence[str] = (),
    include_audio: bool = True,
    allow_omissions: bool = False,
) -> Dict[str, Any]:
    """Keep ranges for every item, and the lifts that survive protecting them.

    `lifts` name the item they came from by `item_index` into `items`; each of
    `items` is one of `rows`, or (without an inventory) a row of its own.
    """
    carried: List[Dict[str, Any]] = []
    left_out: List[Dict[str, Any]] = []
    unsupported: List[Dict[str, Any]] = []
    for row in rows:
        if track_label(row) in leave_out or (row.get("kind") == "audio" and not include_audio):
            left_out.append(_where(row))
            continue
        reason = _unsupported(row)
        if reason:
            unsupported.append({**_where(row), "reason": reason})
            continue
        carried.append(row)
    if unsupported and not allow_omissions:
        return {"unsupported": unsupported}

    cover: Dict[int, List[Span]] = {}
    every_lift = [(l["timeline_start_frame"], l["timeline_end_frame"]) for l in lifts]
    for index, item in enumerate(items):
        spans = [(l["timeline_start_frame"], l["timeline_end_frame"]) for l in lifts if l["item_index"] == index]
        if not spans:
            continue
        cover.setdefault(id(item), []).extend(spans)
        for i in partners(item, rows, fps):
            cover.setdefault(id(rows[i]), []).extend(spans)
    for row in carried:
        if track_label(row) in cut_through:
            cover[id(row)] = list(every_lift)

    final: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    shields = [(row, subtract([_span(row)], cover.get(id(row), []))) for row in carried]
    for lift in lifts:
        whole = (lift["timeline_start_frame"], lift["timeline_end_frame"])
        own = items[lift["item_index"]]
        holders = [(row, shield) for row, shield in shields
                   # Two items cannot overlap on one track, so a shared track never holds a lift.
                   if row.get("_picture_track", track_label(row)) != track_label(own) and intersect([whole], shield)]
        if not holders:
            final.append(lift)
            continue
        clear = [piece for piece in subtract([whole], [s for _, shield in holders for s in shield])
                 if (piece[1] - piece[0]) / fps >= MIN_TRIMMED_LIFT_SECONDS]
        blocked.append({
            "timeline_start_frame": whole[0], "timeline_end_frame": whole[1],
            "item_name": lift.get("item_name"),
            "outcome": "trimmed" if clear else "dropped",
            "held_by": [_where(row) for row, _ in holders],
        })
        final.extend(trim_lift(lift, start, end, fps) for start, end in clear)

    removed = merge((l["timeline_start_frame"], l["timeline_end_frame"]) for l in final)

    def moved(frame: int) -> int:
        return frame - sum(min(end, frame) - start for start, end in removed if start < frame) - timeline_start

    keep: List[Tuple[Tuple[int, int, int], Dict[str, Any]]] = []
    short = 0
    for order, row in enumerate(carried):
        start, _end = _span(row)
        source_fps = row.get("clip_fps") or fps
        step = rate(source_fps) / rate(fps)
        for piece_index, (a, b) in enumerate(subtract([_span(row)], removed)):
            count = source_length(b - a, source_fps, fps)
            if count < 1:
                short += b - a
                continue
            short += (b - a) - timeline_length(count, source_fps, fps)
            first = int(round(row["source_start_frame"] + (a - start) * step))
            entry = {
                "clip_id": row.get("clip_id") or row["media_ref"],
                "start_frame": first,
                "end_frame": first + count,
                "track_type": row["kind"],
                "track_index": int(row.get("track_index") or 1),
                "record_offset": moved(a),
                "record_length": b - a,
            }
            if row["kind"] == "audio":
                entry["media_type"] = 2
            # Sound synthesised for a picture item sits beside its picture range.
            twin = row.get("_mirrors")
            key = (order, piece_index, 0) if twin is None else (twin, piece_index, order)
            keep.append((key, entry))
    return {
        "lifts": final,
        "keep_ranges": [entry for _, entry in sorted(keep, key=lambda pair: pair[0])],
        "blocked_lifts": blocked,
        "omitted": unsupported,
        "left_out": left_out,
        "short_frames": short,
        "speed_unknown": [_where(row) for row in carried if row.get("speed") == "unknown"],
    }


def rows_from_items(items: Sequence[Mapping[str, Any]], *, include_audio: bool) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(items, rows) when the caller supplied only picture items.

    Sound is then assumed to be each clip's own, on the tracks the item names.
    An item that names none has no sound; only an item that says nothing about
    its sound falls back to track 1.
    """
    pictures = [{**item, "kind": "video"} for item in items]
    rows: List[Dict[str, Any]] = list(pictures)
    for order, picture in enumerate(pictures):
        picture.update(_mirrors=order, _picture_track=track_label(picture))
        if not include_audio:
            continue
        named = picture.get("audio_track_indices")
        for index in [1] if named is None else [int(i) for i in named if int(i) > 0]:
            rows.append({**picture, "kind": "audio", "track_index": index})
    return pictures, rows


# -- placing the ranges on the timeline that was built for them ---------------


def place(rows: Sequence[Dict[str, Any]], *, start: int, timeline_fps: Any, offset_fps: Any = None) -> None:
    """Set `record_frame` and `_length` (timeline frames) on every row.

    A row gives its own absolute frame (`_record`), an offset from the timeline
    start (`_offset`), or neither, and then follows the previous range on its
    track. Source and timeline frames are different units whenever the rates
    differ, so a range's length is converted before anything is put after it.
    """
    cursor: Dict[Tuple[int, int], int] = {}
    for row in rows:
        count = row["end_frame"] - row["start_frame"]
        source_fps = row.get("_source_fps")
        row["_length"] = timeline_length(count, source_fps, timeline_fps) if source_fps and timeline_fps else count
        key = (int(row["media_type"]), int(row["track_index"]))
        if row.get("_record") is not None:
            record = row["_record"]
        elif row.get("_offset") is not None:
            offset = row["_offset"]
            if offset_fps and timeline_fps:
                offset = int(offset * rate(timeline_fps) / rate(offset_fps))
            record = start + offset
        else:
            record = cursor.get(key, start)
        row["record_frame"] = record
        cursor[key] = record + row["_length"]


def missing_ranges(rows: Sequence[Mapping[str, Any]], snapshot: Mapping[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """Planned ranges that are not where they were put, or None if the timeline was not readable.

    An append that collides with an item already there drops it without saying
    so, so what landed is read back rather than taken from the append's reply.
    """
    here: Dict[Tuple[str, int, int], List[Any]] = {}
    for kind, block in (snapshot.get("tracks") or {}).items():
        if block.get("track_count") is None:
            return None
        for track in block.get("tracks") or []:
            if track.get("item_count") is None:
                return None
            for item in track.get("items") or []:
                here.setdefault((kind, int(track["track_index"]), item.get("start")), []).append(item.get("duration"))
    missing = []
    for row in rows:
        kind = "video" if int(row["media_type"]) == 1 else "audio"
        found = here.get((kind, int(row["track_index"]), row["record_frame"]))
        # Without the media's rate the length is a guess, so only the place counts.
        match = next((d for d in found or [] if d is None or not row.get("_source_fps")
                      or abs(d - row["_length"]) <= 1), found)
        if match is found:
            missing.append({"track": f"{kind[0].upper()}{row['track_index']}", "clip_id": row["clip_id"],
                            "record_frame": row["record_frame"], "expected_length": row["_length"],
                            "found_lengths": found or []})
        else:
            found.remove(match)
    return missing
