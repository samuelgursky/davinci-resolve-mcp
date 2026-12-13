"""_parse_silencedetect must pair each silence_start with its own silence_end."""

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.utils import media_analysis as ma


class ParseSilencedetectTests(unittest.TestCase):
    def test_negative_start_at_the_head_is_read_and_clamped(self):
        stderr = (
            "[silencedetect @ 0x1] silence_start: -0.00133333\n"
            "[silencedetect @ 0x1] silence_end: 1.5 | silence_duration: 1.50133\n"
            "[silencedetect @ 0x1] silence_start: 4.25\n"
            "[silencedetect @ 0x1] silence_end: 6 | silence_duration: 1.75\n"
        )
        self.assertEqual(
            ma._parse_silencedetect(stderr),
            [
                {"start": 0.0, "end": 1.5, "duration": 1.50133},
                {"start": 4.25, "end": 6.0, "duration": 1.75},
            ],
        )

    def test_positive_starts_are_unchanged(self):
        stderr = (
            "[silencedetect @ 0x1] silence_start: 2.5\n"
            "[silencedetect @ 0x1] silence_end: 3 | silence_duration: 0.5\n"
            "[silencedetect @ 0x1] silence_start: 9\n"
        )
        self.assertEqual(
            ma._parse_silencedetect(stderr),
            [
                {"start": 2.5, "end": 3.0, "duration": 0.5},
                {"start": 9.0, "end": None, "duration": None},
            ],
        )


if __name__ == "__main__":
    unittest.main()
