"""commit_vision checks the pending token, and a replay is idempotent.

The token was compared only when both sides had one, so a commit without a
token went through even while the clip waited on a specific deferred payload,
and an older reply could overwrite a newer analysis. After a commit the token
was dropped, so replaying the accepted reply committed again (and published
metadata again). A missing, wrong or already-used token is refused.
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

    def test_a_commit_without_the_pending_token_is_refused(self) -> None:
        result = self._commit()
        self.assertFalse(result["success"])
        self.assertEqual(result["code"], "VISION_TOKEN_REQUIRED")
        self.assertEqual(self._stored()["vision_token"], TOKEN)

    def test_a_late_answer_without_a_token_does_not_replace_a_committed_one(self) -> None:
        self.assertTrue(self._commit(vision_token=TOKEN)["success"])
        late = self._commit(visual={**VISUAL, "clip_summary": "stale"})
        self.assertEqual(late.get("code"), "VISION_TOKEN_REQUIRED")
        self.assertEqual(self._stored()["visual"]["clip_summary"], VISUAL["clip_summary"])

    def test_a_token_nothing_is_waiting_for_is_refused(self) -> None:
        report = self._stored()
        report.pop("vision_token")
        report["visual"].pop("vision_token")
        with open(self.report_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle)
        self.assertEqual(self._commit(vision_token=TOKEN).get("code"), "VISION_TOKEN_MISMATCH")

    def test_a_failed_or_empty_answer_is_refused_and_the_token_stays_good(self) -> None:
        for visual in ({"success": False, "error": "could not open frames"}, {"status": "failed"}, {},
                       {"clip_summary": "", "content": {"locations": []}, "confidence": {"visual": "low"}}):
            with self.subTest(visual):
                result = self._commit(visual=visual, vision_token=TOKEN)
                self.assertFalse(result["success"], result)
                self.assertEqual(self._stored()["vision_status"], "pending_host_analysis")
        self.assertTrue(self._commit(vision_token=TOKEN)["success"])

    def test_a_preview_stores_nothing_and_leaves_the_token_unused(self) -> None:
        def files() -> dict:
            found = {}
            for folder, _dirs, names in os.walk(self.root):
                for name in names:
                    path = os.path.join(folder, name)
                    with open(path, "rb") as handle:
                        found[path] = handle.read()
            return found
        before = files()
        preview = self._commit(vision_token=TOKEN, dry_run=True)
        self.assertTrue(preview["success"], preview)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["preview_report"]["visual"]["clip_summary"], VISUAL["clip_summary"])
        after = {path: data for path, data in files().items() if "_soul" not in path}
        self.assertEqual(after, before)
        self.assertEqual(self._commit(vision_token="tok-wrong", dry_run=True)["code"], "VISION_TOKEN_MISMATCH")
        committed = self._commit(vision_token=TOKEN)
        self.assertTrue(committed["success"], committed)
        self.assertNotIn("replayed", committed)

    def test_an_id_two_clips_share_goes_by_token_or_not_at_all(self) -> None:
        other = os.path.join(self.root, "clips", "another-clip")
        os.makedirs(other)
        report = self._stored()
        report["clip"]["file_path"] = "/Volumes/Media/B001.mov"
        report["vision_token"] = report["visual"]["vision_token"] = "tok-other-cccccccc"
        with open(os.path.join(other, "analysis.json"), "w", encoding="utf-8") as handle:
            json.dump(report, handle)
        refused = self._commit(force=True)
        self.assertFalse(refused["success"])
        self.assertIn("another-clip, demo-clip", refused["error"])
        self.assertTrue(self._commit(vision_token=TOKEN)["success"])
        self.assertEqual(self._stored()["visual"]["clip_summary"], VISUAL["clip_summary"])

    def test_two_runs_of_one_clip_get_different_tokens(self) -> None:
        from src.utils.media_analysis import build_host_chat_paths_payload

        tokens = {build_host_chat_paths_payload({"clip_id": "c"}, {}, {}, {})["vision_token"] for _ in range(3)}
        self.assertEqual(len(tokens), 3)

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
