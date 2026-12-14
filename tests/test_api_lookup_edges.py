"""Version, stub and parameter lookups at the edges where they used to guess.

Each answer here steers what a caller does next, so a wrong one is worse than a
refusal: a core method reported as missing, a flag read as its opposite, or a
lookup that dies with a traceback.
"""

import ast
import os
import tempfile
import unittest
from unittest import mock

import src.server as server
from src.utils import typed_api_search
from src.utils.action_registry import tables_in_source
from src.utils.api_truth import API_TRUTH
from src.utils.contracts import validate
from src.utils.resolve_versions import (
    UNAVAILABLE,
    UNKNOWN,
    annotate_facts,
    availability,
    gate_for,
    measurement_relevance,
    parse_version,
)


class GateMatchingTest(unittest.TestCase):
    def test_part_of_a_name_is_not_a_match(self):
        for symbol in ("Get", "Project", "SetRenderSettings", "Project.SetRenderSettings",
                       "Timeline", "SetNam", "   ", "Project.SetNameX"):
            with self.subTest(symbol=symbol):
                self.assertIsNone(gate_for(symbol))
                self.assertEqual(availability(symbol, "19.1.3.7")["status"], UNKNOWN)

    def test_control_exact_bare_and_option_names_still_match(self):
        self.assertEqual(gate_for("Resolve.GetFairlightPresets")["introduced_in"], "20.2.2")
        self.assertEqual(gate_for("getfairlightpresets")["symbol"], "Resolve.GetFairlightPresets")
        self.assertEqual(gate_for("UseFullExtents")["symbol"], "Project.SetRenderSettings UseFullExtents")
        # A ledger symbol carries a note after the name.
        self.assertEqual(gate_for("Timeline.GetSelectedClips (empty list)")["introduced_in"], "21.0.4")


class VersionParsingTest(unittest.TestCase):
    def test_a_float_keeps_its_minor_version(self):
        self.assertEqual(parse_version(21.1), (21, 1))
        self.assertEqual(parse_version(21.0), (21, 0))

    def test_numbers_that_are_not_versions_are_unknown(self):
        for value in (float("nan"), float("inf"), -1.0, [float("nan")]):
            self.assertIsNone(parse_version(value), value)

    def test_a_list_of_whole_floats_is_read_like_a_list_of_ints(self):
        self.assertEqual(parse_version([19.0, 1.0, 3.0, 7.0, ""]), (19, 1, 3, 7))

    def test_control_the_usual_shapes(self):
        self.assertEqual(parse_version([19, 1, 3, 7, ""]), (19, 1, 3, 7))
        self.assertEqual(parse_version("DaVinci Resolve Studio 21.0.4.5"), (21, 0, 4, 5))


class SeveralMeasurementsTest(unittest.TestCase):
    BUILDS = ["Studio 21.1.2.10 (Windows)", "free 21.0.3.7 (macOS)"]

    def test_any_matching_build_is_the_same_build(self):
        for live in ("21.1.2.10", "21.0.3.7"):
            self.assertEqual(measurement_relevance(self.BUILDS, live)["relevance"], "same_build")

    def test_the_nearest_older_build_is_named(self):
        result = measurement_relevance(self.BUILDS, "21.1.1.4")
        self.assertEqual(result["relevance"], "older_measurement")
        self.assertIn("21.0.3.7", result["note"])
        self.assertEqual(measurement_relevance(self.BUILDS, "19.1.3.7")["relevance"], "newer_measurement")

    def test_no_ledger_stamp_names_two_builds_in_one_string(self):
        import re
        for entry in API_TRUTH:
            stamps = entry.get("verified_on") or []
            for stamp in [stamps] if isinstance(stamps, str) else stamps:
                builds = re.findall(r"\d+\.\d+(?:\.\d+)+", stamp)
                self.assertLessEqual(len(builds), 1, f"{entry['symbol']}: list the builds separately")

    def test_a_minimum_version_on_the_fact_is_used(self):
        fact = {"symbol": "Nothing.Gated", "min_version": "21.1"}
        out = annotate_facts([fact], "19.1.3.7")[0]["version_context"]["availability"]
        self.assertEqual((out["status"], out["introduced_in"]), (UNAVAILABLE, "21.1"))


class ContractsTest(unittest.TestCase):
    def _check(self, value, **rule):
        return validate({"x": value}, {"x": rule})

    def test_a_flag_or_a_fraction_is_not_an_integer(self):
        for value in (True, 2.7, float("inf"), float("nan")):
            err, _ = self._check(value, type=int)
            self.assertIn("must be an integer", err or "", value)

    def test_a_number_that_is_not_a_number_does_not_pass_a_range(self):
        for value in (float("nan"), float("inf"), "nan", True):
            err, _ = self._check(value, type=float, min=0, max=10)
            self.assertIn("must be a number", err or "", value)

    def test_an_unreadable_flag_is_refused_not_false(self):
        for value in ("maybe", "ture", 7, []):
            err, _ = self._check(value, type=bool)
            self.assertIn("must be true or false", err or "", value)

    def test_paths(self):
        rule = dict(type=str, parent_dir_exists=True)
        self.assertIn("null", self._check("a\0b.png", **rule)[0] or "")
        with tempfile.TemporaryDirectory() as home:
            with mock.patch("os.path.expanduser", lambda path: path.replace("~", home)):
                err, clean = self._check("~/x.png", **rule)
            self.assertIsNone(err)
            self.assertEqual(clean["x"], f"{home}/x.png")

    def test_control_the_forms_callers_do_send(self):
        self.assertEqual(self._check("42", type=int)[1]["x"], 42)
        self.assertEqual(self._check(42.0, type=int)[1]["x"], 42)
        self.assertEqual(self._check("2.5", type=float)[1]["x"], 2.5)
        for value, want in (("yes", True), ("off", False), (True, True), (0, False), ("FALSE", False)):
            self.assertIs(self._check(value, type=bool)[1]["x"], want)


class StubLoadingTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.broken = os.path.join(self.folder.name, "DaVinciResolveScript.pyi")
        with open(self.broken, "w", encoding="utf-8") as handle:
            handle.write("class Resolve(:\n")

    def test_a_broken_installed_stub_is_a_stub_error(self):
        with mock.patch.object(typed_api_search, "installed_stub_path", return_value=self.broken):
            with self.assertRaises(typed_api_search.TypedApiError):
                typed_api_search.load(server.project_dir, "installed")

    def test_a_stub_that_is_not_text_is_a_stub_error(self):
        with open(self.broken, "wb") as handle:
            handle.write(b"\xff\xfe\x00bad")
        with mock.patch.object(typed_api_search, "installed_stub_path", return_value=self.broken):
            with self.assertRaises(typed_api_search.TypedApiError):
                typed_api_search.load(server.project_dir, "installed")

    def test_auto_falls_back_to_the_shipped_copy_and_says_so(self):
        with mock.patch.object(typed_api_search, "installed_stub_path", return_value=self.broken) as probe:
            inventory = typed_api_search.load(server.project_dir, "auto")
        self.assertEqual(inventory["stub_source"], "shipped")
        self.assertIn("could not be read", inventory["stub_warning"])
        self.assertEqual(probe.call_count, 1)
        with mock.patch.object(typed_api_search, "installed_stub_path", return_value=self.broken):
            self.assertIn("stub_warning", typed_api_search.summary(server.project_dir))

    def test_every_match_returned_is_not_truncated(self):
        out = typed_api_search.search(server.project_dir, "Subtitle", source="shipped")
        methods, options = len(out["methods"]), len(out["option_types"])
        self.assertTrue(methods and options)
        out = typed_api_search.search(server.project_dir, "Subtitle", source="shipped",
                                      limit=max(methods, options))
        self.assertEqual(out["total_matches"], len(out["methods"]) + len(out["option_types"]))
        self.assertFalse(out["truncated"])
        if max(methods, options) > 1:
            self.assertTrue(typed_api_search.search(
                server.project_dir, "Subtitle", source="shipped", limit=1)["truncated"])


class HiddenTableTest(unittest.TestCase):
    def test_a_table_written_any_other_way_is_an_error(self):
        table = 'ActionTable("demo", (Action("a", _a),))'
        for source in (f"T: object = {table}\n", f"T = registry.{table}\n",
                       f"if X:\n    T = {table}\n", f"def f():\n    return {table}\n",
                       f"T = wrap({table})\n"):
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    tables_in_source(ast.parse(source))

    def test_control_a_plain_table(self):
        found = tables_in_source(ast.parse('T = ActionTable("demo", (Action("a", _a),))\n'))
        self.assertEqual(found["demo"]["actions"], ["a"])


class LedgerSizeTest(unittest.TestCase):
    """The whole ledger is several hundred kilobytes; one broad call must not send it."""

    def test_a_broad_call_returns_some_facts_and_names_the_rest(self):
        out = server.resolve_control("api_truth", {})
        self.assertEqual(out["count"], len(API_TRUTH))
        self.assertTrue(out["truncated"])
        self.assertLessEqual(len(out["facts"]), 10)
        named = [fact["symbol"] for fact in out["facts"]] + out["more_symbols"]
        self.assertEqual(sorted(named), sorted(entry["symbol"] for entry in API_TRUTH))

    def test_limit_is_the_callers(self):
        self.assertEqual(len(server.resolve_control("api_truth", {"limit": 3})["facts"]), 3)
        out = server.resolve_control("api_truth", {"limit": 10000})
        self.assertEqual(len(out["facts"]), len(API_TRUTH))
        self.assertNotIn("more_symbols", out)
        self.assertIn("error", server.resolve_control("api_truth", {"limit": "many"}))

    def test_control_a_narrow_query_is_whole(self):
        out = server.resolve_control("api_truth", {"query": "ValidateDCTL"})
        self.assertFalse(out["truncated"])
        self.assertEqual(out["count"], len(out["facts"]))


if __name__ == "__main__":
    unittest.main()
