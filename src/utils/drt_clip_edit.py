"""Slip, trim, split, dissolve and retime clips inside an exported native timeline (.drt), frame counts only.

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

- the speed of a video clip (``Retime``): a constant one, forwards or backwards, a freeze, or a
  ramp. Its ``<MediaTimemapBA>`` (a normal-speed one only) is replaced, ``<In>`` becomes the
  in-point in timeline frames into the new map, and ``<Duration>`` may change. Measured on Studio
  19.1.3.7 with five forward speeds, five backwards, a freeze and two ramps: every still compared
  showed the frame ``Retime.shown`` gives. An in-point that is not whole is ``whole|fraction``,
  the fraction a little-endian double; Resolve wrote the same values back.

Every other byte of the timeline stays as Resolve wrote it. Refused, never guessed:

- a clip whose own value is ``frames|hex`` (a retimed clip): slips and trims of one are not measured,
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
import math
import re
import struct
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
        raise DrtEditError(f"{what} is written as {value!r}, a fraction of a frame, which is not edited here")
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
                "maps": _MAP.findall(text),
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


_MAP = re.compile(r"<MediaTimemapBA>([^<]*)</MediaTimemapBA>|<MediaTimemapBA/>")


def _keyed(entries: Sequence[Tuple[str, Any]]) -> bytes:
    """Resolve's keyed record: whole numbers, doubles, text and bytes, big-endian, names in UTF-16."""
    out = struct.pack(">II", 1, len(entries))
    for key, value in entries:
        name = key.encode("utf-16-be")
        out += struct.pack(">I", len(name)) + name
        if isinstance(value, int):
            out += struct.pack(">IBi", 0x02, 0, value)
        elif isinstance(value, float):
            out += struct.pack(">IBd", 0x06, 0, value)
        else:
            data = value.encode("utf-16-be") if isinstance(value, str) else value
            out += struct.pack(">IBI", 0x0A if isinstance(value, str) else 0x0C, 0, len(data)) + data
    return out


#: A freeze map runs this many seconds, whatever the clip's length (as Resolve 19 writes it).
_FREEZE_SECONDS = 60000.0


class Retime:
    """What one clip at another speed plays: its speed map and its in-point into that map.

    ``percent`` is one constant speed, negative for backwards and 0 for a freeze on the first
    frame; ``ramp`` is a list of (timeline frames, percent above 0) from the clip's start. The clip
    starts on ``source_in``. Backwards, it plays the frames the same forward speed would, last
    one first.

    The points are (timeline seconds, source seconds), a straight line between each two. The
    advanced server's ``buildConstantSpeedTimemapKeyed``, ``buildFreezeTimemapKeyed`` and
    ``buildRampTimemapKeyed`` write the same bytes for the same input, but for a backwards speed
    other than -100: theirs ends the line on source frame 0, which is a slightly other speed.
    """

    def __init__(self, source_in: int, length: int, media_frames: int, fps: float,
                 percent: Optional[float] = None, ramp: Optional[Sequence[Tuple[int, float]]] = None) -> None:
        self.length, self.media_frames, self.fps = length, media_frames, fps
        self.left = 0.0  # the in-point: timeline frames into the map
        self.freeze = ramp is None and percent == 0
        # The furthest source position it shows, whichever way it plays.
        self.reach = (source_in + sum(n * p for n, p in ramp) / 100 - ramp[-1][1] / 100 if ramp is not None
                      else source_in + (length - 1) * abs(percent) / 100)
        end = (media_frames - 1) / fps
        self.low: Optional[float] = None
        if ramp is not None:
            x, y = 0.0, source_in / fps
            self.points = [(x, y)]
            for frames, each in ramp:
                x, y = x + frames / fps, y + frames * (each / 100) / fps
                self.points.append((x, y))
            self.high = y
        elif percent == 0:
            self.low = self.high = source_in / fps
            self.points = [(0.0, self.low), (_FREEZE_SECONDS, self.low)]
        else:
            speed = abs(percent) / 100
            last = (media_frames / speed - 1) / fps
            self.high = end
            if percent > 0:
                self.points = [(0.0, 0.0), (last, last * speed)]
                self.left = source_in * 100 / percent
            else:
                self.points = [(0.0, end), (last, end - last * speed if speed != 1 else 0.0)]
                # The first frame shown is the last one the forward speed would show. A slow clip
                # that ends with the media would start before the map: it starts with the map.
                self.left = max(0.0, (media_frames - 1 - (source_in + (length - 1) * speed)) / speed)
            if abs(self.left - round(self.left)) < 1e-6:  # float noise, not a fraction
                self.left = float(round(self.left))

    def source_at(self, frame: float) -> float:
        """The source position ``frame`` timeline frames into the clip; its whole part is the frame shown."""
        x = (self.left + frame) / self.fps
        for (x0, y0), (x1, y1) in zip(self.points, self.points[1:]):
            if x <= x1 or (x1, y1) == self.points[-1]:
                return (y0 + (y1 - y0) * (x - x0) / (x1 - x0)) * self.fps
        raise AssertionError("no points")

    def shown(self, frame: int) -> int:
        """The source frame shown ``frame`` timeline frames into the clip."""
        return math.floor(self.source_at(frame) + 2e-3)  # the tolerance the advanced server fitted to renders

    def fits(self) -> bool:
        """Every frame shown is one the media has."""
        return math.floor(self.reach + 2e-3) < self.media_frames

    def map_hex(self, uid: str) -> str:
        """``MediaTimemapBA`` as Resolve 19 writes it."""
        def point(x: float, y: float) -> bytes:
            return _keyed([("interp", 0), ("YOut", 0.0), ("YIn", 0.0), ("Y", float(y)),
                           ("XOut", 0.0), ("XIn", 0.0), ("X", float(x))])

        points = [(str(n), point(x, y)) for n, (x, y) in enumerate(self.points)]
        return _keyed([*([("YMin", self.low)] if self.low is not None else []),
                       ("YMax", self.high), ("XMax", self.points[-1][0]), ("UniqueId", uid),
                       ("LastValidYOffset", (self.media_frames - 1) / self.fps),
                       ("KeyframesBA", _keyed(points[::-1])), ("DbType", "Sm2TimeMap")]).hex()

    def in_text(self) -> str:
        """The in-point as the file writes it, '' for the blank one of a freeze."""
        return "" if self.freeze else in_text(self.left)


def _normal_speed_frames(text: str, fps: float, label: str) -> int:
    """How many frames of media the clip's map covers, or a refusal when it is not at normal speed."""
    found = _MAP.findall(text)
    if len(found) != 1 or not re.fullmatch(r"(?:[0-9a-fA-F]{2})+", found[0]):
        raise DrtEditError(f"{label} has no single readable speed map to change")
    raw = bytes.fromhex(found[0])
    # Normal speed is the short form: 0x02, then doubles in seconds, the media's last frame first.
    if raw[0] != 0x02 or len(raw) not in (9, 41):
        raise DrtEditError(f"{label} is already retimed, or its speed map has a form that is not read here")
    return round(struct.unpack(">d", raw[1:9])[0] * fps) + 1


def in_text(frames: float) -> str:
    """An in-point as the file writes it: whole frames, or ``whole|fraction`` (a little-endian double)."""
    whole = int(frames)
    part = frames - whole
    return str(whole) if part == 0 else f"{whole}|{struct.pack('<d', part).hex()}"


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


def _retime_of(want: Dict[str, Any]) -> Retime:
    return Retime(int(want["in"]), int(want.get("length") or want["duration"]), int(want["media_frames"]),
                  float(want["fps"]), percent=want.get("speed"), ramp=want.get("ramp"))


def _speed_body(text: str, want: Dict[str, Any], label: str) -> Tuple[str, Dict[str, Any]]:
    """The clip at another speed (see ``Retime``), and what changed."""
    percent, ramp, length = want.get("speed"), want.get("ramp"), int(want.get("length") or want["duration"])
    if (percent is None) == (ramp is None):
        raise DrtEditError(f"{label}: give a speed or a ramp, not both")
    if length < 1:
        raise DrtEditError(f"{label}: a length of {length} frames leaves nothing")
    if percent == 100:
        raise DrtEditError(f"{label}: 100% is the speed it has")
    if ramp is not None and (not ramp or any(int(n) != n or n < 1 or not p > 0 for n, p in ramp)
                             or sum(n for n, _ in ramp) != length):
        raise DrtEditError(f"{label}: a ramp is whole timeline frames, {length} in all, each at a speed above 0")
    frames = _normal_speed_frames(text, float(want["fps"]), label)
    if frames != int(want["media_frames"]):
        raise DrtEditError(f"{label}: its speed map covers {frames} frames of media and Resolve reports "
                           f"{want['media_frames']}")
    plays = _retime_of(want)
    if not plays.fits():
        raise DrtEditError(f"{label}: at that speed it runs past its {frames}-frame media")
    new_in, new_map = plays.in_text(), plays.map_hex(str(uuid.uuid4()))
    text = _MAP.sub(f"<MediaTimemapBA>{new_map}</MediaTimemapBA>", text, count=1)
    text = re.sub(r"<In>[^<]*</In>|<In/>", lambda _: f"<In>{new_in}</In>" if new_in else "<In/>", text, count=1)
    text = re.sub(r"<Duration>[^<]*</Duration>", lambda _: f"<Duration>{length}</Duration>", text, count=1)
    return text, {"in_before": int(want["in"]), "in_after": new_in, "duration_before": int(want["duration"]),
                  "duration_after": length, "speed_after": percent if ramp is None else [list(each) for each in ramp],
                  "map": new_map}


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
    """Write ``output``: ``source`` with each named clip slipped, trimmed, split or retimed, and each
    named cut dissolved.

    ``edits`` rows: ``kind`` ('video'|'audio'), ``track``, ``start``, ``duration``, ``in``
    (the clip as it is: ``start`` is the absolute record frame,
    as TimelineItem.GetStart() reports it and the file writes it), optional ``name``, and
    ``slip`` (frames, + later in the media), ``trim_tail`` (frames off the end, >= 0) and/or
    ``trim_head`` (frames off the start, >= 0: the clip starts that much later), or
    ``split`` alone (frames from the clip's start, inside it: the clip becomes two), or
    ``speed`` alone (percent, video only; negative for backwards, 0 for a freeze) or ``ramp``
    alone (a list of (timeline frames, percent)), with ``fps`` (of the media and the timeline, the same),
    ``media_frames`` and optional ``length`` (the new record length; the same by default).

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
        speeds: Dict[int, Dict[str, Any]] = {}
        for want in edits:
            slip, trim = int(want.get("slip") or 0), int(want.get("trim_tail") or 0)
            head, split = int(want.get("trim_head") or 0), int(want.get("split") or 0)
            retimed = want.get("speed") is not None or want.get("ramp") is not None
            if retimed and (slip or trim or head or split):
                raise DrtEditError("a speed is given alone; make the other edit in another call")
            if trim < 0 or head < 0:
                raise DrtEditError("trim_tail and trim_head shorten only; a longer clip needs media past its ends")
            if split and (slip or trim or head):
                raise DrtEditError("a split is given alone; slip or trim the pieces in another edit")
            if not slip and not trim and not head and not split and not retimed:
                raise DrtEditError("each clip needs slip, trim_tail, trim_head, split or speed")
            row = _find(rows, want)
            if row["in_tags"] != 1 or row["duration_tags"] != 1 or row["start_tags"] != 1:
                raise DrtEditError(f"{row['kind']} {row['track']} '{row['name']}' has {row['in_tags']} <In>, "
                                   f"{row['duration_tags']} <Duration> and {row['start_tags']} <Start> tags; "
                                   "one of each is covered")
            if split and not 0 < split < int(want["duration"]):
                raise DrtEditError(f"{_label(row)}: a split at {split} is not inside its {want['duration']} frames")
            if any(row is chosen for chosen, *_ in targets):
                raise DrtEditError(f"{row['kind']} {row['track']} '{row['name']}' is named twice")
            if retimed:
                if row["kind"] != "video":
                    raise DrtEditError(f"{_label(row)}: a speed is written on a video clip only")
                speeds[id(row)] = want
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
            if id(row) in speeds:
                body, values = _speed_body(old_body, speeds[id(row)], label)
                pieces += [xml[cursor:begin], body]
                cursor = end
                changes.append({"kind": row["kind"], "track": row["track"], "name": row["name"],
                                "start": int(row["start"]), "slip": 0, "trim_tail": 0, "trim_head": 0, **values})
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
    public = [{key: value for key, value in change.items() if key not in ("copy_id", "links_to", "map")}
              for change in changes]
    return {"output": str(output), "changes": public, "transitions": added}


def _expected(old: Dict[str, Any], change: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    expected = _public(old)
    if not change or old["name"] != change["name"]:
        return [expected]
    if "speed_after" in change:
        return [dict(expected, duration=str(change["duration_after"]), **{"in": change["in_after"]})]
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
    maps = []
    for old in before:
        change = planned.get((old["kind"], old["track"], int(old["start"])))
        change = change if change and change["name"] == old["name"] else {}
        maps += [[change["map"]] if "speed_after" in change else old["maps"]] * (2 if change.get("split") else 1)
    if [row["maps"] for row in rows] != maps:
        raise DrtEditError("the edited file reads back with other speeds than planned; nothing was written")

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
