"""Every conversion between timecode labels, frame counts, seconds and frame rates.

Three counts look alike and are not interchangeable:

* source frames, counted in the media's own rate from the head of the file;
* record frames, counted in the timeline's rate. `TimelineItem.GetStart` is
  absolute (it includes the start timecode); timeline marks and markers count
  from the timeline start;
* timecode, which labels frames on the NOMINAL rate (24 for 23.976, 30 for
  29.97). Only real seconds use the true rate (24000/1001).

Plain functions with no Resolve connection of their own, so every caller
converts the same way. tests/test_frame_math.py refuses hand-made versions
elsewhere in src/.
"""

from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any, Optional

#: Frame numbers drop-frame timecode skips at the top of each minute but every tenth.
DROP_FRAMES_PER_MINUTE = {30: 2, 60: 4, 120: 8}

_TIMECODE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})([:;])(\d{2,3})")


# -- rates --------------------------------------------------------------------


def parse_frame_rate(value: Any) -> Optional[float]:
    """The rate in a number or a text such as "23.976", "29.97 DF", "25 fps" or "30000/1001"."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        rate = float(value)
    else:
        # Anything but text is no rate: a number found in its repr would be.
        match = re.match(r"\s*(\d+(?:[.,]\d+)?)(?:\s*/\s*(\d+(?:\.\d+)?))?", value if isinstance(value, str) else "")
        if not match:
            return None
        rate = float(match.group(1).replace(",", "."))
        if match.group(2) is not None:
            below = float(match.group(2))
            rate = rate / below if below else 0.0
    return rate if math.isfinite(rate) and rate > 0 else None


def nominal_rate(fps: float) -> int:
    """The whole number of frames timecode counts in a second."""
    return int(round(float(fps)))


def exact_frame_rate(fps: float) -> float:
    """The rate frames really run at: 23.976 is 24000/1001, not 23.976."""
    for nominal in (24, 30, 48, 60, 120):
        ntsc = nominal * 1000 / 1001
        if abs(fps - ntsc) < 0.01:
            return ntsc
    return float(fps)


def rate_fraction(fps: Any) -> Fraction:
    return Fraction(exact_frame_rate(float(fps))).limit_denominator(1001)


# -- timecode <-> frames ------------------------------------------------------


def label_to_frames(hours: int, minutes: int, seconds: int, frames: int, nominal: int, drop_frame: Any) -> Optional[int]:
    """Frame count of one label; None for a label drop-frame timecode skips."""
    total = ((hours * 3600 + minutes * 60 + seconds) * nominal) + frames
    drop = DROP_FRAMES_PER_MINUTE.get(nominal, 0) if drop_frame else 0
    if drop:
        if seconds == 0 and frames < drop and minutes % 10:
            return None
        total_minutes = hours * 60 + minutes
        total -= drop * (total_minutes - total_minutes // 10)
    return total


def timecode_to_frames(timecode: Any, fps: Any, *, drop_frame: Optional[bool] = None) -> Optional[int]:
    """Convert HH:MM:SS:FF timecode to a frame count.

    Semicolon timecode implies drop-frame. When drop_frame is not specified,
    29.97/59.94 colon timecode is treated as non-drop-frame. Pass it whenever
    the clock is known: people type a drop-frame timeline's timecode with colons.

    Drop-frame skips the labels ;00 and ;01 (;00 to ;03 at 59.94) at the top
    of every minute except every tenth, so `00:01:00;00` names no frame. Such
    a label returns None like any other invalid timecode; counted naively it
    lands two frames before the label that precedes it.
    """
    rate = parse_frame_rate(fps)
    if rate is None:
        return None
    match = _TIMECODE.fullmatch(str(timecode or "").strip())
    if not match:
        return None
    hours, minutes, seconds, separator, frames = match.groups()
    hh, mm, ss, ff = int(hours), int(minutes), int(seconds), int(frames)
    nominal = nominal_rate(rate)
    if mm > 59 or ss > 59 or ff >= nominal:
        return None
    return label_to_frames(hh, mm, ss, ff, nominal, separator == ";" if drop_frame is None else drop_frame)


def frames_to_timecode(frame: Any, fps: Any, *, drop_frame: bool = False) -> Optional[str]:
    """Convert a frame count back to HH:MM:SS:FF timecode.

    The exact inverse of `timecode_to_frames`. `drop_frame` renders drop-frame
    timecode (semicolon separator) at the nominal rates where it is defined;
    at any other rate it is ignored, exactly as `timecode_to_frames` ignores a
    semicolon there.
    """
    rate = parse_frame_rate(fps)
    if rate is None:
        return None
    try:
        frame = max(0, int(frame))
    except (TypeError, ValueError, OverflowError):
        return None
    nominal = nominal_rate(rate)
    if nominal <= 0:
        return None
    drop = DROP_FRAMES_PER_MINUTE.get(nominal, 0) if drop_frame else 0
    if drop:
        # Put back the numbers skipped before this frame, then count as non-drop.
        # A ten-minute block holds one full minute and nine short ones.
        per_minute = nominal * 60 - drop
        tens, rest = divmod(frame, per_minute * 10 + drop)
        frame += drop * 9 * tens
        if rest >= nominal * 60:
            frame += drop * ((rest - drop) // per_minute)
    seconds, frames = divmod(frame, nominal)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{';' if drop else ':'}{frames:02d}"


def is_drop_frame(timecode: Any, fps: float) -> bool:
    return ";" in str(timecode) and nominal_rate(fps) in DROP_FRAMES_PER_MINUTE


def timecode_on_clock(timecode: Any, fps: float, clock_fps: float, clock_drop: bool) -> Optional[float]:
    """Where another clock's frame count stands when it shows the same timecode.

    Timecode sync means "the same label is the same moment", and clocks number
    frames differently: an hour is 86400 frames at 24, 108000 at 29.97 and
    107892 at 29.97 drop-frame.
    """
    own = timecode_to_frames(timecode, fps)
    if own is None:
        return None
    nominal, clock_nominal = nominal_rate(fps), nominal_rate(clock_fps)
    if nominal == clock_nominal and is_drop_frame(timecode, fps) == clock_drop:
        return own
    hours, minutes, seconds, frames = (int(part) for part in re.split("[:;]", str(timecode).strip()))
    minutes += hours * 60
    count = frames * clock_nominal / nominal
    skipped = 0
    per_minute = DROP_FRAMES_PER_MINUTE.get(clock_nominal, 0) if clock_drop else 0
    if per_minute:
        if seconds == 0 and minutes % 10:
            count = max(count, per_minute)  # the first label this clock has in that minute
        skipped = per_minute * (minutes - minutes // 10)
    return (minutes * 60 + seconds) * clock_nominal + count - skipped


def timeline_drop_frame(timeline: Any, fps: Any = None) -> Optional[bool]:
    """Whether a timeline numbers its frames drop-frame. None when it does not say.

    Resolve marks it on the rate ("29.97 DF"), in a setting of its own, or with
    the ';' of the start timecode, depending on the build. `fps` saves reading
    the rate again; a rate with no drop-frame form is False without asking.
    """
    def read(name, *args):
        try:
            value = getattr(timeline, name)(*args)
        except Exception:
            return ""
        return value.strip().upper() if isinstance(value, str) else str(value) if type(value) in (int, float) else ""

    rate = parse_frame_rate(fps)
    if rate is not None and nominal_rate(rate) not in DROP_FRAMES_PER_MINUTE:
        return False
    setting = read("GetSetting", "timelineFrameRate")
    if setting.endswith("DF"):
        return True
    start = read("GetStartTimecode")
    if ";" in start:
        return True
    flag = read("GetSetting", "timelineDropFrameTimecode")
    if flag in ("1", "TRUE"):
        return True
    return False if flag in ("0", "FALSE") or ":" in start else None


# -- source frames <-> record frames ------------------------------------------


def timeline_length(source_frames: int, source_fps: Any, timeline_fps: Any) -> int:
    """Timeline frames a source range fills. Resolve rounds down."""
    return int(source_frames * rate_fraction(timeline_fps) / rate_fraction(source_fps))


def source_length(timeline_frames: int, source_fps: Any, timeline_fps: Any) -> int:
    """Source frames that fill a slot without running past it.

    Exact when the source has at least as many frames per second as the
    timeline. A slower source can land short of the slot, never over it: an
    item one frame too long makes Resolve drop the next one silently.
    """
    step = rate_fraction(source_fps) / rate_fraction(timeline_fps)
    count = -int(-((timeline_frames + 1) * step) // 1) - 1  # ceil - 1
    exact = timeline_frames * step
    if exact.denominator == 1:
        return int(exact)
    # The smallest count that fills the slot, when one does not overshoot.
    least = int(exact) + 1
    return least if least <= count else count


def source_offset(timeline_frames: int, source_fps: Any, timeline_fps: Any) -> int:
    """Source frames between an item's in point and a place `timeline_frames` into it."""
    return int(round(timeline_frames * rate_fraction(source_fps) / rate_fraction(timeline_fps)))
