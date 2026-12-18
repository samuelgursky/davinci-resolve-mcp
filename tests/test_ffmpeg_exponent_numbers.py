"""Scene and black-frame parsers must read ffmpeg's exponent form ("8.33333e-05")."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils import media_analysis as ma


class ExponentNumberTests(unittest.TestCase):
    def test_scene_score_pairs_read_exponent_time(self):
        stderr = (
            "[Parsed_showinfo_2 @ 0x1] n:   0 pts:      1 pts_time:8.33333e-05 pos: 0\n"
            "[Parsed_metadata_1 @ 0x2] lavfi.scene_score=1.5e-05\n"
            "[Parsed_showinfo_2 @ 0x1] n:   1 pts:  100 pts_time:4.5 pos: 0\n"
            "[Parsed_metadata_1 @ 0x2] lavfi.scene_score=0.420000\n"
        )
        self.assertEqual(ma._parse_scene_score_pairs(stderr), [(8.33333e-05, 1.5e-05), (4.5, 0.42)])

    def test_scene_changes_read_exponent_time(self):
        stderr = "[Parsed_showinfo_0 @ 0x1] n: 0 pts: 1 pts_time:8.33333e-05 pos: 0\n"
        self.assertEqual(ma._parse_scene_changes(stderr), [{"time_seconds": 8.33333e-05}])

    def test_blackdetect_reads_exponent_start(self):
        stderr = (
            "[blackdetect @ 0x1] black_start:8.33333e-05 black_end:1.5 black_duration:1.49992\n"
            "[blackdetect @ 0x1] black_start:3 black_end:4 black_duration:1\n"
        )
        self.assertEqual(
            ma._parse_blackdetect(stderr),
            [
                {"start": 8.33333e-05, "end": 1.5, "duration": 1.49992},
                {"start": 3.0, "end": 4.0, "duration": 1.0},
            ],
        )


if __name__ == "__main__":
    unittest.main()
