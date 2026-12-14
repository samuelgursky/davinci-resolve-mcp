"""The installed launcher, run as Resolve runs it: from disk, with `resolve` in scope."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import shutil
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from src.utils import resolve_bridge_client as rbc
from tests.test_bridge_requests import scratch_folder
from tests.test_resolve_bridge import TOKEN, FakeResolve

REPO = Path(__file__).resolve().parent.parent


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Path(scratch_folder(self))
        for name in ("resolve_bridge.py", "resolve_bridge_ops.py"):
            shutil.copy2(REPO / "src/utils" / name, self.runtime / name)
        self.config = {"host": "127.0.0.1", "port": free_port(), "token": TOKEN, "auth_clock_skew_seconds": 60}
        (self.runtime / "bridge.json").write_text(json.dumps(self.config), encoding="utf-8")
        os.chmod(self.runtime / "bridge.json", 0o600)
        saved = {name: sys.modules.get(name) for name in ("resolve_bridge", "resolve_bridge_ops")}
        path = list(sys.path)

        def restore():
            sys.path[:] = path
            for name, module in saved.items():
                sys.modules.pop(name, None)
                if module is not None:
                    sys.modules[name] = module
        self.addCleanup(restore)
        self.transport = rbc.BridgeTransport(self.config, timeout=10.0)
        self.addCleanup(self.transport.close)
        self.proxy = rbc.BridgeProxy(self.transport, "resolve", shape="resolve")
        self.addCleanup(self.shut_down)
        self.running = None

    def launch(self):
        def encoded(path):
            return base64.urlsafe_b64encode(str(path).encode("utf-8")).decode("ascii")

        source = (REPO / "scripts/resolve_bridge_launcher.py").read_text(encoding="utf-8")
        source = source.replace("@@RUNTIME_ROOT_B64@@", encoded(self.runtime))
        source = source.replace("@@CONFIG_PATH_B64@@", encoded(self.runtime / "bridge.json"))
        code = compile(source, "resolve_bridge_launcher", "exec")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            exec(code, {"__name__": "launcher", "resolve": FakeResolve()})

    def launch_blocking(self):
        self.running = threading.Thread(target=self.launch, daemon=True)
        self.running.start()
        self.wait_for_bridge()

    def wait_for_bridge(self):
        deadline = time.monotonic() + 10
        while True:
            try:
                return self.proxy.bridge_health()
            except rbc.BridgeUnavailable:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.02)

    def shut_down(self):
        try:
            self.proxy.bridge_shutdown()
        except (rbc.BridgeUnavailable, rbc.BridgeCallError):
            pass
        if self.running is not None:
            self.running.join(10)
            self.assertFalse(self.running.is_alive())

    def test_a_reload_brings_the_new_files_live(self):
        self.launch_blocking()
        ops = self.runtime / "resolve_bridge_ops.py"
        ops.write_text(ops.read_text(encoding="utf-8") + "\n# a newer version\n", encoding="utf-8")
        result = self.proxy.bridge_reload(timeout=10)
        self.assertTrue(result["reloaded"])
        self.assertTrue(result["runtime_changed"])
        self.assertFalse(result["matches_this_server"])

    def test_a_reload_of_the_same_files_says_nothing_changed(self):
        self.launch_blocking()
        result = self.proxy.bridge_reload(timeout=10)
        self.assertTrue(result["reloaded"])
        self.assertFalse(result["runtime_changed"])
        self.assertTrue(result["matches_this_server"])

    def test_a_reload_that_cannot_load_is_not_a_success(self):
        self.launch_blocking()
        ops = self.runtime / "resolve_bridge_ops.py"
        # Compiles, so it passes the check before the stop; fails when it runs.
        ops.write_text(ops.read_text(encoding="utf-8") + "\nraise RuntimeError('half an install')\n", encoding="utf-8")
        with self.assertRaises(rbc.BridgeCallError) as caught:
            self.proxy.bridge_reload(timeout=10)
        self.assertEqual(caught.exception.code, "reload_failed")
        self.assertIn("half an install", str(caught.exception))
        self.assertEqual(self.proxy.GetProductName(), "DaVinci Resolve")  # still serving

    def test_a_host_that_must_not_block_keeps_its_bridge(self):
        with mock.patch.object(sys, "executable", "/Applications/DaVinci Resolve.app/Contents/MacOS/Resolve"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.launch()  # returns at once, as Resolve's own interpreter needs
            self.assertTrue(self.wait_for_bridge()["connected"])
            self.assertTrue(self.proxy.bridge_reload(timeout=10)["reloaded"])
            self.proxy.bridge_shutdown()
            deadline = time.monotonic() + 10
            while any(t.name == "ResolveBridgeSupervisor" for t in threading.enumerate()):
                self.assertLess(time.monotonic(), deadline, "the bridge did not stop")
                time.sleep(0.02)


class HostExecutableTests(unittest.TestCase):
    def test_resolves_own_binary_is_recognised_on_every_system(self):
        from src.utils import resolve_bridge as rb

        for executable, inside in (
            (r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Resolve.exe", True),
            ("/opt/resolve/bin/resolve", True),
            (r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fuscript.exe", False),
            ("/opt/resolve/libs/Fusion/fuscript", False),
            (r"C:\Python312\python.exe", False),
        ):
            with self.subTest(executable=executable):
                model = rb._host_model(getppid=lambda: 1, process_name_of=lambda pid: "", self_executable=executable)
                self.assertEqual(model["model"] == "in_process", inside)


class InstalledSecretTests(unittest.TestCase):
    def test_the_runtime_copy_of_the_config_is_private_before_it_holds_the_token(self):
        # chmod does nothing on Windows, where the all-users folder is readable by
        # everybody; the private writer is what restricts the file there.
        import importlib.util
        from src.utils import private_state

        spec = importlib.util.spec_from_file_location("installer_under_test", REPO / "scripts/install_resolve_bridge.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        folder = Path(scratch_folder(self))
        config = folder / "config" / "bridge.json"
        target = folder / "Fusion" / "Scripts" / "Utility"
        target.mkdir(parents=True)
        with mock.patch.dict(os.environ, {installer.ENV_CONFIG_PATH: str(config)}), \
                mock.patch.object(private_state, "write_private_file", wraps=private_state.write_private_file) as write:
            installer.ensure_config(port=50127, rotate=False)
            installer._install_to(target, probe_only=False, installed=[])
        runtime = target.parents[1] / ".davinci_mcp_runtime" / "bridge.json"
        self.assertIn(str(runtime), [call.args[0] for call in write.call_args_list])
        self.assertEqual(runtime.read_bytes(), config.read_bytes())


if __name__ == "__main__":
    unittest.main()
