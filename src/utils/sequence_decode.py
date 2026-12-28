"""Decode explicitly selected stills under one deadline, in caller order.

Each input gets its own mapped video stream. A sequence pattern would let a
gap end the check early and could hide changes in resolution between files.
"""

from __future__ import annotations

import itertools
import os
import re
import shutil
import struct
import subprocess
import time
from typing import Iterable, Iterator, List, Optional, Sequence, Tuple

from src.utils.local_media import MediaInputRefused, ffmpeg_input
from src.utils.proc import safe_run

_File = Tuple[int, str]
_Size = Tuple[int, int]
_Result = Tuple[int, str, Optional[_Size], str]

BATCH_SIZE = 8
_DIMENSIONS = re.compile(r"#dimensions\s+([0-9]+):\s*([1-9][0-9]{0,8})x([1-9][0-9]{0,8})")
_FRAME = re.compile(r"([0-9]+),\s*-?\d+,\s*-?\d+,\s*\d+,\s*[1-9]\d*,\s*[0-9a-fA-F]{32}")
_MISSING_DECODER = re.compile(r"decoder [^\n]*not found|unknown decoder|no decoder available", re.I)
_UNCERTAIN = re.compile(
    r"unsupported|not (?:currently |yet )?(?:supported|implemented)|unknown codec|no decoder|"
    r"no such file|permission denied|access denied|input/output error|temporarily unavailable|"
    r"cannot allocate|out of memory|max(?:imum)? pixel|timed out|interrupted|process exited|broken pipe", re.I)
_CORRUPT = re.compile(
    r"invalid data found when processing input|invalid (?:png signature|magic|header)|"
    r"chunk too big|not enough bytes remaining|packet too small for .*header|incomplete header|"
    r"truncated (?:file|image|packet)|crc mismatch|inflate returned error", re.I)
# Keep this conservative, as in render_check.is_readable_type. Some other
# Resolve sequence formats are unreadable even when the file is intact.
_COMMON = frozenset(".dpx .exr .tif .tiff .png .jpg .jpeg .bmp .tga".split())


def _sizes(output: str, count: int) -> Optional[List[_Size]]:
    """Require exactly one size and one nonempty frame hash per mapped stream."""
    expected = {str(i) for i in range(count)}
    sizes = {}
    frames = set()
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("#dimensions"):
            match = _DIMENSIONS.fullmatch(line)
            if not match or match[1] in sizes or match[1] not in expected:
                return None
            sizes[match[1]] = (int(match[2]), int(match[3]))
        elif line and not line.startswith("#"):
            match = _FRAME.fullmatch(line)
            if not match or match[1] in frames or match[1] not in expected:
                return None
            frames.add(match[1])
    if sizes.keys() != expected or frames != expected:
        return None
    return [sizes[str(i)] for i in range(count)]


def _unknown(files: Sequence[_File], reason: str) -> List[_Result]:
    return [(number, "unknown", None, reason) for number, _ in files]


# Scan lines per block by compression method, OpenEXR File Layout, part 5.
# https://openexr.com/en/latest/OpenEXRFileLayout.html#regular-scan-line-blocks
_LINES_PER_CHUNK = (1, 1, 1, 16, 32, 16, 32, 32, 32, 256, 256, 32, 256, 1)


def _exr_stride(channels: bytes) -> Optional[int]:
    """Bytes per pixel for a single-part image with full-resolution channels."""
    pos = stride = 0
    while pos < len(channels) and channels[pos]:
        pos = channels.index(b"\0", pos, pos + 256) + 1
        pixel, x_sample, y_sample = struct.unpack_from("<i4xii", channels, pos)
        if x_sample != 1 or y_sample != 1 or pixel not in (0, 1, 2):
            return None
        stride += (4, 2, 4)[pixel]
        pos += 16
    return stride if channels[pos:] == b"\0" and stride else None


def _exr_complete(path: str, deadline: float) -> Optional[bool]:
    """FFmpeg can return a clean frame for a half-written scanline EXR.

    Check all row coordinates and block extents against the table. Read only
    bounded headers, never a pixel payload size supplied by the file. Unknown
    layouts stay unverified, including deep, tiled and multipart files.
    """
    with open(path, "rb") as handle:
        header = handle.read(256 * 1024)
        magic, version = struct.unpack_from("<II", header)
        if magic != 20000630 or (version & ~0x400) != 2:
            return None
        pos = 8
        height = width = compression = stride = None
        while pos < len(header) and header[pos]:
            end = header.index(b"\0", pos, pos + 256)
            name = header[pos:end]
            end = header.index(b"\0", end + 1, end + 257)
            length, = struct.unpack_from("<I", header, end + 1)
            pos = end + 5
            if pos + length > len(header):
                return None
            if name == b"dataWindow" and length == 16:
                left, top, right, bottom = struct.unpack_from("<4i", header, pos)
                width, height = right - left + 1, bottom - top + 1
            elif name == b"compression" and length == 1:
                compression = header[pos]
            elif name == b"channels":
                stride = _exr_stride(header[pos:pos + length])
            pos += length
        if (pos >= len(header) or not stride or not width or width < 0
                or height is None or not 0 < height <= 100_000
                or compression is None or compression >= len(_LINES_PER_CHUNK)):
            return None
        step = _LINES_PER_CHUNK[compression]
        count = (height + step - 1) // step
        handle.seek(pos + 1)
        table = handle.read(8 * count)
        if len(table) != 8 * count:
            return False
        offsets = struct.unpack(f"<{count}Q", table)
        cursor = handle.tell()
        end = os.fstat(handle.fileno()).st_size
        # Entries are in y order, but the blocks can be stored in a different order.
        for index, offset in sorted(enumerate(offsets), key=lambda pair: pair[1]):
            if time.monotonic() >= deadline:
                return None
            if offset < cursor or offset + 8 > end:
                return False
            handle.seek(offset)
            y, length = struct.unpack("<ii", handle.read(8))
            cursor = offset + 8 + length
            rows = min(step, height - index * step)
            if y != top + index * step or length <= 0 or cursor > end:
                return False
            if compression == 0 and length != rows * width * stride:
                return False
        return True


def _confirmed(number: int, path: str, size: _Size, deadline: float) -> _Result:
    if os.path.splitext(path)[1].lower() == ".exr":
        try:
            complete = _exr_complete(path, deadline)
        except (OSError, ValueError, struct.error):
            complete = None
        if complete is None:
            return number, "unknown", None, "could not confirm EXR scanline layout"
        if not complete:
            return number, "failed", None, "incomplete EXR pixel data"
    return number, "passed", size, ""


def _batch(files: Sequence[_File], ffmpeg: Optional[str], deadline: float,
           missing: set[str]) -> Optional[Iterable[_Result]]:
    """None asks the caller to split the batch. Never attribute shared stderr."""
    if not ffmpeg:
        return _unknown(files, "ffmpeg is unavailable")
    extensions = {os.path.splitext(path)[1].lower() for _, path in files}
    if extensions & missing:
        return _unknown(files, "decoder unavailable") if extensions <= missing else None

    # Limit simultaneous decoders, pixel count and individual allocations.
    argv = [ffmpeg, "-nostdin", "-v", "warning", "-xerror", "-filter_threads", "1",
            "-max_alloc", str(512 << 20)]
    for _, path in files:
        if time.monotonic() >= deadline:
            return []
        try:
            source = ffmpeg_input(path)
        except (MediaInputRefused, OSError):
            return None if len(files) > 1 else _unknown(files, "could not open a local image")
        # ffmpeg_input already does this for literal percent signs.
        if "-pattern_type" not in source:
            source = ["-f", "image2", "-pattern_type", "none", *source]
        argv.extend(["-threads", "1", "-max_pixels", "40000000", "-err_detect", "crccheck+careful", *source])
    for index in range(len(files)):
        argv.extend(["-map", f"{index}:v:0"])
    # Apply the limit to every mapped video stream, including animated inputs.
    argv.extend(["-threads", "1", "-frames:v", "1", "-f", "framemd5", "-"])

    # Leave headroom under CreateProcess's 32,767 UTF-16 code-unit limit.
    if len(subprocess.list2cmdline(argv).encode("utf-16-le", "surrogatepass")) > 2 * 30000:
        return None if len(files) > 1 else _unknown(files, "input name too long")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return []
    try:
        done = safe_run(argv, capture_output=True, encoding="utf-8", errors="replace",
                        timeout=remaining, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return _unknown(files, "decode timed out")
    except (OSError, subprocess.SubprocessError):
        return _unknown(files, "ffmpeg could not run")

    message = (done.stderr or "").strip()
    sizes = _sizes(done.stdout or "", len(files))
    if done.returncode == 0 and not message and sizes:
        # Yield earlier results even if the deadline interrupts the last EXR.
        return (_confirmed(number, path, size, deadline) for (number, path), size in zip(files, sizes)
                if time.monotonic() < deadline)
    if len(extensions) == 1 and _MISSING_DECODER.search(message):
        missing.update(extensions)
        return _unknown(files, "decoder unavailable")
    if len(files) > 1:
        return None
    if (done.returncode != 0 and not sizes and extensions <= _COMMON
            and not _UNCERTAIN.search(message) and _CORRUPT.search(message)):
        return [(files[0][0], "failed", None, "invalid image data")]
    return _unknown(files, "could not confirm a decoded image")


def iter_decoded(files: Iterable[_File], deadline: float) -> Iterator[_Result]:
    """Yield (number, status, dimensions, reason) until the monotonic deadline.

    The caller can resume at the first unreported file. A failed batch is
    retried in halves so a single bad image cannot condemn its neighbours.
    """
    if not files or time.monotonic() >= deadline:
        return
    ffmpeg = shutil.which("ffmpeg")
    missing: set[str] = set()
    frames = iter(files)
    while batch := list(itertools.islice(frames, BATCH_SIZE)):
        pending = [batch]
        while pending:
            if time.monotonic() >= deadline:
                return
            batch = pending.pop()
            results = _batch(batch, ffmpeg, deadline, missing)
            if results is None:
                mid = len(batch) // 2
                pending.extend([batch[mid:], batch[:mid]])
                continue
            for result in results:
                if time.monotonic() >= deadline:
                    return
                yield result
