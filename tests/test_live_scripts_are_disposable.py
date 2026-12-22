"""Live scripts run against whatever Resolve the user has open.

They must create and delete projects through `DisposableProject`, stop only a Resolve
they started (`LaunchedResolve`), and delete only folders they made. This reads every
live script and fails on a direct call. Each exception is listed below with its reason.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from typing import List, Set, Tuple

REPO = Path(__file__).resolve().parent.parent

PROJECT_CALLS = {"CreateProject", "DeleteProject", "CloseProject", "ImportProject", "RestoreProject"}
TOOL_ACTIONS = {"create", "close", "delete", "import_project", "safe_project_create", "safe_project_delete"}
KILLERS = ("pkill", "killall", "taskkill")

#: (file, call): why this one is allowed to be direct.
ALLOWED = {
    ("scripts/bisect_headless_hang.py", "CreateProject"): "each call is a suspect and is timed on its own; unique name",
    ("scripts/bisect_headless_hang.py", "CloseProject"): "runs only after checking the open project is ours",
    ("scripts/bisect_headless_hang.py", "DeleteProject"): "deletes the unique name it created",
    ("scripts/mode_matrix_worker.py", "CloseProject"): "runs only after is_current()",
    ("scripts/mode_matrix.py", "Quit"): "run by LaunchedResolve.stop, after it has checked the process",
    ("tests/live_fuse_smoke.py", "Quit"): "run by LaunchedResolve.stop, after it has checked the process",
    ("scripts/resolve_headless.py", "Quit"): "the stop command; refuses a Resolve with a UI unless told --gui",
    ("scripts/resolve_headless.py", "kill"): "the stop --force command, behind the same refusal",
    ("src/utils/probe_catalogue.py", "CreateProject"): "the probe measures this call; unique name",
    ("src/utils/probe_catalogue.py", "CloseProject"): "the probe measures this call, inside a disposable project",
    ("src/utils/probe_catalogue.py", "DeleteProject"): "the probe measures this call on the name it created",
    ("src/utils/probe_catalogue.py", "delete_project_safely"): "deletes the unique names its probes created",
    ("src/utils/project_lifecycle_live_probe.py", "safe_project_create"): "the probe tests this tool; DisposableProject checks around it",
    ("src/utils/project_lifecycle_live_probe.py", "safe_project_delete"): "the probe tests this tool on copies it imported",
    ("scripts/roundtrip_matrix.py", "rmtree"): "an export bundle it writes inside its own fixture folder",
    ("scripts/roundtrip_rich.py", "rmtree"): "an export bundle it writes inside its own fixture folder",
    ("scripts/mode_matrix_worker.py", "rmtree"): "the temp folder made in Context",
    ("scripts/install_resolve_bridge.py", "rmtree"): "--remove-lua-bridge: the fixed lua-bridge folder in the server's private state",
    ("scripts/relink_moved_media.py", "rmtree"): "an export bundle inside its marked folder",
}


def live_files() -> List[Path]:
    return sorted([*REPO.glob("scripts/*.py"), *REPO.glob("tests/live_*.py"),
                   *REPO.glob("src/utils/*_live_probe.py"), REPO / "src/utils/probe_catalogue.py"])


def _last_name(node: ast.AST) -> str:
    return getattr(node, "attr", None) or getattr(node, "id", "")


def _temp_names(tree: ast.AST) -> Set[str]:
    """Variables and attributes whose every value comes from tempfile.mkdtemp()."""
    good: Set[str] = set()
    bad: Set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            continue
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            made = any(isinstance(n, ast.Call) and _last_name(n.func) == "mkdtemp" for n in ast.walk(node.value))
            if isinstance(node.value, ast.Constant) and node.value.value is None:
                continue
            (good if made else bad).add(ast.unparse(target))
    return good - bad


def direct_calls(source: str) -> List[Tuple[int, str]]:
    tree = ast.parse(source)
    temp = _temp_names(tree)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # Code passed to `python -c`, and a kill by name.
            if ".Quit()\n" in node.value and "scriptapp(" not in node.value.split("\n")[0]:
                found.append((node.lineno, "Quit"))
            if node.value in KILLERS or (node.value.split(" ")[0] in KILLERS and len(node.value) < 60):
                found.append((node.lineno, node.value.split(" ")[0]))
        if not isinstance(node, ast.Call):
            continue
        name = _last_name(node.func)
        first = node.args[0] if node.args else None
        if name in PROJECT_CALLS or name == "Quit":
            found.append((node.lineno, name))
        elif name == "kill" and isinstance(node.func, ast.Attribute) and _last_name(node.func.value) == "os":
            found.append((node.lineno, "kill"))
        elif name == "project_manager" and isinstance(first, ast.Constant) and first.value in TOOL_ACTIONS:
            found.append((node.lineno, first.value))
        elif name == "delete_project_safely":
            found.append((node.lineno, name))
        elif name == "rmtree" and (first is None or ast.unparse(first) not in temp):
            found.append((node.lineno, "rmtree"))
    return found


class LiveScriptsAreDisposable(unittest.TestCase):
    def test_no_live_script_handles_projects_or_processes_directly(self):
        problems, used = [], set()
        for path in live_files():
            rel = path.relative_to(REPO).as_posix()
            for line, call in direct_calls(path.read_text(encoding="utf-8")):
                if (rel, call) in ALLOWED:
                    used.add((rel, call))
                else:
                    problems.append(f"{rel}:{line} {call}")
        self.assertEqual(problems, [], "use DisposableProject, LaunchedResolve or make_disposable_dir")
        self.assertEqual(set(ALLOWED) - used, set(), "these exceptions are no longer needed")

    def test_it_catches_each_pattern(self):
        for source, call in (
            ("pm.CreateProject('x')", "CreateProject"),
            ("pm.CloseProject(pm.GetCurrentProject())", "CloseProject"),
            ("step('d', lambda: pm.DeleteProject(n))", "DeleteProject"),
            ("server.project_manager('delete', {'name': n})", "delete"),
            ("delete_project_safely(pm, n)", "delete_project_safely"),
            ("handle.Quit()", "Quit"),
            ("subprocess.run(['pkill', '-9', '-f', 'MacOS/Resolve'])", "pkill"),
            ("os.system('killall Resolve')", "killall"),
            ("os.kill(pid, 9)", "kill"),
            ("shutil.rmtree(output_dir / 'renders')", "rmtree"),
            ("d = Path.home() / 'Movies'\nshutil.rmtree(d)", "rmtree"),
            ("d = tempfile.mkdtemp()\nd = args.out\nshutil.rmtree(d)", "rmtree"),
        ):
            with self.subTest(source=source):
                self.assertEqual([c for _, c in direct_calls(source)], [call])

    def test_it_allows_the_safe_forms(self):
        for source in (
            "with DisposableProject(resolve, 'X') as scratch:\n    scratch.project.GetMediaPool()",
            "d = Path(tempfile.mkdtemp(prefix='x'))\nshutil.rmtree(d, ignore_errors=True)",
            "self.work = Path(tempfile.mkdtemp())\nshutil.rmtree(self.work)",
            "proc.kill()",
            "server.project_manager('save')",
        ):
            with self.subTest(source=source):
                self.assertEqual(direct_calls(source), [])

    def test_the_scan_sees_the_files(self):
        self.assertGreater(len(live_files()), 50)


if __name__ == "__main__":
    unittest.main()
