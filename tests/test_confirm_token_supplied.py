"""A confirm_token key that is present must validate.

Every gated action previews when no token is passed. Once a caller passes the key
— under either spelling — the value has to be a live token for that action, params,
project, timeline and client. An empty string, null, false, 0 or whitespace is not
"no token": it is a bad token, and the action is refused with nothing changed.

The fake Resolve below records every method called on it, so "nothing changed"
is checked directly: a refused call may read (Get*/Is*/Has*) but call nothing else.
"""

import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

import src.server as s
from src.utils import analysis_runs, confirm_tokens, destructive_hook

_READ_PREFIXES = ("Get", "Is", "Has")

FALSY_TOKENS = ("", None, False, 0, "   ")


def _world(tmp: str):
    """A recording MagicMock Resolve with one project, one clip, one folder, one timeline."""
    media = os.path.join(tmp, "m.mov")
    root = mock.MagicMock(name="resolve")
    pm = root.GetProjectManager.return_value
    proj = pm.GetCurrentProject.return_value
    proj.GetName.return_value = "Show A"
    proj.GetUniqueId.return_value = "proj-a"
    mp = proj.GetMediaPool.return_value
    rootf = mp.GetRootFolder.return_value
    rootf.GetUniqueId.return_value = "root"
    rootf.GetName.return_value = "Master"
    clip = mock.MagicMock(name="clip")
    clip.GetUniqueId.return_value = "clip-1"
    clip.GetName.return_value = "clip"
    clip.GetClipProperty.return_value = {"File Path": media}
    sub = mock.MagicMock(name="subfolder")
    sub.GetUniqueId.return_value = "folder-1"
    sub.GetName.return_value = "Sub"
    sub.GetClipList.return_value = []
    sub.GetSubFolderList.return_value = []
    rootf.GetClipList.return_value = [clip]
    rootf.GetSubFolderList.return_value = [sub]
    mp.GetCurrentFolder.return_value = rootf
    tl = proj.GetCurrentTimeline.return_value
    tl.GetUniqueId.return_value = "tl-1"
    tl.GetName.return_value = "TL"
    tl.GetTrackCount.side_effect = lambda kind="video": 1 if kind == "video" else 0
    tl.GetIsTrackLocked.return_value = False
    tl.GetStartFrame.return_value = 0
    tl.GetEndFrame.return_value = 100
    item = mock.MagicMock(name="item")
    item.GetUniqueId.return_value = "item-1"
    item.GetName.return_value = "item"
    item.GetStart.return_value = 0
    item.GetEnd.return_value = 10
    item.GetDuration.return_value = 10
    item.GetSourceStartFrame.return_value = 0
    item.GetSourceEndFrame.return_value = 10
    item.GetTrackTypeAndIndex.return_value = ["video", 1]
    item.GetMediaPoolItem.return_value = clip
    item.GetLinkedItems.return_value = []
    item.GetFusionCompCount.return_value = 0
    item.GetTakesCount.return_value = 0
    hero = mock.MagicMock(name="hero")
    hero.GetUniqueId.return_value = "hero-1"
    hero.GetName.return_value = "hero"
    hero.GetMediaPoolItem.return_value.GetUniqueId.return_value = "hero-media"
    tl.GetItemListInTrack.return_value = [hero, item]
    proj.GetTimelineCount.return_value = 1
    proj.GetTimelineByIndex.return_value = tl
    return root, pm, proj


def _base_params(tmp: str):
    return {
        "dry_run": False,
        "ripple": True,
        "clip_ids": ["clip-1"],
        "clip_id": "clip-1",
        "folder_ids": ["folder-1"],
        "timeline_ids": ["tl-1"],
        "timeline_item_id": "item-1",
        "target_ids": ["item-1"],
        "hero_id": "hero-1",
        "path": os.path.join(tmp, "g.drx"),
        "track_type": "video",
        "track_index": 1,
        "index": 1,
        "timeline_name": "TL",
        "speech_generation_settings": {"TextInput": "hi"},
        "new_path": os.path.join(tmp, "m.mov"),
        "folder_path": tmp,
        "slip_frames": 1,
        "acknowledge_trap": True,
    }


_PLAN = {
    "plan_id": "p1", "timeline_name": "TL", "kind": None,
    "keep_ranges": [{"track_type": "video", "start": 0, "end": 5}],
    "alternates": [{"resolve_clip_id": "clip-1", "source_frame_range": [0, 5]}],
    "item": {"timeline_start_frame": 0, "timeline_end_frame": 10, "track_index": 1},
}


def _plan_of(kind, tmp):
    """A plan made on the fake world's own timeline, so it still fits it."""
    tl = _world(tmp)[2].GetCurrentTimeline()
    bound = s._edit_inventory_mod.binding(tl, s._edit_inventory_mod.read_state(tl))
    return mock.patch.object(s._edit_engine_mod, "load_plan", return_value={**_PLAN, **bound, "kind": kind})


#: (tool, action) -> (param overrides, list of patch factories taking tmp)
CASES = {
    ("timeline", "delete_track"): ({}, []),
    ("timeline", "delete_clips"): ({"clip_ids": ["item-1"]}, []),
    ("timeline", "apply_cuts"): (
        {"cuts": [{"action": "ripple_delete", "span": {"start": 0, "end": 5}, "kind": "filler"}]}, []),
    ("timeline", "ripple_insert"): (
        {"clip_infos": [{"clip_id": "clip-1", "start_frame": 0, "end_frame": 5}],
         "record_frame": 0, "record_frame_mode": "relative"}, []),
    ("timeline", "replace_source_range"): ({}, []),
    ("media_pool", "delete_clips"): ({}, []),
    ("media_pool", "delete_folders"): ({}, []),
    ("media_pool", "delete_timelines"): ({}, []),
    ("media_pool", "rebuild_multicam"): ({}, [
        lambda tmp: mock.patch.object(s._multicam_recovery, "prepare", return_value=
                                      s._multicam_recovery.Plan({"clip_id": "clip-1"}, [], {})),
    ]),
    ("media_pool", "relink"): ({}, []),
    ("media_pool", "unlink"): ({}, []),
    ("media_pool", "safe_relink"): ({}, []),
    ("media_pool", "safe_unlink"): ({}, []),
    ("media_pool", "link_full_resolution_checked"): ({}, []),
    ("media_pool_item", "replace_clip"): ({}, []),
    ("media_pool_item", "replace_clip_preserve_sub_clip"): ({}, []),
    ("media_pool_item", "link_full_resolution_media"): ({}, []),
    ("media_pool_item", "remove_motion_blur"): ({}, []),
    ("media_pool_item_markers", "replace_clip_preserve_sub_clip"): ({}, []),
    ("media_pool_item_markers", "link_full_resolution_media"): ({}, []),
    ("folder", "remove_motion_blur"): ({"path": None, "folder_path": None, "folder_id": "folder-1"}, []),
    ("project_settings", "generate_speech"): ({}, []),
    ("timeline_versioning", "prune"): ({}, [
        lambda tmp: mock.patch.object(s._timeline_versioning, "plan_prune", return_value={
            "to_prune": [{"name": "TL__v1", "version": 1}], "kept": []}),
    ]),
    ("edit_engine", "execute_selects"): ({"plan_id": "p1"}, [lambda tmp: _plan_of("selects", tmp)]),
    ("edit_engine", "execute_tighten"): ({"plan_id": "p1"}, [lambda tmp: _plan_of("tighten", tmp)]),
    ("edit_engine", "execute_silence_ripple"): ({"plan_id": "p1"}, [lambda tmp: _plan_of("silence_ripple", tmp)]),
    ("edit_engine", "execute_swap"): ({"plan_id": "p1", "alternate_index": 0, "inherit_properties": False},
                                    [lambda tmp: _plan_of("swap", tmp)]),
    ("graph", "apply_grade_from_drx"): ({}, [
        lambda tmp: mock.patch.object(s, "_refuse_empty_track_grade", return_value=None)]),
    ("graph", "reset_all_grades"): ({}, []),
    ("timeline_item_color", "apply_trace_plan"): ({"plan": {"target": {}}}, [
        lambda tmp: mock.patch.object(s, "_load_trace_plan", return_value=({"target": {}}, None)),
        lambda tmp: mock.patch.object(s, "_resolve_trace_plan", return_value=[{
            "status": "apply", "reason": None, "ambiguous": False, "live": {"id": "item-1"},
            "target": {"name": "item", "start": 0}, "source": "src", "method": "exact",
            "confidence": 1.0, "drx_path": os.path.join(tmp, "g.drx")}]),
    ]),
    ("timeline_item_color", "bulk_match_to_hero"): ({"method": "copy_grade", "min_source_trust": None}, [
        lambda tmp: mock.patch.object(s, "_grade_evidence_base", return_value={
            "evidence_base": "evidence base: test", "source_trust": "high"}),
    ]),
    ("timeline_item_color", "safe_copy_grade"): ({}, []),
    ("timeline_item_color", "copy_grades"): ({}, []),
    ("timeline_item_color", "safe_apply_drx"): ({}, []),
    ("timeline_item", "update_sidecar"): ({}, []),
    ("timeline_item_color", "propose_grade"): ({
        "target_id": "item-1", "evidence_base": "evidence base: test",
        "frame_paths": ["/a.png", "/b.png"], "operation_class": "opaque",
        "cdl_delta_or_artifact": {"copy_source": "hero-1"}, "execute": True,
    }, []),
    ("resolve_control", "quit"): ({"discard_untitled": True}, [
        lambda tmp: mock.patch.object(s.project_switch, "leave_unsaved_default", return_value=s.project_switch.SwitchResult(
            True, name="Untitled Project", project=mock.Mock(**{"GetTimelineCount.return_value": 1}))),
        lambda tmp: mock.patch.object(s.app_control, "quit_resolve_app", return_value={"success": True}),
    ]),
}


class _Harness(unittest.TestCase):
    def setUp(self):
        s._CONFIRM_TOKENS.clear()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        with open(os.path.join(self.tmp, "g.drx"), "w", encoding="utf-8") as fh:
            fh.write("<x/>")
        with open(os.path.join(self.tmp, "m.mov"), "wb") as fh:
            fh.write(b"0")
        self.addCleanup(s._CONFIRM_TOKENS.clear)

    def _call(self, tool, action, extra=None, *, project_id="proj-a"):
        # The wrapper archives a timeline once per analysis run. A fresh run per
        # call keeps an earlier call's archive from hiding this call's.
        analysis_runs._reset_for_test()
        overrides, patch_factories = CASES[(tool, action)]
        params = {**_base_params(self.tmp), **overrides, **(extra or {})}
        params = {k: v for k, v in params.items() if v is not None or k in confirm_tokens.TOKEN_PARAM_KEYS}
        root, pm, proj = _world(self.tmp)
        proj.GetUniqueId.return_value = project_id
        patches = [
            mock.patch.object(s, "resolve", root),
            mock.patch.object(s, "get_resolve", return_value=root),
            mock.patch.object(s, "_check", return_value=(pm, proj, None)),
            mock.patch.object(s, "_confirm_token_required", return_value=True),
            mock.patch.object(destructive_hook, "is_strict_required", return_value=False),
            mock.patch.object(s, "_activate_resolve_window", return_value={}),
            *[factory(self.tmp) for factory in patch_factories],
        ]
        for p in patches:
            p.start()
        try:
            out = getattr(s, tool)(action, params)
        finally:
            for p in reversed(patches):
                p.stop()
        return out, root

    @staticmethod
    def _writes(root):
        names = []
        for call in root.mock_calls:
            name = call[0].rsplit(".", 1)[-1]
            if name and not name.startswith(_READ_PREFIXES) and not name.startswith("__"):
                names.append(call[0])
        return names

    def _code(self, out):
        err = out.get("error") if isinstance(out, dict) else None
        return err.get("code") if isinstance(err, dict) else None


class EveryGatedActionTest(_Harness):
    def test_cases_cover_every_gated_action(self):
        gated = set(s._TOKEN_GATED_DESTRUCTIVE_ACTIONS) | {("timeline", "delete_clips"), ("resolve_control", "quit")}
        self.assertEqual(set(CASES), gated)

    #: Token action keys that do not spell "<tool>.<action>".
    KEY_ALIASES = {
        "safe_copy_grade": ("timeline_item_color", "safe_copy_grade"),
        "safe_apply_drx": ("timeline_item_color", "safe_apply_drx"),
        "apply_trace_plan": ("timeline_item_color", "apply_trace_plan"),
        "timeline.delete_clips_ripple": ("timeline", "delete_clips"),
    }

    def test_every_token_action_key_in_the_server_is_a_case(self):
        """A new gated handler must join the wrapper's gated set and this test."""
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo, "src", "server.py"), encoding="utf-8") as fh:
            source = fh.read()
        keys = set(re.findall(r'_consume_confirm_token\(\s*action="([^"]+)"', source))
        keys |= set(re.findall(r'_media_identity_gate\(\s*"([^"]+)"', source))
        self.assertGreater(len(keys), 20)
        for key in keys:
            pair = self.KEY_ALIASES.get(key) or tuple(key.split(".", 1))
            with self.subTest(key=key):
                self.assertIn(pair, CASES)

    def test_absent_token_previews_without_writing(self):
        for tool, action in CASES:
            with self.subTest(tool=tool, action=action):
                out, root = self._call(tool, action)
                self.assertEqual(out.get("status"), "confirmation_required", out)
                self.assertEqual(self._writes(root), [])

    def test_present_but_empty_token_is_refused_without_writing(self):
        for tool, action in CASES:
            for key in confirm_tokens.TOKEN_PARAM_KEYS:
                for value in FALSY_TOKENS:
                    with self.subTest(tool=tool, action=action, key=key, value=value):
                        out, root = self._call(tool, action, {key: value})
                        self.assertEqual(self._code(out), "CONFIRM_TOKEN_INVALID", out)
                        self.assertNotEqual(out.get("status"), "confirmation_required")
                        self.assertEqual(self._writes(root), [])

    def test_stale_token_is_refused_without_writing(self):
        for tool, action in CASES:
            with self.subTest(tool=tool, action=action):
                token = self._call(tool, action)[0]["confirm_token"]
                s._CONFIRM_TOKENS[token]["expires_at"] = 0
                out, root = self._call(tool, action, {"confirm_token": token})
                self.assertEqual(self._code(out), "CONFIRM_TOKEN_INVALID", out)
                self.assertEqual(self._writes(root), [])

    def test_token_from_another_project_is_refused_without_writing(self):
        for tool, action in CASES:
            with self.subTest(tool=tool, action=action):
                token = self._call(tool, action)[0]["confirm_token"]
                out, root = self._call(tool, action, {"confirm_token": token}, project_id="proj-b")
                self.assertEqual(self._code(out), "PROJECT_CHANGED", out)
                self.assertEqual(self._writes(root), [])

    def test_valid_token_passes_the_gate_once(self):
        """Control: a real token gets past the gate, and only the first time."""
        store = s._CONFIRM_TOKEN_STORE
        real_consume = store.consume
        verdicts = []

        def recording_consume(**kwargs):
            verdicts.append(real_consume(**kwargs))
            return verdicts[-1]

        for tool, action in CASES:
            with self.subTest(tool=tool, action=action):
                token = self._call(tool, action)[0]["confirm_token"]
                verdicts.clear()
                with mock.patch.object(store, "consume", side_effect=recording_consume):
                    try:
                        self._call(tool, action, {"confirm_token": token})
                    except Exception:
                        pass  # past the gate, the fake world is too thin for some executors
                self.assertEqual(verdicts, [None])
                second, root = self._call(tool, action, {"confirm_token": token})
                self.assertEqual(self._code(second), "CONFIRM_TOKEN_INVALID", second)
                self.assertEqual(self._writes(root), [])


class StoreTokenValueTest(unittest.TestCase):
    def setUp(self):
        self.store = confirm_tokens.ConfirmTokenStore(err=confirm_tokens.plain_error)
        # A live token exists, so a lookup bug cannot hide behind an empty store.
        self.store.issue(action="a", params={"k": 1}, preview={})

    def test_present_falsy_or_non_string_values_are_refused(self):
        for key in confirm_tokens.TOKEN_PARAM_KEYS:
            for value in (*FALSY_TOKENS, [], {}, 1, True, ["x"]):
                with self.subTest(key=key, value=value):
                    out = self.store.consume(action="a", params={"k": 1, key: value})
                    self.assertIsNotNone(out)
                    self.assertEqual(out["code"], "CONFIRM_TOKEN_INVALID")

    def test_disagreeing_spellings_are_refused(self):
        token = self.store.issue(action="a", params={"k": 1}, preview={})["confirm_token"]
        out = self.store.consume(action="a", params={"k": 1, "confirm_token": token, "confirmToken": ""})
        self.assertEqual(out["code"], "CONFIRM_TOKEN_INVALID")

    def test_no_token_reaching_consume_is_refused(self):
        """A handler that forgets to preview must not fall through to the mutation."""
        out = self.store.consume(action="a", params={"k": 1})
        self.assertEqual(out["code"], "CONFIRM_TOKEN_INVALID")

    def test_gate_switched_off_still_proceeds(self):
        store = confirm_tokens.ConfirmTokenStore(err=confirm_tokens.plain_error, required=lambda: False)
        self.assertIsNone(store.consume(action="a", params={"confirm_token": ""}))

    def test_token_supplied_is_key_presence(self):
        self.assertFalse(confirm_tokens.token_supplied({}))
        self.assertFalse(confirm_tokens.token_supplied(None))
        for key in confirm_tokens.TOKEN_PARAM_KEYS:
            for value in (*FALSY_TOKENS, "abc"):
                self.assertTrue(confirm_tokens.token_supplied({key: value}))


class UnreadableIdentityTest(unittest.TestCase):
    def setUp(self):
        self.store = confirm_tokens.ConfirmTokenStore(err=confirm_tokens.plain_error)

    def _issue(self, **binding):
        return self.store.issue(action="a", params={}, preview={}, **binding)["confirm_token"]

    def test_unreadable_project_refuses_a_project_bound_token(self):
        token = self._issue(target_project={"name": "Show A", "id": "proj-a"})
        out = self.store.consume(action="a", params={"confirm_token": token}, target_project=None)
        self.assertEqual(out["code"], "PROJECT_CHANGED")

    def test_unreadable_timeline_refuses_a_timeline_bound_token(self):
        token = self._issue(target_timeline={"name": "TL", "id": "tl-1"})
        out = self.store.consume(action="a", params={"confirm_token": token}, target_timeline=None)
        self.assertEqual(out["code"], "TIMELINE_CHANGED")

    def test_unknown_client_refuses_a_client_bound_token(self):
        with mock.patch.object(confirm_tokens.client_session, "current_client",
                               return_value={"id": "c1", "name": "alice"}):
            token = self._issue()
        with mock.patch.object(confirm_tokens.client_session, "current_client_id", return_value=None):
            out = self.store.consume(action="a", params={"confirm_token": token})
        self.assertEqual(out["code"], "CONFIRM_TOKEN_OTHER_CLIENT")
        # Not spent: the client that was shown the preview can still use it.
        with mock.patch.object(confirm_tokens.client_session, "current_client_id", return_value="c1"):
            self.assertIsNone(self.store.consume(action="a", params={"confirm_token": token}))

    def test_nothing_bound_still_redeems(self):
        """Control: offline or panel tokens carry no identity and keep working."""
        token = self._issue()
        self.assertIsNone(self.store.consume(action="a", params={"confirm_token": token}))

    def test_same_identity_redeems(self):
        token = self._issue(target_project={"name": "A", "id": "p"}, target_timeline={"name": "T", "id": "t"})
        self.assertIsNone(self.store.consume(
            action="a", params={"confirm_token": token},
            target_project={"name": "A", "id": "p"}, target_timeline={"name": "T", "id": "t"}))


class RedeemableNeverStricterThanConsumeTest(unittest.TestCase):
    """The wrapper skips its archive when `redeemable` says False, so False must be certain."""

    def setUp(self):
        self.store = confirm_tokens.ConfirmTokenStore(err=confirm_tokens.plain_error)
        self.project = {"name": "A", "id": "p"}

    def test_unusable_unknown_and_foreign_project_tokens_are_not_redeemable(self):
        token = self.store.issue(action="a", params={}, preview={}, target_project=self.project)["confirm_token"]
        for params in ({"confirm_token": ""}, {"confirmToken": None}, {"confirm_token": "nope"}):
            self.assertFalse(self.store.redeemable(params, target_project=self.project))
        self.assertFalse(self.store.redeemable({"confirm_token": token}, target_project={"name": "B", "id": "q"}))

    def test_what_consume_may_accept_stays_redeemable(self):
        token = self.store.issue(action="a", params={}, preview={}, target_project=self.project,
                                 target_timeline={"name": "T", "id": "t"})["confirm_token"]
        # The project may be readable again by the time consume looks.
        self.assertTrue(self.store.redeemable({"confirm_token": token}, target_project=None))
        # The timeline is the handler's to judge; the wrapper cannot see the same one.
        self.assertTrue(self.store.redeemable({"confirm_token": token}, target_project=self.project))
        self.assertIn(token, self.store.tokens, "redeemable must not spend the token")

    def test_ungated_action_with_a_junk_token_still_archives(self):
        """Only gated actions refuse a bad token, so only they may skip the archive."""
        with mock.patch.object(s, "_confirm_token_required", return_value=True):
            self.assertFalse(s._action_will_gate_pending_confirm(
                "timeline", "delete_clips", {"ripple": False, "confirm_token": ""}))
            self.assertTrue(s._action_will_gate_pending_confirm(
                "timeline", "delete_clips", {"ripple": True, "confirm_token": ""}))


class NoHandRolledTokenTestGuard(unittest.TestCase):
    """Whether a token was passed is decided by confirm_tokens.token_supplied, nowhere else.

    A handler that tests the key itself — `"confirm_token" in p`, or worse
    `p.get("confirm_token")`, which reads "" and null as "no token" — is how the
    gate came to wave empty tokens through.
    """

    PATTERN = re.compile(
        r"""["']confirm_?[tT]oken["']\s+(?:not\s+)?in\b"""
        r"""|\.get\(\s*["']confirm_?[tT]oken["']"""
        r"""|\[\s*["']confirm_?[tT]oken["']\s*\]"""
    )

    #: (path, stripped line) pairs that are not a gate deciding whether to mutate.
    ALLOWED = {
        # Reads a tool's response, not a caller's params.
        ("src/cli.py", 'result.get("confirm_token")'),
        ("src/cli.py", 'if isinstance(result, dict) and result.get("confirm_token"):'),
        ("src/cli.py", 'token = result["confirm_token"]'),
        ("src/utils/color_grade_live_probe.py", 'token = result.get("confirm_token")'),
        ("src/utils/extension_authoring_live_probe.py", 'token = first.get("confirm_token")'),
        # Hands the caller's value on as it is; the compound handler decides.
        ("src/granular/compound.py", 'params["confirm_token"] = confirm_token'),
        # media_analysis deepen: a cost estimate confirmed by an equality check
        # against a token derived from the shots; a blank value just re-previews.
        ("src/server.py", 'confirm_token=p.get("confirm_token") or p.get("confirmToken"),'),
    }

    def test_no_new_hand_rolled_token_checks(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        offenders = []
        for base, _dirs, files in os.walk(os.path.join(repo, "src")):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(base, name)
                rel = os.path.relpath(path, repo).replace(os.sep, "/")
                if rel == "src/utils/confirm_tokens.py":
                    continue
                with open(path, encoding="utf-8") as fh:
                    for lineno, line in enumerate(fh, 1):
                        if self.PATTERN.search(line) and (rel, line.strip()) not in self.ALLOWED:
                            offenders.append(f"{rel}:{lineno}: {line.strip()}")
        self.assertEqual(offenders, [], "use confirm_tokens.token_supplied(params) instead")

    def test_guard_sees_the_old_shape(self):
        for line in ('if "confirm_token" not in p and "confirmToken" not in p:',
                     'if not p.get("confirm_token"):',
                     "token = params['confirmToken']"):
            self.assertTrue(self.PATTERN.search(line), line)


class GranularCopyGradesEmptyTokenTest(unittest.TestCase):
    def test_empty_token_is_refused(self):
        from src.granular import common

        common.CONFIRM_TOKENS.tokens.clear()
        out = common.CONFIRM_TOKENS.consume(action="ti_copy_grades", params={"confirm_token": ""})
        self.assertEqual(out["code"], "CONFIRM_TOKEN_INVALID")


if __name__ == "__main__":
    unittest.main()
