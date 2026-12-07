"""The generated per-tool action index, and the schema the server builds from it.

`src/utils/tool_action_index.py` is generated from `src/server.py`. The server
advertises each tool's actions in the tool's schema from it, so a stale index
means a client is told about an action that is gone, or not told about one that
exists. These tests fail when it is stale, and check what a client is sent.
"""

import ast
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import gen_tool_action_index as generator  # noqa: E402
from src.utils import tool_action_index  # noqa: E402
from src.utils.action_registry import advertised_actions_in_source  # noqa: E402


class ToolActionIndexTest(unittest.TestCase):

    def test_the_index_is_up_to_date(self):
        self.assertEqual(
            generator.INDEX.read_text(encoding="utf-8"), generator.render(generator.current_actions()),
            "src/utils/tool_action_index.py is stale. Run: python scripts/gen_tool_action_index.py")

    def test_the_command_line_check_agrees(self):
        self.assertEqual(generator.main(["--check"]), 0)
        with mock.patch.object(generator, "current_actions", return_value={"timeline": ["only_this"]}):
            self.assertEqual(generator.main(["--check"]), 1)

    def test_the_module_holds_what_the_generator_reads(self):
        self.assertEqual(tool_action_index.TOOL_ACTIONS, generator.current_actions())

    def test_nearly_every_tool_has_a_list(self):
        # A tool whose list cannot be read as literals is left out on purpose.
        # That set should not grow without someone noticing.
        tree = ast.parse(generator.SERVER.read_text(encoding="utf-8"))
        tools = [node.name for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and any(ast.unparse(d).startswith("mcp.tool") for d in node.decorator_list)]
        without = sorted(set(tools) - set(tool_action_index.TOOL_ACTIONS))
        self.assertEqual(without, [])

    def test_timeline_versioning_list_matches_its_dispatch(self):
        # Its list is written out by hand in the _unknown call; hold it to the
        # `action == "..."` branches so a new action cannot go unadvertised.
        tree = ast.parse(generator.SERVER.read_text(encoding="utf-8"))
        fn = next(node for node in tree.body
                  if isinstance(node, ast.FunctionDef) and node.name == "timeline_versioning")
        dispatched = sorted({
            node.comparators[0].value for node in ast.walk(fn)
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name)
            and node.left.id == "action" and isinstance(node.ops[0], ast.Eq)
            and isinstance(node.comparators[0], ast.Constant)
        })
        self.assertEqual(sorted(tool_action_index.TOOL_ACTIONS["timeline_versioning"]), dispatched)

    def test_lists_have_no_repeats_and_no_blanks(self):
        for tool, actions in tool_action_index.TOOL_ACTIONS.items():
            with self.subTest(tool=tool):
                self.assertEqual(len(actions), len(set(actions)))
                self.assertTrue(all(isinstance(a, str) and a for a in actions))

    def test_the_reader_takes_a_table_or_an_unknown_list(self):
        source = (
            'T = ActionTable("tabled", (Action("a", _a), Action("b", _b)))\n'
            'NAMES = ["x", "y"]\n'
            '@mcp.tool()\n'
            'def tabled(action, params=None):\n    return T.run(action, {}, unknown=_unknown)\n'
            '@mcp.tool()\n'
            'def listed(action, params=None):\n    return _unknown(action, [*NAMES, "z", "x"])\n'
            '@mcp.tool()\n'
            'def unreadable(action, params=None):\n    return _unknown(action, compute())\n'
            'def not_a_tool(action):\n    return _unknown(action, ["q"])\n')
        self.assertEqual(advertised_actions_in_source(ast.parse(source)),
                         {"tabled": ["a", "b"], "listed": ["x", "y", "z"]})


class AdvertisedSchemaTest(unittest.TestCase):
    """What a client receives in tools/list."""

    @classmethod
    def setUpClass(cls):
        import src.server as server

        cls.server = server
        cls.tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}

    def test_each_tool_lists_its_actions_and_still_takes_any_string(self):
        for name, actions in tool_action_index.TOOL_ACTIONS.items():
            with self.subTest(tool=name):
                prop = self.tools[name].inputSchema["properties"]["action"]
                branches = prop["anyOf"]
                self.assertEqual([b for b in branches if "enum" in b][0]["enum"], actions)
                self.assertIn({"type": "string"}, branches,
                              "a bare enum would have a wrong name rejected before the server could answer")

    def test_every_tool_advertises_its_actions(self):
        self.assertEqual(sorted(self.tools), sorted(tool_action_index.TOOL_ACTIONS))
        for name, tool in self.tools.items():
            with self.subTest(tool=name):
                branches = tool.inputSchema["properties"]["action"].get("anyOf") or []
                self.assertTrue([b for b in branches if "enum" in b], f"{name} advertises no action enum")

    def test_a_client_that_validates_first_still_sends_a_wrong_action(self):
        # The server never validates a call against this schema, so calling the
        # tool proves nothing. A client may: validate the way a strict one would.
        # A wrong name has to pass, or that client refuses to send it and the
        # caller never sees the server's reply listing the valid actions.
        import copy

        import jsonschema

        schema = self.tools["knowledge"].inputSchema
        jsonschema.validate({"action": "not_an_action"}, schema)
        jsonschema.validate({"action": "topics", "params": {"category": "guide"}}, schema)
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate({"action": 7}, schema)
        # The control: with the enum alone, the same wrong name is refused.
        bare = copy.deepcopy(schema)
        bare["properties"]["action"] = [b for b in schema["properties"]["action"]["anyOf"] if "enum" in b][0]
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate({"action": "not_an_action"}, bare)

    def test_the_reply_to_a_wrong_action_names_the_valid_ones(self):
        result = asyncio.run(self.server.mcp.call_tool("knowledge", {"action": "not_an_action"}))
        text = repr(result)
        self.assertIn("Unknown action 'not_an_action'", text)
        self.assertIn("topics", text)

    def test_advertising_twice_changes_nothing(self):
        before = {name: tool.inputSchema["properties"]["action"] for name, tool in self.tools.items()}
        self.server._advertise_tool_actions(self.server.mcp)
        after = {tool.name: tool.inputSchema["properties"]["action"]
                 for tool in asyncio.run(self.server.mcp.list_tools())}
        self.assertEqual(before, after)

    def test_the_import_stand_in_is_skipped_quietly(self):
        from src.utils import mcp_import_stubs

        stub_class = type("FastMCP", (), {"__module__": mcp_import_stubs.__name__})
        with self.assertNoLogs("resolve-mcp", level="WARNING"):
            self.assertEqual(self.server._advertise_tool_actions(stub_class()), 0)

    def test_it_works_on_a_fresh_server_from_the_installed_sdk(self):
        from mcp.server.fastmcp import FastMCP

        app = FastMCP("advertise-shape")

        @app.tool()
        def knowledge(action: str, params: dict = None) -> dict:  # same name as an indexed tool
            return {}

        @app.tool()
        def unindexed(action: str) -> dict:
            return {}

        self.assertEqual(self.server._advertise_tool_actions(app), 1)
        listed = {tool.name: tool for tool in asyncio.run(app.list_tools())}
        self.assertEqual(
            [b for b in listed["knowledge"].inputSchema["properties"]["action"]["anyOf"] if "enum" in b][0]["enum"],
            tool_action_index.TOOL_ACTIONS["knowledge"])
        self.assertEqual(listed["unindexed"].inputSchema["properties"]["action"]["type"], "string")

    def test_an_sdk_that_hides_its_tools_is_reported(self):
        with self.assertLogs("resolve-mcp", level="WARNING") as logs:
            self.assertEqual(self.server._advertise_tool_actions(object()), 0)
        self.assertTrue(any("NOT advertised" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
