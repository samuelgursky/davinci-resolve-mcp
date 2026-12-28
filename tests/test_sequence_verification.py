"""Exercise full sequence QC through the same job adapter as render.verify_output."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import server
from src.utils import render_start
from tests.test_render_start_and_restore import HAS_FFMPEG, compound, make_movie
from tests.test_render_verify_output import _job, _proj


class VerifySequence(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.out = self.root / "image sequence"
        self.out.mkdir()
        registry = mock.patch.dict(os.environ, {"RESOLVE_MCP_RENDER_STARTS": str(self.root / "starts.json")})
        registry.start()
        self.addCleanup(registry.stop)
        self.job = _job(job_id="images", target_dir=str(self.out), filename="T00086400.png")
        self.project = _proj([self.job], {"JobStatus": "Complete", "CompletionPercentage": 100,
                                           "TimeTakenToRenderInMs": 1225})
        self.project.GetTimelineByIndex(1).GetSetting.return_value = "24"
        self.project.StartRendering.return_value = True

    def start(self):
        result = compound(self.project, "start", {"job_ids": ["images"]})
        self.assertTrue(result.get("success"), result)

    def check(self, **options):
        return compound(self.project, "verify_output", {"job_id": "images", **options})

    def full(self, **options):
        return self.check(sequence_mode="full", **options)

    def _four_frames(self):
        self.job["MarkOut"] = 86403
        self.start()
        for number in range(86400, 86404):
            (self.out / f"T{number:08d}.png").write_bytes(b"frame")

        def decoded(files, deadline):
            for n, _ in files:
                yield n, "passed", (128, 72), ""

        decoder = mock.patch.object(server._render_sequence.sequence_decode, "iter_decoded", decoded)
        decoder.start()
        self.addCleanup(decoder.stop)

    def test_full_check_rejects_conflicting_completion_signals(self):
        self._four_frames()
        for state, percent in (("Cancelled", 100), ("Rendering", 100), ("Failed", 100),
                               ("Background Render Cancelled", 100), ("Ready to remotely render", 100),
                               ("Complete", 40), ("Complete", "nan"), ("Complete", 101)):
            with self.subTest(state=state, percent=percent):
                status = {"JobStatus": state, "CompletionPercentage": percent}
                if state == "Complete":
                    status["TimeTakenToRenderInMs"] = 1225
                self.project.GetRenderJobStatus.return_value = status
                self.assertEqual(self.full(expected_frames=4)["verdict"], "unverified")

    def test_full_check_uses_the_finished_job_record_in_every_language(self):
        self._four_frames()
        for state in ("Complete", "Concluso", "Terminé"):
            with self.subTest(state=state):
                status = {"JobStatus": state, "CompletionPercentage": 100, "TimeTakenToRenderInMs": 1225}
                self.project.GetRenderJobStatus.return_value = status
                self.assertTrue(self.full(expected_frames=4)["verified"])
                status["Error"] = "output unavailable"
                self.assertFalse(self.full(expected_frames=4)["verified"])

        status = {"CompletionPercentage": 100, "TimeTakenToRenderInMs": 0, "EstimatedTimeRemainingInMs": 50}
        self.project.GetRenderJobStatus.return_value = status
        self.assertFalse(self.full(expected_frames=4)["verified"])

        # A percentage can reach 100 before Resolve records the finished job.
        for state in ("Annullato", "Rendering", "Complete"):
            with self.subTest(incomplete=state):
                self.project.GetRenderJobStatus.return_value = {"JobStatus": state, "CompletionPercentage": 100}
                self.assertEqual(self.full(expected_frames=4)["verdict"], "unverified")

    def test_full_check_needs_both_rates_to_infer_length_from_marks(self):
        self._four_frames()
        self.job["FrameRate"] = "48"
        timeline = self.project.GetTimelineByIndex(1)
        timeline.GetItemListInTrack.side_effect = RuntimeError("unavailable")
        result = self.full()
        self.assertEqual(result["verdict"], "contradicted")
        self.assertEqual(result["checks"]["frame_count"]["expected_frames"], 8)
        timeline.GetSetting.side_effect = RuntimeError("unavailable")
        self.assertEqual(self.full()["verdict"], "unverified")
        self.assertTrue(self.full(expected_frames=4)["verified"])
        self.assertTrue(self.full(expected_duration_seconds=4 / 48)["verified"])
        self.job.pop("FrameRate")
        self.assertEqual(self.full()["verdict"], "unverified")
        self.assertTrue(self.full(expected_frames=4)["verified"])

    def test_misspelled_sequence_or_expectation_options_are_refused(self):
        for name in ("sequence_mod", "sequenceMode", "expected_frame", "sequence_budegt_seconds"):
            with self.subTest(key=name):
                self.assertIn("error", self.check(**{name: "full"}))

    def test_remote_host_never_checks_a_local_lookalike(self):
        with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": "remote.invalid"}), \
                mock.patch.object(os, "scandir", side_effect=AssertionError("remote path probed")):
            result = self.full()
        self.assertFalse(result.get("verified"))
        self.assertTrue(result.get("error") or result.get("verdict") == "unverified")

    def test_invalid_options_cannot_silently_downgrade_to_sample(self):
        for options in ({"sequence_mode": "complete"}, {"sequence_mode": True},
                        {"sequence_start_frame": 1}, {"sequence_mode": "full", "expected_width": 32},
                        {"sequence_mode": "full", "expected_height": 24, "expected_width": -1},
                        {"sequence_mode": "full", "sequence_start_frame": 1.5},
                        {"sequence_mode": "full", "sequence_start_frame": True},
                        {"sequence_mode": "full", "expected_frames": 1.5},
                        {"sequence_mode": "full", "expected_duration_seconds": "nan"},
                        {"sequence_mode": "full", "sequence_budget_seconds": 0},
                        {"sequence_mode": "full", "sequence_budget_seconds": 999},
                        {"sequence_mode": "full", "sequence_resume_token": "skip-100"}):
            with self.subTest(options=options):
                self.assertIn("error", self.check(**options))

    def test_full_verification_does_not_fall_back_to_movie_probe(self):
        self.job["OutputFilename"] = "movie.mov"
        (self.out / "movie.mov").touch()
        with mock.patch.object(server, "_ffprobe_media_summary") as probe:
            result = self.full()
        probe.assert_not_called()
        self.assertFalse(result.get("verified"))
        self.assertIn("error", result)

    def test_refuse_untrusted_job_filename_before_access(self):
        for value in ("../outside0001.png", "sub/T0001.png", r"sub\T0001.png", "a.png:stream.png"):
            with self.subTest(name=value), mock.patch.object(server._render_check, "image_sequence") as scan:
                self.job["OutputFilename"] = value
                result = self.full()
                scan.assert_not_called()
                self.assertIn("error", result)

    @unittest.skipUnless(HAS_FFMPEG, "needs local FFmpeg")
    def test_gap_and_corruption_are_localized_beyond_the_three_samples(self):
        self.start()
        make_movie(self.out / "T%08d.png", 96, "-start_number", "86400")
        clean = self.full()
        self.assertTrue(clean["verified"], clean)
        self.assertEqual(clean["checks"]["sequence_integrity"]["checked_frames"], 96)

        (self.out / "T00086417.png").write_bytes(b"")
        damaged = self.out / "T00086418.png"
        damaged.write_bytes(damaged.read_bytes()[:16])
        self.assertTrue(self.check()["verified"])
        bad = self.full()
        self.assertEqual(bad["verdict"], "contradicted", bad)
        detail = bad["checks"]["sequence_integrity"]
        self.assertEqual((detail["failed_frames"], detail["checked_frames"]), (2, 96))
        self.assertEqual([x["first"] for x in detail["problems"]], [86417, 86418])
        self.assertNotIn(str(self.out), str(detail))

        for n in (86419, 86420, 86421):
            (self.out / f"T{n:08d}.png").unlink()
        missing = self.full()
        self.assertEqual(missing["output_frame_files"], 93)
        self.assertEqual(missing["checks"]["frame_count"]["status"], "failed")
        detail = missing["checks"]["sequence_integrity"]
        self.assertEqual(detail["failed_frames"], 5)
        self.assertIn((86419, 86421), [(x["first"], x["last"]) for x in detail["problems"]])

    @unittest.skipUnless(HAS_FFMPEG, "needs local FFmpeg")
    def test_consistency_and_explicit_dimensions(self):
        self.start()
        make_movie(self.out / "T%08d.png", 96, "-start_number", "86400")
        self.assertTrue(self.full(expected_width=128, expected_height=72)["verified"])
        wrong = self.full(expected_width=160, expected_height=90)
        self.assertEqual(wrong["checks"]["sequence_integrity"]["failed_frames"], 96)
        make_movie(self.out / "T00086448.png", 1, "-vf", "scale=160:90")
        changed = self.full()["checks"]["sequence_integrity"]
        self.assertEqual(changed["status"], "failed")
        self.assertEqual(changed["failed_frames"], 1)
        self.assertEqual(changed["problems"][0]["first"], 86448)

    @unittest.skipUnless(HAS_FFMPEG, "needs local FFmpeg")
    def test_plain_filename_with_a_shifted_range_needs_an_explicit_anchor(self):
        self.job["OutputFilename"] = "T.png"
        self.start()
        make_movie(self.out / "T%08d.png", 96, "-start_number", "86401")
        self.assertFalse(self.full()["verified"])
        result = self.full(sequence_start_frame=86400)
        self.assertEqual(result["verdict"], "contradicted")
        self.assertEqual(result["checks"]["sequence_integrity"]["problems"][0]["first"], 86400)
        self.assertTrue(self.full(sequence_start_frame=86401)["verified"])

    @unittest.skipUnless(HAS_FFMPEG, "needs local FFmpeg")
    def test_no_start_evidence_cannot_verify_an_otherwise_good_sequence(self):
        make_movie(self.out / "T%08d.png", 96, "-start_number", "86400")
        with mock.patch.object(render_start, "all_starts", return_value={}):
            out = self.full()
        self.assertEqual(out["verdict"], "unverified")
        self.assertEqual(out["checks"]["written_by_this_start"]["status"], "unknown")
