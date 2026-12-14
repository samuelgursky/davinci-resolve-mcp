"""Resolve's raw clip thumbnail, as a JSON answer no larger than the caller asked for."""

import base64
from typing import Any, Dict


def fit_thumbnail(image: Any, width: int, height: int) -> Dict[str, Any]:
    """{image_width, image_height, format, data} for what GetCurrentClipThumbnailImage gave.

    Shrinks 8-bit RGB to fit inside width x height, never enlarges. Any other format is
    passed on at its own size, which the answer states.
    """
    if not isinstance(image, dict) or not image.get("data"):
        return {}
    wide, high = int(image.get("width") or 0), int(image.get("height") or 0)
    data, kind = image["data"], image.get("format")
    if isinstance(data, bytes):
        data = base64.b64encode(data).decode("ascii")
    scale = min(1.0, width / wide, height / high) if wide > 0 and high > 0 else 1.0
    if scale < 1.0 and kind == "RGB 8 bit":
        raw = base64.b64decode(data)
        if len(raw) == wide * high * 3:
            new_wide, new_high = max(1, int(wide * scale)), max(1, int(high * scale))
            columns = [x * wide // new_wide * 3 for x in range(new_wide)]
            rows = [y * high // new_high * wide * 3 for y in range(new_high)]
            data = base64.b64encode(b"".join(raw[r + c:r + c + 3] for r in rows for c in columns)).decode("ascii")
            wide, high = new_wide, new_high
    return {"image_width": wide, "image_height": high, "format": kind, "data": data}
