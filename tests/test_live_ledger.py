"""The live-run ledger: what it will run, what it refuses to, and what it records.

Everything here is offline. The scripts it would run against a real Resolve are
replaced by stand-ins, and the question "is Resolve running" is answered by the
test. What is under test is the runner's judgement and its record keeping.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import live_ledger as ledger  # noqa: E402


class ManifestTest(unittest.TestCase):

    def test_every_live_script_is_classified_and_nothing_else_is(self):
        # A script missing from the manifest is treated as unreviewed, which is
        # safe, but it also means nobody was asked to look at it.
        manifest = ledger.load_manifest()
        on_disk = ledger.live_scripts_on_disk(PROJECT_ROOT / "tests")
        self.assertEqual(sorted(manifest), on_disk)

    def test_every_entry_says_why(self):
        for name, entry in ledger.load_manifest().items():
            with self.subTest(script=name):
                self.assertIn(entry["touches"], ledger.TOUCHES)
                self.assertGreater(len(entry.get("why", "")), 15)

    def test_what_runs_by_default_is_only_what_was_read_and_found_contained(self):
        manifest = ledger.load_manifest()
        rows = ledger.plan(manifest, sorted(manifest), "19.1.3.7", None)
        running = {row["script"]: row["touches"] for row in rows if row["run"]}
        self.assertTrue(running)
        self.assertLessEqual(set(running.values()), set(ledger.DEFAULT_TOUCHES))
        # The scripts that install into Resolve's plugin or LUT folders are the
        # ones that must never ride along with a default run.
        for name in ("fuse_smoke", "lut_file_controls", "extension_authoring_validation", "path_probe"):
            self.assertNotIn(name, running)

    def test_a_bad_classification_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps({"scripts": {"x": {"touches": "probably-fine"}}}), encoding="utf-8")
            with self.assertRaises(SystemExit):
                ledger.load_manifest(path)


class PlanTest(unittest.TestCase):

    MANIFEST = {
        "reads": {"touches": "nothing"},
        "own": {"touches": "own-project"},
        "kept": {"touches": "own-project-kept"},
        "outside": {"touches": "outside-project"},
        "person": {"touches": "interactive"},
        "newer": {"touches": "own-project", "min_resolve": "21.1"},
    }

    def _plan(self, version="19.1.3.7", only=None, on_disk=None):
        rows = ledger.plan(self.MANIFEST, on_disk or sorted(self.MANIFEST), version, only)
        return {row["script"]: row for row in rows}

    def test_default_run(self):
        rows = self._plan()
        self.assertEqual(sorted(name for name, row in rows.items() if row["run"]), ["own", "reads"])
        self.assertIn("--only", rows["outside"]["reason"])
        self.assertIn("needs Resolve 21.1", rows["newer"]["reason"])

    def test_naming_a_script_is_how_the_others_get_run(self):
        rows = self._plan(only=["outside", "kept"])
        self.assertEqual(sorted(name for name, row in rows.items() if row["run"]), ["kept", "outside"])
        self.assertEqual(rows["reads"]["reason"], "not selected")

    def test_an_interactive_script_is_never_run_even_when_named(self):
        self.assertFalse(self._plan(only=["person"])["person"]["run"])

    def test_a_script_for_a_newer_resolve_is_not_run_on_an_older_one_even_when_named(self):
        self.assertFalse(self._plan(only=["newer"])["newer"]["run"])
        self.assertTrue(self._plan(version="21.1.2.10", only=["newer"])["newer"]["run"])

    def test_a_script_nobody_classified_is_unreviewed(self):
        rows = self._plan(on_disk=sorted(self.MANIFEST) + ["brand_new"])
        self.assertEqual(rows["brand_new"]["touches"], "unreviewed")
        self.assertFalse(rows["brand_new"]["run"])

    def test_a_name_that_is_not_a_live_script_is_an_error(self):
        with self.assertRaises(SystemExit):
            self._plan(only=["no_such_script"])

    def test_version_comparison(self):
        self.assertTrue(ledger.meets(None, "19.1.3.7"))
        self.assertTrue(ledger.meets("21.0", "21.0.4.5"))
        self.assertTrue(ledger.meets("21.0.4", "21.0.4.5"))
        self.assertFalse(ledger.meets("21.0.4", "21.0.3"))
        self.assertFalse(ledger.meets("21.1", "19.1.3.7"))
        self.assertFalse(ledger.meets("21.1", None), "an unknown build must not pass a minimum")


class RunAndRecordTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.tests_dir = self.tmp / "tests"
        self.tests_dir.mkdir()

    def _script(self, name, body):
        (self.tests_dir / f"live_{name}.py").write_text(body, encoding="utf-8")

    def test_outcomes(self):
        self._script("ok", "print('SECRET /Users/someone/project')\n")
        self._script("bad", "import sys\nprint('no')\nsys.exit(3)\n")
        self._script("slow", "import time\ntime.sleep(30)\n")
        ok = ledger.run_script("ok", self.tests_dir, self.tmp / "logs", 60)
        self.assertEqual((ok["outcome"], ok["exit_code"]), ("passed", 0))
        bad = ledger.run_script("bad", self.tests_dir, self.tmp / "logs", 60)
        self.assertEqual((bad["outcome"], bad["exit_code"]), ("failed", 3))
        slow = ledger.run_script("slow", self.tests_dir, self.tmp / "logs", 1)
        self.assertEqual((slow["outcome"], slow["exit_code"]), ("timeout", None))
        # Output goes to the log file, and nowhere near the record.
        self.assertIn("SECRET", (self.tmp / "logs" / "ok.log").read_text(encoding="utf-8"))
        self.assertNotIn("SECRET", json.dumps(ok))

    def test_the_ledger_is_appended_to_and_read_back(self):
        path = self.tmp / "evidence" / "live-runs.jsonl"
        base = {"commit": "abc", "resolve": {"product": "R", "version": "19.1.3.7"}, "at": "t1"}
        ledger.append([{**base, "script": "a", "outcome": "failed"}], path)
        ledger.append([{**base, "script": "a", "outcome": "passed", "at": "t2"},
                       {**base, "script": "b", "outcome": "timeout"}], path)
        records = ledger.read_ledger(path)
        self.assertEqual(len(records), 3)
        latest = ledger.latest_per_script(records)
        self.assertEqual(latest["a"]["outcome"], "passed")
        self.assertEqual(latest["a"]["at"], "t2")
        self.assertEqual(latest["b"]["outcome"], "timeout")
        self.assertEqual(ledger.read_ledger(self.tmp / "missing.jsonl"), [])

    def _run(self, argv, info):
        self._script("reads", "pass\n")
        self._script("own", "import sys\nsys.exit(1)\n")
        self._script("outside", "raise SystemExit('must not run')\n")
        manifest = {"reads": {"touches": "nothing"}, "own": {"touches": "own-project"},
                    "outside": {"touches": "outside-project"}}
        path = self.tmp / "evidence" / "live-runs.jsonl"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ledger, "load_manifest", return_value=manifest), \
                mock.patch.object(ledger, "live_scripts_on_disk", return_value=sorted(manifest)), \
                mock.patch.object(ledger, "resolve_info", return_value=info) as asked, \
                mock.patch.object(ledger, "repository_state",
                                  return_value={"commit": "abc123", "version": "9.9.9", "dirty": "no"}), \
                mock.patch.object(ledger, "LEDGER", path), \
                mock.patch.object(ledger, "LOG_ROOT", self.tmp / "logs"), \
                mock.patch.object(ledger, "REPO", self.tmp), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ledger.main(argv)
        return code, ledger.read_ledger(path), out.getvalue(), err.getvalue(), asked

    INFO = {"product": "DaVinci Resolve Studio", "version": "19.1.3.7", "transport": "direct"}

    def test_a_run_records_each_script_and_fails_if_any_did(self):
        code, records, out, _, _ = self._run(["run"], self.INFO)
        self.assertEqual(code, 1)
        self.assertEqual([(r["script"], r["outcome"]) for r in records], [("own", "failed"), ("reads", "passed")])
        record = records[0]
        self.assertEqual(record["commit"], "abc123")
        self.assertEqual(record["version"], "9.9.9")
        self.assertEqual(record["resolve"], {"product": "DaVinci Resolve Studio", "version": "19.1.3.7"})
        self.assertEqual(record["transport"], "direct")
        self.assertEqual(sorted(record), ["at", "commit", "exit_code", "os", "outcome", "python", "resolve",
                                          "script", "seconds", "touches", "transport", "uncommitted_changes",
                                          "version"])
        self.assertIn("1 passed, 1 did not", out)

    def test_a_redirected_run_leaves_the_real_ledger_alone(self):
        # The first version of the runner bound the ledger path as a default
        # argument, so this very test wrote its stand-in rows into the tracked
        # evidence file.
        real = PROJECT_ROOT / "docs" / "reference" / "evidence" / "live-runs.jsonl"
        before = real.read_bytes() if real.is_file() else None
        self._run(["run"], self.INFO)
        self.assertEqual(real.read_bytes() if real.is_file() else None, before)

    def test_without_resolve_nothing_runs_and_nothing_is_recorded(self):
        code, records, _, err, asked = self._run(["run"], None)
        self.assertEqual(code, 2)
        self.assertEqual(records, [])
        self.assertIn("not running", err)
        asked.assert_called_once_with(False)

    def test_launch_is_only_asked_for_when_the_flag_is_given(self):
        _, _, _, _, asked = self._run(["run", "--launch"], self.INFO)
        asked.assert_called_once_with(True)

    def test_a_dry_run_asks_nothing_runs_nothing_and_records_nothing(self):
        code, records, out, _, asked = self._run(["run", "--dry-run"], self.INFO)
        self.assertEqual(code, 0)
        self.assertEqual(records, [])
        asked.assert_not_called()
        self.assertIn("2 would run", out)
        self.assertFalse((self.tmp / "logs").exists())

    def test_a_script_outside_the_defaults_runs_only_when_named(self):
        code, records, _, _, _ = self._run(["run", "--only", "outside"], self.INFO)
        self.assertEqual([(r["script"], r["outcome"]) for r in records], [("outside", "failed")])
        self.assertEqual(code, 1)

    def test_a_script_that_says_skip_is_not_counted_as_a_pass(self):
        self._script("nothing_to_see", "print('SKIP: the open project has no timeline')\n")
        result = ledger.run_script("nothing_to_see", self.tests_dir, self.tmp / "logs", 60)
        self.assertEqual((result["outcome"], result["exit_code"]), ("skipped", 0))
        record = {"script": "nothing_to_see", "at": "t", "resolve": {"product": "R", "version": "1"}, **result}
        self.assertEqual(ledger.latest_per_script([record]), {}, "a skip is not a result")

    def test_a_script_is_given_its_own_place_for_the_servers_bookkeeping(self):
        names = ("DAVINCI_RESOLVE_MCP_ANALYSIS_ROOT", "RESOLVE_MCP_AUDIT_LOG_FILE",
                 "RESOLVE_MCP_OPERATION_LOG_FILE", "RESOLVE_MCP_TRACE_FILE",
                 "RESOLVE_MCP_TRACE_REPORT_DIR", "RESOLVE_MCP_LOG_FILE")
        self._script("env", "import os\n" + "".join(f"print(os.environ[{name!r}])\n" for name in names))
        logs = self.tmp / "logs"
        with mock.patch.dict(os.environ, {name: "/the/operators/own" for name in names}):
            ledger.run_script("env", self.tests_dir, logs, 60)
        seen = (logs / "env.log").read_text(encoding="utf-8").split()
        self.assertEqual(len(seen), len(names))
        for path in seen:
            self.assertTrue(Path(path).is_relative_to(logs), path)

    def test_the_names_the_runner_redirects_are_the_ones_the_server_reads(self):
        # A renamed variable would silently send a live run's records back to
        # the operator's real folders.
        sources = "".join(path.read_text(encoding="utf-8")
                          for path in (PROJECT_ROOT / "src").rglob("*.py"))
        for name in ledger.contained_state(self.tmp):
            self.assertIn(f'"{name}"', sources, f"{name} is not read anywhere under src/")

    def test_each_record_is_written_as_its_script_finishes(self):
        seen = []
        real_run = ledger.run_script

        def watching(name, *args, **kwargs):
            seen.append(len(ledger.read_ledger(self.tmp / "evidence" / "live-runs.jsonl")))
            return real_run(name, *args, **kwargs)

        with mock.patch.object(ledger, "run_script", side_effect=watching):
            self._run(["run"], self.INFO)
        self.assertEqual(seen, [0, 1])

    def test_a_timeout_stops_the_batch(self):
        def timing_out(name, *args, **kwargs):
            return {"outcome": "timeout", "exit_code": None, "seconds": 1.0}

        with mock.patch.object(ledger, "run_script", side_effect=timing_out):
            code, records, _, err, _ = self._run(["run"], self.INFO)
        self.assertEqual(code, 1)
        self.assertEqual([r["script"] for r in records], ["own"], "the script after the timeout must not run")
        self.assertIn("STOPPED", err)
        self.assertIn("1 script(s) not run", err)

    def test_a_dry_run_never_launches_whatever_else_is_passed(self):
        _, records, _, _, asked = self._run(["run", "--dry-run", "--launch"], self.INFO)
        asked.assert_not_called()
        self.assertEqual(records, [])

    def test_an_empty_only_is_refused_and_does_not_become_the_default_run(self):
        for value in ("", " , "):
            code, records, _, err, asked = self._run(["run", "--only", value], self.INFO)
            self.assertEqual(code, 2)
            self.assertEqual(records, [])
            asked.assert_not_called()
            self.assertIn("--only", err)


class ReadingTheLedgerTest(unittest.TestCase):

    def _record(self, script, at, outcome, version="19.1.3.7"):
        return {"script": script, "at": at, "outcome": outcome, "commit": "c",
                "resolve": {"product": "DaVinci Resolve Studio", "version": version}}

    def test_latest_is_by_time_and_not_by_line(self):
        # Lines from two branches, merged, are not in time order.
        records = [self._record("a", "2026-12-06T02:00:00Z", "passed"),
                   self._record("a", "2026-12-06T01:00:00Z", "failed")]
        self.assertEqual(ledger.latest_per_script(records)["a"]["outcome"], "passed")

    def test_a_result_on_one_build_does_not_hide_another(self):
        records = [self._record("a", "t1", "failed", "19.1.3.7"), self._record("a", "t2", "passed", "21.0.4.5"),
                   self._record("a", "t3", "skipped", "21.0.4.5")]
        latest = ledger.latest_per_script_and_build(records)
        self.assertEqual({build: record["outcome"] for (_, build), record in latest.items()},
                         {"DaVinci Resolve Studio 19.1.3.7": "failed", "DaVinci Resolve Studio 21.0.4.5": "passed"})

    def test_a_version_with_a_suffix_still_compares(self):
        self.assertEqual(ledger.parse_version("20.0b3"), (20, 0))
        self.assertEqual(ledger.parse_version("21.1.0 (Beta)"), (21, 1, 0))
        self.assertTrue(ledger.meets("20.0", "20.0b3"))
        self.assertFalse(ledger.meets("21.1", "20.0b3"))

    def test_a_missing_manifest_says_where_to_run_from(self):
        with self.assertRaises(SystemExit) as raised:
            ledger.load_manifest(Path(tempfile.gettempdir()) / "no-such-manifest.json")
        self.assertIn("checkout", str(raised.exception))


class RepositoryStateTest(unittest.TestCase):

    def _dirty(self, porcelain):
        calls = []

        def fake(command, **kwargs):
            calls.append(command)
            out = porcelain if command[1] == "status" else "abc123"
            return mock.Mock(stdout=out)

        with mock.patch.object(ledger.subprocess, "run", side_effect=fake):
            state = ledger.repository_state()
        return state, next(call for call in calls if call[1] == "status")

    def test_only_tracked_changes_other_than_the_ledger_count(self):
        state, status = self._dirty("")
        self.assertEqual(state["dirty"], "no")
        self.assertIn("--untracked-files=no", status)
        self.assertIn(":(exclude)docs/reference/evidence/live-runs.jsonl", status)
        state, _ = self._dirty(" M src/server.py")
        self.assertEqual(state["dirty"], "yes")


class ResolveInfoTest(unittest.TestCase):

    class _Handle:
        def GetProductName(self):
            return "DaVinci Resolve Studio"

        def GetVersionString(self):
            return "19.1.3.7"

    def _info(self, launch, connected=True):
        import src.server as server
        handle = self._Handle() if connected else None
        with mock.patch.object(server, "get_resolve", return_value=handle) as launching, \
                mock.patch.object(server, "_try_connect", return_value=handle) as connecting:
            return ledger.resolve_info(launch), launching, connecting

    def test_without_launch_it_only_connects(self):
        info, launching, connecting = self._info(False)
        launching.assert_not_called()
        connecting.assert_called_once()
        self.assertEqual(info, {"product": "DaVinci Resolve Studio", "version": "19.1.3.7", "transport": "direct"})

    def test_with_launch_it_uses_the_connect_or_launch_path(self):
        _, launching, connecting = self._info(True)
        launching.assert_called_once()
        connecting.assert_not_called()

    def test_no_resolve_is_none(self):
        self.assertIsNone(self._info(False, connected=False)[0])


if __name__ == "__main__":
    unittest.main()
