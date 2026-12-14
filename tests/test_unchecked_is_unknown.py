"""A check that could not be made must not read as one that passed.

Project lint, picture lock, the setup sheet, the project spec and the mix
measurement all answered something definite about things they had not looked at.
"""

from __future__ import annotations

import ast
import pathlib
import tempfile
import unittest
from unittest import mock

from src.utils import mix_plan
from src.utils import project_journal as pj
from src.utils import project_lint as pl
from src.utils import project_spec as ps
from src.utils import setup_sheet as ss

UTILS = pathlib.Path(__file__).resolve().parents[1] / "src" / "utils"


class ProjectLintCoverageTests(unittest.TestCase):
    STATE = {"project": "S", "current_timeline": "A",
             "timelines": [{"name": "A", "fps": 24, "item_count": 1}]}

    def test_media_nobody_looked_at_is_named(self) -> None:
        report = pl.lint_report(self.STATE)
        self.assertEqual(report["not_checked"], ["offline_media", "unanalyzed_clips"])
        self.assertFalse(report["complete"])
        issue = next(i for i in report["issues"] if i["code"] == "offline_media_not_checked")
        self.assertEqual(issue["severity"], "warning")
        self.assertIn("detect_missing_media", issue["detail"])

    def test_a_count_of_zero_is_a_check_that_was_made(self) -> None:
        report = pl.lint_report({**self.STATE, "offline_media_count": 0, "unanalyzed_clip_count": 0})
        self.assertTrue(report["ok"])
        self.assertTrue(report["complete"])
        self.assertEqual(report["not_checked"], [])
        self.assertNotIn("offline_media_not_checked", [i["code"] for i in report["issues"]])


def shot(start, end, ref="a", source=0):
    return {"timeline_start_frame": start, "timeline_end_frame": end,
            "media_ref": ref, "source_start_frame": source}


class PictureLockSourceTests(unittest.TestCase):
    CUT = [shot(0, 100, "a", 10), shot(100, 250, "b", 20)]

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name

    def check(self, items):
        return pj.check_picture_lock(self.root, timeline_name="EP01", items=items)

    def test_a_replaced_source_and_a_slip_trip_the_lock(self) -> None:
        pj.set_picture_lock(self.root, timeline_name="EP01", items=self.CUT)
        self.assertFalse(self.check(self.CUT)["drifted"])
        self.assertFalse(self.check(list(reversed(self.CUT)))["drifted"])
        for recut in ([shot(0, 100, "c", 10), self.CUT[1]], [shot(0, 100, "a", 14), self.CUT[1]]):
            out = self.check(recut)
            self.assertTrue(out["drifted"])
            self.assertTrue(out["sources_drifted"])
            self.assertIn("source", out["note"])

    def test_moving_the_media_files_is_not_a_recut(self) -> None:
        before = [{**shot(0, 100, None, 5), "media_path": "/Volumes/A/day1/x.mov"}]
        after = [{**shot(0, 100, None, 5), "media_path": "D:\\media\\x.mov"}]
        pj.set_picture_lock(self.root, timeline_name="EP01", items=before)
        self.assertFalse(self.check(after)["drifted"])

    def test_a_lock_from_before_sources_were_recorded_says_so(self) -> None:
        old = pj.timeline_fingerprint(self.CUT)
        old.pop("sources_hash")
        pj.append(self.root, kind=pj.KIND_PICTURE_LOCK, summary="x", ref="EP01", data=old)
        out = self.check(self.CUT)
        self.assertFalse(out["drifted"])
        self.assertIsNone(out["sources_drifted"])
        self.assertIn("not recorded", out["note"])
        self.assertTrue(self.check(self.CUT + [shot(250, 300)])["drifted"])


class SetupSheetSourceFrameTests(unittest.TestCase):
    def rep(self, **over):
        item = {**shot(0, 240, "a", 100), "reel_name": "A001", "clip_fps": 24.0, **over}
        return ss.select_representatives([item], fps=24.0)["representatives"][0]

    def test_the_offset_is_counted_in_the_clips_own_frames(self) -> None:
        self.assertEqual(self.rep()["source_frame"], 220)
        fast = self.rep(clip_fps=48.0)
        self.assertEqual(fast["source_frame"], 100 + 240)
        self.assertEqual(fast["source_seconds"], round(340 / 48, 3))

    def test_an_unknown_clip_rate_gives_no_source_frame(self) -> None:
        rep = self.rep(clip_fps=None)
        self.assertIsNone(rep["source_frame"])
        self.assertIsNone(rep["source_seconds"])
        self.assertEqual(rep["timeline_frame"], 120)

    def test_the_sheet_says_it_assumes_normal_speed(self) -> None:
        out = ss.select_representatives([shot(0, 10)], fps=24.0)
        self.assertIn("speed", out["source_frame_basis"])


class ProjectSpecShapeTests(unittest.TestCase):
    def test_infinity_and_nan_compare_as_text(self) -> None:
        for value in ("inf", "-inf", "nan", "1e999"):
            self.assertEqual(ps._norm_setting_value(value), value)
        self.assertEqual(ps._norm_setting_value("24.0"), "24")

    def test_a_string_where_a_list_belongs_is_refused(self) -> None:
        for bad in (
            {"bins": "Media"}, {"timelines": "Edit"}, {"hooks": {"before": "true"}}, {"hooks": ["true"]},
            {"timelines": [{"name": "A", "markers": "abc"}]}, {"timelines": [{"name": "A", "settings": "abc"}]},
            {"timelines": [{"name": "A", "fps": "fast"}]}, {"timelines": [{"name": "A", "fps": "inf"}]},
        ):
            with self.subTest(bad=bad), self.assertRaises(ps.SpecError):
                ps.spec_from_dict({"project": "P", **bad})
        good = ps.spec_from_dict({"project": "P", "bins": ["Media"], "hooks": {"before": ["true"]},
                                  "timelines": [{"name": "A", "fps": "24", "markers": [{"frame": 1}]}]})
        self.assertEqual(good.bins, ["Master/Media"])
        self.assertEqual(good.timelines[0].fps, 24.0)


SUMMARY = ("[Parsed_ebur128_0 @ 0x1] Summary:\n\n  Integrated loudness:\n"
           "    I:         -23.0 LUFS\n\n  Loudness range:\n    LRA:         5.0 LU\n\n"
           "  True peak:\n    Peak:       -3.0 dBFS\n")


class MixMeasurementTests(unittest.TestCase):
    """ffmpeg stopped part way still prints a summary, of the part it read."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.stem = str(pathlib.Path(folder.name, "stem.wav"))
        pathlib.Path(self.stem).write_bytes(b"RIFF\x00")

    def run_with(self, code, call):
        with mock.patch.object(mix_plan, "_require"), \
                mock.patch.object(mix_plan, "_run", return_value=(code, b"", SUMMARY)):
            return call()

    def test_a_failed_run_measures_nothing(self) -> None:
        self.assertEqual(self.run_with(0, lambda: mix_plan.measure(self.stem))["integrated_lufs"], -23.0)
        with self.assertRaises(mix_plan.MixPlanError):
            self.run_with(255, lambda: mix_plan.measure(self.stem))

    def test_a_failed_run_is_not_speech_from_end_to_end(self) -> None:
        self.assertEqual(self.run_with(0, lambda: mix_plan._speech_regions(self.stem, 4.0)),
                         [{"start": 0.0, "end": 4.0}])
        with self.assertRaises(mix_plan.MixPlanError):
            self.run_with(1, lambda: mix_plan._speech_regions(self.stem, 4.0))

    def test_guard_no_exit_code_is_thrown_away(self) -> None:
        """`_, out, err = _run(...)` is how the code was lost."""
        found = []
        for path in sorted(UTILS.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                        and isinstance(node.targets[0], ast.Tuple)):
                    continue
                called = getattr(node.value.func, "id", getattr(node.value.func, "attr", ""))
                first = node.targets[0].elts[0]
                if called in {"_run", "_run_command", "_ffmpeg_stderr_filter"} and getattr(first, "id", "") == "_":
                    found.append(f"{path.name}:{node.lineno}")
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
