"""Work that ran out of time leaves no program behind and writes nothing later."""
import ast
import json
import os
import shlex
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src import server
from src.utils import analysis_caps, bounded_work, media_analysis, proc, sync_detection, transport_provider

SRC = Path(__file__).resolve().parent.parent / "src"
HANG = 30
STARTED = 6  # long enough for two programs to start on a busy machine


def parent_of(child_code):
    """argv of a program that runs `child_code` in a program of its own, as a Windows ffmpeg shim does."""
    return [sys.executable, "-c", f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child_code!r}])"]


class TimedOutCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name
        self.ready = os.path.join(self.dir, "ready")
        self.late = os.path.join(self.dir, "late")
        self.go = os.path.join(self.dir, "go")
        # Says that it runs, then writes `late` once told to, unless it is ended first.
        self.child = (f"import os, time\nopen({self.ready!r}, 'w', encoding='utf-8').close()\n"
                      f"while not os.path.exists({self.go!r}): time.sleep(0.05)\n"
                      f"open({self.late!r}, 'w', encoding='utf-8').close()")

    def assert_child_ended(self):
        self.assertTrue(os.path.exists(self.ready), "the child never ran, so nothing was tested")
        open(self.go, "w", encoding="utf-8").close()
        time.sleep(2)
        self.assertFalse(os.path.exists(self.late), "the child went on working")


class ProgramTests(TimedOutCase):
    def test_a_transport_provider_is_ended_with_its_children(self):
        env = {transport_provider.ENV: json.dumps(parent_of(self.child))}
        with mock.patch.dict(os.environ, env):
            answer = transport_provider.call([], timeout=STARTED)
        self.assertEqual(answer["code"], "PROVIDER_TIMEOUT")
        self.assert_child_ended()

    def test_a_program_that_ends_in_time_answers_as_before(self):
        code = "import sys; print(sys.stdin.read().upper()); sys.exit(3)"
        done = proc.safe_run([sys.executable, "-c", code], input="abc", capture_output=True, text=True,
                             encoding="utf-8", timeout=HANG)
        self.assertEqual((done.stdout.strip(), done.returncode), ("ABC", 3))
        with self.assertRaises(proc.subprocess.CalledProcessError):
            proc.safe_run([sys.executable, "-c", "import sys; sys.exit(3)"], timeout=HANG, check=True)

    def test_the_wait_for_the_pipes_ends_even_when_the_kill_fails(self):
        with mock.patch.object(bounded_work, "kill_process_tree"), \
                mock.patch.object(bounded_work, "DRAIN_SECONDS", 0.2), \
                self.assertRaises(proc.subprocess.TimeoutExpired):
            started = time.monotonic()
            proc.safe_run([sys.executable, "-c", "import time; time.sleep(8)"], capture_output=True, timeout=0.2)
        self.assertLess(time.monotonic() - started, 7)


    def test_every_runner_that_takes_any_program_ends_its_children(self):
        hook = SimpleNamespace(command=shlex.join(parent_of(self.child)), name="h")
        runners = {
            "sync_detection": lambda: sync_detection._run_json(parent_of(self.child), STARTED),
            "spec hook": lambda: server._make_spec_hook_runner(timeout=STARTED)(hook),
        }
        if os.name == "nt":
            del runners["spec hook"]  # shlex.join quotes for a POSIX shell
        for name, run in runners.items():
            with self.subTest(name):
                for path in (self.ready, self.go, self.late):
                    if os.path.exists(path):
                        os.remove(path)
                run()
                self.assert_child_ended()


#: Programs that answer at once and start nothing of their own.
SHORT_PROGRAMS = {"ps", "lsof", "git", "osascript", "powershell", "powershell.exe", "tasklist", "wmic", "icacls",
                  "wmctrl", "xdotool"}
#: The same, where the program is not a literal in the call: file and function.
SHORT_CALLS = {
    ("src/utils/resolve_runtime.py", "_process_table"),
    ("src/server.py", "_find_luac"), ("src/server.py", "_validate_lua_syntax"),
    ("src/analysis_dashboard.py", "_launch_claude_code_terminal"), ("src/analysis_dashboard.py", "_native_directory_picker"),
}


def plain_runs_with_a_limit(source):
    """(line, function, program) of each subprocess call whose limit ends only the program itself."""
    found = []

    def walk(node, function):
        for child in ast.iter_child_nodes(node):
            inside = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and child.func.attr in ("run", "call", "check_call", "check_output", "communicate")
                    and any(word.arg == "timeout" for word in child.keywords)
                    and (child.func.attr == "communicate" or getattr(child.func.value, "id", "") in
                         ("subprocess", "_subprocess", "sp"))):
                argv = child.args[0] if child.args else None
                first = argv.elts[0] if isinstance(argv, (ast.List, ast.Tuple)) and argv.elts else None
                found.append((child.lineno, inside, first.value if isinstance(first, ast.Constant) else None))
            walk(child, inside)

    walk(ast.parse(source), "")
    return found


class LimitGuardTest(unittest.TestCase):
    def test_a_long_program_with_a_limit_goes_through_safe_run(self):
        offenders = []
        for path in sorted(SRC.rglob("*.py")):
            name = path.relative_to(SRC.parent).as_posix()
            if name in ("src/utils/bounded_work.py", "src/utils/media_analysis.py"):
                continue  # the two places that end the whole tree themselves
            offenders += [f"{name}:{line} ({function})" for line, function, program
                          in plain_runs_with_a_limit(path.read_text(encoding="utf-8"))
                          if program not in SHORT_PROGRAMS and (name, function) not in SHORT_CALLS]
        self.assertEqual(offenders, [], "subprocess.run ends only the program, not what it started: use "
                                        "src.utils.proc.safe_run, or add a short program to the list here")

    def test_the_guard_sees_a_new_offender(self):
        source = ("def a():\n    subprocess.run(['ffmpeg', '-i', x], timeout=5)\n"
                  "def b():\n    safe_run(['ffmpeg'], timeout=5)\n"
                  "def c():\n    subprocess.run(['ps'], timeout=5)\n")
        self.assertEqual(plain_runs_with_a_limit(source), [(2, "a", "ffmpeg"), (6, "c", "ps")])


class JobTests(TimedOutCase):
    def run_out_of_time(self, work, limit=STARTED):
        with self.assertRaises(analysis_caps.WallClockTimeout):
            analysis_caps.run_with_timeout(work, limit)

    def artifacts(self):
        return {"transcript_json": os.path.join(self.dir, "transcript.json"),
                "transcript_srt": os.path.join(self.dir, "transcript.srt"),
                "analysis_json": os.path.join(self.dir, "analysis.json")}

    def text(self):
        with open(os.path.join(self.dir, "transcript.json"), encoding="utf-8") as handle:
            return json.load(handle)["text"]

    def test_a_slow_worker_that_ends_after_a_newer_one_does_not_replace_its_result(self):
        artifacts, go, ended, refused = self.artifacts(), threading.Event(), threading.Event(), []

        def slow():
            go.wait(HANG)
            try:
                media_analysis._write_transcript_artifacts({"text": "old", "segments": []}, artifacts)
            except bounded_work.WorkAbandoned as exc:
                refused.append(exc)
            ended.set()

        self.run_out_of_time(slow, 0.05)
        analysis_caps.run_with_timeout(media_analysis._write_transcript_artifacts, HANG,
                                       {"text": "new", "segments": []}, artifacts)
        go.set()
        self.assertTrue(ended.wait(HANG))
        self.assertEqual(self.text(), "new")
        self.assertEqual(len(refused), 1)

    def test_the_programs_of_a_job_are_ended_with_their_children(self):
        self.run_out_of_time(lambda: media_analysis._run_command(parent_of(self.child), timeout=HANG))
        self.assert_child_ended()

    def test_a_job_out_of_time_starts_no_further_program(self):
        go, answers = threading.Event(), []

        def slow():
            go.wait(HANG)
            try:
                media_analysis._run_command([sys.executable, "-c", self.child], timeout=HANG)
            except bounded_work.WorkAbandoned as exc:
                answers.append(exc)

        before = set(threading.enumerate())
        self.run_out_of_time(slow, 0.05)
        worker = (set(threading.enumerate()) - before).pop()
        go.set()
        worker.join(HANG)
        self.assertEqual(len(answers), 1)
        self.assertFalse(os.path.exists(self.ready))

    def test_a_provider_is_not_pointed_at_the_transcript_itself(self):
        """It may write its answer there after the request was given up."""
        asked = []

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                asked.append(body["output_path"])
                asked.append(os.path.isdir(os.path.dirname(body["output_path"])))
                data = b'{"text": "hello", "segments": []}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        artifacts = self.artifacts()
        with mock.patch.object(media_analysis, "_http_provider_endpoint",
                               return_value=f"http://127.0.0.1:{server.server_port}/stt"):
            out = media_analysis._transcribe_with_http_provider("clip.mov", artifacts, {}, {"id": "x", "label": "X"})
        thread.join(HANG)
        self.assertTrue(out["success"], out)
        self.assertEqual(self.text(), "hello")
        path, folder_was_there = asked
        self.assertNotEqual(os.path.dirname(path), self.dir)
        self.assertTrue(folder_was_there)
        self.assertFalse(os.path.exists(os.path.dirname(path)))


class GuardTests(unittest.TestCase):
    def test_every_job_with_a_time_limit_is_known(self):
        """A new caller has to write its results under writing_results(), then be named here."""
        callers = set()
        for path in SRC.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.FunctionDef):
                    for call in ast.walk(node):
                        if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "run_with_timeout":
                            callers.add((path.relative_to(SRC).as_posix(), node.name))
        self.assertEqual(callers, {("utils/media_analysis.py", "_transcribe")})


if __name__ == "__main__":
    unittest.main()
