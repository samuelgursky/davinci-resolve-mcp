"""Writes that change which file a clip points at are HIGH, confirmed and recorded.

`replace_clip` was a bare `clip.ReplaceClip(path)` on a tool with the hook but no
registry entry, so safe mode, the audit log and the confirm gate never saw it.
Every timeline use of the clip silently showed a different file, and Resolve
keeps no record of the old path. The same held for relink, unlink, the
full-resolution link and the proxy links.

Each is now rated (HIGH for the identity changes, MEDIUM for proxies), the HIGH
ones ask for a confirm token whose preview names each clip's current path, and
every applied write leaves a `media_pool_changes` row with the path before and
after.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from src.utils import destructive_hook, media_pool_changes, timeline_brain_db
from src.utils.execution_lifecycle import classify_operation_risk

HIGH = [
    ("media_pool", "relink"), ("media_pool", "unlink"),
    ("media_pool", "safe_relink"), ("media_pool", "safe_unlink"),
    ("media_pool", "link_full_resolution_checked"),
    ("media_pool_item", "replace_clip"), ("media_pool_item", "replace_clip_preserve_sub_clip"),
    ("media_pool_item", "link_full_resolution_media"),
    ("media_pool_item_markers", "replace_clip_preserve_sub_clip"),
    ("media_pool_item_markers", "link_full_resolution_media"),
]
MEDIUM = [("media_pool_item", "link_proxy"), ("media_pool_item", "unlink_proxy"),
          ("media_pool", "link_proxy_checked")]


class _Clip:
    def __init__(self, path="/media/A001.mov"):
        self.path = path
        self.replaced = []

    def GetUniqueId(self):
        return "clip-1"

    def GetName(self):
        return "A001"

    def GetClipProperty(self, key):
        return {"File Path": self.path, "Proxy Media Path": ""}.get(key)

    def ReplaceClip(self, path):
        self.replaced.append(path)
        self.path = path
        return True


class RatingsTest(unittest.TestCase):
    def test_identity_writes_are_high_and_registered(self) -> None:
        for tool, action in HIGH:
            with self.subTest(action=f"{tool}.{action}"):
                risk = classify_operation_risk(tool, action, {})
                self.assertTrue(risk.recognised)
                self.assertEqual(risk.level.value, "high")
                self.assertIn(action, destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL[tool])

    def test_proxy_links_are_medium_and_registered(self) -> None:
        for tool, action in MEDIUM:
            with self.subTest(action=f"{tool}.{action}"):
                risk = classify_operation_risk(tool, action, {})
                self.assertEqual(risk.level.value, "medium")
                self.assertIn(action, destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL[tool])


class ReplaceClipGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = (destructive_hook._PROVIDER, destructive_hook._PREFERENCE_PROVIDER,
                      destructive_hook._PENDING_CONFIRM_CHECK)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "project")
        os.makedirs(self.root)
        self.audit = os.path.join(self.tmp.name, "audit.jsonl")
        self._prefs(safe_mode=False)
        destructive_hook.register_project_root_provider(
            lambda: (mock.Mock(), mock.Mock(), self.root, "Show"))

    def tearDown(self) -> None:
        (destructive_hook._PROVIDER, destructive_hook._PREFERENCE_PROVIDER,
         destructive_hook._PENDING_CONFIRM_CHECK) = self.saved
        timeline_brain_db.close_all()  # Windows cannot delete an open SQLite file
        self.tmp.cleanup()

    def _prefs(self, *, safe_mode: bool) -> None:
        values = {"destructive.safe_mode": safe_mode, "destructive.audit_log": True,
                  "destructive.audit_log_path": self.audit}
        destructive_hook.register_preference_provider(values.get)

    def _call(self, params, clip, *, token_required):
        from src import server
        mp = mock.Mock()
        with mock.patch.object(server, "_get_mp", return_value=(None, None, mp, None)), \
                mock.patch.object(server, "_find_clip", return_value=clip), \
                mock.patch.object(server, "_confirm_token_required", return_value=token_required):
            return server.media_pool_item("replace_clip", params)

    def test_safe_mode_blocks_replace_clip(self) -> None:
        self._prefs(safe_mode=True)
        clip = _Clip()
        result = self._call({"clip_id": "clip-1", "path": "/media/B001.mov"}, clip, token_required=False)
        self.assertFalse(result.get("success"), result)
        self.assertEqual(clip.replaced, [])
        with open(self.audit, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertTrue(any(r.get("action") == "replace_clip" and r.get("status") == "blocked"
                            for r in rows), rows)

    def test_first_call_returns_a_token_naming_the_current_path(self) -> None:
        clip = _Clip()
        result = self._call({"clip_id": "clip-1", "path": "/media/B001.mov"}, clip, token_required=True)
        self.assertEqual(clip.replaced, [])
        text = json.dumps(result)
        self.assertIn("confirm_token", text)
        self.assertIn("/media/A001.mov", text)
        self.assertEqual(media_pool_changes.get_media_pool_change_history(project_root=self.root), [])

    def test_applied_replace_logs_old_and_new_path(self) -> None:
        clip = _Clip()
        result = self._call({"clip_id": "clip-1", "path": "/media/B001.mov"}, clip, token_required=False)
        self.assertTrue(result.get("success"), result)
        self.assertEqual(clip.replaced, ["/media/B001.mov"])
        rows = media_pool_changes.get_media_pool_change_history(project_root=self.root)
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        self.assertEqual(row["action"], "media_pool_item.replace_clip")
        blob = json.dumps(row)
        self.assertIn("/media/A001.mov", blob)
        self.assertIn("/media/B001.mov", blob)


if __name__ == "__main__":
    unittest.main()
