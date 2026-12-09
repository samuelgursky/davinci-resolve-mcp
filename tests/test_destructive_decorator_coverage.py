"""Enforce that every tool that owns destructive actions is decorated (C6).

If you add a new entry to `DESTRUCTIVE_ACTIONS_BY_TOOL`, the corresponding
top-level tool function in `src/server.py` must be decorated with
`@_destructive_op("<tool_name>")` — otherwise the version-on-mutate hook never
fires for that tool and edits go un-archived.

This test does a static text scan of `server.py` (independent of FastMCP's
runtime behavior) to guarantee the wiring.
"""

from __future__ import annotations

import os
import re
import unittest

from src.utils.destructive_hook import DESTRUCTIVE_ACTIONS_BY_TOOL

SERVER_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "src", "server.py",
)


class DestructiveDecoratorCoverage(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with open(SERVER_PATH, "r", encoding="utf-8") as fh:
            cls.source = fh.read()

    def test_every_registered_tool_is_decorated(self) -> None:
        missing: list[str] = []
        for tool_name in sorted(DESTRUCTIVE_ACTIONS_BY_TOOL):
            # Look for either order — @mcp.tool() before @_destructive_op or vice
            # versa — followed by the def line.
            pattern = re.compile(
                # An async tool is decorated on its synchronous body,
                # `_<tool>_sync`, which runs in a worker thread (media_analysis).
                rf"@_destructive_op\(\"{re.escape(tool_name)}\"\)\s*\n"
                rf"def\s+(?:{re.escape(tool_name)}|_{re.escape(tool_name)}_sync)\s*\(",
                re.MULTILINE,
            )
            if not pattern.search(self.source):
                missing.append(tool_name)
        self.assertFalse(
            missing,
            msg=(
                "These tools have destructive actions registered but are NOT "
                "decorated with @_destructive_op in src/server.py: "
                f"{missing}. Decorate them so the version-on-mutate hook fires."
            ),
        )

    def test_decorator_pairs_with_mcp_tool(self) -> None:
        """Every `@_destructive_op(X)` decorates `def X`, whatever `@mcp.tool(...)` above it says."""
        # Matched from the decorator down to the def, not from `@mcp.tool()`
        # down: a table-driven tool is registered as `@mcp.tool(description=...)`,
        # and a pattern that wanted the empty parentheses skipped such a tool
        # without checking it.
        pattern = re.compile(
            r"@_destructive_op\(\"(?P<tool>[a-z_]+)\"\)\s*\n(?:@[^\n]*\n)*def\s+(?P<fn>[a-z_]+)",
            re.MULTILINE,
        )
        matches = list(pattern.finditer(self.source))
        self.assertEqual(len(matches), len(re.findall(r"^@_destructive_op\(", self.source, re.MULTILINE)),
                         "a @_destructive_op was not matched to its function, so it was not checked")
        for match in matches:
            self.assertIn(
                match.group("fn"), (match.group("tool"), f"_{match.group('tool')}_sync"),
                msg=(
                    f"@_destructive_op(\"{match.group('tool')}\") sits above "
                    f"def {match.group('fn')}(...) — the function must be the tool "
                    f"or its `_<tool>_sync` body."
                ),
            )

    def test_destructive_op_only_on_registered_tools(self) -> None:
        """Reject `@_destructive_op(X)` for X not in the registry."""
        pattern = re.compile(
            r"@_destructive_op\(\"(?P<tool>[a-z_]+)\"\)",
            re.MULTILINE,
        )
        unregistered: list[str] = []
        for match in pattern.finditer(self.source):
            tool = match.group("tool")
            if tool not in DESTRUCTIVE_ACTIONS_BY_TOOL:
                unregistered.append(tool)
        self.assertFalse(
            unregistered,
            msg=(
                "These tools are decorated but have no entry in "
                f"DESTRUCTIVE_ACTIONS_BY_TOOL: {unregistered}. Either add the "
                "actions to the registry or remove the decorator."
            ),
        )


if __name__ == "__main__":
    unittest.main()
