"""Drift guard: the tool counts quoted across docs must match reality.

Counts are computed STATICALLY (no imports, no deps — same posture as the other drift
guards so this runs in the dependency-light publish gate):
  - compound  = `@mcp.tool(` decorators in `src/server.py`
  - granular  = `@mcp.tool(` decorators across `src/granular/*.py`
  - advanced  = entries in the `TOOLS` array in `resolve-advanced/server/index.mjs`

Docs (README, README.zh-CN, install, contributing, SKILL, api-coverage,
copilot-instructions) quote those counts by hand and drift. This asserts the docs still
match — a stale count fails the offline suite and the release publish gate instead of
shipping wrong numbers.

Two non-doc places quote the granular count too, and both are checked here because
neither fails on its own in the offline suite: the startup log line in
`src/resolve_mcp_server.py`, and the literal in `tests/test_import.py`. That file is
pytest-style, so `unittest discover` does not collect it — its stale `341` survived a
green 2560-test run and would only have surfaced in the publish gate, which runs it as
a script.

Fix drift by updating the docs to the printed counts, not by loosening this test.
Keep this guard free of hand-written expected counts; it computes the authoritative
values from the source tree so the assertion moves with the implementation.

Decorators are counted from the **parsed syntax tree**, not by matching the text
`@mcp.tool(`. A regex counts the string wherever it appears, including inside a
docstring — which is how a comment explaining where a decorator has to sit once
reported a 35th tool and failed this guard. Prose that mentions the decorator is
not a tool, and a guard that cannot tell the difference reports drift that is not
there.
"""

import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _is_mcp_tool(decorator: ast.expr) -> bool:
    """`@mcp.tool()` and `@mcp.tool(annotations=...)`, bare or called."""
    node = decorator.func if isinstance(decorator, ast.Call) else decorator
    return isinstance(node, ast.Attribute) and node.attr == "tool" and (
        isinstance(node.value, ast.Name) and node.value.id == "mcp"
    )


def _count_decorators(*rel_globs: str) -> int:
    total = 0
    for rel in rel_globs:
        for path in sorted(ROOT.glob(rel)):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    total += sum(1 for d in node.decorator_list if _is_mcp_tool(d))
    return total


def _advanced_count() -> int:
    idx = (ROOT / "resolve-advanced" / "server" / "index.mjs").read_text(encoding="utf-8")
    m = re.search(r"const TOOLS\s*=\s*\[([^\]]+)\]", idx)
    if not m:
        raise AssertionError("could not find the TOOLS array in resolve-advanced/server/index.mjs")
    return len([t for t in m.group(1).split(",") if t.strip()])


class DocToolCountsDriftTest(unittest.TestCase):
    def test_doc_counts_match_reality(self):
        comp = _count_decorators("src/server.py")
        gran = _count_decorators("src/granular/*.py")
        adv = _advanced_count()

        # (file, required substring) — each must be present verbatim.
        checks = [
            ("README.md", f"{adv} tools:"),
            ("README.md", f"**{comp}** compound / **{gran}** granular"),
            ("README.md", f"Advanced (offline) tools | **{adv}**"),
            ("README.md", f"Advanced%20(offline)-{adv}%20tools"),
            ("README.md", f"MCP%20Tools-{comp}%20({gran}%20full)"),
            ("README.zh-CN.md", f"MCP%20Tools-{comp}%20({gran}%20full)"),
            ("README.zh-CN.md", f"`src/resolve_mcp_server.py` | {gran} |"),
            ("README.zh-CN.md", f"**{comp}** 复合 / **{gran}** 细粒度"),
            ("README.zh-TW.md", f"MCP%20Tools-{comp}%20({gran}%20full)"),
            ("README.zh-TW.md", f"`src/resolve_mcp_server.py` | {gran} |"),
            ("README.zh-TW.md", f"**{comp}** 複合 / **{gran}** 細粒度"),
            ("resolve-advanced/README.md", f"## Tools ({adv})"),
            ("docs/install.md", f"`src/server.py` | {comp} |"),
            ("docs/install.md", f"`src/resolve_mcp_server.py` | {gran} |"),
            ("docs/install.md", f"full {gran}-tool server"),
            ("install.py", f'{comp} compound · {gran} full · 3 platforms'),
            ("src/resolve_mcp_server.py", f"({gran} granular tools)"),
            ("tests/test_import.py", f"assert total == {gran}"),
            # test_import.py hard-codes the compound count too. Adding a 35th
            # tool failed there while this guard passed, because the guard
            # checked only the granular literal in the same file.
            ("tests/test_import.py", f'"server.py") == {comp}'),
            ("src/server.py", f"{comp} compound tools"),
            ("docs/contributing.md", f"Compound MCP server — {comp} tools"),
            ("docs/SKILL.md", f"`src/server.py` | {comp} tools"),
            ("docs/SKILL.md", f"`src/server.py --full` | {gran} tools"),
            ("docs/reference/api-coverage.md", f"**{comp} tools**"),
            ("docs/reference/api-coverage.md", f"**{gran} individual tools**"),
            (".github/copilot-instructions.md", f"compound MCP server ({comp} tools)"),
            (".github/copilot-instructions.md", f"Full server ({gran} tools)"),
        ]

        stale = []
        for rel, needle in checks:
            text = (ROOT / rel).read_text(encoding="utf-8")
            if needle not in text:
                stale.append(f"{rel}: expected to contain {needle!r}")

        # Presence is not enough. `src/server.py` said "34 compound tools" in its
        # module docstring and "32 compound tools" in the agent-facing workflow
        # prompt, and the presence check above passed on the first while the second
        # went out to every agent. Any *other* number in front of the phrase is
        # drift, wherever it sits.
        for rel in ("src/server.py", "docs/SKILL.md", "docs/contributing.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for wrong in re.findall(r"\b(\d+)\s+compound tools", text):
                if int(wrong) != comp:
                    stale.append(
                        f"{rel}: says {wrong!r} compound tools; there are {comp}"
                    )

        self.assertEqual(
            stale,
            [],
            "Doc tool counts are stale (authoritative: "
            f"compound={comp}, granular={gran}, advanced={adv}). "
            "Update these docs:\n  " + "\n  ".join(stale),
        )


class StaleCountsTest(unittest.TestCase):
    """A count that is right in one place and wrong in another.

    `test_doc_counts_match_reality` asserts that each expected string is
    present. It cannot see a second, stale figure sitting beside it: the
    coverage page said 36 compound / 365 granular in its stats table while the
    next section said 37 and 390, `server.py` logged "377-tool granular server"
    on a server with 390, and the README badge said 93.6% live-tested above a
    table that said 96.7%. Each passed, because the right string was also there.
    So these look for any figure of the same kind and require every one to agree.
    """

    def _text(self, rel):
        path = ROOT / rel
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def test_no_other_granular_tool_count_is_quoted(self):
        gran = _count_decorators("src/granular/*.py")
        patterns = (
            r"(\d+)-tool granular",
            r"full (\d+)-tool server",
            r"\*\*(\d+)\*\* granular",
            r"\*\*(\d+)\*\* (?:细粒度|細粒度)",
            r"entrypoint — (\d+) tools",
            r"`src/resolve_mcp_server\.py` \| (\d+) \|",
            r"`src/server\.py --full` \| (\d+) tools",
            r"`src/server\.py --full` 或 `src/resolve_mcp_server\.py` \| (\d+) \|",
            r"MCP%20Tools-\d+%20\((\d+)%20full\)",
        )
        # Every file is expected to quote the figure at least once in a form
        # above. A file that matches nothing has been reworded past the
        # patterns, and would otherwise pass by not being looked at.
        for rel in ("src/server.py", "docs/contributing.md", "docs/reference/api-coverage.md",
                    "README.md", "README.zh-CN.md", "README.zh-TW.md", "docs/install.md", "docs/SKILL.md"):
            text = self._text(rel)
            if text is None:
                continue  # a translation may be removed
            quoted = [(pattern, found) for pattern in patterns for found in re.findall(pattern, text)]
            with self.subTest(file=rel):
                self.assertTrue(quoted, f"{rel} quotes the granular tool count in no form this test knows")
            for pattern, found in quoted:
                with self.subTest(file=rel, pattern=pattern):
                    self.assertEqual(int(found), gran,
                                     f"{rel} quotes {found} granular tools; there are {gran}")

    def test_no_other_compound_tool_count_is_quoted(self):
        comp = _count_decorators("src/server.py")
        for rel in ("docs/reference/api-coverage.md", "README.md", "README.zh-CN.md", "README.zh-TW.md"):
            text = self._text(rel)
            if text is None:
                continue
            quoted = re.findall(r"\*\*(\d+)\*\* (?:compound|复合|複合)", text)
            with self.subTest(file=rel):
                self.assertTrue(quoted, f"{rel} quotes the compound tool count in no form this test knows")
            for found in quoted:
                with self.subTest(file=rel, found=found):
                    self.assertEqual(int(found), comp,
                                     f"{rel} quotes {found} compound tools; there are {comp}")

    def test_the_live_tested_badge_agrees_with_the_table_beside_it(self):
        # The table carries the counts; the percentage must follow from them and
        # the badge must repeat it.
        for rel in ("README.md", "README.zh-CN.md", "README.zh-TW.md"):
            text = self._text(rel)
            if text is None:
                continue  # a translation may be removed
            with self.subTest(file=rel):
                badge = re.search(r"Live%20Tested-([0-9.]+)%25", text)
                # "covered" is 361/361 and "pass rate" is 349/349; the live-tested
                # row is the one where the two numbers differ.
                rows = [m for m in re.finditer(r"\*\*(\d+)/(\d+)\*\*\s*[（(]([0-9.]+)%[）)]", text)
                        if m.group(1) != m.group(2)]
                self.assertIsNotNone(badge, f"{rel} has no Live Tested badge")
                self.assertTrue(rows, f"{rel} has no tested/covered row to check the badge against")
                row = rows[0]
                tested, covered, quoted = int(row.group(1)), int(row.group(2)), row.group(3)
                self.assertEqual(quoted, f"{100 * tested / covered:.1f}",
                                 f"{rel}: {tested}/{covered} is not {quoted}%")
                self.assertEqual(badge.group(1), quoted,
                                 f"{rel}: the badge says {badge.group(1)}%, the table says {quoted}%")

    def _ledger(self):
        """(covered, tested) counted from the coverage page's own method rows."""
        page = self._text("docs/reference/api-coverage.md")
        marks = re.findall(r"(?m)^\|\s*\d+\s*\|\s*`[^`]+`\s*\|\s*(\S+)", page)
        tested = sum(1 for mark in marks if mark.startswith(("✅", "⚠")))
        return len(marks), tested

    def test_the_coverage_totals_are_what_the_ledger_adds_up_to(self):
        # The page states totals above a table of every method. Count the table.
        covered, tested = self._ledger()
        self.assertGreater(covered, 300, "the method rows were not found; the table format changed")
        page = self._text("docs/reference/api-coverage.md")
        self.assertIn(f"**{covered}/{covered}** (100%)", page)
        self.assertIn(f"**{tested}/{covered}**", page)
        self.assertIn(f"### Untested Methods ({covered - tested} of {covered})", page)

    def test_every_statement_of_the_method_count_matches_the_ledger(self):
        # docs/SKILL.md and the server's own docstring said 336 covered and 331
        # tested for months while the ledger held 361 and 349: nothing compared
        # them, and each was right about a baseline that had moved on.
        covered, tested = self._ledger()
        claims = (
            ("docs/SKILL.md", r"All (\d+) non-deprecated methods", covered),
            ("docs/SKILL.md", r"and (\d+) of them have been live-tested", tested),
            ("src/server.py", r"Scripting API \((\d+) methods\)", covered),
            ("README.md", r"API Methods Covered \| \*\*(\d+)/", covered),
            ("README.md", r"Methods Live Tested \| \*\*(\d+)/", tested),
        )
        for rel, pattern, expected in claims:
            with self.subTest(file=rel, pattern=pattern):
                found = re.findall(pattern, self._text(rel))
                self.assertTrue(found, f"{rel} no longer states this figure in the form this test knows")
                for value in found:
                    self.assertEqual(int(value), expected, f"{rel} says {value}; the ledger adds up to {expected}")

    def test_the_coverage_page_the_badge_links_to_says_the_same(self):
        readme = re.search(r"Live%20Tested-([0-9.]+)%25", self._text("README.md")).group(1)
        page = self._text("docs/reference/api-coverage.md")
        rows = [m for m in re.finditer(r"\*\*(\d+)/(\d+)\*\*\s*\(([0-9.]+)%\)", page)
                if m.group(1) != m.group(2)]
        self.assertTrue(rows, "api-coverage.md has no tested/covered row")
        for row in rows:
            self.assertEqual(row.group(3), readme,
                             f"api-coverage.md says {row.group(3)}% live-tested; the README badge says {readme}%")


if __name__ == "__main__":
    unittest.main()
