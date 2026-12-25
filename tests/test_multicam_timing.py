"""Timing helpers for multicam rate canonicalization, timecode clocks, and marker sync."""

from __future__ import annotations

import unittest
from fractions import Fraction

from src.utils import multicam_timing as mt

#: Independent exact SMPTE frame rates (frames per real second) for cross-checking.
EXACT_RATES = {
    23.976: Fraction(24000, 1001),
    24.0: Fraction(24, 1),
    25.0: Fraction(25, 1),
    29.97: Fraction(30000, 1001),
    30.0: Fraction(30, 1),
    50.0: Fraction(50, 1),
    59.94: Fraction(60000, 1001),
    60.0: Fraction(60, 1),
}


def _seg(start: int, duration: int, fps: float, frames: int) -> dict:
    return {"start": start, "duration": duration, "fps": fps, "frames": frames}


class RateTest(unittest.TestCase):
    def test_canonical_integer_and_fractional_rates(self):
        cases = (
            (24, 24.0),
            (24.0, 24.0),
            ("24", 24.0),
            (25, 25.0),
            ("25 fps", 25.0),
            (30, 30.0),
            ("30", 30.0),
            (50, 50.0),
            ("50", 50.0),
            (60, 60.0),
            ("60", 60.0),
            (23.976, 23.976),
            ("23.976", 23.976),
            ("24000/1001", 23.976),
            (24000 / 1001, 23.976),
            (29.97, 29.97),
            ("29.97", 29.97),
            ("29.97 DF", 29.97),
            ("30000/1001", 29.97),
            (30000 / 1001, 29.97),
            (59.94, 59.94),
            ("59.94", 59.94),
            ("59.94 DF", 59.94),
            ("60000/1001", 59.94),
            (60000 / 1001, 59.94),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                result = mt.rate(raw)
                self.assertIsInstance(result, float)
                self.assertEqual(result, expected)

    def test_malformed_and_unsupported_rates_return_none(self):
        bad_values = (
            None,
            "",
            "   ",
            True,
            False,
            0,
            -24,
            float("nan"),
            float("inf"),
            float("-inf"),
            "0/0",
            "0/1",
            "N/A",
            "abc",
            object(),
            12,
            15,
            24.1,
            29.9,
            30.5,
            90,
            240,
        )
        for raw in bad_values:
            with self.subTest(raw=raw):
                self.assertIsNone(mt.rate(raw))


class ClockTest(unittest.TestCase):
    def test_reject_disagreement_between_df_flag_and_label(self):
        self.assertIsNone(mt.clock("01:00:00:00", "29.97 DF"))
        self.assertEqual(mt.clock("01:00:00;00", "29.97 DF"), 107892)
        self.assertIsNone(mt.rate("24 DF"))
        self.assertIsNone(mt.clock("01:00:00;00", 30))

    def test_ndf_zero_and_one_hour_at_every_supported_rate(self):
        one_hour = (
            (23.976, 86400),
            (24.0, 86400),
            (25.0, 90000),
            (29.97, 108000),
            (30.0, 108000),
            (50.0, 180000),
            (59.94, 216000),
            (60.0, 216000),
        )
        for fps, expected in one_hour:
            with self.subTest(fps=fps):
                self.assertEqual(mt.clock("00:00:00:00", fps), 0)
                self.assertEqual(mt.clock("01:00:00:00", fps), expected)

    def test_ndf_max_frame_and_max_hour(self):
        for fps, nominal in (
            (23.976, 24),
            (24, 24),
            (25, 25),
            (29.97, 30),
            (30, 30),
            (50, 50),
            (59.94, 60),
            (60, 60),
        ):
            with self.subTest(fps=fps):
                label = f"00:00:01:{nominal - 1:02d}"
                self.assertEqual(mt.clock(label, fps), 2 * nominal - 1)
        self.assertEqual(mt.clock("23:59:59:23", 24), 2073599)

    def test_df_minute_and_tenth_minute_boundaries(self):
        cases_2997 = (
            ("00:00:59;29", 1799),
            ("00:01:00;02", 1800),
            ("00:09:59;29", 17981),
            ("00:10:00;00", 17982),
            ("00:10:00;01", 17983),
            ("00:10:59;29", 19781),
            ("00:11:00;02", 19782),
            ("01:00:00;00", 107892),
            ("01:00:00;01", 107893),
            ("23:59:59;29", 2589407),
        )
        for label, expected in cases_2997:
            with self.subTest(fps=29.97, label=label):
                self.assertEqual(mt.clock(label, 29.97), expected)

        cases_5994 = (
            ("00:00:59;59", 3599),
            ("00:01:00;04", 3600),
            ("00:09:59;59", 35963),
            ("00:10:00;00", 35964),
            ("00:10:00;03", 35967),
            ("00:10:59;59", 39563),
            ("00:11:00;04", 39564),
            ("01:00:00;00", 215784),
            ("01:00:00;03", 215787),
        )
        for label, expected in cases_5994:
            with self.subTest(fps=59.94, label=label):
                self.assertEqual(mt.clock(label, 59.94), expected)

    def test_df_skipped_labels_are_rejected(self):
        for label in ("00:01:00;00", "00:01:00;01", "00:02:00;00", "00:09:00;01", "00:11:00;00", "01:01:00;01"):
            with self.subTest(fps=29.97, label=label):
                self.assertIsNone(mt.clock(label, 29.97))
        for label in ("00:01:00;00", "00:01:00;01", "00:01:00;02", "00:01:00;03", "00:11:00;02", "02:05:00;03"):
            with self.subTest(fps=59.94, label=label):
                self.assertIsNone(mt.clock(label, 59.94))

    def test_df_separator_rejected_at_non_df_rates(self):
        for fps in (23.976, 24, 25, 30, 50, 60):
            for label in ("00:00:00;00", "01:00:00;00"):
                with self.subTest(fps=fps, label=label):
                    self.assertIsNone(mt.clock(label, fps))

    def test_invalid_timecodes_and_rates_are_rejected(self):
        bad_timecodes = (
            "24:00:00:00",
            "25:00:00:00",
            "99:00:00:00",
            "00:60:00:00",
            "00:00:60:00",
            "00:00:00:24",
            "",
            "00:00:00",
            "00:00:00:0",
            "00:00:00:000",
            "00-00-00-00",
            "00;00;00;00",
            "00:00:00:00 extra",
            None,
            123,
        )
        for label in bad_timecodes:
            with self.subTest(label=label):
                self.assertIsNone(mt.clock(label, 24))
        self.assertIsNone(mt.clock("24:00:00;00", 29.97))

        for fps, nominal in ((23.976, 24), (25, 25), (29.97, 30), (30, 30), (50, 50), (59.94, 60), (60, 60)):
            with self.subTest(fps=fps, overflow=nominal):
                self.assertIsNone(mt.clock(f"00:00:00:{nominal:02d}", fps))

        for bad_fps in (None, 0, 15, "bad"):
            with self.subTest(fps=bad_fps):
                self.assertIsNone(mt.clock("00:00:00:00", bad_fps))


class MarkerFramesTest(unittest.TestCase):
    def assert_valid_markers(self, segments: list[dict], timeline_fps: float, result: list[int] | None):
        self.assertIsInstance(result, list)
        self.assertEqual(len(result), len(segments))

        tl_rate = EXACT_RATES[timeline_fps]
        overlap_start = Fraction(max(s["start"] for s in segments), 1) / tl_rate
        overlap_end = Fraction(min(s["start"] + s["duration"] for s in segments), 1) / tl_rate

        wall_times = []
        for seg, frame in zip(segments, result):
            self.assertIs(type(frame), int)
            self.assertGreater(frame, 0)
            self.assertLess(frame, seg["frames"] - 1)
            wall = Fraction(seg["start"], 1) / tl_rate + Fraction(frame, 1) / EXACT_RATES[seg["fps"]]
            wall_times.append(wall)

        self.assertEqual(len(set(wall_times)), 1)
        self.assertGreater(wall_times[0], overlap_start)
        self.assertLess(wall_times[0], overlap_end)

    def test_uniform_24_midpoint_and_absolute_start_invariance(self):
        base = [_seg(0, 96, 24.0, 96), _seg(12, 96, 24.0, 96)]
        shifted = [_seg(86400, 96, 24.0, 96), _seg(86412, 96, 24.0, 96)]
        for segments in (base, shifted):
            with self.subTest(start0=segments[0]["start"]):
                result = mt.marker_frames(segments, 24.0)
                self.assertEqual(result, [54, 42])
                self.assert_valid_markers(segments, 24.0, result)

    def test_mixed_rate_24_and_30_exact_midpoint(self):
        cases = (
            (24.0, [_seg(0, 48, 24.0, 48), _seg(8, 48, 30.0, 60)], [28, 25]),
            (30.0, [_seg(0, 60, 24.0, 48), _seg(10, 60, 30.0, 60)], [28, 25]),
        )
        for timeline_fps, segments, expected in cases:
            with self.subTest(timeline_fps=timeline_fps):
                result = mt.marker_frames(segments, timeline_fps)
                self.assertEqual(result, expected)
                self.assert_valid_markers(segments, timeline_fps, result)

    def test_mixed_rate_24_and_25_exact_midpoint(self):
        segments = [_seg(0, 120, 24.0, 120), _seg(24, 120, 25.0, 125)]
        result = mt.marker_frames(segments, 24.0)
        self.assertEqual(result, [72, 50])
        self.assert_valid_markers(segments, 24.0, result)

    def test_mixed_rate_ntsc_two_and_three_cameras(self):
        cases = (
            # Exact midpoint on common wall-time grid: t = 28 -> 28*1001/24000 s.
            (23.976, [_seg(0, 48, 23.976, 48), _seg(8, 48, 29.97, 60)], [28, 25]),
            # Midpoint 55 is off-grid; nearest valid t ≡ 10 (mod 4) is 54.
            (23.976, [_seg(0, 100, 23.976, 100), _seg(10, 100, 29.97, 125)], [54, 55]),
            # Large absolute timeline offset stays exact without float drift.
            (23.976, [_seg(864000, 100, 23.976, 100), _seg(864010, 100, 29.97, 125)], [54, 55]),
            # Three cameras: 23.976, 29.97, 59.94 aligned at timeline frame 70.
            (
                59.94,
                [
                    _seg(0, 120, 23.976, 48),
                    _seg(10, 120, 29.97, 60),
                    _seg(20, 120, 59.94, 120),
                ],
                [28, 30, 50],
            ),
        )
        for timeline_fps, segments, expected in cases:
            with self.subTest(timeline_fps=timeline_fps, start0=segments[0]["start"], count=len(segments)):
                result = mt.marker_frames(segments, timeline_fps)
                self.assertEqual(result, expected)
                self.assert_valid_markers(segments, timeline_fps, result)

    def test_off_grid_midpoint_chooses_nearest_valid_wall_time(self):
        # Overlap [4, 49], midpoint 26.5; valid t ≡ 0 (mod 4) are 24 (dist 2.5) and 28 (dist 1.5).
        segments = [_seg(0, 49, 24.0, 49), _seg(4, 48, 30.0, 60)]
        result = mt.marker_frames(segments, 24.0)
        self.assertEqual(result, [28, 30])
        self.assert_valid_markers(segments, 24.0, result)

    def test_no_overlap_and_boundary_only_overlaps_return_none(self):
        refused = (
            ("touching", [_seg(0, 48, 24.0, 48), _seg(48, 48, 24.0, 48)]),
            ("disjoint", [_seg(0, 24, 24.0, 24), _seg(36, 24, 24.0, 24)]),
            ("one_frame_overlap", [_seg(0, 24, 24.0, 24), _seg(23, 24, 24.0, 24)]),
            ("two_frame_overlap", [_seg(0, 24, 24.0, 24), _seg(22, 24, 24.0, 24)]),
            ("two_frame_clip", [_seg(0, 48, 24.0, 48), _seg(10, 2, 24.0, 2)]),
        )
        for name, segments in refused:
            with self.subTest(case=name):
                self.assertIsNone(mt.marker_frames(segments, 24.0))

        # Three frames leave exactly one strictly interior source frame.
        three_overlap = [_seg(0, 24, 24.0, 24), _seg(21, 24, 24.0, 24)]
        self.assertEqual(mt.marker_frames(three_overlap, 24.0), [22, 1])
        self.assert_valid_markers(three_overlap, 24.0, [22, 1])

        three_clip = [_seg(0, 48, 24.0, 48), _seg(10, 3, 24.0, 3)]
        self.assertEqual(mt.marker_frames(three_clip, 24.0), [11, 1])
        self.assert_valid_markers(three_clip, 24.0, [11, 1])

    def test_unrepresentable_mixed_offsets_return_none(self):
        cases = (
            ("24_24_on_25", 25.0, [_seg(0, 100, 24.0, 96), _seg(1, 100, 24.0, 96)]),
            ("24_24_on_2997", 29.97, [_seg(0, 120, 24.0, 96), _seg(1, 120, 24.0, 96)]),
            ("23976_2997_on_24", 24.0, [_seg(0, 96, 23.976, 96), _seg(1, 96, 29.97, 120)]),
            ("23976_24_on_2997", 29.97, [_seg(0, 120, 23.976, 96), _seg(1, 120, 24.0, 96)]),
        )
        for name, timeline_fps, segments in cases:
            with self.subTest(case=name):
                self.assertIsNone(mt.marker_frames(segments, timeline_fps))

    def test_alignment_only_on_endpoints_or_outside_clip_returns_none(self):
        cases = (
            # Only t=0 aligns before t=1000/24 s, which is the first source frame (not interior).
            ("ntsc_vs_24_same_start", 24.0, [_seg(0, 120, 23.976, 120), _seg(0, 120, 24.0, 120)]),
            # First exact match is k0=1000, beyond a 96-frame clip.
            ("ntsc_vs_24_short_offset", 24.0, [_seg(0, 96, 23.976, 96), _seg(1, 96, 24.0, 96)]),
            # Overlap (1 s, 2 s) contains no interior integer-second match.
            ("24_vs_25_endpoints_only", 24.0, [_seg(0, 48, 24.0, 48), _seg(24, 48, 25.0, 50)]),
        )
        for name, timeline_fps, segments in cases:
            with self.subTest(case=name):
                self.assertIsNone(mt.marker_frames(segments, timeline_fps))

    def test_invalid_inputs_return_none(self):
        valid = _seg(0, 48, 24.0, 48)
        self.assertIsNone(mt.marker_frames([], 24.0))
        self.assertIsNone(mt.marker_frames([valid, _seg(12, 48, 24.0, 48)], 15))
        self.assertIsNone(mt.marker_frames([valid, _seg(12, 48, 24.0, 48)], "bad"))
        self.assertIsNone(mt.marker_frames([valid, _seg(12, 48, 15, 48)], 24.0))
        self.assertIsNone(mt.marker_frames([valid, _seg(12, 0, 24.0, 48)], 24.0))
        self.assertIsNone(mt.marker_frames([valid, _seg(12, 48, 24.0, 0)], 24.0))


if __name__ == "__main__":
    unittest.main()
