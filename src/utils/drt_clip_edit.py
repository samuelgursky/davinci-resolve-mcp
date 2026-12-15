"""Slip and trim clips inside an exported native timeline (.drt), frame counts only.

Resolve 19.x has no scripting call that slips or trims an item. It does import a .drt as a
new timeline, and an export can be changed on the way. Measured on Studio 19.1.3.7: an <In>
rewritten from 12 to 20 in an export came back as a new timeline with that clip slipped to
20, the other clip and every record position unchanged, the grade nodes present, and the
original timeline untouched. Through DRT the grades and grade versions survive; FCPXML, FCP 7
XML and AAF bring the clips back ungraded.

What this file changes, and nothing else:

- ``<In>`` of a clip (its source in-point, in frames) for a slip,
- ``<Duration>`` of a clip (its record length, in frames) for a tail trim, shorter only,
- ``<Start>``, ``<In>`` and ``<Duration>`` together for a head trim: the clip starts later in
  the record and in the source by the same frames and is that much shorter. Measured on
  Studio 19.1.3.7: a head trim of 6 written this way, on a clip and its linked audio, came
  back 6 frames later and 6 frames shorter, the in-point 6 later, still linked.

Every other byte of the timeline stays as Resolve wrote it. Refused, never guessed:

- a value written as ``frames|hex``: the second field's meaning has not been measured,
- a clip with more than one ``<In>``, ``<Duration>`` or ``<Start>`` inside it,
- a clip the request does not name exactly (kind, track, start, length, in-point, name),
- a slip below the first frame of the media, or a trim to nothing.

The live route (``timeline_copy_edit``) imports the result and compares every item with
Resolve's own answers before it is used. Nothing here talks to Resolve.
"""
from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from src.utils.input_limits import BoundedZipFile, LimitError

_TIMELINE = re.compile(r'<Sm2Timeline DbId="[^"]+">([\s\S]*?)</Sm2Timeline>')
_SEQUENCE = re.compile(r'<Sm2Sequence DbId="([^"]+)"')
_TRACK = re.compile(r'<Sm2TiTrack DbId="([^"]+)">([\s\S]*?)</Sm2TiTrack>')
_TAGS = {"video": "Sm2TiVideoClip", "audio": "Sm2TiAudioClip"}
_KIND_OF_TYPE = {"0": "video", "1": "audio"}

Source = Union[str, Path, bytes]


class DrtEditError(ValueError):
    """The file or the request is outside what this edit covers; nothing was written."""


def _scalar(xml: str, tag: str) -> Optional[str]:
    found = re.search(rf"<{tag}>([^<]*)</{tag}>", xml)
    return found.group(1).strip() if found else None


def _whole(value: Optional[str], what: str) -> Optional[int]:
    """A plain whole number of frames, None for a blank tag; anything else is refused."""
    if value is None:
        return None
    if "|" in value:
        raise DrtEditError(f"{what} is written as {value!r}; the field after '|' has not been measured")
    if not re.fullmatch(r"-?\d+", value):
        raise DrtEditError(f"{what} is {value!r}, not a whole number of frames")
    return int(value)


def _open(source: Source) -> zipfile.ZipFile:
    try:
        return BoundedZipFile(io.BytesIO(source) if isinstance(source, bytes) else str(source))
    except (OSError, zipfile.BadZipFile, LimitError) as exc:
        raise DrtEditError(f"not a readable .drt: {exc}") from exc


def _read(archive: zipfile.ZipFile, name: str) -> str:
    try:
        return archive.read(name).decode("utf-8")
    except LimitError as exc:
        raise DrtEditError(str(exc)) from exc


def _main_sequence(archive: zipfile.ZipFile) -> str:
    """The sequence of the one timeline the file holds; compound clips have others."""
    found = []
    for name in archive.namelist():
        if name.startswith("MediaPool/") and name.endswith("MpFolder.xml"):
            for body in _TIMELINE.findall(_read(archive, name)):
                sequence = _SEQUENCE.search(body)
                if sequence:
                    found.append(sequence.group(1))
    if len(found) != 1:
        raise DrtEditError(f"expected one timeline in the file, found {len(found)}")
    return found[0]


def _container(archive: zipfile.ZipFile, sequence: str) -> Tuple[str, str]:
    """(entry name, xml) of the SeqContainer whose tracks belong to the main sequence."""
    owners = []
    for name in archive.namelist():
        if re.fullmatch(r"SeqContainer/[^/]+\.xml", name):
            xml = _read(archive, name)
            if f"<Sequence>{sequence}</Sequence>" in xml:
                owners.append((name, xml))
    if len(owners) != 1:
        raise DrtEditError(f"expected one container for the timeline's tracks, found {len(owners)}")
    return owners[0]


def _clips(xml: str, sequence: str) -> List[Dict[str, Any]]:
    """Clip rows of the main sequence, with where each clip body sits in ``xml``.

    ``track`` counts the sequence's tracks of one kind in file order, from 1.
    """
    rows: List[Dict[str, Any]] = []
    counts = {"video": 0, "audio": 0}
    for track in _TRACK.finditer(xml):
        body = track.group(2)
        if _scalar(body, "Sequence") != sequence:
            continue
        kind = _KIND_OF_TYPE.get(_scalar(body, "Type") or "")
        if kind is None:
            continue
        counts[kind] += 1
        tag = _TAGS[kind]
        offset = track.start(2)
        for clip in re.finditer(rf'<{tag} DbId="([^"]+)">([\s\S]*?)</{tag}>', body):
            text = clip.group(2)
            raw_in = _scalar(text, "In")
            rows.append({
                "kind": kind, "track": counts[kind], "id": clip.group(1),
                "name": _scalar(text, "Name"),
                "start": _scalar(text, "Start"), "duration": _scalar(text, "Duration"),
                "in": raw_in if raw_in is not None else ("" if "<In/>" in text else None),
                "media_ref": _scalar(text, "MediaRef"),
                "span": (offset + clip.start(2), offset + clip.end(2)),
                "in_tags": len(re.findall(r"<In>[^<]*</In>|<In/>", text)),
                "duration_tags": len(re.findall(r"<Duration>[^<]*</Duration>|<Duration/>", text)),
                "start_tags": len(re.findall(r"<Start>[^<]*</Start>|<Start/>", text)),
            })
    return rows


def _public(row: Dict[str, Any]) -> Dict[str, Any]:
    return {key: row[key] for key in ("kind", "track", "name", "start", "duration", "in", "media_ref")}


def read_clips(source: Source) -> List[Dict[str, Any]]:
    """The main timeline's clips as the file writes them (strings, '' for a blank <In/>)."""
    with _open(source) as archive:
        sequence = _main_sequence(archive)
        _, xml = _container(archive, sequence)
    return [_public(row) for row in _clips(xml, sequence)]


def _matches(row: Dict[str, Any], want: Dict[str, Any]) -> bool:
    try:
        source_in = 0 if row["in"] == "" else _whole(row["in"], "in-point")
        return (row["kind"] == want["kind"] and row["track"] == int(want["track"])
                and _whole(row["start"], "start") == int(want["start"])
                and _whole(row["duration"], "length") == int(want["duration"])
                and source_in == int(want["in"])
                and (want.get("name") is None or row["name"] == want["name"]))
    except DrtEditError:
        return False


def _find(rows: List[Dict[str, Any]], want: Dict[str, Any]) -> Dict[str, Any]:
    hits = [row for row in rows if _matches(row, want)]
    if not hits:
        for row in rows:
            if row["kind"] == want["kind"] and row["track"] == int(want["track"]) and row["start"] == str(want["start"]):
                label = f"{row['kind']} {row['track']} '{row['name']}' at {row['start']}"
                _whole(row["duration"], f"{label} length")  # refuses a value it cannot read, with why
                if row["in"] != "":
                    _whole(row["in"], f"{label} in-point")
    if len(hits) != 1:
        label = f"{want['kind']} {want['track']} at {want['start']} ({want.get('name')})"
        near = [row for row in rows if row["kind"] == want["kind"] and row["start"] == str(want["start"])]
        raise DrtEditError(
            f"{len(hits)} clips in the file match {label}"
            + (f"; at that start the file has {[_public(r) for r in near]}" if near and not hits else ""))
    return hits[0]


def _new_body(text: str, slip: int, trim: int, label: str, head: int = 0) -> Tuple[str, Dict[str, int]]:
    in_raw = _scalar(text, "In")
    blank_in = in_raw is None and "<In/>" in text
    if in_raw is None and not blank_in:
        raise DrtEditError(f"{label} has no <In> to change")
    old_in = 0 if blank_in else _whole(in_raw, f"{label} in-point")
    old_duration = _whole(_scalar(text, "Duration"), f"{label} length")
    if old_duration is None:
        raise DrtEditError(f"{label} has no <Duration>")
    old_start = _whole(_scalar(text, "Start"), f"{label} start")
    if old_start is None:
        raise DrtEditError(f"{label} has no <Start>")
    new_in, new_duration, new_start = old_in + slip + head, old_duration - trim - head, old_start + head
    if new_in < 0:
        raise DrtEditError(f"{label}: a slip of {slip} would start before the first frame of the media")
    if new_duration < 1:
        raise DrtEditError(f"{label}: trimming {head + trim} frames leaves nothing of a {old_duration}-frame clip")
    if slip or head:
        new_tag = f"<In>{new_in}</In>"
        text = (text.replace("<In/>", new_tag, 1) if blank_in
                else re.sub(r"<In>[^<]*</In>", lambda _: new_tag, text, count=1))
    if head:
        text = re.sub(r"<Start>[^<]*</Start>", lambda _: f"<Start>{new_start}</Start>", text, count=1)
    if trim or head:
        text = re.sub(r"<Duration>[^<]*</Duration>", lambda _: f"<Duration>{new_duration}</Duration>",
                      text, count=1)
    return text, {"start_before": old_start, "start_after": new_start, "in_before": old_in, "in_after": new_in,
                  "duration_before": old_duration, "duration_after": new_duration}


def edit_clips(source: Source, output: Union[str, Path], edits: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Write ``output``: ``source`` with each named clip slipped and/or trimmed.

    ``edits`` rows: ``kind`` ('video'|'audio'), ``track``, ``start``, ``duration``, ``in``
    (the clip as it is: ``start`` is the absolute record frame,
    as TimelineItem.GetStart() reports it and the file writes it), optional ``name``, and
    ``slip`` (frames, + later in the media), ``trim_tail`` (frames off the end, >= 0) and/or
    ``trim_head`` (frames off the start, >= 0: the clip starts that much later).

    The result is read back before it is written: the named clips must have their new
    values and every other clip must be as it was. ``output`` must not exist.
    """
    output = Path(output)
    if output.exists():
        raise DrtEditError(f"{output} already exists; the edit writes a new file only")
    if not edits:
        raise DrtEditError("no clips to change")
    with _open(source) as archive:
        sequence = _main_sequence(archive)
        entry, xml = _container(archive, sequence)
        rows = _clips(xml, sequence)
        targets = []
        for want in edits:
            slip, trim = int(want.get("slip") or 0), int(want.get("trim_tail") or 0)
            head = int(want.get("trim_head") or 0)
            if trim < 0 or head < 0:
                raise DrtEditError("trim_tail and trim_head shorten only; a longer clip needs media past its ends")
            if not slip and not trim and not head:
                raise DrtEditError("each clip needs slip, trim_tail or trim_head")
            row = _find(rows, want)
            if row["in_tags"] != 1 or row["duration_tags"] != 1 or row["start_tags"] != 1:
                raise DrtEditError(f"{row['kind']} {row['track']} '{row['name']}' has {row['in_tags']} <In>, "
                                   f"{row['duration_tags']} <Duration> and {row['start_tags']} <Start> tags; "
                                   "one of each is covered")
            if any(row is chosen for chosen, *_ in targets):
                raise DrtEditError(f"{row['kind']} {row['track']} '{row['name']}' is named twice")
            targets.append((row, slip, trim, head))
        changes, pieces, cursor = [], [], 0
        for row, slip, trim, head in sorted(targets, key=lambda target: target[0]["span"][0]):
            begin, end = row["span"]
            label = f"{row['kind']} {row['track']} '{row['name']}' at {row['start']}"
            body, values = _new_body(xml[begin:end], slip, trim, label, head)
            pieces += [xml[cursor:begin], body]
            cursor = end
            changes.append({"kind": row["kind"], "track": row["track"], "name": row["name"],
                            "start": int(row["start"]), "slip": slip, "trim_tail": trim, "trim_head": head,
                            **values})
        pieces.append(xml[cursor:])
        edited = "".join(pieces)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
            for info in archive.infolist():
                try:
                    data = edited.encode("utf-8") if info.filename == entry else archive.read(info.filename)
                except LimitError as exc:
                    raise DrtEditError(str(exc)) from exc
                out.writestr(info, data)
    payload = buffer.getvalue()
    _check(rows, read_clips(payload), changes)
    with open(output, "xb") as handle:
        handle.write(payload)
    return {"output": str(output), "changes": changes}


def _check(before: List[Dict[str, Any]], after: List[Dict[str, Any]], changes: List[Dict[str, Any]]) -> None:
    """The written file reads back with exactly the requested change; else nothing is written."""
    if len(before) != len(after):
        raise DrtEditError("the edited file reads back with another number of clips; nothing was written")
    planned = {(c["kind"], c["track"], c["start"]): c for c in changes}
    for old, new in zip(before, after):
        expected = _public(old)
        change = planned.get((old["kind"], old["track"], int(old["start"])))
        if change and old["name"] == change["name"]:
            if change["slip"] or change.get("trim_head"):
                expected["in"] = str(change["in_after"])
            if change["trim_tail"] or change.get("trim_head"):
                expected["duration"] = str(change["duration_after"])
            if change.get("trim_head"):
                expected["start"] = str(change["start_after"])
        if new != expected:
            raise DrtEditError(f"the edited file reads back {new} where {expected} was planned; nothing was written")
