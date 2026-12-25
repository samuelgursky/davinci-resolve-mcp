"""Frame and timecode checks shared by multicam inspection and reconstruction."""
from __future__ import annotations

import math
import re
import struct

from src.utils import frame_math

RATES = (23.976, 24.0, 25.0, 29.97, 30.0, 50.0, 59.94, 60.0)


def rate(value):
    """Accept Resolve's short rate labels and their exact equivalents only."""
    if isinstance(value, str) and not re.fullmatch(r"\d+(?:\.\d+|/\d+)?(?: (?:DF|fps))?", value.strip()):
        return None
    try:
        number = frame_math.parse_frame_rate(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number:
        for fps in RATES:
            if number == fps or abs(number - frame_math.exact_frame_rate(fps)) < 1e-6:
                if str(value).strip().endswith("DF") and fps not in (29.97, 59.94):
                    return None
                return fps
    return None


def archive_rate(value):
    """The first double holds the frame rate. The final byte can flag drop-frame."""
    if not re.fullmatch(r"[0-9a-fA-F]{16}0{15}[01]", value):
        return None
    number = rate(struct.unpack("<d", bytes.fromhex(value[:16]))[0])
    if value.endswith("1") and number not in (29.97, 59.94):
        return None
    return number


def clock(value, fps):
    if rate(fps) is None or not isinstance(value, str) or not re.fullmatch(r"\d\d:\d\d:\d\d[:;]\d\d", value):
        return None
    if str(fps).strip().endswith("DF") and ";" not in value:
        return None
    if int(value[:2]) >= 24 or (";" in value and rate(fps) not in (29.97, 59.94)):
        return None
    return frame_math.timecode_to_frames(value, fps)


def day_frames(fps, drop):
    last = frame_math.nominal_rate(fps) - 1
    return frame_math.timecode_to_frames(f"23:59:59:{last:02d}", fps, drop_frame=drop) + 1


def source_frames(value, fps, timeline_fps):
    """Return the media length only for an identity time map, including conforming rates."""
    if not fps or not timeline_fps or len(value) not in (18, 82) or not re.fullmatch(r"02[0-9a-fA-F]+", value):
        return None
    values = struct.unpack(">d" if len(value) == 18 else ">5d", bytes.fromhex(value[2:]))
    if not all(math.isfinite(v) and 0 <= v < 86400 * 1.001 for v in values):
        return None
    media_rate = frame_math.rate_fraction(fps)
    frames = round(values[0] * media_rate) + 1
    last = (frames - 1) / media_rate
    # At mixed rates Resolve writes the last timeline sample and last source
    # sample separately. Comparing the two for equality would reject both.
    record_last = frames / media_rate - 1 / frame_math.rate_fraction(timeline_fps)
    if len(values) == 1 and fps != timeline_fps:
        return None
    expected = (last,) if len(values) == 1 else (last, 0, record_last, 0, last)
    return frames if all(abs(x - y) < 1e-8 for x, y in zip(values, expected)) else None


def marker_frames(segments, timeline_fps):
    """Pick an instant common to every source, without rounding a fractional offset."""
    if not segments or not rate(timeline_fps) or any(not rate(s["fps"]) for s in segments):
        return None
    timeline = frame_math.rate_fraction(timeline_fps)
    ratios = [frame_math.rate_fraction(s["fps"]) / timeline for s in segments]
    lo = max(s["start"] for s in segments)
    hi = min(s["start"] + s["duration"] for s in segments)
    if hi - lo < 3:
        return None
    # Only visit frames that align on the coarsest grid. The intersection
    # repeats every period, independent of how many hours the edit spans.
    grid = max(ratio.denominator for ratio in ratios)
    period = math.lcm(*(ratio.denominator for ratio in ratios))
    base = next(s["start"] for s, r in zip(segments, ratios) if r.denominator == grid)
    mid = (lo + hi) // 2
    lower = mid - (mid - base) % grid
    near = (lower, lower + grid)
    if lo + hi - 2 * lower > grid:
        near = near[::-1]
    for distance in range(0, min(period + grid, hi - lo + grid), grid):
        for point in near:
            at = point - distance if point == lower else point + distance
            if not lo < at < hi - 1:
                continue
            offsets = [(at - s["start"]) * ratio for s, ratio in zip(segments, ratios)]
            if all(n.denominator == 1 and 0 < n < s["frames"] - 1 for n, s in zip(offsets, segments)):
                return [int(n) for n in offsets]
    return None
