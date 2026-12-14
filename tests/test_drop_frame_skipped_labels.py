"""Drop-frame timecode labels that name no frame.

Drop-frame skips the labels ;00 and ;01 at 29.97 (;00 to ;03 at 59.94) at the
top of every minute except every tenth. `00:01:00;00` therefore does not exist:
the frame after `00:00:59;29` is `00:01:00;02`. Counted with the usual formula,
the skipped label came out two frames BEFORE `00:00:59;29`, so a typed or
hand-edited timecode silently moved backwards in time instead of being refused
like any other impossible timecode.
"""

import unittest

from src.utils.frame_math import frames_to_timecode, timecode_to_frames


class SkippedDropFrameLabels(unittest.TestCase):
    def test_skipped_labels_are_refused_at_29_97(self):
        for label in ("00:01:00;00", "00:01:00;01", "01:09:00;01", "00:11:00;00"):
            with self.subTest(label=label):
                self.assertIsNone(timecode_to_frames(label, 29.97))

    def test_skipped_labels_are_refused_at_59_94(self):
        for label in ("00:01:00;00", "00:01:00;03", "02:05:00;02"):
            with self.subTest(label=label):
                self.assertIsNone(timecode_to_frames(label, 59.94))

    def test_forced_drop_frame_on_colon_timecode_refuses_them_too(self):
        self.assertIsNone(timecode_to_frames("00:01:00:00", 29.97, drop_frame=True))

    def test_labels_next_to_the_skip_still_convert(self):
        self.assertEqual(timecode_to_frames("00:00:59;29", 29.97), 1799)
        self.assertEqual(timecode_to_frames("00:01:00;02", 29.97), 1800)
        self.assertEqual(timecode_to_frames("00:01:00;04", 59.94), 3600)
        # Every tenth minute keeps its :00 and :01.
        self.assertEqual(timecode_to_frames("00:10:00;00", 29.97), 17982)
        self.assertEqual(timecode_to_frames("01:00:00;01", 29.97), 107893)

    def test_non_drop_frame_keeps_every_label(self):
        self.assertEqual(timecode_to_frames("00:01:00:00", 29.97), 1800)
        self.assertEqual(timecode_to_frames("00:01:00;00", 24.0), 1440)

    def test_every_label_frames_to_timecode_produces_still_converts(self):
        for fps in (29.97, 59.94):
            for frame in range(0, int(round(fps)) * 60 * 12):
                label = frames_to_timecode(frame, fps, drop_frame=True)
                self.assertEqual(timecode_to_frames(label, fps), frame, (fps, label))


if __name__ == "__main__":
    unittest.main()
