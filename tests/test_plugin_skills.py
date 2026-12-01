"""Plugin marketplace skills must ship as standalone copies.

The installable plugin at plugins/davinci-resolve-mcp/ must not symlink into
.agents/skills (Windows checkouts without symlink support, and client caches
that copy the plugin tree, both break). It also must not ship maintainer-only
skills such as release-check, and every shipped SKILL.md must resolve without a
repo checkout around it.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "agent-rules"))

from sync_plugin_skills import (  # noqa: E402
    EXCLUDE,
    PLUGIN_SKILLS,
    has_checkout_only_refs,
    user_facing_skill_names,
)


class PluginSkills(unittest.TestCase):
    def test_skills_dir_is_real_not_symlink(self):
        self.assertTrue(PLUGIN_SKILLS.exists(), "plugins/.../skills is missing")
        self.assertFalse(PLUGIN_SKILLS.is_symlink(), "plugins/.../skills must not be a symlink")
        self.assertTrue(PLUGIN_SKILLS.is_dir(), "plugins/.../skills must be a directory")

    def test_excludes_maintainer_skills_and_matches_user_facing_set(self):
        expected = set(user_facing_skill_names())
        actual = {p.name for p in PLUGIN_SKILLS.iterdir() if p.is_dir()}
        self.assertEqual(actual, expected)
        self.assertNotIn("release-check", actual)
        self.assertNotIn("house-style", actual)
        for name in EXCLUDE:
            self.assertNotIn(name, actual)

    def test_shipped_skills_have_no_checkout_only_refs(self):
        for skill_dir in sorted(p for p in PLUGIN_SKILLS.iterdir() if p.is_dir()):
            for path in sorted(skill_dir.rglob("*.md")):
                text = path.read_text(encoding="utf-8")
                leftovers = has_checkout_only_refs(text)
                with self.subTest(skill=skill_dir.name, file=path.name):
                    self.assertEqual(
                        leftovers,
                        [],
                        f"{skill_dir.name}/{path.relative_to(skill_dir)} still cites checkout-only paths",
                    )

    def test_manifests_point_at_local_skills_and_omit_version_and_logo(self):
        codex = json.loads(
            (REPO / "plugins" / "davinci-resolve-mcp" / ".codex-plugin" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        claude = json.loads(
            (REPO / "plugins" / "davinci-resolve-mcp" / ".claude-plugin" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn("version", codex)
        self.assertNotIn("version", claude)
        self.assertTrue(str(codex.get("skills", "")).startswith("./"))
        interface = codex.get("interface") or {}
        self.assertNotIn("logo", interface)
        self.assertNotIn("logoUrl", interface)
        self.assertEqual((interface.get("category") or "").lower(), "development")

        agents_mp = json.loads((REPO / ".agents" / "plugins" / "marketplace.json").read_text(encoding="utf-8"))
        claude_mp = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        agents_cat = agents_mp["plugins"][0].get("category", "")
        claude_cat = claude_mp["plugins"][0].get("category", "")
        self.assertEqual(agents_cat.lower(), "development")
        self.assertEqual(claude_cat.lower(), "development")

    def test_sync_check_is_clean(self):
        from sync_plugin_skills import run

        self.assertEqual(run(check_only=True), 0, "run scripts/agent-rules/sync_plugin_skills.py")


if __name__ == "__main__":
    unittest.main()
