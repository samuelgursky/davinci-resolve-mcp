"""A Resolve this server launches must not stay tied to the server (#432).

Over stdio, the server's stdin and stdout are the JSON-RPC stream and the MCP
client usually holds the other end of its stderr pipe. Resolve keeps running
after the client restarts and replaces the server. The launches redirected
stdin and stdout only, so a Resolve started by the server still held the old
server's stderr pipe (whose reader was gone) and shared its session. Reported
on Linux Studio 21.2.1: after an MCP restart, that Resolve kept rendering but
refused every new scripting connection until it was relaunched.

The control panel and HTTP server launches already detach fully: DEVNULL on
all three streams and their own session. These tests hold every Resolve launch
to the same rule, through one helper, `proc.launch_detached`.
"""

import ast
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from src.utils import proc

REPO = Path(__file__).resolve().parents[1]

#: Every function that starts the Resolve application, by file.
RESOLVE_LAUNCHERS = {
    "src/server.py": "_launch_resolve",
    "src/granular/common.py": "_launch_resolve",
    "src/utils/app_control.py": "restart_resolve_app",
}


def _calls(func_node):
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call):
            f = node.func
            yield f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)


class LaunchDetachedOptions(unittest.TestCase):
    def test_no_stream_is_inherited_and_the_child_gets_its_own_session(self):
        with mock.patch.object(proc.subprocess, "Popen") as popen:
            proc.launch_detached(("/x/Resolve", "-nogui"))
        (command,), options = popen.call_args
        self.assertEqual(command, ["/x/Resolve", "-nogui"])
        for stream in ("stdin", "stdout", "stderr"):
            self.assertIs(options.get(stream), subprocess.DEVNULL, stream)
        self.assertTrue(options.get("close_fds"))
        if os.name == "nt":
            self.assertTrue(options["creationflags"] & 0x200)  # CREATE_NEW_PROCESS_GROUP
            self.assertTrue(options["creationflags"] & 0x8)    # DETACHED_PROCESS
        else:
            self.assertTrue(options.get("start_new_session"))


@unittest.skipIf(os.name == "nt", "sessions and /dev/null are the POSIX half")
class LaunchDetachedForReal(unittest.TestCase):
    """Starts a real child through the helper, from a parent whose stderr is a
    pipe (as under an MCP client), and asks the child what it holds."""

    def test_child_holds_none_of_the_parents_streams_and_leaves_its_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = os.path.join(tmp, "report.txt")
            child = textwrap.dedent(f"""
                import os
                null = os.stat(os.devnull)
                same = [os.fstat(fd).st_ino == null.st_ino and os.fstat(fd).st_dev == null.st_dev
                        for fd in (0, 1, 2)]
                with open({report!r}, "w", encoding="utf-8") as out:
                    out.write(f"{{os.getsid(0)}} {{all(same)}}")
            """)
            parent = textwrap.dedent(f"""
                import os, sys
                sys.path.insert(0, {str(REPO)!r})
                from src.utils.proc import launch_detached
                launch_detached([sys.executable, "-c", {child!r}]).wait()
                print(os.getsid(0))
            """)
            result = subprocess.run(
                [sys.executable, "-c", parent],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            parent_sid = int(result.stdout.strip())
            with open(report, encoding="utf-8") as handle:
                child_sid, all_null = handle.read().split()
        self.assertNotEqual(int(child_sid), parent_sid)
        self.assertEqual(all_null, "True")


class EveryResolveLaunchIsDetached(unittest.TestCase):
    def test_each_launcher_uses_the_helper_and_spawns_nothing_itself(self):
        for rel, name in RESOLVE_LAUNCHERS.items():
            with self.subTest(file=rel):
                tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
                funcs = [n for n in ast.walk(tree)
                         if isinstance(n, ast.FunctionDef) and n.name == name]
                self.assertEqual(len(funcs), 1, f"{rel}: {name} not found once")
                calls = set(_calls(funcs[0]))
                self.assertIn("launch_detached", calls)
                self.assertNotIn("Popen", calls)


if __name__ == "__main__":
    unittest.main()
