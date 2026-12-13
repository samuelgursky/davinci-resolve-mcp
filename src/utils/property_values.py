"""Value normalization for TimelineItem.SetProperty."""

from __future__ import annotations

import math
from typing import Any


def coerce_property_value(value: Any) -> Any:
    """Convert a numeric string to int/float; return anything else unchanged.

    Some MCP clients send untyped (``Any``) tool arguments as JSON strings, so
    ``"1.5"`` arrives instead of ``1.5``. ``TimelineItem.SetProperty`` rejects
    strings for numeric keys (ZoomX, Opacity, Pan, ...) by returning False
    without writing, which looks like an unsupported property rather than a
    type mismatch. Non-numeric strings are left alone.
    """
    if not isinstance(value, str):
        return value
    text = value.strip()
    try:
        return int(text)
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        return value
    return number if math.isfinite(number) else value
