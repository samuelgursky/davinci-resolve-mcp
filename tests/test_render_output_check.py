"""render.verify_output: the file must be this job's, whole, and playable."""

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from src import server
from tests.test_render_start_and_restore import HAS_FFMPEG, compound, make_movie
from tests.test_render_verify_output import _job, _proj

DONE = {"JobStatus": "Complete", "CompletionPercentage": 100}


class SequenceNumbering(unittest.TestCase):
    def test_duplicate_padding_cannot_override_the_named_first_image(self):
        from src.utils import render_check
        with tempfile.TemporaryDirectory() as folder:
            for name in ("T0001.png", "T01.png"):
                Path(folder, name).touch()
            first = os.path.join(folder, "T0001.png")
            with os.scandir(folder) as entries:
                files = list(entries)
            for order in (files, files[::-1]):
                with mock.patch.object(os, "scandir") as scan:
                    scan.return_value.__enter__.return_value = order
                    self.assertEqual(render_check.image_sequence(first)[1], first)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not installed")
class VerifyOutput(unittest.TestCase):
    """The job covers 96 frames at 24 fps."""

    count = 0

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="render-check-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        VerifyOutput.count += 1
        self.job_id = f"check-{os.getpid()}-{VerifyOutput.count}"

    def path(self, name="out.mov"):
        return Path(self.dir, name)

    def project(self, status=DONE, **job):
        job = {"job_id": self.job_id, "target_dir": self.dir, **job}
        proj = _proj([_job(**job)], status)
        proj.StartRendering.return_value = True
        return proj

    def start(self, proj):
        self.assertTrue(compound(proj, "start", {"job_ids": [self.job_id]})["success"])

    def verify(self, proj, **params):
        return compound(proj, "verify_output", {"job_id": self.job_id, **params})

    def rendered(self, write, proj=None, **params):
        proj = proj or self.project()
        self.start(proj)
        write()
        return self.verify(proj, **params)

    def assertVerdict(self, out, verdict, check=None, status=None):
        self.assertIs(out["verified"], verdict == "verified", out)
        self.assertEqual(out["verdict"], verdict, out)
        if check:
            self.assertEqual(out["checks"][check]["status"], status, out)

    # ── controls ──

    def test_a_render_of_this_job_is_verified(self):
        out = self.rendered(lambda: make_movie(self.path(), 96))
        self.assertVerdict(out, "verified")
        self.assertEqual(out["warnings"], [])

    def test_a_render_over_an_older_file_is_verified(self):
        make_movie(self.path(), 96)
        os.utime(self.path(), (1_700_000_000, 1_700_000_000))
        self.assertVerdict(self.rendered(lambda: make_movie(self.path(), 96)), "verified")

    def test_an_audio_only_render_is_verified(self):
        proj = self.project(filename="out.wav", IsExportVideo=False)
        out = self.rendered(lambda: subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=4", str(self.path("out.wav"))],
            check=True), proj)
        self.assertVerdict(out, "verified")

    def test_an_image_sequence_is_verified(self):
        for filename in ("T00086400.png", "T.png"):
            with self.subTest(filename=filename):
                shutil.rmtree(self.dir)
                os.mkdir(self.dir)
                proj = self.project(filename=filename)
                out = self.rendered(lambda: make_movie(self.path("T%08d.png"), 96, "-start_number", "86400"), proj)
                self.assertVerdict(out, "verified")
                self.assertEqual(out["warnings"], [])

    def test_missing_sequence_start_cannot_be_replaced_by_a_tail_frame(self):
        proj = self.project(filename="T.png", MarkOut=86403)
        out = self.rendered(lambda: make_movie(self.path("T%08d.png"), 4, "-start_number", "86401"),
                            proj, expected_frames=4)
        self.assertVerdict(out, "unverified", "frame_count", "unknown")
        self.assertIn("sequence_start_frame", out["checks"]["frame_count"]["detail"])

    def test_plain_name_with_different_numbering_needs_an_explicit_start(self):
        proj = self.project(filename="T.png", MarkOut=86403, status={**DONE, "TimeTakenToRenderInMs": 1000})
        out = self.rendered(lambda: make_movie(self.path("T%04d.png"), 4, "-start_number", "0"),
                            proj, expected_frames=4)
        self.assertVerdict(out, "unverified", "frame_count", "unknown")
        self.assertVerdict(self.verify(proj, expected_frames=4, sequence_mode="full", sequence_start_frame=0),
                           "verified")

    def test_missing_numbered_image_is_not_a_sequence_prefix(self):
        proj = self.project(filename="T.1.png", MarkIn=1, MarkOut=4)
        out = self.rendered(lambda: make_movie(self.path("T.%d.png"), 4, "-start_number", "11"),
                            proj, expected_frames=4)
        self.assertVerdict(out, "contradicted", "output_file", "failed")
        self.assertFalse(out["output_exists"])

    def test_numbered_output_can_start_elsewhere_than_mark_in(self):
        proj = self.project(filename="T0001.png", MarkOut=86403)
        out = self.rendered(lambda: make_movie(self.path("T%04d.png"), 4, "-start_number", "1"),
                            proj, expected_frames=4)
        self.assertVerdict(out, "verified")

    def test_plain_name_uses_numeric_mark_in_even_with_an_earlier_file(self):
        proj = self.project(filename="T.png", MarkIn="86400", MarkOut="86403")
        self.start(proj)
        self.path("T00086399.png").write_bytes(b"unrelated")
        make_movie(self.path("T%08d.png"), 4, "-start_number", "86400")
        self.assertVerdict(self.verify(proj, expected_frames=4), "verified")

    def test_mxf_without_a_frame_count_is_verified(self):
        proj = self.project(filename="out.mxf")
        self.assertVerdict(self.rendered(lambda: make_movie(self.path("out.mxf"), 96), proj), "verified")

    # ── not this render ──

    def test_an_old_file_in_the_folder_is_contradicted(self):
        make_movie(self.path(), 96)
        out = self.rendered(lambda: None)
        self.assertVerdict(out, "contradicted", "written_by_this_start", "failed")

    def test_old_frames_of_a_sequence_are_contradicted(self):
        make_movie(self.path("T%08d.png"), 96, "-start_number", "86400")
        for frame in self.path().parent.iterdir():
            os.utime(frame, (1_700_000_000, 1_700_000_000))
        proj = self.project(filename="T00086400.png")
        out = self.rendered(lambda: make_movie(self.path("T%08d.png"), 48, "-start_number", "86400"), proj)
        self.assertVerdict(out, "contradicted", "written_by_this_start", "failed")

    def test_a_job_this_server_did_not_start_is_not_a_pass(self):
        make_movie(self.path(), 96)
        self.assertVerdict(self.verify(self.project()), "unverified", "written_by_this_start", "unknown")

    def test_the_record_outlives_the_process(self):
        make_movie(self.path(), 96)
        proj = self.project()
        self.start(proj)
        from src.utils import render_start
        with mock.patch.object(render_start, "_memory", {}):
            self.assertVerdict(self.verify(proj), "contradicted", "written_by_this_start", "failed")

    def test_starting_a_finished_job_again_does_not_condemn_its_file(self):
        proj = self.project()
        self.assertVerdict(self.rendered(lambda: make_movie(self.path(), 96), proj), "verified")
        self.start(proj)
        self.assertVerdict(self.verify(proj), "unverified", "written_by_this_start", "unknown")

    def test_a_start_resolve_refused_is_not_a_start(self):
        proj = self.project()
        self.assertVerdict(self.rendered(lambda: make_movie(self.path(), 96), proj), "verified")
        proj.StartRendering.return_value = False
        compound(proj, "start", {"job_ids": [self.job_id]})
        self.assertVerdict(self.verify(proj), "verified")

    def test_a_later_job_at_the_same_path_leaves_the_owner_unknown(self):
        proj = self.project()
        self.start(proj)
        other = f"{self.job_id}-b"
        proj.GetRenderJobList.return_value.append(_job(other, self.dir))
        compound(proj, "start", {"job_ids": [other]})
        make_movie(self.path(), 96)
        self.assertVerdict(self.verify(proj), "unverified", "written_by_this_start", "unknown")
        self.assertVerdict(compound(proj, "verify_output", {"job_id": other}), "verified")

    # ── not whole ──

    def test_a_short_file_is_contradicted(self):
        self.assertVerdict(self.rendered(lambda: make_movie(self.path(), 80)), "contradicted", "frame_count", "failed")

    def test_one_frame_off_is_neither_unless_the_caller_knows(self):
        out = self.rendered(lambda: make_movie(self.path(), 95))
        self.assertVerdict(out, "unverified", "frame_count", "unknown")
        self.assertVerdict(self.rendered(lambda: make_movie(self.path(), 95), expected_frames=96), "contradicted")
        self.assertVerdict(self.rendered(lambda: make_movie(self.path(), 95), expected_frames=95), "verified")

    def test_another_render_rate_is_not_a_wrong_length(self):
        proj = self.project(FrameRate="48")
        proj.GetTimelineByIndex(1).GetSetting.return_value = "24"
        out = self.rendered(lambda: make_movie(self.path(), 192, "-r", "48", "-vf", "fps=48"), proj)
        self.assertVerdict(out, "verified")

    def test_a_missing_frame_file_is_contradicted(self):
        def write():
            make_movie(self.path("T%08d.png"), 96, "-start_number", "86400")
            self.path("T00086450.png").unlink()

        self.assertVerdict(self.rendered(write, self.project(filename="T00086400.png")),
                           "contradicted", "frame_count", "failed")

    def test_individual_clips_are_not_counted_against_the_range(self):
        proj = self.project(RenderMode="Individual clips")
        self.assertVerdict(self.rendered(lambda: make_movie(self.path(), 20), proj), "unverified", "frame_count", "unknown")

    # ── not playable ──

    def test_bytes_that_are_no_movie_are_contradicted(self):
        out = self.rendered(lambda: self.path().write_bytes(b"x" * 4096))
        self.assertVerdict(out, "contradicted", "decodes", "failed")

    def test_a_movie_with_a_broken_end_is_contradicted(self):
        def write():
            make_movie(self.path(), 96, "-c:v", "png", "-movflags", "+faststart")
            data = bytearray(self.path().read_bytes())
            data[len(data) * 3 // 4:] = bytes(len(data) - len(data) * 3 // 4)
            self.path().write_bytes(data)

        out = self.rendered(write)
        self.assertNotEqual(out["checks"]["decodes"]["status"], "passed", out)
        self.assertIn("end", out["checks"]["decodes"]["detail"])
        self.assertFalse(out["verified"])

    def test_a_format_ffmpeg_cannot_read_is_not_called_broken(self):
        proj = self.project(filename="out.braw")
        self.assertVerdict(self.rendered(lambda: self.path("out.braw").write_bytes(b"x" * 4096), proj),
                           "unverified", "decodes", "unknown")

    def test_sound_only_from_a_video_job_is_not_a_pass_and_not_broken(self):
        proj = self.project(filename="out.mp4", IsExportVideo=True)
        out = self.rendered(lambda: subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=4", str(self.path("out.mp4"))],
            check=True), proj)
        self.assertVerdict(out, "unverified", "picture", "unknown")

    def test_without_ffmpeg_it_is_not_checked(self):
        proj = self.project()
        self.start(proj)
        make_movie(self.path(), 96)
        with mock.patch("shutil.which", return_value=None):
            out = self.verify(proj)
        self.assertVerdict(out, "unverified", "decodes", "unknown")
        self.assertIn("not checked", out["checks"]["decodes"]["detail"])

    def test_the_time_limit_ends_in_not_checked(self):
        from src.utils import render_check
        proj = self.project()
        self.start(proj)
        make_movie(self.path(), 96)
        began = time.monotonic()
        with mock.patch.object(render_check, "DECODE_BUDGET_SECONDS", 0.0):
            out = self.verify(proj)
        self.assertLess(time.monotonic() - began, 10)
        self.assertVerdict(out, "unverified", "decodes", "unknown")

    # ── missing, or not finished ──

    def test_a_complete_job_without_its_file_is_contradicted(self):
        self.assertVerdict(self.rendered(lambda: None), "contradicted", "output_file", "failed")

    def test_a_folder_this_machine_cannot_see_is_not_proof(self):
        proj = self.project(target_dir=os.path.join(self.dir, "elsewhere"))
        self.assertVerdict(self.rendered(lambda: None, proj), "unverified", "output_file", "unknown")

    def test_a_running_job_is_unverified(self):
        proj = self.project(status={"JobStatus": "Rendering", "CompletionPercentage": 40})
        self.assertVerdict(self.rendered(lambda: make_movie(self.path(), 40), proj), "unverified")

    def test_verifying_costs_one_more_resolve_call(self):
        proj = self.project()
        self.start(proj)
        make_movie(self.path(), 96)
        proj.reset_mock()
        timeline = proj.GetTimelineByIndex(1)
        timeline.reset_mock()
        proj.reset_mock()
        self.verify(proj)
        self.assertEqual([c[0] for c in proj.method_calls],
                         ["GetRenderJobStatus", "GetRenderJobList", "GetTimelineCount", "GetTimelineByIndex"])
        self.assertEqual([c[0] for c in timeline.method_calls],
                         ["GetName", "GetStartFrame", "GetTrackCount", "GetItemListInTrack", "GetSetting"])


if __name__ == "__main__":
    unittest.main()
