"""Slip, trim, split and dissolve clips inside an exported native timeline (.drt), frame counts only.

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
- a split: the clip is shortened to the split, and a copy of it, in its own ``<Element>``
  right after it, starts at the split with the in-point moved by the same frames. Every DbId
  declared inside the copy gets a new value, and so does every reference to it (the grade's
  ``pActive`` among them). A linked clip names its partner's DbId inside its ``FieldsBlob``
  (a 9-byte header, then zstd or plain data); the copy's blob is pointed at the partner's
  copy, so a linked partner must be split at the same frame. Measured on Studio 19.1.3.7: a
  split written this way came back as two clips with the original's grade; with the blob left
  alone the second piece stayed linked to the first piece's partner.

- a cross dissolve on the cut between two clips that touch: one new ``<Sm2TiTransition>`` in
  its own ``<Element>`` after the outgoing clip's, centred on the cut. Neither clip changes.
  The element is one Resolve wrote itself, with a new DbId, start and length.

Every other byte of the timeline stays as Resolve wrote it. Refused, never guessed:

- a value written as ``frames|hex``: the second field's meaning has not been measured,
- a clip with more than one ``<In>``, ``<Duration>`` or ``<Start>`` inside it,
- a clip the request does not name exactly (kind, track, start, length, in-point, name),
- a slip below the first frame of the media, or a trim to nothing,
- a split outside the clip, a split with another edit on the same clip, and a split of a
  linked clip whose partner is not split at the same frame,
- a compressed ``FieldsBlob`` that this Python cannot read (zstd is in the standard library
  from Python 3.14), when the clip is split,
- a transition where no two clips touch, that reaches past either clip, or that overlaps
  another transition.

The live route (``timeline_copy_edit``) imports the result and compares every item with
Resolve's own answers before it is used. Nothing here talks to Resolve.
"""
from __future__ import annotations

import io
import re
import uuid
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


_BLOB = re.compile(r"<FieldsBlob>([0-9a-fA-F]*)</FieldsBlob>")
_DB_ID = re.compile(r'DbId="([^"]+)"')


def _zstd() -> Any:
    try:
        from compression import zstd  # Python 3.14 and later
    except ImportError:
        return None
    return zstd


def _blob_data(hex_text: str) -> Tuple[Optional[bytes], bytes]:
    """(the data, the header) of a ``FieldsBlob``: version 2 is a 9-byte header (2, length,
    flag) and data, zstd when the flag is 0x81 and plain when 0x80. Any other form is read as
    it stands, with an empty header; None when compressed data cannot be read here.
    """
    raw = bytes.fromhex(hex_text)
    if len(raw) >= 9 and raw[:4] == b"\0\0\0\x02" and int.from_bytes(raw[4:8], "big") == len(raw) - 8:
        if raw[8] == 0x80:
            return raw[9:], raw[:9]
        if raw[8] == 0x81:
            zstd = _zstd()
            if zstd is None:
                return None, raw[:9]
            return zstd.decompress(raw[9:]), raw[:9]
    return raw, b""


def _blob_hex(data: bytes, header: bytes) -> str:
    """A version-2 ``FieldsBlob`` with ``data``, compressed as before when it was."""
    if header[8] == 0x81:
        data = _zstd().compress(data)
    return (b"\0\0\0\x02" + (len(data) + 1).to_bytes(4, "big") + header[8:9] + data).hex()


def _ids_in(data: bytes, ids: Sequence[str]) -> List[str]:
    return [one for one in ids if one.encode("utf-16-be") in data or one.encode("ascii") in data]


def _blob_refs(text: str, ids: Sequence[str], label: str) -> List[str]:
    """Which of ``ids`` the clip's ``FieldsBlob``s name."""
    found: List[str] = []
    for hex_text in _BLOB.findall(text):
        data, _ = _blob_data(hex_text)
        if data is None:
            raise DrtEditError(f"{label} has a compressed FieldsBlob and this Python has no zstd (Python 3.14 "
                               "and later): its links cannot be read, so it is not split")
        found += [one for one in _ids_in(data, ids) if one not in found]
    return found


def _renamed_blobs(text: str, renames: Dict[str, str], label: str) -> str:
    """``text`` with each id in the ``FieldsBlob``s renamed, the same length (UTF-16 and ASCII)."""
    def each(match: Any) -> str:
        data, header = _blob_data(match.group(1))
        hits = [old for old in renames if old.encode("utf-16-be") in data or old.encode("ascii") in data]
        if not hits:
            return match.group(0)
        if not header:
            raise DrtEditError(f"{label} names a clip in a FieldsBlob of a form that is not rewritten here")
        for old in hits:
            new = renames[old]
            if len(new) != len(old):
                raise DrtEditError(f"{label}: the id {old!r} cannot be replaced by one of another length")
            data = data.replace(old.encode("utf-16-be"), new.encode("utf-16-be")).replace(
                old.encode("ascii"), new.encode("ascii"))
        return f"<FieldsBlob>{_blob_hex(data, header)}</FieldsBlob>"

    return _BLOB.sub(each, text)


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
            closing = re.match(r"\s*</Element>", body[clip.end():])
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
                "tag": tag, "clip_span": (offset + clip.start(), offset + clip.end()),
                "element_end": offset + clip.end() + closing.end() if closing else None,
            })
    return rows


#: A cross dissolve as Resolve writes it (the advanced server's place_transition uses the same one).
#: The parameters stay in the form Resolve gave them; only the id, start and length are filled in.
CROSS_DISSOLVE = "Cross Dissolve"
_DISSOLVE = """<Element>
<Sm2TiTransition DbId="{uid}">
 <FieldsBlob>000000020000001c8012190000002c789c6366606400028ee3f30fbf642000006baa031f</FieldsBlob>
 <PrettyType>Cross Dissolve</PrettyType>
 <Name>Cross Dissolve</Name>
 <Start>{start}</Start>
 <Duration>{duration}</Duration>
 <LinkedItemSync/>
 <WasDisbanded>false</WasDisbanded>
 <MarkersBA/>
 <UiMemento>0</UiMemento>
 <Flags>0</Flags>
 <PriorityIndex>0</PriorityIndex>
 <EffectFiltersBA>000000020000003a800a37081238024a004a004a004a004a29088b015224ffffffe00000000000000c0000000000000000001800000000000c00000000000000f03f</EffectFiltersBA>
 <ImportExportMetadataBA/>
 <RenderTextEnabled>true</RenderTextEnabled>
 <RenderTextGanged>true</RenderTextGanged>
 <RenderTextPrefixed>true</RenderTextPrefixed>
 <AlignmentType>2</AlignmentType>
 <Position>2</Position>
</Sm2TiTransition>
</Element>"""


def transition_span(at: int, frames: int) -> Tuple[int, int]:
    """(first frame, end) of a transition of ``frames`` centred on the cut at ``at``."""
    start = at - frames // 2
    return start, start + frames


def _transitions(xml: str, sequence: str) -> List[Dict[str, Any]]:
    """The main sequence's transitions: kind, track, type, start, duration (strings, as written)."""
    rows: List[Dict[str, Any]] = []
    counts = {"video": 0, "audio": 0}
    for track in _TRACK.finditer(xml):
        body = track.group(2)
        kind = _KIND_OF_TYPE.get(_scalar(body, "Type") or "")
        if _scalar(body, "Sequence") != sequence or kind is None:
            continue
        counts[kind] += 1
        for found in re.finditer(r'<Sm2TiTransition DbId="[^"]+">([\s\S]*?)</Sm2TiTransition>', body):
            text = found.group(1)
            rows.append({"kind": kind, "track": counts[kind], "type": _scalar(text, "PrettyType"),
                         "start": _scalar(text, "Start"), "duration": _scalar(text, "Duration")})
    return rows


def read_transitions(source: Source) -> List[Dict[str, Any]]:
    """The main timeline's transitions as the file writes them."""
    with _open(source) as archive:
        sequence = _main_sequence(archive)
        _, xml = _container(archive, sequence)
    return _transitions(xml, sequence)


def _with_transition(xml: str, sequence: str, want: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """``xml`` with one cross dissolve centred on the cut ``want`` names, and what was added."""
    kind, track, at, frames = want["kind"], int(want["track"]), int(want["at"]), int(want["frames"])
    where = f"the cut at {at} on {kind} {track}"
    if kind != "video":
        raise DrtEditError("a cross dissolve is written on a video track only")
    if frames < 2:
        raise DrtEditError("a transition needs at least 2 frames")
    start, end = transition_span(at, frames)
    here = [row for row in _clips(xml, sequence) if row["kind"] == kind and row["track"] == track]
    bounds = []
    for row in here:
        first, length = _whole(row["start"], f"{_label(row)} start"), _whole(row["duration"], f"{_label(row)} length")
        if first is None or length is None:
            raise DrtEditError(f"{_label(row)} has no start or length")
        bounds.append((row, first, first + length))
    outgoing = [each for each in bounds if each[2] == at]
    incoming = [each for each in bounds if each[1] == at]
    if len(outgoing) != 1 or len(incoming) != 1:
        raise DrtEditError(f"no two clips touch at {where}")
    if start < outgoing[0][1] or end > incoming[0][2]:
        raise DrtEditError(f"{frames} frames at {where} reach past one of its two clips")
    for other in _transitions(xml, sequence):
        if other["kind"] != kind or other["track"] != track:
            continue
        first, length = _whole(other["start"], "a transition's start"), _whole(other["duration"], "a transition's length")
        if first is None or length is None or (first < end and start < first + length):
            raise DrtEditError(f"another transition ({other['type']}) is in the way at {where}")
    place = outgoing[0][0]["element_end"]
    if place is None:
        raise DrtEditError(f"{_label(outgoing[0][0])} is not alone in an <Element>; a transition is not written there")
    element = _DISSOLVE.format(uid=uuid.uuid4(), start=start, duration=frames)
    added = {"kind": kind, "track": track, "type": CROSS_DISSOLVE, "at": at, "start": start, "duration": frames}
    return xml[:place] + "\n" + element + xml[place:], added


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


def _label(row: Dict[str, Any]) -> str:
    return f"{row['kind']} {row['track']} '{row['name']}' at {row['start']}"


def _split_plans(xml: str, rows: List[Dict[str, Any]],
                 targets: List[Tuple[Dict[str, Any], int, int, int, int]]) -> Dict[int, Dict[str, Any]]:
    """For each clip to split, by id(row): the copy's new ids, and its partners' renames."""
    plans: Dict[int, Dict[str, Any]] = {}
    for row, _, _, _, split in targets:
        if not split:
            continue
        if row["element_end"] is None:
            raise DrtEditError(f"{_label(row)} is not alone in an <Element>; a split is not written there")
        begin, end = row["clip_span"]
        declared = list(dict.fromkeys(_DB_ID.findall(xml[begin:end])))
        plans[id(row)] = {"row": row, "split": split, "at": int(row["start"]) + split,
                          "renames": {old: str(uuid.uuid4()) for old in declared}}
    clip_ids = [row["id"] for row in rows]
    by_clip_id = {plan["row"]["id"]: plan for plan in plans.values()}
    for plan in plans.values():
        row = plan["row"]
        begin, end = row["clip_span"]
        partners = [one for one in _blob_refs(xml[begin:end], clip_ids, _label(row)) if one != row["id"]]
        for partner in partners:
            other = by_clip_id.get(partner)
            if other is None or other["at"] != plan["at"]:
                named = next((_label(each) for each in rows if each["id"] == partner), partner)
                raise DrtEditError(f"{_label(row)} is linked to {named}, which is not split at the same frame; "
                                   "split both, or unlink them first")
            plan["renames"][partner] = other["renames"][partner]
        plan["partners"] = partners
    return plans


def edit_clips(source: Source, output: Union[str, Path], edits: Sequence[Dict[str, Any]],
               transitions: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """Write ``output``: ``source`` with each named clip slipped, trimmed or split, and each
    named cut dissolved.

    ``edits`` rows: ``kind`` ('video'|'audio'), ``track``, ``start``, ``duration``, ``in``
    (the clip as it is: ``start`` is the absolute record frame,
    as TimelineItem.GetStart() reports it and the file writes it), optional ``name``, and
    ``slip`` (frames, + later in the media), ``trim_tail`` (frames off the end, >= 0) and/or
    ``trim_head`` (frames off the start, >= 0: the clip starts that much later), or
    ``split`` alone (frames from the clip's start, inside it: the clip becomes two).

    ``transitions`` rows: ``kind`` ('video'), ``track``, ``at`` (the absolute record frame where
    one clip ends and the next begins, after ``edits``) and ``frames`` (the length, centred on
    the cut). Whether both clips have media past the cut is for the caller to check: the file
    does not say how long the media is.

    The result is read back before it is written: the named clips must have their new
    values, a split clip's copy must name its partners' copies, every other clip must be
    as it was, and the transitions must be the ones there were and the ones asked for.
    ``output`` must not exist.
    """
    output = Path(output)
    if output.exists():
        raise DrtEditError(f"{output} already exists; the edit writes a new file only")
    if not edits and not transitions:
        raise DrtEditError("no clips to change")
    with _open(source) as archive:
        sequence = _main_sequence(archive)
        entry, xml = _container(archive, sequence)
        rows = _clips(xml, sequence)
        targets = []
        for want in edits:
            slip, trim = int(want.get("slip") or 0), int(want.get("trim_tail") or 0)
            head, split = int(want.get("trim_head") or 0), int(want.get("split") or 0)
            if trim < 0 or head < 0:
                raise DrtEditError("trim_tail and trim_head shorten only; a longer clip needs media past its ends")
            if split and (slip or trim or head):
                raise DrtEditError("a split is given alone; slip or trim the pieces in another edit")
            if not slip and not trim and not head and not split:
                raise DrtEditError("each clip needs slip, trim_tail, trim_head or split")
            row = _find(rows, want)
            if row["in_tags"] != 1 or row["duration_tags"] != 1 or row["start_tags"] != 1:
                raise DrtEditError(f"{row['kind']} {row['track']} '{row['name']}' has {row['in_tags']} <In>, "
                                   f"{row['duration_tags']} <Duration> and {row['start_tags']} <Start> tags; "
                                   "one of each is covered")
            if split and not 0 < split < int(want["duration"]):
                raise DrtEditError(f"{_label(row)}: a split at {split} is not inside its {want['duration']} frames")
            if any(row is chosen for chosen, *_ in targets):
                raise DrtEditError(f"{row['kind']} {row['track']} '{row['name']}' is named twice")
            targets.append((row, slip, trim, head, split))
        plans = _split_plans(xml, rows, targets)
        changes, pieces, cursor = [], [], 0
        for row, slip, trim, head, split in sorted(targets, key=lambda target: target[0]["span"][0]):
            begin, end = row["span"]
            label = _label(row)
            old_body = xml[begin:end]
            if split:
                length = _whole(row["duration"], f"{label} length")
                body, values = _new_body(old_body, 0, length - split, label)
                copy_body, copy_values = _new_body(old_body, 0, 0, label, split)
                plan = plans[id(row)]
                tag_begin, tag_end = row["clip_span"]
                copy = xml[tag_begin:begin] + copy_body + xml[end:tag_end]
                for old, new in plan["renames"].items():
                    if old in _DB_ID.findall(xml[tag_begin:tag_end]):  # the id and every reference to it
                        copy = re.sub(rf"(?<![\w-]){re.escape(old)}(?![\w-])", lambda _, new=new: new, copy)
                copy = _renamed_blobs(copy, plan["renames"], label)
                pieces += [xml[cursor:begin], body, xml[end:row["element_end"]],
                           "\n<Element>\n" + copy + "\n</Element>"]
                cursor = row["element_end"]
                changes.append({"kind": row["kind"], "track": row["track"], "name": row["name"],
                                "start": int(row["start"]), "slip": 0, "trim_tail": 0, "trim_head": 0,
                                "split": split, **values,
                                "copy": {"start": copy_values["start_after"], "in": copy_values["in_after"],
                                         "duration": copy_values["duration_after"]},
                                "copy_id": plan["renames"][row["id"]],
                                "links_to": [plan["renames"][one] for one in plan["partners"]]})
                continue
            body, values = _new_body(old_body, slip, trim, label, head)
            pieces += [xml[cursor:begin], body]
            cursor = end
            changes.append({"kind": row["kind"], "track": row["track"], "name": row["name"],
                            "start": int(row["start"]), "slip": slip, "trim_tail": trim, "trim_head": head,
                            **values})
        pieces.append(xml[cursor:])
        edited = "".join(pieces)
        dissolved = _transitions(xml, sequence)
        added = []
        for want in transitions:
            edited, one = _with_transition(edited, sequence, want)
            added.append(one)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
            for info in archive.infolist():
                try:
                    data = edited.encode("utf-8") if info.filename == entry else archive.read(info.filename)
                except LimitError as exc:
                    raise DrtEditError(str(exc)) from exc
                out.writestr(info, data)
    payload = buffer.getvalue()
    _check(rows, payload, changes, dissolved, added)
    with open(output, "xb") as handle:
        handle.write(payload)
    public = [{key: value for key, value in change.items() if key not in ("copy_id", "links_to")}
              for change in changes]
    return {"output": str(output), "changes": public, "transitions": added}


def _expected(old: Dict[str, Any], change: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    expected = _public(old)
    if not change or old["name"] != change["name"]:
        return [expected]
    if change.get("split"):
        expected["duration"] = str(change["duration_after"])
        copy = dict(_public(old), start=str(change["copy"]["start"]), duration=str(change["copy"]["duration"]),
                    **{"in": str(change["copy"]["in"])})
        return [expected, copy]
    if change["slip"] or change.get("trim_head"):
        expected["in"] = str(change["in_after"])
    if change["trim_tail"] or change.get("trim_head"):
        expected["duration"] = str(change["duration_after"])
    if change.get("trim_head"):
        expected["start"] = str(change["start_after"])
    return [expected]


def _check(before: List[Dict[str, Any]], payload: bytes, changes: List[Dict[str, Any]],
           dissolved: Sequence[Dict[str, Any]] = (), added: Sequence[Dict[str, Any]] = ()) -> None:
    """The written file reads back with exactly the requested change; else nothing is written."""
    with _open(payload) as archive:
        sequence = _main_sequence(archive)
        _, xml = _container(archive, sequence)
    rows = _clips(xml, sequence)
    after = [_public(row) for row in rows]
    planned = {(c["kind"], c["track"], c["start"]): c for c in changes}
    expected = [want for old in before for want in _expected(old, planned.get((old["kind"], old["track"],
                                                                                 int(old["start"]))))]
    if len(expected) != len(after):
        raise DrtEditError("the edited file reads back with another number of clips; nothing was written")
    for want, new in zip(expected, after):
        if new != want:
            raise DrtEditError(f"the edited file reads back {new} where {want} was planned; nothing was written")
    def key(row: Dict[str, Any]) -> Tuple[str, ...]:
        return tuple(str(row[name]) for name in ("kind", "track", "type", "start", "duration"))

    if sorted(map(key, _transitions(xml, sequence))) != sorted(map(key, [*dissolved, *added])):
        raise DrtEditError("the edited file reads back with other transitions than planned; nothing was written")
    by_id = {row["id"]: row for row in rows}
    all_ids = list(by_id)
    for change in changes:
        if not change.get("split"):
            continue
        copy = by_id.get(change["copy_id"])
        if copy is None:
            raise DrtEditError(f"the copy of {change['name']} is not in the edited file; nothing was written")
        begin, end = copy["clip_span"]
        named = sorted(one for one in _blob_refs(xml[begin:end], all_ids, change["name"]) if one != copy["id"])
        if named != sorted(change["links_to"]):
            raise DrtEditError(f"the copy of {change['name']} names {named} as linked, not "
                               f"{sorted(change['links_to'])}; nothing was written")
