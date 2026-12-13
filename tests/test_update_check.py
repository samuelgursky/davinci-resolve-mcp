import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.utils import update_check


class _FakeResponse:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, size=-1):
        return self._payload if size < 0 else self._payload[:size]


class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        # The module keeps the last result in a process-wide cache, and several
        # tests below seed or populate it. Reset around every test so a cached
        # "update_available" from one test cannot leak into another module's
        # get_cached_update_status call later in the same run.
        self._reset_cached_status()
        self.addCleanup(self._reset_cached_status)

    @staticmethod
    def _reset_cached_status():
        with update_check._cached_lock:
            update_check._cached_status.clear()
            update_check._cached_status.update({"status": "unknown"})

    def test_compare_versions_handles_release_tags(self):
        self.assertEqual(update_check.compare_versions("2.20.0", "v2.21.0"), -1)
        self.assertEqual(update_check.compare_versions("2.20", "2.20.0"), 0)
        self.assertEqual(update_check.compare_versions("2.21.0", "v2.20.0"), 1)
        self.assertIsNone(update_check.compare_versions("dev", "v2.20.0"))

    def test_check_for_updates_detects_new_release_and_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "update.json"
            env = {
                update_check.ENV_URL: "https://example.test/latest",
                update_check.ENV_STATE_PATH: str(state_path),
            }
            payload = {
                "tag_name": "v2.21.0",
                "html_url": "https://github.com/example/releases/tag/v2.21.0",
            }

            with patch.object(
                update_check.urllib.request,
                "urlopen",
                return_value=_FakeResponse(payload),
            ) as urlopen:
                result = update_check.check_for_updates(
                    "2.20.0",
                    tmp,
                    env=env,
                    now=1000,
                )
                cached = update_check.check_for_updates(
                    "2.20.0",
                    tmp,
                    env=env,
                    now=1001,
                )

            self.assertEqual(result["status"], "update_available")
            self.assertEqual(result["latest_version"], "2.21.0")
            self.assertEqual(cached["status"], "update_available")
            self.assertTrue(cached["cached"])
            self.assertEqual(urlopen.call_count, 1)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["status"], "update_available")

    def test_check_for_updates_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "update.json"
            result = update_check.check_for_updates(
                "2.20.0",
                tmp,
                env={
                    update_check.ENV_ENABLED: "false",
                    update_check.ENV_STATE_PATH: str(state_path),
                },
                now=1000,
            )

            self.assertEqual(result["status"], "disabled")
            self.assertFalse(state_path.exists())

    def test_persisted_never_mode_disables_update_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "update.json"
            env = {update_check.ENV_STATE_PATH: str(state_path)}
            update_check.set_update_mode(tmp, "never", env=env, now=1000)

            result = update_check.check_for_updates(
                "2.20.0",
                tmp,
                env=env,
                now=1001,
            )

            self.assertEqual(result["status"], "disabled")
            self.assertEqual(result["update_mode"], "never")
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["update_mode"], "never")

    def test_update_prompt_decision_respects_ignore_snooze_and_auto(self):
        base = {
            "status": "update_available",
            "current_version": "2.20.0",
            "latest_version": "2.21.0",
            "latest_tag": "v2.21.0",
            "update_mode": "prompt",
        }

        self.assertEqual(update_check.update_prompt_decision(base, now=1000)["action"], "prompt")
        self.assertEqual(
            update_check.update_prompt_decision(
                {**base, "ignored_version": "2.21.0"},
                now=1000,
            )["reason"],
            "ignored",
        )
        self.assertEqual(
            update_check.update_prompt_decision(
                {**base, "snooze_until": 2000},
                now=1000,
            )["reason"],
            "snoozed",
        )
        self.assertEqual(
            update_check.update_prompt_decision({**base, "update_mode": "auto"}, now=1000)["action"],
            "auto",
        )

    def test_network_error_preserves_last_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "update.json"
            env = {update_check.ENV_STATE_PATH: str(state_path)}
            state_path.write_text(
                json.dumps(
                    {
                        "status": "up_to_date",
                        "current_version": "2.20.0",
                        "latest_version": "2.20.0",
                        "latest_tag": "v2.20.0",
                        "release_url": "https://github.com/example/releases/tag/v2.20.0",
                        "checked_at": 1000,
                        "checked_at_iso": "1970-01-01T00:16:40Z",
                    }
                ),
                encoding="utf-8",
            )

            with patch.object(
                update_check.urllib.request,
                "urlopen",
                side_effect=OSError("offline"),
            ):
                result = update_check.check_for_updates(
                    "2.20.0",
                    tmp,
                    env=env,
                    now=100000,
                )

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["last_success"]["status"], "up_to_date")

    def test_cached_release_is_reclassified_for_newer_running_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "update.json"
            state_path.write_text(
                json.dumps(
                    {
                        "status": "update_available",
                        "current_version": "2.135.0",
                        "latest_version": "2.210.0",
                        "latest_tag": "v2.210.0",
                        "checked_at": 1000,
                        "update_mode": "prompt",
                    }
                ),
                encoding="utf-8",
            )
            env = {update_check.ENV_STATE_PATH: str(state_path)}
            with update_check._cached_lock:
                update_check._cached_status.clear()
                update_check._cached_status.update({"status": "unknown"})

            result = update_check.get_cached_update_status(tmp, "2.212.1", env=env)

            self.assertEqual(result["current_version"], "2.212.1")
            self.assertEqual(result["status"], "current_ahead")
            self.assertEqual(
                update_check.update_prompt_decision(result, env=env)["action"],
                "none",
            )

    def test_throttled_check_reclassifies_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "update.json"
            state_path.write_text(
                json.dumps(
                    {
                        "status": "update_available",
                        "current_version": "2.135.0",
                        "latest_version": "2.210.0",
                        "latest_tag": "v2.210.0",
                        "checked_at": 1000,
                        "update_mode": "prompt",
                    }
                ),
                encoding="utf-8",
            )
            env = {
                update_check.ENV_STATE_PATH: str(state_path),
                update_check.ENV_INTERVAL_HOURS: "24",
            }

            result = update_check.check_for_updates(
                "2.212.1", tmp, env=env, now=1001, force=False
            )

            self.assertTrue(result["cached"])
            self.assertEqual(result["current_version"], "2.212.1")
            self.assertEqual(result["status"], "current_ahead")
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["status"], "current_ahead")
            self.assertEqual(persisted["current_version"], "2.212.1")

    def test_in_memory_cached_release_is_reclassified(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {update_check.ENV_STATE_PATH: str(Path(tmp) / "missing.json")}
            with update_check._cached_lock:
                update_check._cached_status.clear()
                update_check._cached_status.update(
                    {
                        "status": "update_available",
                        "current_version": "2.135.0",
                        "latest_version": "2.210.0",
                        "latest_tag": "v2.210.0",
                    }
                )

            result = update_check.get_cached_update_status(tmp, "2.212.1", env=env)

            self.assertEqual(result["status"], "current_ahead")
            self.assertEqual(result["current_version"], "2.212.1")

    def test_error_and_disabled_cached_statuses_are_preserved(self):
        for status in ("error", "disabled"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                state_path = Path(tmp) / "update.json"
                original = {
                    "status": status,
                    "current_version": "2.135.0",
                    "latest_version": "2.210.0",
                    "error": "offline" if status == "error" else None,
                }
                state_path.write_text(json.dumps(original), encoding="utf-8")
                env = {update_check.ENV_STATE_PATH: str(state_path)}
                with update_check._cached_lock:
                    update_check._cached_status.clear()
                    update_check._cached_status.update({"status": "unknown"})

                result = update_check.get_cached_update_status(tmp, "2.212.1", env=env)

                self.assertEqual(result["status"], status)
                self.assertEqual(result["current_version"], "2.135.0")
                self.assertEqual(result.get("error"), original["error"])

    # ── what the state file keeps, and for how long an answer is reused ──

    def _state(self, **state):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "update.json"
        if state:
            path.write_text(json.dumps(state), encoding="utf-8")
        return path, {update_check.ENV_STATE_PATH: str(path)}

    def _check(self, env, *, now=1000, payload=None, current="2.20.0", **kwargs):
        with patch.object(update_check.urllib.request, "urlopen",
                          return_value=_FakeResponse(payload or {"tag_name": "v2.21.0"})) as urlopen:
            result = update_check.check_for_updates(current, "unused", env=env, now=now, **kwargs)
        return result, urlopen.call_count

    def _saved(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def test_a_check_keeps_the_cadence_saved_in_setup(self):
        path, env = self._state(check_interval_hours=6, snooze_hours=48, ignored_tag="v1")
        self._check(env, now=1_000_000)
        saved = self._saved(path)
        self.assertEqual((saved.get("check_interval_hours"), saved.get("snooze_hours"), saved["ignored_tag"]),
                         (6, 48, "v1"))

    def test_a_policy_from_the_environment_is_used_but_not_saved(self):
        for variable, value in ((update_check.ENV_MODE, "auto"), ("DAVINCI_RESOLVE_MCP_AUTO_UPDATE", "1")):
            for stored in ({}, {"update_mode": "notify"}):
                with self.subTest(variable=variable, stored=stored):
                    path, env = self._state(**stored)
                    for now in (1000, 1001):  # a fresh answer, then a reused one
                        result, _ = self._check({**env, variable: value}, now=now)
                        self.assertEqual(result["update_mode"], "auto")
                        self.assertEqual(self._saved(path).get("update_mode"), stored.get("update_mode"))
                    self.assertEqual(update_check.get_update_mode("unused", env), stored.get("update_mode", "prompt"))

    def test_only_an_answer_to_this_question_is_reused(self):
        good = {"status": "up_to_date", "latest_version": "2.20.0", "checked_at": 1000}
        cases = {
            "same question": (good, 0),
            "checks were off": ({**good, "status": "disabled"}, 1),
            "another channel": ({**good, "channel": "beta"}, 1),
            "unreadable time": ({**good, "checked_at": "yesterday"}, 1),
            "a time in the future": ({**good, "checked_at": 9e9}, 1),
            "failed a minute ago": ({"status": "error", "checked_at": 1000}, 0),
            "failed two hours ago": ({"status": "error", "checked_at": 1060 - 7200}, 1),
        }
        for name, (state, calls) in cases.items():
            with self.subTest(case=name):
                _, env = self._state(**state)
                self.assertEqual(self._check(env, now=1060)[1], calls)

    def test_a_preference_saved_during_the_request_is_not_lost(self):
        path, env = self._state()

        def answer(*args, **kwargs):
            update_check.snooze_update_prompt("unused", env=env, now=1000)
            return _FakeResponse({"tag_name": "v2.21.0"})

        with patch.object(update_check.urllib.request, "urlopen", side_effect=answer):
            update_check.check_for_updates("2.20.0", "unused", env=env, now=1000)
        self.assertIn("snooze_until", self._saved(path))

    def test_a_check_can_leave_the_state_file_alone(self):
        path, env = self._state()
        result, _ = self._check(env, persist=False)
        self.assertEqual(result["status"], "update_available")
        self.assertFalse(path.exists())

    # ── prereleases ──

    def test_prereleases_come_before_their_release_and_in_order(self):
        ordered = ["1.9.0", "v2.0.0-alpha.1", "2.0.0-beta.2", "2.0.0-beta.10", "2.0.0-rc.1", "2.0.0", "2.0.1-beta.1"]
        for lower, higher in zip(ordered, ordered[1:]):
            with self.subTest(lower=lower, higher=higher):
                self.assertEqual(update_check.compare_versions(lower, higher), -1)
                self.assertEqual(update_check.compare_versions(higher, lower), 1)
        self.assertEqual(update_check.compare_versions("2.0.0-beta.1", "v2.0.0-beta.1"), 0)

    def test_ignoring_a_prerelease_does_not_ignore_the_release(self):
        _, env = self._state()
        env[update_check.ENV_CHANNEL] = "beta"
        beta, _ = self._check(env, payload=[{"tag_name": "v2.21.0-beta.1", "prerelease": True}])
        self.assertEqual(beta["latest_version"], "2.21.0-beta.1")
        update_check.ignore_update_version("unused", beta, env=env)
        self.assertEqual(update_check.update_prompt_decision(
            self._check(env, payload=[{"tag_name": "v2.21.0-beta.1", "prerelease": True}], force=True)[0],
            env=env)["reason"], "ignored")
        final, _ = self._check(env, payload=[{"tag_name": "v2.21.0"}], force=True)
        self.assertEqual(update_check.update_prompt_decision(final, env=env)["action"], "prompt")

    def test_the_beta_channel_never_offers_a_development_build(self):
        _, env = self._state()
        env[update_check.ENV_CHANNEL] = "beta"
        dev = {"tag_name": "v3.0.0-dev.1", "prerelease": True}
        result, _ = self._check(env, payload=[dev])
        self.assertEqual(result["status"], "error")
        result, _ = self._check(env, payload=[dev, {"tag_name": "v2.21.0-beta.1", "prerelease": True}], force=True)
        self.assertEqual(result["latest_tag"], "v2.21.0-beta.1")

    # ── the reply ──

    def test_only_a_web_address_is_fetched(self):
        _, env = self._state()
        result, calls = self._check({**env, update_check.ENV_URL: "file:///etc/hosts"})
        self.assertEqual((result["status"], calls), ("error", 0))

    def test_an_oversized_reply_is_an_error(self):
        _, env = self._state()
        with patch.object(update_check, "MAX_RESPONSE_BYTES", 10):
            result, _ = self._check(env)
        self.assertEqual(result["status"], "error")

    def test_release_notes_full_of_blank_lines_are_scanned_quickly(self):
        started = time.perf_counter()
        self.assertEqual(update_check._scan_for_breaking_changes("\n" * 30000 + "nothing"), [])
        self.assertLess(time.perf_counter() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
