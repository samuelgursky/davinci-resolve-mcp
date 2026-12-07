"""Every action edit_engine advertises is described in its docstring.

The docstring is the only place a client reads an action's parameters. An
action that is advertised but not described can be called, but not called
correctly, so a new action must not ship without its line.
"""

import ast
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.utils import tool_action_index  # noqa: E402


def _docstring(name):
    tree = ast.parse((PROJECT_ROOT / "src" / "server.py").read_text(encoding="utf-8"))
    fn = next(node for node in tree.body
              if isinstance(node, ast.FunctionDef) and node.name == name)
    return ast.get_docstring(fn) or ""


class EditEngineDocstringTest(unittest.TestCase):

    def test_every_advertised_action_has_a_line(self):
        doc = _docstring("edit_engine")
        lines = [line.strip() for line in doc.splitlines()]
        missing = []
        for action in tool_action_index.TOOL_ACTIONS["edit_engine"]:
            described = any(
                line.startswith(f"- {action}(") or f"/ {action}(" in line
                for line in lines
            )
            if not described:
                missing.append(action)
        self.assertEqual(missing, [], "edit_engine actions with no docstring line")

    def test_the_index_lists_edit_engine(self):
        self.assertIn("plan_report", tool_action_index.TOOL_ACTIONS["edit_engine"])


if __name__ == "__main__":
    unittest.main()
