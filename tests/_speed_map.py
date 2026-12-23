"""Read a clip's speed out of a timeline file, for the stand-ins that play Resolve's import.

A reader of its own: it shares nothing with the writer it checks (``drt_clip_edit.speed_map``).
"""
import struct


def normal(frames, fps=24.0):
    """The map of a clip at normal speed: 0x02 and the media's extent in seconds."""
    end = (frames - 1) / fps
    return (b"\x02" + struct.pack(">5d", end, 0, end, 0, end)).hex()


def _entries(data):
    count, at, found = struct.unpack(">I", data[4:8])[0], 8, {}
    for _ in range(count):
        size = struct.unpack(">I", data[at:at + 4])[0]
        key = data[at + 4:at + 4 + size].decode("utf-16-be")
        at += 4 + size
        kind = struct.unpack(">I", data[at:at + 4])[0]
        at += 5
        if kind == 0x02:
            value, at = struct.unpack(">i", data[at:at + 4])[0], at + 4
        elif kind == 0x06:
            value, at = struct.unpack(">d", data[at:at + 8])[0], at + 8
        else:
            size = struct.unpack(">I", data[at:at + 4])[0]
            value, at = data[at + 4:at + 4 + size], at + 4 + size

        found[key] = value
    assert at == len(data), "bytes left over"
    return found


def plays(hex_text, in_text):
    """n timeline frames into the clip -> the source position, as Resolve reads the file at 24 fps."""
    raw, first = bytes.fromhex(hex_text or ""), frames_in(in_text)
    if raw[:1] in (b"\x02", b""):
        return lambda n: first + n
    keys = _entries(_entries(raw)["KeyframesBA"])
    points = [(p["X"] * 24, p["Y"] * 24) for p in (_entries(keys[name]) for name in sorted(keys, key=int))]

    def at(n):
        x = first + n
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            if x <= x1 or (x1, y1) == points[-1]:
                return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return at


def frames_in(text):
    """An <In> as frames: whole, or ``whole|fraction``."""
    whole, _, part = (text or "0").partition("|")
    return int(whole) + (struct.unpack("<d", bytes.fromhex(part))[0] if part else 0)
