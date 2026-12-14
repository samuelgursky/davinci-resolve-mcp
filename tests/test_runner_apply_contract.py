"""The offline runner's apply contract must name actions that exist and arguments they read.

`resolve-advanced/server/runner-apply-contract.mjs` tells an orchestrator which
calls carry out a pipeline stage. It is written in Node and describes the Python
live server, so nothing connected the two: it carried a note saying "VERIFY
against the live server's real action names/args", and it never was. Of eleven
mappings, three named an action that exists and all three passed arguments the
handler does not read. `render.add_job` was handed the deliverables and their QC
specs and queued whatever render settings were current.

This test is that verification, run on every commit. It reads the contract's own
declared list (`CONTRACT_ACTIONS`), and for each entry:

- finds `tool.action` in the server that owns it, live or advanced;
- for an action the contract can emit as executable, checks every argument key
  it sends is one the handler's own branch reads.

The Node suite checks the other half: that everything the contract emits is in
that declared list.
"""

import ast
import json
import re
import subprocess
import unittest
from pathlib import Path

from tests.test_managed_install_sync import NODE, requires_node

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "resolve-advanced" / "server" / "runner-apply-contract.mjs"
ADVANCED_TOOLS = ROOT / "resolve-advanced" / "server" / "tools"
SERVER = ROOT / "src" / "server.py"


def _live_tool_sources():
    """{tool name: source of its function} for every top-level function in server.py."""
    source = SERVER.read_text(encoding="utf-8")
    tree = ast.parse(source)
    return {
        node.name: ast.get_source_segment(source, node)
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _live_branch(tool_source, action):
    """The text of one `action == "x"` branch, up to the next branch. None if absent."""
    match = re.search(rf'action == ["\']{re.escape(action)}["\']\s*:', tool_source)
    if not match:
        return None
    rest = tool_source[match.end():]
    # `\s`, not `\b`: there is no word boundary between `==` and the space
    # after it, so `\b` never ended a branch and every "branch" ran to the end
    # of the tool, where some later action reads almost any key.
    following = re.search(r'\n\s*(?:el)?if action (?:==|in)\s', rest)
    return rest[: following.start()] if following else rest


def _reads_key(branch, key):
    return re.search(rf'p\[["\']{re.escape(key)}["\']\]|p\.get\(\s*["\']{re.escape(key)}["\']', branch) is not None


def _advanced_has_action(tool, action):
    path = ADVANCED_TOOLS / f"{tool}.mjs"
    if not path.is_file():
        return False
    return re.search(rf"action === ['\"]{re.escape(action)}['\"]", path.read_text(encoding="utf-8")) is not None


@requires_node
class RunnerApplyContractTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        script = (
            f"import({json.dumps(CONTRACT.as_uri())})"
            ".then((m) => process.stdout.write(JSON.stringify(m.CONTRACT_ACTIONS)))"
        )
        proc = subprocess.run(
            [NODE, "--input-type=module", "-e", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=60, check=False, cwd=str(ROOT / "resolve-advanced"))
        if proc.returncode != 0:
            raise AssertionError(f"could not load the apply contract: {proc.stderr[-800:]}")
        cls.declared = json.loads(proc.stdout)
        cls.live = _live_tool_sources()

    def test_the_contract_declares_something_to_check(self):
        self.assertGreaterEqual(len(self.declared), 6)
        self.assertTrue(any(entry["argKeys"] for entry in self.declared),
                        "no executable action is declared, so the argument check below checks nothing")

    def test_every_named_action_exists_on_the_server_that_owns_it(self):
        for entry in self.declared:
            tool, action = entry["action"].split(".", 1)
            with self.subTest(stage=entry["stage"], action=entry["action"]):
                if entry["server"] == "live":
                    self.assertIn(tool, self.live, f"the live server has no tool named {tool!r}")
                    self.assertIsNotNone(
                        _live_branch(self.live[tool], action),
                        f"the live {tool} tool has no {action!r} action")
                elif entry["server"] == "advanced":
                    self.assertTrue(
                        _advanced_has_action(tool, action),
                        f"the advanced {tool} tool has no {action!r} action")
                else:
                    self.fail(f"{entry['action']} names no server")

    def test_every_argument_an_executable_action_sends_is_read_by_its_handler(self):
        for entry in self.declared:
            if entry["server"] != "live" or not entry["argKeys"]:
                continue
            tool, action = entry["action"].split(".", 1)
            branch = _live_branch(self.live[tool], action)
            for key in entry["argKeys"]:
                with self.subTest(action=entry["action"], argument=key):
                    self.assertTrue(
                        _reads_key(branch, key),
                        f"the contract sends {key!r} to {entry['action']}, whose handler does not read it")

    def test_the_arguments_the_old_contract_sent_are_the_ones_this_check_rejects(self):
        # The control: the check has to be able to say no. These are the exact
        # mismatches that shipped.
        import_branch = _live_branch(self.live["media_pool"], "import_timeline")
        self.assertFalse(_reads_key(import_branch, "xml"))
        self.assertFalse(_reads_key(import_branch, "pathMaps"))
        add_job = _live_branch(self.live["render"], "add_job")
        self.assertFalse(_reads_key(add_job, "deliverables"))
        self.assertFalse(_reads_key(add_job, "qc"))
        self.assertIsNone(_live_branch(self.live["media_storage"], "copy_verify"))
        self.assertIsNone(_live_branch(self.live["timeline"], "auto_sync_audio"))
        self.assertNotIn("fairlight", self.live)
        self.assertNotIn("offline_ref", self.live)

    def test_every_key_a_carried_look_sends_is_read_by_the_apply(self):
        script = (
            f"import({json.dumps((ROOT / 'resolve-advanced' / 'server' / 'season-look.mjs').as_uri())})"
            ".then((m) => process.stdout.write(JSON.stringify(m.CARRY_ARG_KEYS)))"
        )
        proc = subprocess.run(
            [NODE, "--input-type=module", "-e", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=60, check=False, cwd=str(ROOT / "resolve-advanced"))
        self.assertEqual(proc.returncode, 0, proc.stderr[-800:])
        handler = self.live["_safe_apply_drx"] + self.live["_color_graph_from_params"]
        for key in json.loads(proc.stdout):
            with self.subTest(argument=key):
                self.assertTrue(_reads_key(handler, key))
        # The names it used to send, which the handler ignores.
        for key in ("drxPath", "group", "gradeMode"):
            self.assertFalse(_reads_key(handler, key))

    def test_add_job_is_not_what_the_deliver_stage_names(self):
        # It takes no settings: naming it for a deliverable queues the wrong render.
        self.assertNotIn("render.add_job", [entry["action"] for entry in self.declared])


if __name__ == "__main__":
    unittest.main()
