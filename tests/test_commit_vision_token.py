"""commit_vision checks the pending token, and a replay is idempotent.

The token was compared only when both sides had one, so a commit without a
token went through even while the clip waited on a specific deferred payload,
and an older reply could overwrite a newer analysis. After a commit the token
was dropped, so replaying the accepted reply committed again (and published
metadata again). A commit without the token while one is pending now warns
(refused from the next release); a wrong or already-used token is refused.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from src.utils import timeline_brain_db
from src.utils.media_analysis import HOST_CHAT_PATHS_PROVIDER, commit_visual_analysis

TOKEN = "tok-pending-aaaaaaaa"
VISUAL = {
    "clip_summary": "Static wide shot of an empty room.",
    "editorial_classification": {"primary_use": "establishing", "select_potential": "low", "reason": "no subject"},
}


class CommitVisionToken(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="commit-vision-token-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(timeline_brain_db.close_all)
        self.root = os.path.join(self.tmp, "project-root")
        clip_dir = os.path.join(self.root, "clips", "demo-clip")
        os.makedirs(clip_dir)
        self.report_path = os.path.join(clip_dir, "analysis.json")
        self._write_pending(TOKEN)

    def _write_pending(self, token: str) -> None:
        with open(self.report_path, "w", encoding="utf-8") as handle:
            json.dump({
                "success": True,
                "analysis_version": "0.2",
                "analyzed_at": "2026-06-10T00:00:00Z",
                "clip": {"clip_id": "clip-tok", "clip_name": "A001.mov", "file_path": "/Volumes/Media/A001.mov"},
                "technical": {"video": [{"frame_rate": 24}]},
                "readthrough": {"scenes": {"items": []}, "cut_analysis": {"cut_points": [], "shot_ranges": []}},
                "motion": {"analysis_keyframes": [], "overall_motion_level": "low"},
                "transcription": {"success": True, "segments": []},
                "visual": {"success": True, "status": "pending_host_analysis",
                           "provider": HOST_CHAT_PATHS_PROVIDER, "vision_token": token},
                "analysis_profile": {"vision_enabled": True, "transcription_enabled": False},
                "vision_status": "pending_host_analysis",
                "vision_token": token,
            }, handle)

    def _commit(self, visual=VISUAL, **kwargs):
        return commit_visual_analysis(project_root=self.root, clip_id="clip-tok", visual=visual, **kwargs)

    def _stored(self) -> dict:
        with open(self.report_path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_a_commit_without_the_pending_token_warns_this_release(self) -> None:
        # One release of warning before it is refused (interview answer 4).
        result = self._commit()
        self.assertTrue(result["success"], result)
        self.assertTrue(any("deprecated" in w for w in result.get("warnings", [])), result.get("warnings"))
        self.assertTrue(self._stored()["vision_receipt"]["tokenless"])

    def test_a_commit_with_the_token_has_no_deprecation_warning(self) -> None:
        result = self._commit(vision_token=TOKEN)
        self.assertFalse(any("deprecated" in w for w in result.get("warnings", [])))

    def test_force_commits_without_the_token_and_says_so(self) -> None:
        result = self._commit(force=True)
        self.assertTrue(result["success"], result)
        self.assertTrue(result["vision_receipt"]["forced"])

    def test_the_matching_token_commits_and_leaves_a_receipt(self) -> None:
        result = self._commit(vision_token=TOKEN)
        self.assertTrue(result["success"], result)
        receipt = self._stored()["vision_receipt"]
        self.assertEqual(receipt["vision_token"], TOKEN)
        self.assertFalse(receipt["forced"])

    def test_replaying_the_accepted_reply_returns_the_receipt_and_writes_nothing(self) -> None:
        first = self._commit(vision_token=TOKEN)
        self.assertTrue(first["success"], first)
        before = os.stat(self.report_path).st_mtime_ns
        again = self._commit(vision_token=TOKEN)
        self.assertTrue(again["success"])
        self.assertTrue(again["replayed"])
        self.assertEqual(again["vision_receipt"], first["vision_receipt"])
        self.assertEqual(os.stat(self.report_path).st_mtime_ns, before)

    def test_a_used_token_with_a_different_visual_is_refused(self) -> None:
        self.assertTrue(self._commit(vision_token=TOKEN)["success"])
        result = self._commit(visual={**VISUAL, "clip_summary": "something else"}, vision_token=TOKEN)
        self.assertFalse(result["success"])
        self.assertEqual(result["code"], "VISION_TOKEN_CONSUMED")
        self.assertEqual(self._stored()["visual"]["clip_summary"], VISUAL["clip_summary"])

    def test_an_older_revisions_reply_submitted_last_is_refused(self) -> None:
        # Revision 1 is issued, then the clip is re-analysed (revision 2). The
        # reply to revision 2 lands first; the late reply to revision 1 must not win.
        self._write_pending("tok-rev2-bbbbbbbb")
        self.assertTrue(self._commit(vision_token="tok-rev2-bbbbbbbb")["success"])
        late = self._commit(visual={**VISUAL, "clip_summary": "stale"}, vision_token=TOKEN)
        self.assertFalse(late["success"])
        self.assertEqual(late["code"], "VISION_TOKEN_MISMATCH")
        self.assertEqual(self._stored()["visual"]["clip_summary"], VISUAL["clip_summary"])

    def test_a_clip_not_waiting_for_vision_still_commits_without_a_token(self) -> None:
        with open(self.report_path, encoding="utf-8") as handle:
            report = json.load(handle)
        report.pop("vision_token")
        report.pop("vision_status")
        report["visual"].pop("vision_token")
        with open(self.report_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle)
        self.assertTrue(self._commit()["success"])


if __name__ == "__main__":
    unittest.main()
