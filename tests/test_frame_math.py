"""One module converts between timecode, frames, seconds and rates, and it agrees with SMPTE."""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.utils import frame_math as fm

SRC = Path(__file__).resolve().parents[1] / "src"
HOUR = "01:00:00"

#: rate, drop-frame, frames labelled in one hour, label of the frame one real minute of labels in
TABLE = [
    ("23.976", False, 86400), ("24", False, 86400), ("25", False, 90000),
    ("29.97", False, 108000), ("29.97 DF", True, 107892), ("30", False, 108000),
    ("50", False, 180000), ("59.94", False, 216000), ("59.94 DF", True, 215784),
    ("119.88", False, 432000), ("119.88 DF", True, 431568),
]


class TimecodeTableTest(unittest.TestCase):
    def test_one_hour_at_every_rate(self):
        for rate, drop, frames in TABLE:
            with self.subTest(rate=rate):
                label = f"{HOUR}{';' if drop else ':'}00"
                self.assertEqual(fm.timecode_to_frames(label, rate), frames)
                self.assertEqual(fm.timecode_to_frames(f"{HOUR}:00", rate, drop_frame=drop), frames)
                self.assertEqual(fm.frames_to_timecode(frames, rate, drop_frame=drop), label)

    def test_every_frame_of_twelve_minutes_comes_back(self):
        for rate, drop, _ in TABLE:
            last = None
            for frame in range(0, fm.nominal_rate(fm.parse_frame_rate(rate)) * 60 * 12):
                label = fm.frames_to_timecode(frame, rate, drop_frame=drop)
                if fm.timecode_to_frames(label, rate) != frame or label == last:
                    self.fail(f"{rate}: frame {frame} reads {label}")
                last = label

    def test_labels_around_the_skipped_ones(self):
        for rate, frame, label in (("29.97", 1799, "00:00:59;29"), ("29.97", 1800, "00:01:00;02"),
                                   ("29.97", 17982, "00:10:00;00"), ("59.94", 3600, "00:01:00;04")):
            self.assertEqual(fm.frames_to_timecode(frame, rate, drop_frame=True), label)

    def test_a_rate_is_read_from_every_spelling_resolve_and_ffprobe_use(self):
        for text, rate in (("23.976", 23.976), ("29.97 DF", 29.97), ("25 fps", 25.0), (24, 24.0), ("23,976", 23.976),
                           ("30000/1001", 30000 / 1001), ("0/0", None), ("0/1", None), ("", None), (None, None),
                           (True, None), (float("nan"), None), (-24, None), ("N/A", None), ("-24", None), (object(), None)):
            with self.subTest(text=text):
                self.assertEqual(fm.parse_frame_rate(text), rate)


class SourceAndRecordFramesTest(unittest.TestCase):
    RATES = (23.976, 24, 25, 29.97, 30, 50, 59.94, 60)

    def test_the_same_rate_changes_nothing(self):
        for rate in self.RATES:
            for count in (0, 1, 7, 48, 99999):
                self.assertEqual((fm.timeline_length(count, rate, rate), fm.source_length(count, rate, rate),
                                  fm.source_offset(count, rate, rate)), (count, count, count))

    def test_measured_conversion(self):
        # Studio 19.1.3.7: 435 frames of a 24 fps sound on a 29.97 timeline last 543.
        self.assertEqual(fm.timeline_length(435, 24, 29.97), 543)
        self.assertEqual(fm.source_length(543, 24, 29.97), 435)

    def test_a_source_range_never_runs_past_its_slot(self):
        for source in self.RATES:
            for timeline in self.RATES:
                for slot in range(1, 400):
                    landed = fm.timeline_length(fm.source_length(slot, source, timeline), source, timeline)
                    short = slot - landed
                    allowed = 0 if source >= timeline else timeline / source
                    if not 0 <= short <= allowed:
                        self.fail(f"{source} in {timeline}: a slot of {slot} gets {landed}")


class DropFrameTimelineTest(unittest.TestCase):
    def read(self, rate, start="01:00:00:00", flag=None):
        settings = {"timelineFrameRate": rate, "timelineDropFrameTimecode": flag}
        return fm.timeline_drop_frame(SimpleNamespace(GetSetting=settings.get, GetStartTimecode=lambda: start), rate)

    def test_each_way_a_timeline_says_it(self):
        self.assertIs(self.read("29.97 DF"), True)
        self.assertIs(self.read("29.97", start="01:00:00;00"), True)
        self.assertIs(self.read("59.94", flag="1"), True)
        self.assertIs(self.read("29.97"), False)
        self.assertIs(self.read("29.97", start=None, flag="0"), False)
        self.assertIsNone(self.read("29.97", start=None))

    def test_a_rate_without_drop_frame_is_never_drop_frame(self):
        self.assertIs(self.read("24", start="01:00:00;00", flag="1"), False)


#: Arithmetic that only belongs in frame_math: labels from frames, frames from labels, and reading a rate
#: with float(), which fails on "29.97 DF".
HAND_MADE = {
    "timecode to frames": re.compile(r"\* *3600[^\n]*\* *(?:60)?[^\n]*\)\s*\* *(?:\w*(?:fps|rate|nominal|base)\w*)\b"),
    "frames to timecode": re.compile(r"(?:%|//|/|divmod\([^\n]*,) *\(?\w*(?:fps|rate|nominal)\w* *\* *(?:60|3600)\b"),
    "frames to seconds and frames": re.compile(r"divmod\([^\n]*, *(?:int\(round\()?\w*(?:fps|rate|nominal)\w*\)"),
    "float() of a frame rate": re.compile(r"float\((?:str\()?[\w.]*\.?Get(?:Setting\(\"timelineFrameRate\"|ClipProperty\(\"FPS\")"),
    "source frame plus timeline length": re.compile(
        r"\b(?:src_start|source_start|lo) *\+ *(?:\(?(?:overlap|t)_\w+ *-|duration(?:_tl)?\b(?! */))"),
}
#: (file, kind) -> how many are known and why they stay.
ALLOWED = {
    # Being replaced with the rest of that module.
    ("utils/clip_data.py", "float() of a frame rate"): 1,
    # The last resort where no rate can be read, in _timeline_item_source_end_exclusive and
    # _append_clip_info_from_timeline_item.
    ("server.py", "source frame plus timeline length"): 2,
    # HH:MM:SS of running time, not a label: real seconds at the true rate.
    ("server.py", "timecode to frames"): 1,
}


def hand_made(text: str):
    """(kind, line number) of every conversion written by hand, comments and docstrings aside."""
    prose = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            prose.update(range(node.lineno, node.end_lineno + 1))
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        if number in prose or line.lstrip().startswith("#"):
            continue
        found += [(kind, number) for kind, pattern in HAND_MADE.items() if pattern.search(line)]
    return found


class OneConverterTest(unittest.TestCase):
    def test_no_conversion_is_written_by_hand_elsewhere(self):
        seen = {}
        for path in sorted(SRC.rglob("*.py")):
            name = path.relative_to(SRC).as_posix()
            if name == "utils/frame_math.py":
                continue
            for kind, number in hand_made(path.read_text(encoding="utf-8")):
                seen.setdefault((name, kind), []).append(number)
        self.maxDiff = None
        extra = {key: lines for key, lines in seen.items() if len(lines) > ALLOWED.get(key, 0)}
        self.assertEqual(extra, {}, "use src/utils/frame_math.py")

    def test_the_search_sees_the_shapes_it_is_for(self):
        for line in (
            "total = ((hours * 3600 + minutes * 60 + seconds) * nominal_fps) + frames",
            "frame = int(round(((hours * 3600) + (minutes * 60) + seconds) * fps)) + frames",
            "hours, rem = divmod(f, rate * 3600)",
            "seconds, frames = divmod(rem, rate)",
            'fps = float(tl.GetSetting("timelineFrameRate"))',
            'fps = float(str(tl_for_job.GetSetting("timelineFrameRate")))',
            "src_end = src_start + duration_tl",
            "source_boundary = lo + duration_tl",
        ):
            self.assertTrue(hand_made(line), line)
        for line in ("age = hours * 3600 + minutes * 60", "minutes, rest = divmod(tenths, 600)",
                     "levels = measure(path, source_start + duration / 2.0)"):
            self.assertEqual(hand_made(line), [], line)


if __name__ == "__main__":
    unittest.main()
