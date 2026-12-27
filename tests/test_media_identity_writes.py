"""Writes that change which file a clip points at are HIGH, confirmed and recorded.

`replace_clip` was a bare `clip.ReplaceClip(path)` on a tool with the hook but no
registry entry, so safe mode, the audit log and the confirm gate never saw it.
Every timeline use of the clip silently showed a different file, and Resolve
keeps no record of the old path. The same held for relink, unlink, the
full-resolution link and the proxy links.

Each is now rated (HIGH for the identity changes, MEDIUM for proxies), the HIGH
ones ask for a confirm token whose preview names each clip's current path, and
every applied write leaves a `media_pool_changes` row with the path before and
after. A replace also warns about each of the clip's own settings that changed with
the media (utils/replace_settings_check).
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


class _OnAProject(unittest.TestCase):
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


class ReplaceClipGateTest(_OnAProject):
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


OLD_FILE = {"File Path": "/media/A001.mov", "File Name": "A001.mov", "Video Codec": "Apple ProRes 422 HQ",
            "Resolution": "1920x1080", "Duration": "00:00:10:00", "Date Modified": "Mon Jan 5 2026",
            "Clip Name": "A001.mov", "Reel Name": "A001"}
NEW_FILE = {"File Path": "/media/B001.mov", "File Name": "B001.mov", "Video Codec": "Apple ProRes 4444",
            "Resolution": "3840x2160", "Duration": "00:00:12:00", "Date Modified": "Tue Jan 6 2026",
            "Clip Name": "B001.mov", "Reel Name": "B001"}
SETTINGS = {"IDT": "Sony SLog3 SGamut3Cine", "Input LUT": "", "Data Level": "Auto", "Super Scale": 1,
            "Flags": "Blue", "Clip Color": "Orange", "Start TC": "01:00:00:00", "PAR": "Square",
            "Field Dominance": "Progressive", "Usage": "3"}


class _ClipWithSettings(_Clip):
    """Lists its properties as Resolve does, and answers None for a name it does not know."""

    def __init__(self, on_replace=None, unreadable=(), lists=True, refuses=False):
        super().__init__()
        self.properties = {**OLD_FILE, **SETTINGS}
        self.on_replace, self.unreadable = on_replace or {}, unreadable
        self.lists, self.refuses = lists, refuses
        self.writes = []

    def GetClipProperty(self, key=""):
        if not key:
            if not self.lists:
                raise RuntimeError("no list")
            return {name: value for name, value in self.properties.items() if name not in self.unreadable}
        if key in self.unreadable:
            raise RuntimeError("no answer")
        return self.properties.get(key)

    def SetClipProperty(self, *args):
        self.writes.append(args)
        return True

    def ReplaceClip(self, path):
        self.replaced.append(path)
        if self.refuses:
            return False
        self.properties.update(NEW_FILE)
        for name, value in self.on_replace.items():
            if value is None:
                self.properties.pop(name, None)
            else:
                self.properties[name] = value
        return True

    ReplaceClipPreserveSubClip = ReplaceClip


class ReplaceSettingsWarningTest(_OnAProject):
    """A replace that changes the clip's own settings says so; one that does not is quiet."""

    def _replace(self, clip, action="replace_clip", tool="media_pool_item"):
        from src import server
        with mock.patch.object(server, "_get_mp", return_value=(None, None, mock.Mock(), None)), \
                mock.patch.object(server, "_find_clip", return_value=clip), \
                mock.patch.object(server, "_confirm_token_required", return_value=False):
            result = getattr(server, tool)(action, {"clip_id": "clip-1", "path": "/media/B001.mov"})
        self.assertEqual(clip.writes, [], "a setting was put back")
        json.dumps(result)
        return result

    def test_a_blanked_input_transform_warns_with_both_values(self) -> None:
        for tool, action in (("media_pool_item", "replace_clip"),
                             ("media_pool_item", "replace_clip_preserve_sub_clip"),
                             ("media_pool_item_markers", "replace_clip_preserve_sub_clip")):
            with self.subTest(action=f"{tool}.{action}"):
                result = self._replace(_ClipWithSettings({"IDT": ""}), action, tool)
                self.assertTrue(result["success"], result)
                self.assertEqual(result["clip_settings"]["status"], "changed")
                self.assertEqual(result["clip_settings"]["changed"],
                                 [{"property": "IDT", "before": "Sony SLog3 SGamut3Cine", "after": ""}])
                self.assertIn("IDT was 'Sony SLog3 SGamut3Cine', now blank", result["warning"])
                self.assertNotIn("Codec", result["warning"])

    def test_a_replace_that_changes_only_the_file_is_quiet(self) -> None:
        result = self._replace(_ClipWithSettings())
        self.assertTrue(result["success"], result)
        self.assertNotIn("warning", result)
        report = result["clip_settings"]
        self.assertEqual((report["status"], report["changed"], report["not_checked"], report["other_changes"]),
                         ("unchanged", [], [], []))
        self.assertEqual({row["property"] for row in report["file_changes"]}, set(OLD_FILE))
        self.assertGreaterEqual(report["settings_compared"], len(SETTINGS) - 1)  # Usage is not a setting
        self.assertIn("Input Gamma", report["not_offered"])
        self.assertNotIn("IDT", report["not_offered"])

    def test_an_unreadable_setting_is_reported_as_not_checked(self) -> None:
        result = self._replace(_ClipWithSettings(unreadable=("IDT",)))
        report = result["clip_settings"]
        self.assertEqual(report["status"], "not_fully_checked")
        self.assertEqual([row["property"] for row in report["not_checked"]], ["IDT"])
        self.assertIn("Could not be checked, so may have changed: IDT", result["warning"])

    def test_a_setting_resolve_stops_answering_for_keeps_its_old_value_in_the_warning(self) -> None:
        result = self._replace(_ClipWithSettings({"IDT": None}))
        self.assertEqual(result["clip_settings"]["status"], "not_fully_checked")
        self.assertIn("IDT (was 'Sony SLog3 SGamut3Cine')", result["warning"])

    def test_without_the_property_list_it_never_says_unchanged(self) -> None:
        result = self._replace(_ClipWithSettings({"IDT": ""}, lists=False))
        self.assertIn("IDT was", result["warning"])
        self.assertIn("did not list", result["warning"])
        nothing = self._replace(_ClipWithSettings(lists=False))
        self.assertEqual(nothing["clip_settings"]["status"], "not_fully_checked")
        self.assertIn("warning", nothing)

    def test_a_value_the_new_file_may_have_brought_is_marked(self) -> None:
        result = self._replace(_ClipWithSettings({"Start TC": "00:00:00:00", "Comments": "from the file"}))
        self.assertEqual(result["clip_settings"]["changed"],
                         [{"property": "Start TC", "before": "01:00:00:00", "after": "00:00:00:00",
                           "may_come_from_file": True}])
        self.assertIn("may be the new file's own value", result["warning"])

    def test_other_changes_are_listed_without_a_warning(self) -> None:
        result = self._replace(_ClipWithSettings({"Usage": "2"}))
        self.assertNotIn("warning", result)
        self.assertEqual(result["clip_settings"]["other_changes"],
                         [{"property": "Usage", "before": "3", "after": "2"}])

    def test_a_name_a_person_gave_the_clip_is_a_setting(self) -> None:
        clip = _ClipWithSettings()
        clip.properties["Clip Name"] = "Hero wide"
        self.assertIn("Clip Name was 'Hero wide', now 'B001.mov'", self._replace(clip)["warning"])

    def test_a_refused_replace_answers_as_before(self) -> None:
        clip = _ClipWithSettings(refuses=True)
        result = self._replace(clip)
        self.assertEqual(clip.replaced, ["/media/B001.mov"])
        self.assertIs(result["success"], False)
        self.assertNotIn("clip_settings", result)
        self.assertNotIn("warning", result)
        self.assertEqual(result["media_identity"]["after"][0]["file_path"], "/media/A001.mov")

    def test_the_old_value_is_kept_in_the_change_log(self) -> None:
        self._replace(_ClipWithSettings({"IDT": ""}))
        row = media_pool_changes.get_media_pool_change_history(project_root=self.root)[0]
        self.assertEqual(row["before_state"]["clips"][0]["settings"], {"IDT": "Sony SLog3 SGamut3Cine"})
        self.assertEqual(row["after_state"]["clips"][0]["settings"], {"IDT": ""})


if __name__ == "__main__":
    unittest.main()
