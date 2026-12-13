"""Drop-frame timecode only exists at 29.97 and 59.94.

`_timecode_to_frame_id` and `_frame_id_to_timecode` derived a drop count from
any rate (`round(fps * 0.0667)`), so a semicolon timecode on a 24, 25 or 50 fps
timeline lost 2-3 frames every minute: `01:00:00;00` at 24 fps came back as
frame 86292 instead of 86400. `utils.multicam.timecode_to_frames` already drops
frames only at 30 and 60 nominal; the marker helpers now agree with it.
"""

import unittest

from src.server import _frame_id_to_timecode, _timecode_to_frame_id
from src.utils.multicam import timecode_to_frames


class DropFrameRatesTest(unittest.TestCase):
    def test_semicolon_drops_nothing_where_drop_frame_is_not_defined(self):
        for fps, expected in ((24, 86400), (23.976, 86400), (25, 90000), (50, 180000)):
            with self.subTest(fps=fps):
                frames, err = _timecode_to_frame_id("01:00:00;00", fps)
                self.assertIsNone(err)
                self.assertEqual(frames, expected)
                self.assertEqual(frames, timecode_to_frames("01:00:00;00", fps))

    def test_frame_to_timecode_drops_nothing_where_drop_frame_is_not_defined(self):
        for fps, frame in ((24, 86400), (25, 90000), (50, 180000)):
            with self.subTest(fps=fps):
                self.assertEqual(
                    _frame_id_to_timecode(frame, fps, separator=";", drop_frame=True),
                    "01:00:00;00",
                )

    def test_ntsc_rates_still_drop(self):
        self.assertEqual(_timecode_to_frame_id("01:00:00;00", 29.97), (107892, None))
        self.assertEqual(_timecode_to_frame_id("01:00:00;00", 59.94), (215784, None))
        self.assertEqual(
            _frame_id_to_timecode(107892, 29.97, separator=";", drop_frame=True),
            "01:00:00;00",
        )

    def test_119_88_keeps_its_count(self):
        self.assertEqual(_timecode_to_frame_id("01:00:00;00", 119.88), (431568, None))
        self.assertEqual(
            _frame_id_to_timecode(431568, 119.88, separator=";", drop_frame=True),
            "01:00:00;00",
        )


if __name__ == "__main__":
    unittest.main()
