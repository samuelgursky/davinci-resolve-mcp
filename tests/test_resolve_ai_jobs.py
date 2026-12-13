"""Background AI jobs report done when Resolve does, not when the call returns (#446)."""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

import src.server as server
from src.utils import background_jobs, resolve_ai_jobs

DONE = {"JobStatus": "Complete"}
RUNNING = {"JobStatus": "Analyzing", "CompletionPercentage": 40}


class _Clip:
    def __init__(self, status="Transcribed"):
        self.status = status

    def GetUniqueId(self):
        return "clip-1"

    def GetName(self):
        return "A001"

    def GetClipProperty(self, key):
        return self.status if key == "Transcription Status" else ""


class _Folder:
    def __init__(self, clips=(), subs=(), answer=True):
        self.clips, self.subs, self.answer = list(clips), list(subs), answer

    def TranscribeAudio(self, *args):
        return self.answer

    def AnalyzeForSlate(self, color):
        return self.answer

    def GetClipList(self):
        return self.clips

    def GetSubFolderList(self):
        return self.subs


def _project(status):
    """A Project whose transcription and slate status is whatever `status[0]` holds."""
    return SimpleNamespace(GetTranscribeAudioStatus=lambda: status[0],
                           GetAnalyzeForSlateStatus=lambda: status[0])


def _folder_call(action, folder, project, **params):
    with mock.patch.object(server, "_get_mp", return_value=(None, project, mock.Mock(), None)), \
            mock.patch.object(server, "_folder_from_params", return_value=(folder, None)), \
            mock.patch.object(server, "get_resolve", return_value=SimpleNamespace(MARKER_BLUE=1.0)):
        return server.folder(action, params)


def _started(job_id):
    """Wait for the starting thread to return, without asking Resolve anything."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = background_jobs._jobs[job_id]
        if job["following"] or job["status"] != "running":
            return
        time.sleep(0.01)
    raise AssertionError("the job never started")


class StateTest(unittest.TestCase):
    def test_reported_states(self):
        for state, running in (("Initializing", True), ("Analyzing", True), ("Some New Stage", True),
                               ("Complete", False), ("Inactive", False), ("Failed", False), ("Cancelled", False)):
            with self.subTest(state=state):
                self.assertEqual(resolve_ai_jobs.is_running({"JobStatus": state}), running)
        for empty in (None, {}, "", {"JobStatus": None}, lambda: None):
            self.assertFalse(resolve_ai_jobs.is_running(empty))


class BackgroundTest(unittest.TestCase):
    def status(self, job_id):
        return server.resolve_control("job_status", {"job_id": job_id})

    def test_done_waits_for_resolve(self):
        for action in ("transcribe_audio", "analyze_for_slate"):
            with self.subTest(action=action):
                status = [DONE]  # What an idle project says about its previous job.
                folder = _Folder([_Clip()], [_Folder([_Clip(), _Clip("")])])
                job_id = _folder_call(action, folder, _project(status), background=True)["job_id"]
                _started(job_id)
                self.assertEqual(self.status(job_id)["status"], "running")
                status[0] = RUNNING
                job = self.status(job_id)
                self.assertEqual((job["status"], job["result"]), ("running", None))
                self.assertEqual(job["resolve_status"], RUNNING)
                status[0] = DONE
                job = self.status(job_id)
                self.assertEqual(job["status"], "done")
                self.assertTrue(job["result"]["success"], job)
                self.assertTrue(job["result"]["finished"])
                if action == "transcribe_audio":
                    self.assertEqual(job["result"]["transcription_status"], {"Transcribed": 2, "(none)": 1})

    def test_a_job_too_quick_to_be_seen_still_ends(self):
        job_id = _folder_call("transcribe_audio", _Folder(), _project([DONE]), background=True)["job_id"]
        _started(job_id)
        with mock.patch.object(resolve_ai_jobs, "STALE_SECONDS", 0):
            self.assertEqual(self.status(job_id)["status"], "done")

    def test_a_job_that_does_not_complete_is_not_a_success(self):
        status = [RUNNING]
        job_id = _folder_call("transcribe_audio", _Folder(), _project(status), background=True)["job_id"]
        _started(job_id)
        self.status(job_id)
        status[0] = {"JobStatus": "Failed"}
        result = self.status(job_id)["result"]
        self.assertFalse(result["success"])
        self.assertIn("'failed'", result["error"])

    def test_resolve_is_not_asked_while_another_long_call_runs(self):
        job_id = _folder_call("transcribe_audio", _Folder(), _project([RUNNING]), background=True)["job_id"]
        _started(job_id)
        with mock.patch.object(background_jobs, "current_long_op", return_value={"label": "x"}), \
                mock.patch.object(resolve_ai_jobs.AIJob, "read", side_effect=AssertionError("asked")):
            self.assertEqual(self.status(job_id)["status"], "running")

    def test_an_unreadable_status_ends_as_unknown(self):
        status = [RUNNING]
        job_id = _folder_call("transcribe_audio", _Folder(), _project(status), background=True)["job_id"]
        _started(job_id)
        status[0] = None
        jobs = [self.status(job_id) for _ in range(3)]
        self.assertEqual([j["status"] for j in jobs], ["running", "running", "done"])
        self.assertIsNone(jobs[-1]["result"]["finished"])

    def test_a_refused_start_and_an_older_build_end_at_once(self):
        for folder, project in ((_Folder(answer=False), _project([RUNNING])), (_Folder(), SimpleNamespace())):
            job_id = _folder_call("transcribe_audio", folder, project, background=True)["job_id"]
            _started(job_id)
            job = self.status(job_id)
            self.assertEqual((job["status"], job["result"]["success"]), ("done", folder.answer))


class ForegroundTest(unittest.TestCase):
    def test_a_job_still_running_is_reported(self):
        result = _folder_call("transcribe_audio", _Folder(), _project([RUNNING]))
        self.assertTrue(result["success"])
        self.assertIs(result["finished"], False)
        self.assertEqual(result["resolve_status"], RUNNING)

    def test_a_finished_or_older_build_reply_is_unchanged(self):
        for project in (_project([DONE]), SimpleNamespace()):
            self.assertNotIn("finished", _folder_call("transcribe_audio", _Folder(), project))


class SaveTest(unittest.TestCase):
    def save(self, project, saved):
        pm = SimpleNamespace(GetCurrentProject=lambda: project, SaveProject=lambda: saved)
        return server._save_current_project(pm)

    def test_reasons(self):
        show = SimpleNamespace(GetName=lambda: "Show", **vars(_project([RUNNING])))
        self.assertEqual(self.save(show, True), {"success": True})
        failed = self.save(show, None)
        self.assertFalse(failed["success"])
        self.assertEqual(failed["error"]["code"], "SAVE_FAILED")
        self.assertIn("still running: slate, transcribe", failed["error"]["message"])
        idle = self.save(SimpleNamespace(GetName=lambda: "Show"), False)
        self.assertIn("open dialog", idle["error"]["message"])
        untitled = self.save(SimpleNamespace(GetName=lambda: "Untitled Project"), True)
        self.assertFalse(untitled["success"])


if __name__ == "__main__":
    unittest.main()
