"""A confirm token covers the objects and files its preview listed, nothing else.

Many actions find their target by position or by the current Media Pool selection,
so unchanged params can name another clip by the time the token is spent. Every case
below previews, changes one thing in the fake project, and confirms with the same
params: the call must be refused with nothing written. The controls change something
that is not the target (a name, the playhead) and must go through.
"""

import ast
import os
import unittest
from unittest import mock

import src.server as s
from src.utils import confirm_targets, confirm_tokens
from tests import test_confirm_token_supplied as gated


def _items(proj):
    return proj.GetCurrentTimeline.return_value.GetItemListInTrack.return_value


def _clip(proj):
    return proj.GetMediaPool.return_value.GetRootFolder.return_value.GetClipList.return_value[0]


def _sub(proj):
    return proj.GetMediaPool.return_value.GetRootFolder.return_value.GetSubFolderList.return_value[0]


def _another_clip(uid="clip-2"):
    clip = mock.MagicMock(name=uid)
    clip.GetUniqueId.return_value = uid
    clip.GetName.return_value = uid
    return clip


def move_item(proj, tmp):
    _items(proj)[1].GetStart.return_value = 5


def other_item_at_the_position(proj, tmp):
    _items(proj).reverse()


def select_other_clip(proj, tmp):
    proj.GetMediaPool.return_value.GetSelectedClips.return_value = [_another_clip()]


def new_item_on_track(proj, tmp):
    extra = mock.MagicMock(name="extra")
    extra.GetUniqueId.return_value = "item-9"
    _items(proj).append(extra)


def new_clip_in_bin(proj, tmp):
    _sub(proj).GetClipList.return_value = [_another_clip()]


def clip_relinked(proj, tmp):
    _clip(proj).GetClipProperty.side_effect = (
        lambda key="": "/elsewhere.mov" if key == "File Path" else {"File Path": "/elsewhere.mov"})


def drx_rewritten(proj, tmp):
    with open(os.path.join(tmp, "g.drx"), "w", encoding="utf-8") as fh:
        fh.write("<another grade/>")


def other_active_version(proj, tmp):
    for item in _items(proj):
        item.GetCurrentVersion.return_value = {"versionName": "Version 2", "versionType": 0}


POSITION = {"timeline_item_id": None, "item_index": 1}
SELECTED = {"clip_ids": None, "selected": True}

#: (tool, action, extra params, change). One line per way a target can move.
CHANGES = [
    ("timeline", "delete_track", {}, new_item_on_track),
    ("timeline", "delete_clips", {"clip_ids": ["item-1"]}, move_item),
    ("timeline", "replace_source_range", {}, move_item),
    ("media_pool", "delete_folders", {}, new_clip_in_bin),
    ("media_pool", "delete_clips", {}, clip_relinked),
    ("media_pool", "relink", {}, clip_relinked),
    ("media_pool", "unlink", {}, clip_relinked),
    ("media_pool", "safe_relink", SELECTED, select_other_clip),
    ("media_pool", "safe_unlink", SELECTED, select_other_clip),
    ("media_pool_item", "replace_clip", {}, clip_relinked),
    ("folder", "remove_motion_blur", {}, new_clip_in_bin),
    ("graph", "apply_grade_from_drx", {"source": "item", **POSITION}, other_item_at_the_position),
    ("graph", "apply_grade_from_drx", {}, drx_rewritten),
    ("graph", "reset_all_grades", {"source": "item", **POSITION}, other_item_at_the_position),
    ("graph", "reset_all_grades", {"source": "item"}, other_active_version),
    ("timeline_item_color", "safe_apply_drx", POSITION, other_item_at_the_position),
    ("timeline_item_color", "safe_apply_drx", {}, drx_rewritten),
    ("timeline_item_color", "safe_copy_grade", {**POSITION, "item_index": 0}, other_item_at_the_position),
    ("timeline_item_color", "copy_grades", {**POSITION, "item_index": 0}, other_item_at_the_position),
    ("timeline_item_color", "copy_grades", {}, other_active_version),
    ("timeline_item_color", "bulk_match_to_hero", {}, move_item),
    ("timeline_item_color", "propose_grade",
     {"operation_class": "direct", "cdl_delta_or_artifact": {"cdl": {"NodeIndex": 1}}}, move_item),
]


class _ChangingWorld(gated._Harness):
    """`_call` with a change applied to the fake project first."""

    def call_after(self, change, tool, action, extra):
        real_world = gated._world

        def changed(tmp):
            root, pm, proj = real_world(tmp)
            proj.GetMediaPool.return_value.GetSelectedClips.return_value = [_clip(proj)]
            for item in _items(proj):
                item.GetCurrentVersion.return_value = {"versionName": "Version 1", "versionType": 0}
            if change:
                change(proj, tmp)
            return root, pm, proj

        with mock.patch.object(gated, "_world", changed):
            return self._call(tool, action, extra)

    def _edits(self, root):
        """Writes apart from the archive copy the tool wrapper makes before any confirmed edit."""
        archive = ("AddSubFolder", "SetCurrentFolder", "DuplicateTimeline", "SetCurrentTimeline")
        return [name for name in self._writes(root) if not name.endswith(archive)]

    def preview(self, tool, action, extra):
        out, _root = self.call_after(None, tool, action, extra)
        self.assertEqual(out.get("status"), "confirmation_required", out)
        return out


class WhatWasConfirmedIsWhatGetsChangedTest(_ChangingWorld):
    def test_a_moved_target_is_refused_and_nothing_is_written(self):
        for tool, action, extra, change in CHANGES:
            with self.subTest(tool=tool, action=action, change=change.__name__):
                with open(os.path.join(self.tmp, "g.drx"), "w", encoding="utf-8") as fh:
                    fh.write("<x/>")
                token = self.preview(tool, action, extra)["confirm_token"]
                out, root = self.call_after(change, tool, action, {**extra, "confirm_token": token})
                self.assertEqual(self._code(out), "CONFIRM_TOKEN_STATE_CHANGED", out)
                self.assertTrue(out["error"]["state"]["changes"], "the refusal must say what changed")
                self.assertEqual(self._edits(root), [])

    def test_a_playhead_move_or_a_rename_does_not_refuse(self):
        def unrelated(proj, tmp):
            tl = proj.GetCurrentTimeline.return_value
            tl.GetCurrentTimecode.return_value = "01:00:09:09"
            for thing in (*_items(proj), _clip(proj), _sub(proj)):
                thing.GetName.return_value = "renamed"

        real = s._CONFIRM_TOKEN_STORE.consume
        for tool, action, extra, _change in CHANGES:
            with self.subTest(tool=tool, action=action):
                token = self.preview(tool, action, extra)["confirm_token"]
                verdicts = []

                def consume(**kwargs):
                    verdicts.append(real(**kwargs))
                    return verdicts[-1]

                with mock.patch.object(s._CONFIRM_TOKEN_STORE, "consume", side_effect=consume):
                    try:
                        self.call_after(unrelated, tool, action, {**extra, "confirm_token": token})
                    except Exception:
                        pass  # past the gate, the fake world is too thin for some executors
                self.assertEqual(verdicts, [None])

    def test_the_refusal_names_the_move(self):
        token = self.preview("timeline_item_color", "bulk_match_to_hero", {})["confirm_token"]
        out, _ = self.call_after(move_item, "timeline_item_color", "bulk_match_to_hero", {"confirm_token": token})
        self.assertIn("start was 0, is now 5", out["error"]["message"])

    def test_a_target_without_an_id_gets_no_token(self):
        def no_id(proj, tmp):
            _items(proj)[1].GetUniqueId.return_value = None

        s._CONFIRM_TOKENS.clear()
        for tool, action in (("timeline_item_color", "safe_apply_drx"), ("graph", "reset_all_grades")):
            with self.subTest(action=action):
                out, root = self.call_after(no_id, tool, action, {"source": "item", **POSITION})
                self.assertEqual(self._code(out), "TARGET_ID_UNREADABLE", out)
                self.assertNotIn("confirm_token", out)
                self.assertEqual(self._writes(root), [])
        self.assertEqual(s._CONFIRM_TOKENS, {})

    def test_the_preview_lists_what_the_token_covers(self):
        out = self.preview("timeline_item_color", "safe_apply_drx", {})
        listed = out["bound_targets"]
        self.assertEqual([t["id"] for t in listed["targets"]], ["item-1"])
        self.assertEqual(listed["files"][0]["path"], os.path.join(self.tmp, "g.drx"))
        self.assertEqual(len(listed["files"][0]["sha256"]), 64)


class UnreadableIdentityIsNotAnIdentityTest(unittest.TestCase):
    """A Resolve getter answers None without raising; str(None) is not an id."""

    def _object(self, uid, name="TL"):
        obj = mock.MagicMock()
        obj.GetUniqueId.return_value = uid
        obj.GetName.return_value = name
        return obj

    def test_two_unreadable_timelines_are_not_the_same(self):
        self.assertIsNone(s._timeline_ref(self._object(None)))
        self.assertFalse(s._same_timeline(self._object(None), self._object(None)))
        self.assertTrue(s._same_timeline(self._object("a"), self._object("a")))
        self.assertEqual(s._timeline_ref(self._object("a")), {"name": "TL", "id": "a"})

    def test_project_without_an_id_is_unknown(self):
        root = mock.MagicMock()
        project = root.GetProjectManager.return_value.GetCurrentProject.return_value
        project.GetUniqueId.return_value = None
        with mock.patch.object(s, "resolve", root):
            self.assertIsNone(s._confirm_target_project()["id"])
            with mock.patch.object(s, "_confirm_token_required", return_value=True):
                out = s._issue_confirm_token(action="a", params={}, preview={})
            self.assertEqual(out["error"]["code"], "TARGET_ID_UNREADABLE")
            project.GetUniqueId.return_value = "p"
            project.GetName.return_value = "Show"
            self.assertEqual(s._confirm_target_project(), {"name": "Show", "id": "p"})

    def test_a_pin_to_a_timeline_without_an_id_is_refused(self):
        current, wanted = self._object(None, "Current"), self._object(None, "Wanted")
        proj = mock.MagicMock()
        proj.GetTimelineCount.return_value = 2
        proj.GetTimelineByIndex.side_effect = [current, wanted, current, wanted]
        proj.GetCurrentTimeline.return_value = current
        with mock.patch.object(s, "_check", return_value=(mock.MagicMock(), proj, None)):
            out = s.timeline("get_start_frame", {"timeline_name": "Wanted"})
        self.assertEqual(out["error"]["code"], "TIMELINE_PIN_FAILED", out)
        current.GetStartFrame.assert_not_called()


class UnreadableListIsNotAnEmptyListTest(unittest.TestCase):
    def test_a_track_whose_items_cannot_be_read_gets_no_token(self):
        tl = mock.MagicMock()
        tl.GetUniqueId.return_value = "tl-1"
        tl.GetItemListInTrack.side_effect = RuntimeError("busy")
        with mock.patch.object(s, "_confirm_token_required", return_value=True), \
                mock.patch.object(s, "_confirm_target_project", return_value=None), \
                mock.patch.object(s, "_check", return_value=(None, mock.MagicMock(), None)), \
                mock.patch.object(s, "_current_timeline_of", return_value=tl), \
                mock.patch.object(s, "_get_tl", return_value=(None, tl, None)):
            out = s.timeline("delete_track", {"track_type": "video", "index": 1})
        self.assertEqual(out["error"]["code"], "TARGET_ID_UNREADABLE", out)
        tl.DeleteTrack.assert_not_called()

    def test_a_bin_whose_contents_cannot_be_read_gets_no_token(self):
        store = confirm_tokens.ConfirmTokenStore(err=confirm_tokens.plain_error)

        def issue(clips):
            bin_ = mock.Mock()
            bin_.GetUniqueId.return_value = "bin"
            bin_.GetName.return_value = "Day 1"
            bin_.GetSubFolderList.return_value = []
            bin_.GetClipList.side_effect = clips
            return store.issue(action="a", params={}, preview={},
                               bound_state=confirm_targets.frozen([confirm_targets.folder(bin_)]))

        nameless = mock.Mock()
        nameless.GetUniqueId.return_value = None
        for clips in (RuntimeError("busy"), [[nameless]]):
            self.assertEqual(issue(clips)["code"], "TARGET_ID_UNREADABLE")
        self.assertIn("confirm_token", issue([[]]))  # control: an empty bin


class SidecarTargetTest(unittest.TestCase):
    def test_a_sidecar_rewrite_of_an_unidentifiable_item_gets_no_token(self):
        store = confirm_tokens.ConfirmTokenStore(err=confirm_tokens.plain_error)
        item = mock.Mock()
        for uid, key, value in ((None, "code", "TARGET_ID_UNREADABLE"), ("i1", "status", "confirmation_required")):
            item.GetUniqueId.return_value = uid
            out = store.issue(action="a", params={}, preview={}, bound_state=confirm_tokens.sidecar_target(item))
            self.assertEqual(out[key], value)


class FrozenListTest(unittest.TestCase):
    def setUp(self):
        self.store = confirm_tokens.ConfirmTokenStore(err=confirm_tokens.plain_error)

    def _row(self, uid, start=0, name="n"):
        return {"role": "target", "kind": "timeline_item", "id": uid, "name": name, "start": start}

    def _run(self, before, after):
        token = self.store.issue(action="a", params={}, preview={}, bound_state=before)["confirm_token"]
        return self.store.consume(action="a", params={"confirm_token": token}, bound_state=after)

    def test_order_and_names_are_not_part_of_the_identity(self):
        before = confirm_targets.frozen([self._row("1"), self._row("2")])
        after = confirm_targets.frozen([self._row("2", name="new"), self._row("1")])
        self.assertIsNone(self._run(before, after))

    def test_each_kind_of_change_is_described(self):
        before = confirm_targets.frozen([self._row("1")], mode=1)
        for after, words in (
            (confirm_targets.frozen([self._row("2")], mode=1), "was not in the preview"),
            (confirm_targets.frozen([], mode=1), "no longer selected"),
            (confirm_targets.frozen([self._row("1", start=4)], mode=1), "start was 0, is now 4"),
            (confirm_targets.frozen([self._row("1")], mode=2), "mode changed"),
            (confirm_targets.frozen([self._row(None)], mode=1), "no id that can be read"),
        ):
            with self.subTest(words=words):
                out = self._run(before, after)
                self.assertEqual(out["code"], "CONFIRM_TOKEN_STATE_CHANGED")
                self.assertIn(words, out["error"])

    def test_a_record_written_to_disk_still_describes_the_change(self):
        """The command line hands the record to its next command as JSON."""
        import json
        before = confirm_targets.frozen([self._row("1")])
        token = self.store.issue(action="a", params={}, preview={}, bound_state=before)["confirm_token"]
        self.store.tokens[token] = json.loads(json.dumps(self.store.tokens[token]))
        self.assertIsNone(self.store.consume(action="a", params={"confirm_token": token}, bound_state=before))

    def test_only_a_regular_file_is_hashed(self):
        self.assertIsNone(confirm_targets.file(os.path.dirname(os.path.abspath(__file__)))["sha256"])
        self.assertEqual(len(confirm_targets.file(os.path.abspath(__file__))["sha256"]), 64)


class EveryTokenIsBoundToItsTargetsGuard(unittest.TestCase):
    """A new gated action must bind its token to what it resolved."""

    #: Creates a new timeline from a plan that is loaded by id and checked against its fingerprint.
    UNBOUND = {"edit_engine.execute_selects"}
    #: Functions whose key is a variable, and why they need no list.
    UNBOUND_FUNCTIONS = {
        "_apply_clip_data",  # rows are keyed by clip in the params
        "_quick_export_upload_gate",  # uploads the current timeline, which every render token is bound to
    }

    def _offenders(self, tree):
        out = []
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            if fn.name in self.UNBOUND_FUNCTIONS:
                continue
            for call in [n for n in ast.walk(fn) if isinstance(n, ast.Call)]:
                if getattr(call.func, "id", getattr(call.func, "attr", "")) not in ("_issue_confirm_token", "_consume_confirm_token"):
                    continue
                words = {k.arg: k.value for k in call.keywords}
                action = getattr(words.get("action"), "value", None)
                if "bound_state" not in words and action not in self.UNBOUND:
                    out.append(f"{fn.name}:{call.lineno} {ast.unparse(call.func)} {action or ''}")
        return sorted(set(out))

    def test_every_gated_action_binds_its_token(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        offenders = []
        for name in ("server.py", "utils/edit_executor.py", "utils/edit_swap.py"):
            with open(os.path.join(repo, "src", name), encoding="utf-8") as fh:
                offenders += self._offenders(ast.parse(fh.read()))
        self.assertEqual(offenders, [],
                         "pass bound_state=_frozen_targets(...) to both the issue and the consume call")

    def test_the_guard_sees_an_unbound_token(self):
        tree = ast.parse("def new_action(p):\n    return _consume_confirm_token(action='x.y', params=p)\n")
        self.assertEqual(len(self._offenders(tree)), 1)


if __name__ == "__main__":
    unittest.main()
