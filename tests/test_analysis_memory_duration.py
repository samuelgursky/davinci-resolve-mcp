"""Tests for the duration labels in the analysis memory summary."""

from __future__ import annotations

import unittest

from src.utils.analysis_memory import _fmt_duration


class FmtDurationTests(unittest.TestCase):
    def test_short_durations_keep_one_decimal(self):
        self.assertEqual(_fmt_duration(0), "0s")
        self.assertEqual(_fmt_duration(12.34), "12.3s")
        self.assertEqual(_fmt_duration(59.94), "59.9s")

    def test_duration_that_rounds_to_a_minute_is_carried(self):
        self.assertEqual(_fmt_duration(59.96), "1m00s")
        self.assertEqual(_fmt_duration(59.999), "1m00s")

    def test_minutes_and_hours(self):
        self.assertEqual(_fmt_duration(60), "1m00s")
        self.assertEqual(_fmt_duration(125.9), "2m05s")
        self.assertEqual(_fmt_duration(3600), "1h00m")

    def test_past_a_minute_counts_whole_elapsed_seconds(self):
        self.assertEqual(_fmt_duration(60.95), "1m00s")
        self.assertEqual(_fmt_duration(119.97), "1m59s")
        self.assertEqual(_fmt_duration(3599.97), "59m59s")


if __name__ == "__main__":
    unittest.main()
