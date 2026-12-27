"""render check_progress / stop — telling a hung render from a working one (issue #431)."""
import os
import tempfile
import unittest
from unittest import mock

from src import server
from src.utils import render_progress


class FakeRender:
    """A render queue whose percentages, output files and clock the test moves by hand."""

    def __init__(self, folder):
        self.folder, self.now, self.rendering = folder, 0.0, True
        self.status = {"a": {"JobStatus": "Rendering", "CompletionPercentage": 10}}
        self.on_sleep = lambda: None
        self.output_name = None

    def GetUniqueId(self):
        return "project"

    def IsRenderingInProgress(self):
        return self.rendering

    def GetRenderJobList(self):
        return [{"JobId": j, "TargetDir": self.folder, "OutputFilename": self.output_name or f"{j}.mov"} for j in self.status]

    def GetRenderJobStatus(self, job_id):
        return self.status[job_id]

    def StopRendering(self):
        return None

    def write(self, name, size):
        with open(os.path.join(self.folder, name), "wb") as handle:
            handle.write(b"x" * size)

    def sleep(self, seconds):
        self.now += seconds
        self.on_sleep()


class CheckProgress(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.r = FakeRender(tmp.name)
        watch = render_progress.RenderWatch(clock=lambda: self.r.now, sleep=self.r.sleep)
        for target, value in (("_RENDER_WATCH", watch), ("_check", lambda: (None, self.r, None))):
            patch = mock.patch.object(server, target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def check(self, **params):
        return server.render("check_progress", {"wait_seconds": 0, **params})

    def test_a_render_that_never_moves_is_stalled_only_after_the_limit(self):
        self.assertEqual(self.check()["state"], "quiet")
        self.r.now = 119
        self.assertEqual(self.check()["state"], "quiet")
        self.r.now = 121
        out = self.check()
        self.assertEqual((out["state"], out["code"]), ("stalled", "RENDER_STALLED"))
        self.assertEqual(out["seconds_without_progress"], 121)
        self.assertIn("Resolve's window", out["guidance"])

    def test_a_growing_file_is_progress_when_the_percentage_is_not(self):
        self.r.write("a.mov", 10)
        self.check()
        self.r.now = 500
        self.r.write("a.mov", 20)
        out = self.check()
        self.assertEqual((out["state"], out["seconds_without_progress"]), ("progressing", 0))
        self.assertEqual(out["jobs"][0]["output_folder_bytes"], 20)

    def test_new_frames_of_an_image_sequence_are_progress(self):
        # Resolve reports the first frame as the job's OutputFilename; it never grows.
        self.r.output_name = "a00086400.dpx"
        self.r.write("a00086400.dpx", 10)
        self.check()
        self.r.now = 500
        self.r.write("a00086401.dpx", 10)
        self.assertEqual(self.check()["state"], "progressing")

    def test_a_shared_output_folder_is_scanned_once_per_read(self):
        self.r.status["b"] = {"JobStatus": "Ready", "CompletionPercentage": 0}
        self.r.write("frame001.dpx", 10)
        with mock.patch.object(render_progress, "_output_signature",
                               wraps=render_progress._output_signature) as scan:
            first = self.check()
            self.assertEqual(scan.call_count, 1)
            self.assertEqual([job["output_folder_bytes"] for job in first["jobs"]], [10, 10])

            self.r.write("frame002.dpx", 15)
            second = self.check()
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(second["state"], "progressing")
            self.assertEqual([job["output_folder_bytes"] for job in second["jobs"]], [25, 25])

    def test_different_folders_keep_their_own_output_sizes(self):
        self.r.status["b"] = {"JobStatus": "Ready", "CompletionPercentage": 0}
        self.r.write("a.mov", 10)
        with tempfile.TemporaryDirectory() as other:
            with open(os.path.join(other, "b.mov"), "wb") as handle:
                handle.write(b"other")
            jobs = self.r.GetRenderJobList()
            jobs[1]["TargetDir"] = other
            with mock.patch.object(self.r, "GetRenderJobList", return_value=jobs):
                result = self.check()
        self.assertEqual([job["output_folder_bytes"] for job in result["jobs"]], [10, 5])

    def test_a_queued_job_is_not_stalled_while_another_one_moves(self):
        self.r.status["b"] = {"JobStatus": "Ready", "CompletionPercentage": 0}
        self.check(job_id="b")
        self.r.now = 500
        self.r.status["a"] = {"JobStatus": "Rendering", "CompletionPercentage": 60}
        self.assertEqual(self.check(job_id="b")["state"], "progressing")

    def test_finished_failed_and_idle(self):
        self.r.status["a"] = {"JobStatus": "Concluso", "CompletionPercentage": 100}
        self.assertEqual(self.check(job_id="a")["state"], "completed")
        self.r.status["a"] = {"JobStatus": "Failed", "CompletionPercentage": 3, "Error": "disk"}
        self.assertEqual(self.check(job_id="a")["state"], "failed")
        self.r.rendering = False
        self.assertEqual(self.check()["state"], "not_rendering")

    def test_a_second_render_does_not_inherit_the_first_ones_quiet_time(self):
        self.check()
        self.r.rendering, self.r.now = False, 50
        self.check()
        self.r.rendering, self.r.now = True, 500
        self.assertEqual(self.check()["state"], "quiet")

    def test_waiting_returns_as_soon_as_something_moves(self):
        def move():
            if self.r.now >= 3:
                self.r.status["a"] = {"JobStatus": "Rendering", "CompletionPercentage": 11}
        self.r.on_sleep = move
        self.assertEqual(self.check(wait_seconds=30)["state"], "progressing")
        self.assertEqual(self.r.now, 3)

    def test_bad_parameters_and_unknown_jobs_are_refused(self):
        for params in ({"wait_seconds": 31}, {"stall_seconds": 1}, {"stall_seconds": "soon"}, {"wait_seconds": "nan"}):
            self.assertEqual(self.check(**params)["error"]["code"], "INVALID_PARAMETER", params)
        self.assertEqual(self.check(job_id="zz")["error"]["code"], "JOB_NOT_FOUND")

    def test_stop_says_when_the_render_did_not_stop(self):
        with mock.patch("time.sleep"):
            self.assertEqual(server.render("stop")["error"]["code"], "RENDER_STILL_RUNNING")
            self.r.StopRendering = lambda: setattr(self.r, "rendering", False)
            self.assertTrue(server.render("stop")["success"])


if __name__ == "__main__":
    unittest.main()
