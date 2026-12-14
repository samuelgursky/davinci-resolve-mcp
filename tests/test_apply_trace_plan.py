"""Contract tests for timeline_item_color.apply_trace_plan — the live half of
the advanced server's color_trace (identity-matched ColorTrace replacement)."""
import json
import os
import tempfile
import unittest

import src.server as compound


class _GraphStub:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    def ApplyGradeFromDRX(self, path, mode):
        self.calls.append((path, mode))
        return self.ok


class _ItemStub:
    def __init__(self, uid, name, start, duration, ok=True):
        self._uid, self._name, self._start, self._dur = uid, name, start, duration
        self.graph = _GraphStub(ok)
        self.versions = []

    def GetUniqueId(self):
        return self._uid

    def GetName(self):
        return self._name

    def GetStart(self):
        return self._start

    def GetDuration(self):
        return self._dur

    def GetEnd(self):
        return self._start + self._dur

    def GetNodeGraph(self):
        return self.graph

    def AddVersion(self, name, vtype):
        self.versions.append((name, vtype))
        return True


class _TimelineStub:
    def __init__(self, name, tracks):
        self._name = name
        self._tracks = tracks  # {1: [items]}

    def GetName(self):
        return self._name

    def GetTrackCount(self, track_type):
        return len(self._tracks) if track_type == "video" else 0

    def GetItemListInTrack(self, track_type, idx):
        return self._tracks.get(idx, []) if track_type == "video" else []


def _match(index, name, start, duration, drx, source="SRC", method="media-overlap", confidence=0.95,
           status="ready", ambiguous=False):
    return {
        "index": index,
        "target": {"name": name, "start": start, "duration": duration},
        "source": {"name": source} if source else None,
        "method": method, "confidence": confidence, "ambiguous": ambiguous,
        "gradeApply": {"status": status, "drxPath": drx} if source else None,
    }


class _ResolveStub:
    def __init__(self, page="edit", can_switch=True):
        self.page = page
        self.can_switch = can_switch
        self.opened = []

    def GetCurrentPage(self):
        return self.page

    def OpenPage(self, page):
        self.opened.append(page)
        if not self.can_switch:
            return False
        self.page = page
        return True


class ApplyTracePlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="trace-test-")
        self.drx_a = os.path.join(self.tmp, "trace-0000.drx")
        self.drx_b = os.path.join(self.tmp, "trace-0001.drx")
        for pth in (self.drx_a, self.drx_b):
            with open(pth, "w", encoding="utf-8") as fh:
                fh.write("<Gallery::GyStill/>")
        self.a = _ItemStub("a", "SHOT_A", 86400, 48)
        self.b = _ItemStub("b", "SHOT_B", 86448, 24)
        self.b2 = _ItemStub("b2", "SHOT_B", 86448, 60)  # stacked on V2, different duration
        self.tl = _TimelineStub("REEL_01 v08", {1: [self.a, self.b], 2: [self.b2]})
        for name in ("_get_tl", "_confirm_token_required", "get_resolve"):
            self.addCleanup(setattr, compound, name, getattr(compound, name))  # setUp may run twice in a test
        compound._get_tl = lambda: (object(), self.tl, None)
        compound._confirm_token_required = lambda: True
        self.resolve = _ResolveStub(page="edit")
        compound.get_resolve = lambda: self.resolve

    def _plan(self, matches, timeline="REEL_01 v08"):
        plan = {"kind": "color_trace.plan", "target": {"timeline": timeline}, "source": {"timeline": "REEL_01 v07"},
                "matches": matches}
        path = os.path.join(self.tmp, "plan.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(plan, fh)
        return path

    def test_missing_plan(self):
        out = compound._apply_trace_plan({})
        self.assertEqual(out["error"]["code"], "MISSING_PLAN")

    def test_timeline_mismatch_refuses(self):
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)], timeline="OTHER")
        out = compound._apply_trace_plan({"plan_path": path, "dry_run": True})
        self.assertEqual(out["error"]["code"], "TIMELINE_MISMATCH")
        out = compound._apply_trace_plan({"plan_path": path, "dry_run": True, "allow_timeline_mismatch": True})
        self.assertTrue(out["success"])

    def test_dry_run_resolves_every_entry_with_a_reason(self):
        path = self._plan([
            _match(0, "SHOT_A", 86400, 48, self.drx_a),                              # apply
            _match(1, "SHOT_B", 86448, 24, self.drx_b),                              # stacked: duration disambiguates
            _match(2, "SHOT_C", 90000, 10, self.drx_a),                              # not on timeline
            _match(3, "SHOT_A", 86400, 48, self.drx_a, method="normalized-name", confidence=0.6),  # below gate
            _match(4, "SHOT_A", 86400, 48, os.path.join(self.tmp, "nope.drx")),      # drx missing
            _match(5, "SHOT_A", 86400, 48, self.drx_a, status="no-source-grade"),
            _match(6, "SHOT_X", 1, 1, None, source=None),                            # unmatched
        ])
        out = compound._apply_trace_plan({"plan_path": path, "dry_run": True})
        self.assertTrue(out["success"])
        self.assertTrue(out["dry_run"])
        self.assertTrue(os.path.isfile(out["report_path"]))
        self.assertEqual(os.path.dirname(out["report_path"]), self.tmp)
        self.assertFalse(out["resolution"]["truncated"])
        statuses = [(r["status"], r["reason"]) for r in out["resolution"]["rows"]]
        self.assertEqual(statuses, [
            ("apply", None), ("apply", None),
            ("skip", "live_item_not_found"), ("skip", "below_min_confidence"),
            ("skip", "drx_missing"), ("skip", "no-source-grade"), ("skip", "unmatched"),
        ])
        self.assertEqual(out["resolution"]["rows"][1]["live"]["id"], "b")
        self.assertEqual(out["summary"]["would_apply"], 2)
        # attention = non-bulk skips; unmatched / no-source-grade are bulk noise
        self.assertEqual(sorted(r["reason"] for r in out["attention"]["rows"]),
                         ["below_min_confidence", "drx_missing", "live_item_not_found"])
        self.assertEqual(out["summary"]["skipped_by_reason"]["live_item_not_found"], 1)
        self.assertEqual(self.a.graph.calls, [])  # nothing mutated

    def test_ambiguous_live_item_is_skipped_not_guessed(self):
        self.tl = _TimelineStub("REEL_01 v08", {1: [self.b], 2: [_ItemStub("b3", "SHOT_B", 86448, 24)]})
        compound._get_tl = lambda: (object(), self.tl, None)
        path = self._plan([_match(0, "SHOT_B", 86448, 24, self.drx_b)])
        out = compound._apply_trace_plan({"plan_path": path, "dry_run": True})
        row = out["resolution"]["rows"][0]
        self.assertEqual(row["reason"], "ambiguous_live_item")
        self.assertEqual(len(row["live_candidates"]), 2)

    def test_drx_outside_temp_refused_unless_opted_out(self):
        outside = os.path.join(os.path.expanduser("~"), "not-temp-trace.drx")
        path = self._plan([_match(0, "SHOT_A", 86400, 48, outside)])
        # file need not exist for the temp check to be the reason only if it exists; create-less path → drx_missing
        out = compound._apply_trace_plan({"plan_path": path, "dry_run": True})
        self.assertEqual(out["resolution"]["rows"][0]["reason"], "drx_missing")

    def test_token_then_apply_with_version(self):
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a), _match(1, "SHOT_B", 86448, 24, self.drx_b)])
        params = {"plan_path": path, "version_name": "traced v07", "grade_mode": 0}
        first = compound._apply_trace_plan(dict(params))
        self.assertEqual(first["status"], "confirmation_required")
        self.assertEqual(first["preview"]["will_apply"], 2)
        self.assertEqual(self.a.graph.calls, [])
        second = compound._apply_trace_plan({**params, "confirm_token": first["confirm_token"]})
        self.assertTrue(second["success"], second)
        self.assertEqual(second["applied"]["count"], 2)
        self.assertEqual(len(second["applied"]["rows"]), 2)
        self.assertTrue(os.path.isfile(second["report_path"]))
        with open(second["report_path"], encoding="utf-8") as fh:
            report = json.load(fh)
        self.assertEqual(len(report["applied"]), 2)
        self.assertEqual(self.a.graph.calls, [(self.drx_a, 0)])
        self.assertEqual(self.b.graph.calls, [(self.drx_b, 0)])
        self.assertEqual(self.b2.graph.calls, [])
        self.assertEqual(self.a.versions, [("traced v07", 0)])
        self.assertEqual(second["summary"]["applied"], 2)
        # Grade calls return False off the color page (19.1.3.7): the batch runs
        # on the color page and the user's page comes back afterwards.
        self.assertEqual(self.resolve.opened, ["color", "edit"])
        self.assertEqual(second["page"], {"before": "edit", "switched": True, "restored": True})

    def test_refused_add_version_leaves_the_grade_untouched(self):
        # The caller named a version to protect the current grade. If Resolve
        # refuses to create it, applying the DRX would replace that grade.
        self.a.AddVersion = lambda name, vtype: False
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a), _match(1, "SHOT_B", 86448, 24, self.drx_b)])
        out = compound._apply_trace_plan({"plan_path": path, "version_name": "traced v07"})
        self.assertEqual(self.a.graph.calls, [], "DRX applied over the grade the caller asked to keep")
        self.assertEqual(self.b.graph.calls, [(self.drx_b, 0)])
        self.assertFalse(out["success"])
        self.assertEqual(out["failed"][0]["target"]["name"], "SHOT_A")
        self.assertIn("version_not_created", out["failed"][0]["error"])

    def test_wrong_active_version_after_add_leaves_the_grade_untouched(self):
        self.a.GetCurrentVersion = lambda: {"versionName": "Version 1", "versionType": 0}
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        out = compound._apply_trace_plan({"plan_path": path, "version_name": "traced v07"})
        self.assertEqual(self.a.graph.calls, [])
        self.assertEqual(out["failed"][0]["reason"], "version_not_active")
        self.assertIn("DRX not applied", out["failed"][0]["error"])
        self.assertEqual(out["failed"][0]["active_version"], "Version 1")

    def test_matching_active_version_applies(self):
        self.a.GetCurrentVersion = lambda: {"versionName": "traced v07", "versionType": 0}
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        out = compound._apply_trace_plan({"plan_path": path, "version_name": "traced v07"})
        self.assertTrue(out["success"], out)
        self.assertEqual(self.a.graph.calls, [(self.drx_a, 0)])

    def test_without_version_name_add_version_is_not_consulted(self):
        self.a.AddVersion = lambda name, vtype: False
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        out = compound._apply_trace_plan({"plan_path": path})
        self.assertTrue(out["success"], out)
        self.assertEqual(self.a.graph.calls, [(self.drx_a, 0)])

    def test_rerun_with_existing_active_version_applies(self):
        # A retry after a partial batch: the version exists and is active, so
        # AddVersion refuses the duplicate name but the apply belongs there.
        self.a.AddVersion = lambda name, vtype: False
        self.a.GetCurrentVersion = lambda: {"versionName": "traced v07", "versionType": 0}
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        out = compound._apply_trace_plan({"plan_path": path, "version_name": "traced v07"})
        self.assertTrue(out["success"], out)
        self.assertEqual(self.a.graph.calls, [(self.drx_a, 0)])
        self.assertTrue(out["applied"]["rows"][0]["version_reused"])

    def test_numeric_version_name_matches_its_string_readback(self):
        self.a.GetCurrentVersion = lambda: {"versionName": "7", "versionType": 0}
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        out = compound._apply_trace_plan({"plan_path": path, "version_name": 7})
        self.assertTrue(out["success"], out)

    def test_version_failures_carry_a_reason_and_counts_and_restore_the_page(self):
        self.a.AddVersion = lambda name, vtype: False
        self.b.AddVersion = lambda name, vtype: False
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a), _match(1, "SHOT_B", 86448, 24, self.drx_b)])
        out = compound._apply_trace_plan({"plan_path": path, "version_name": "traced v07"})
        self.assertEqual([r["reason"] for r in out["failed"]], ["version_not_created"] * 2)
        self.assertEqual(out["summary"]["applied"], 0)
        self.assertEqual(out["summary"]["failed"], 2)
        self.assertEqual(out["page"], {"before": "edit", "switched": True, "restored": True})
        self.assertFalse(out["failed"][0]["version_verified"])

    def test_already_on_color_page_does_not_switch(self):
        self.resolve.page = "color"
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        out = compound._apply_trace_plan({"plan_path": path})
        self.assertTrue(out["success"])
        self.assertEqual(self.resolve.opened, [])
        self.assertEqual(out["page"], {"before": "color", "switched": False, "restored": None})

    def test_page_switch_failure_refuses_before_touching_clips(self):
        self.resolve.can_switch = False
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        out = compound._apply_trace_plan({"plan_path": path})
        self.assertEqual(out["error"]["code"], "PAGE_SWITCH_FAILED")
        self.assertEqual(self.a.graph.calls, [])
        self.assertEqual(self.a.versions, [])

    def test_partial_failure_is_reported_not_hidden(self):
        self.b.graph.ok = False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a), _match(1, "SHOT_B", 86448, 24, self.drx_b)])
        compound._confirm_token_required = lambda: False
        out = compound._apply_trace_plan({"plan_path": path})
        self.assertFalse(out["success"])
        self.assertEqual(out["applied"]["count"], 1)
        self.assertEqual(out["failed"][0]["target"]["name"], "SHOT_B")
        self.assertIn("returned False", out["failed"][0]["error"])

    def test_nothing_to_apply_needs_no_token(self):
        path = self._plan([_match(0, "SHOT_C", 90000, 10, self.drx_a)])
        out = compound._apply_trace_plan({"plan_path": path})
        self.assertTrue(out["success"])
        self.assertEqual(out["applied"], [])
        self.assertIn("nothing to apply", out["note"])

    def test_max_rows_truncates_lists_but_never_failed(self):
        path = self._plan([_match(i, "SHOT_C", 90000 + i, 10, self.drx_a) for i in range(5)])
        out = compound._apply_trace_plan({"plan_path": path, "dry_run": True, "max_rows": 2})
        self.assertEqual(out["resolution"]["count"], 5)
        self.assertTrue(out["resolution"]["truncated"])
        self.assertEqual(len(out["resolution"]["rows"]), 2)
        with open(out["report_path"], encoding="utf-8") as fh:
            self.assertEqual(len(json.load(fh)["resolution"]), 5)
        full = compound._apply_trace_plan({"plan_path": path, "dry_run": True, "max_rows": 2, "verbose": True})
        self.assertFalse(full["resolution"]["truncated"])
        self.assertEqual(len(full["resolution"]["rows"]), 5)

    def test_dispatch_does_not_need_an_item(self):
        # Empty timeline: _get_item would fail; apply_trace_plan is timeline-scoped.
        compound._get_tl = lambda: (object(), _TimelineStub("REEL_01 v08", {}), None)
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        out = compound.timeline_item_color("apply_trace_plan", {"plan_path": path, "dry_run": True})
        self.assertTrue(out.get("success"), out)
        self.assertEqual(out["resolution"]["rows"][0]["reason"], "live_item_not_found")

    # ── which clip a plan entry may land on ────────────────────────────────
    def _reasons(self, matches, **params):
        out = compound._apply_trace_plan({"plan_path": self._plan(matches), "dry_run": True, **params})
        return [r["reason"] for r in out["resolution"]["rows"]]

    def test_a_single_candidate_with_another_duration_is_skipped(self):
        self.assertEqual(self._reasons([_match(0, "SHOT_A", 86400, 30, self.drx_a)]), ["live_duration_differs"])
        self.assertEqual(self._reasons([_match(0, "SHOT_A", 86400, None, self.drx_a)]), ["target_duration_unknown"])
        self.assertEqual(self._reasons([_match(0, "SHOT_A", 86400, 48.0, self.drx_a)]), [None])  # control

    def test_a_tie_in_the_plan_is_never_applied(self):
        self.assertEqual(self._reasons([_match(0, "SHOT_A", 86400, 48, self.drx_a, ambiguous=True)]),
                         ["ambiguous_match"])

    def test_two_entries_for_one_live_clip_are_both_skipped(self):
        self.assertEqual(self._reasons([
            _match(0, "SHOT_A", 86400, 48, self.drx_a),
            _match(1, "SHOT_A", 86400, 48, self.drx_b),
            _match(2, "SHOT_B", 86448, 24, self.drx_b),
        ]), ["duplicate_live_target", "duplicate_live_target", None])

    def test_a_confidence_that_is_not_a_number_does_not_pass_the_gate(self):
        nan = float("nan")
        for bad in (nan, "0.99", True, None):
            with self.subTest(confidence=bad):
                self.assertEqual(self._reasons([_match(0, "SHOT_A", 86400, 48, self.drx_a, confidence=bad)]),
                                 ["below_min_confidence"])
        for bad in (nan, "nan", "high", -1, 2):
            with self.subTest(min_confidence=bad):
                out = compound._apply_trace_plan({
                    "plan_path": self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a, confidence=0.1)]),
                    "dry_run": True, "min_confidence": bad})
                self.assertEqual(out["error"]["code"], "INVALID_TRACE_LIMIT")

    # ── the confirmed plan is the one that runs ────────────────────────────
    def _confirm_after(self, change):
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a), _match(1, "SHOT_B", 86448, 24, self.drx_b)])
        token = compound._apply_trace_plan({"plan_path": path})["confirm_token"]
        change()
        return compound._apply_trace_plan({"plan_path": path, "confirm_token": token})

    def test_a_change_after_the_preview_refuses_the_batch(self):
        def rewrite_drx():
            with open(self.drx_a, "w", encoding="utf-8") as fh:
                fh.write("<Gallery::GyStill>other</Gallery::GyStill>")

        def swap_grades():
            self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_b), _match(1, "SHOT_B", 86448, 24, self.drx_a)])

        def drop_an_entry():
            self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])

        def move_the_clip():
            self.a._start += 10

        def replace_the_clip():
            self.a._uid = "someone-else"

        for change in (rewrite_drx, swap_grades, drop_an_entry, move_the_clip, replace_the_clip):
            with self.subTest(change=change.__name__):
                self.setUp()
                out = self._confirm_after(change)
                self.assertEqual(out["error"]["code"], "CONFIRM_TOKEN_STATE_CHANGED", out)
                self.assertTrue(out["error"]["state"]["changes"])
                self.assertEqual(self.a.graph.calls + self.b.graph.calls, [])

    def test_a_move_elsewhere_or_a_renamed_neighbour_still_runs(self):
        def unrelated():
            self.b2._name, self.b2._start = "RENAMED", 90000

        out = self._confirm_after(unrelated)
        self.assertTrue(out["success"], out)
        self.assertEqual(out["summary"]["applied"], 2)

    # ── a grade that lands in another graph ────────────────────────────────
    def test_a_grade_that_lands_in_the_group_graph_stops_the_batch(self):
        from tests.test_drx_apply_readback import _Graph, _Group

        clip_graph, pre = _Graph([("", "")]), _Graph([("Show LUT", "show.cube")])
        clip_graph.on_apply = lambda: setattr(pre, "nodes", [("", "")])
        self.a.graph = clip_graph
        self.a.GetColorGroup = lambda: _Group("G", pre, _Graph([]))
        compound._confirm_token_required = lambda: False
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a), _match(1, "SHOT_B", 86448, 24, self.drx_b)])
        out = compound._apply_trace_plan({"plan_path": path})
        self.assertFalse(out["success"])
        self.assertEqual([r["reason"] for r in out["failed"]], ["applied_to_other_graph", "not_attempted"])
        self.assertEqual(out["failed"][0]["changed_graphs"], ["color_group_pre"])
        self.assertEqual(self.b.graph.calls, [], "the rest of the batch must not run")
        self.assertTrue(out["stopped_after_wrong_graph"])
        self.assertEqual(out["page"]["restored"], True)

    def test_a_grade_that_lands_in_the_clip_graph_is_reported_verified(self):
        from tests.test_drx_apply_readback import _Graph, _Group

        clip_graph = _Graph([("", "")])
        clip_graph.on_apply = lambda: setattr(clip_graph, "nodes", [("a", ""), ("b", "")])
        self.a.graph = clip_graph
        self.a.GetColorGroup = lambda: _Group("G", _Graph([]), _Graph([]))
        compound._confirm_token_required = lambda: False
        out = compound._apply_trace_plan({"plan_path": self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])})
        self.assertTrue(out["success"], out)
        self.assertTrue(out["applied"]["rows"][0]["verified"])
        self.assertEqual(out["applied"]["rows"][0]["changed_graphs"], ["item"])

    # GHSA-c3m4-m58c-4pc7: report_path was opened for writing with no check,
    # on a dry run and before any confirm token.
    def _outside_temp_dir(self):
        outside = tempfile.mkdtemp(prefix="trace-outside-", dir=os.path.dirname(os.path.abspath(__file__)))
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        return outside

    def test_report_path_outside_temp_is_refused_before_anything_is_written(self):
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        victim = os.path.join(self._outside_temp_dir(), "overwritten.json")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("keep me")
        for extra in ({"dry_run": True}, {}, {"dry_run": True, "require_temp_path": False}):
            with self.subTest(extra=extra):
                out = compound._apply_trace_plan({"plan_path": path, "report_path": victim, **extra})
                self.assertEqual(out["error"]["code"], "REPORT_PATH_NOT_ALLOWED", out)
        with open(victim, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "keep me")

    def test_report_path_must_be_json_and_not_a_symlink(self):
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        out = compound._apply_trace_plan({"plan_path": path, "dry_run": True,
                                          "report_path": os.path.join(self.tmp, "report.sh")})
        self.assertEqual(out["error"]["code"], "REPORT_PATH_NOT_ALLOWED")
        if os.name != "nt":
            victim = os.path.join(self._outside_temp_dir(), "victim.json")
            link = os.path.join(self.tmp, "link-report.json")
            os.symlink(victim, link)
            out = compound._apply_trace_plan({"plan_path": path, "dry_run": True, "report_path": link})
            self.assertEqual(out["error"]["code"], "REPORT_PATH_NOT_ALLOWED")
            self.assertFalse(os.path.exists(victim))

    def test_trace_report_helper_itself_never_writes_outside_temp(self):
        victim = os.path.join(self._outside_temp_dir(), "overwritten.json")
        written = compound._trace_report({"report_path": victim, "dry_run": True}, {"source": "t"},
                                         "dry-run", {"summary": {}})
        self.assertIsNone(written)
        self.assertFalse(os.path.exists(victim))

    def test_temp_report_path_is_honoured(self):
        path = self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)])
        target = os.path.join(self.tmp, "custom-report.json")
        out = compound._apply_trace_plan({"plan_path": path, "dry_run": True, "report_path": target})
        self.assertTrue(out["success"], out)
        self.assertEqual(out["report_path"], target)
        self.assertTrue(os.path.isfile(target))

    def test_plan_outside_temp_is_refused_unless_opted_out_and_report_falls_back_to_temp(self):
        outside = self._outside_temp_dir()
        plan_path = os.path.join(outside, "plan.json")
        with open(self._plan([_match(0, "SHOT_A", 86400, 48, self.drx_a)]), encoding="utf-8") as src, \
                open(plan_path, "w", encoding="utf-8") as dst:
            dst.write(src.read())
        out = compound._apply_trace_plan({"plan_path": plan_path, "dry_run": True})
        self.assertEqual(out["error"]["code"], "PLAN_PATH_NOT_TEMP")
        out = compound._apply_trace_plan({"plan_path": plan_path, "dry_run": True, "require_temp_path": False})
        self.assertTrue(out["success"], out)
        self.assertFalse(os.path.exists(os.path.join(outside, "dry-run-report.json")))
        self.assertTrue(compound._temp_path_resolved_ok(out["report_path"]), out["report_path"])

    def test_shared_temp_guard_resolves_symlinks(self):
        """_render_temp_path_ok backs every require_temp_path guard (timeline
        export, LUT, DRX, project export, renders). It compared abspaths, so a
        link inside /tmp pointing elsewhere passed."""
        self.assertTrue(compound._render_temp_path_ok(os.path.join(self.tmp, "x.json")))
        self.assertTrue(compound._render_temp_path_ok(os.path.join(tempfile.gettempdir(), "new", "x.drx")))
        self.assertFalse(compound._render_temp_path_ok(os.path.abspath(__file__)))
        self.assertFalse(compound._render_temp_path_ok(""))
        if os.name != "nt":
            outside = self._outside_temp_dir()
            link = os.path.join(self.tmp, "escape")
            os.symlink(outside, link)
            self.assertFalse(compound._render_temp_path_ok(os.path.join(link, "x.drx")))
            self.assertFalse(compound._grade_temp_path_ok(os.path.join(link, "x.drx")))

    def test_shared_temp_guard_survives_a_root_on_another_drive(self):
        """v5.6.0 broke Windows: "/tmp" resolves onto the current drive, and
        commonpath raises ValueError for two drives. One try around all roots
        let that error refuse the temp dir itself. Simulated here by making
        every root except the system temp dir raise."""
        from unittest import mock

        temp_root = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
        real_commonpath = os.path.commonpath

        def commonpath(paths):
            if paths[1] != temp_root:
                raise ValueError("Paths don't have the same drive")
            return real_commonpath(paths)

        with mock.patch.object(compound.os.path, "commonpath", side_effect=commonpath):
            self.assertTrue(compound._render_temp_path_ok(tempfile.gettempdir()))
            self.assertTrue(compound._render_temp_path_ok(os.path.join(self.tmp, "x.json")))
            self.assertFalse(compound._render_temp_path_ok(os.path.abspath(__file__)))


if __name__ == "__main__":
    unittest.main()
