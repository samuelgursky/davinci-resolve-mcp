"""Build ffmpeg filter strings with every value escaped or range-checked.

A filter graph is a small language: ',' ';' '[' ']' end a filter, ':' and '='
split its options, and some filters open or write files. A caller value pasted
into one can therefore add a filter of its own. Numbers here must be finite
and in range; text is escaped at both levels ffmpeg reads (the option value,
then the filter inside the graph), so a value can only ever be one value.

tests/test_ffmpeg_filter_values.py fails when a new string-built filter appears
in src/. resolve-advanced/vendor/ffmpeg-filter.js is the Node twin.
"""
from __future__ import annotations

import math
import re
from typing import Union

_NAME = re.compile(r"^[a-z0-9_]+$")
_OPTION = re.compile(r"^[A-Za-z0-9_]+$")


class Text:
    """One option value to be escaped: a path, or an expression built from checked numbers."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise ValueError(f"ffmpeg filter text must be a string, got {type(value).__name__}")
        if "\0" in value:
            raise ValueError("ffmpeg filter text contains a NUL byte")
        self.value = value


def number(value, *, field: str = "value", lo: float = -math.inf, hi: float = math.inf,
           integer: bool = False) -> Union[int, float]:
    """value if it is a finite int/float in [lo, hi] (and whole when integer), else ValueError."""
    ok = (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
          and lo <= value <= hi and (not integer or float(value).is_integer()))
    if not ok:
        kind = "whole number" if integer else "number"
        raise ValueError(f"{field} must be a {kind} in {lo}..{hi}, got {value!r}")
    return value


def _escape(text: str) -> str:
    level1 = re.sub(r"([\\':])", r"\\\1", text)  # inside an option value
    return re.sub(r"([\\'\[\],;])", r"\\\1", level1)  # inside the filter graph


def _format_number(n: Union[int, float]) -> str:
    s = str(n)
    if "e" in s.lower():  # exponent notation is not a valid ffmpeg duration
        s = f"{n:.20f}".rstrip("0").rstrip(".")
    return s


def _value(v, where: str) -> str:
    if isinstance(v, Text):
        return _escape(v.value)
    # A bare string is refused so text is always marked on purpose, and a
    # string can never stand in where a number was meant.
    return _format_number(number(v, field=where))


def filter(name: str, *positional, **named) -> str:  # noqa: A001 - mirrors ffmpeg's word
    """filter("scale", 64, 36) -> "scale=64:36"; filter("lut3d", file=Text(p)) -> "lut3d=file=..."."""
    if not isinstance(name, str) or not _NAME.match(name):
        raise ValueError(f"not an ffmpeg filter name: {name!r}")
    parts = [_value(v, f"{name} value {i + 1}") for i, v in enumerate(positional)]
    for key, v in named.items():
        if not _OPTION.match(key):
            raise ValueError(f"not an ffmpeg option name: {key!r}")
        parts.append(f"{key}={_value(v, f'{name} {key}')}")
    return f"{name}={':'.join(parts)}" if parts else name
