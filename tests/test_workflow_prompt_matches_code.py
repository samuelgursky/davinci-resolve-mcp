"""The workflow prompt's versioning claims match the code that enforces them.

The prompt used to name `timeline.delete_timelines` as strict (the action is
`media_pool.delete_timelines` and is not strict), list metrics that nothing
captures, and say every destructive op archives first. Its lists are now built
from `destructive_hook` and `brain_edits`; these tests hold the text to them.
"""

from __future__ import annotations

import os
import re
import unittest

from src import server
from src.utils import brain_edits, destructive_hook

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _bullet(prompt: str, starts: str) -> str:
    for line in prompt.splitlines():
        if line.startswith(starts):
            return line
    raise AssertionError(f"no prompt line starts with {starts!r}")


def _ticked(text: str) -> list:
    return re.findall(r"`([^`]+)`", text)


class WorkflowPromptMatchesCode(unittest.TestCase):
    def setUp(self) -> None:
        self.prompt = server.davinci_resolve_workflow()

    def test_every_strict_action_named_is_strict(self) -> None:
        line = _bullet(self.prompt, "- Strict actions REFUSE")
        named = [n for n in _ticked(line.split("Pass `strict=true`")[0]) if "." in n]
        self.assertTrue(named)
        for name in named:
            tool, _, action = name.partition(".")
            params = {}
            if action.endswith("(ripple=True)"):
                action, params = action.split("(")[0], {"ripple": True}
            with self.subTest(name=name):
                self.assertTrue(destructive_hook.is_strict_required(tool, action, params))

    def test_named_not_strict_action_is_not_strict(self) -> None:
        line = _bullet(self.prompt, "- Strict actions REFUSE")
        self.assertIn("`media_pool.delete_timelines` is confirm-token gated but not strict", line)
        self.assertFalse(destructive_hook.is_strict_required("media_pool", "delete_timelines", {}))

    def test_every_metric_named_has_a_capturer(self) -> None:
        line = _bullet(self.prompt, "- When you're making a deliberate edit")
        listed = line.split("Metrics captured live:", 1)[1].split(". Any other", 1)[0]
        names = _ticked(listed)
        self.assertEqual(sorted(names), sorted(brain_edits.METRIC_CAPTURERS))

    def test_every_archive_exemption_named_is_exempt(self) -> None:
        line = _bullet(self.prompt, "- A destructive timeline op")
        exempt = line.split("leave the current one unchanged (", 1)[1].split(")", 1)[0]
        names = {tuple(n.split(".", 1)) for n in _ticked(exempt)}
        self.assertEqual(names, set(destructive_hook.NON_MUTATING_TIMELINE_ACTIONS))

    def test_no_stale_plan_guarantee_is_claimed(self) -> None:
        for rel in ("src/utils/edit_engine.py", "docs/SKILL.md", "src/server.py"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
                text = " ".join(fh.read().split())
            with self.subTest(file=rel):
                self.assertNotIn("stale plan cannot run against a changed project", text)

    def test_swap_text_names_which_timeline_is_archived(self) -> None:
        with open(os.path.join(ROOT, "src/server.py"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn('"A timeline version is archived first."', text)
        self.assertNotIn("timeline (version-archived first).", text)

    def test_skill_doc_strict_and_metric_lists(self) -> None:
        with open(os.path.join(ROOT, "docs/SKILL.md"), encoding="utf-8") as fh:
            text = " ".join(fh.read().split())
        strict = text.split("**Strict mode** —", 1)[1].split("REFUSE", 1)[0]
        self.assertNotIn("delete_timelines", strict)
        metrics = text.split("Metrics captured live", 1)[1].split("Any other", 1)[0]
        named = [n for n in _ticked(metrics) if n not in ("METRIC_CAPTURERS", "brain_edits.py")]
        self.assertEqual(sorted(named), sorted(brain_edits.METRIC_CAPTURERS))


if __name__ == "__main__":
    unittest.main()
