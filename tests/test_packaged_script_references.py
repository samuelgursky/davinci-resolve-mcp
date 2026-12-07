"""Every script the Python code runs from `scripts/` ships in the npm package.

`offline_fallback` needs `scripts/author_interchange.mjs` and the control
panel needs `resolve-advanced/scripts/panel-bridge.mjs`; `package.json`
`files` listed neither, so every npx install reported the offline tier
unavailable and the panel's advanced bridge missing. This holds each
reference to a `files` pattern.
"""

from __future__ import annotations

import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# os.path.join(<root>, "scripts", "name.ext") and "scripts/name.ext" literals.
_JOIN = re.compile(r'"scripts",\s*"([^"/]+\.(?:mjs|js|cjs|py|sh))"')
_LITERAL = re.compile(r'["\'/](scripts/[A-Za-z0-9_.-]+\.(?:mjs|js|cjs|py|sh))\b')


def _pattern_regex(pattern: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += r"(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += r".*"
            i += 2
        elif pattern[i] == "*":
            out += r"[^/]*"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    if pattern.endswith("/"):
        out += r".*"
    return re.compile(out + r"\Z")


def _shipped(path: str, patterns: list) -> bool:
    included = False
    for pattern in patterns:
        negate = pattern.startswith("!")
        if _pattern_regex(pattern.lstrip("!")).match(path):
            included = not negate
    return included


def _referenced_scripts() -> set:
    found = set()
    for dirpath, _dirs, files in os.walk(os.path.join(ROOT, "src")):
        for name in files:
            if not name.endswith(".py"):
                continue
            with open(os.path.join(dirpath, name), encoding="utf-8") as fh:
                text = fh.read()
            for script in _JOIN.findall(text):
                found.add(script)
            for rel in _LITERAL.findall(text):
                found.add(rel.split("/", 1)[1])
    return found


class PackagedScriptReferences(unittest.TestCase):
    def setUp(self) -> None:
        with open(os.path.join(ROOT, "package.json"), encoding="utf-8") as fh:
            self.patterns = json.load(fh)["files"]

    def test_matcher(self) -> None:
        self.assertTrue(_shipped("scripts/a.mjs", ["scripts/*.mjs"]))
        self.assertTrue(_shipped("scripts/x/y.py", ["scripts/**/*.py"]))
        self.assertFalse(_shipped("scripts/a.mjs", ["scripts/**/*.py"]))
        self.assertFalse(_shipped("a/b.md", ["a/**", "!a/b.md"]))

    def test_known_references_are_found(self) -> None:
        refs = _referenced_scripts()
        self.assertIn("author_interchange.mjs", refs)
        self.assertIn("panel-bridge.mjs", refs)

    def test_every_referenced_script_ships(self) -> None:
        for script in sorted(_referenced_scripts()):
            candidates = [rel for rel in (f"scripts/{script}", f"resolve-advanced/scripts/{script}")
                          if os.path.isfile(os.path.join(ROOT, rel))]
            if not candidates:
                continue  # a path printed in a hint, not a file the code runs
            with self.subTest(script=script):
                self.assertTrue(any(_shipped(rel, self.patterns) for rel in candidates),
                                f"{candidates} is referenced from src/ but not in package.json files")


if __name__ == "__main__":
    unittest.main()
