"""A networked server tells its clients apart.

Two MCP clients connected to one `--transport streamable-http` server used to be
indistinguishable: one client could spend a confirm token minted for the other,
both were stamped with the same actor, and neither could see that the other was
connected. These tests run the real streamable-http transport (uvicorn on a
loopback port, the real bearer middleware, the real threaded dispatch) with two
real MCP clients, so they also prove the request context reaches the worker
thread a tool body runs on.
"""
import asyncio
import json
import os
import socket
import threading
import time
import unittest
from unittest import mock

from src.utils import actor_identity, client_session
from src.utils import mcp_transport as T

TOKEN = "networked-clients-test-token"


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _build_server():
    """A FastMCP with probe tools wired to the server's real token gate."""
    from mcp.server.fastmcp import FastMCP

    import src.server as server

    app = FastMCP("networked-clients-test")

    @app.tool()
    def mint() -> dict:
        return server._issue_confirm_token(action="probe.delete", params={}, preview={})

    @app.tool()
    def spend(token: str) -> dict:
        err = server._consume_confirm_token(
            action="probe.delete", params={"confirm_token": token})
        return err or {"success": True, "spent": token}

    @app.tool()
    def whoami() -> dict:
        return {
            "actor": actor_identity.actor_string(),
            "actor_record": actor_identity.current_actor(),
            "clients": server._connected_clients_payload(),
        }

    @app.tool()
    def lock_current() -> dict:
        return server.timeline("lock", {})

    @app.tool()
    def rename_first_clip(name: str) -> dict:
        return server.timeline_item("set_name", {"item_index": 0, "name": name})

    server._install_threaded_tool_dispatch(app)
    return app


class NetworkedClientsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import uvicorn

        import src.server as server

        cls._patches = [mock.patch.object(server, "_confirm_token_required", lambda: True)]
        for p in cls._patches:
            p.start()
        cls._instance = actor_identity.get_instance()
        actor_identity.set_instance("network-http")
        client_session._reset_for_test()

        cls.port = _free_port()
        cls._env = {k: os.environ.get(k) for k in ("DAVINCI_MCP_TOKEN",)}
        os.environ["DAVINCI_MCP_TOKEN"] = TOKEN

        app = _build_server()
        captured = {}

        def fake_serve(asgi, host, port, on_started):
            captured["config"] = uvicorn.Config(asgi, host=host, port=port, log_level="error")

        with mock.patch.object(T, "_serve", fake_serve):
            T.run_networked(app, "streamable-http", host="127.0.0.1", port=cls.port)
        cls.uv = uvicorn.Server(captured["config"])
        cls.thread = threading.Thread(target=cls.uv.run, daemon=True)
        cls.thread.start()
        deadline = time.time() + 15
        while not cls.uv.started and time.time() < deadline:
            time.sleep(0.05)
        if not cls.uv.started:
            raise RuntimeError("uvicorn did not start")
        # run_networked's finally cleared its record when the stub returned;
        # rewrite it so connected_clients can report the transport.
        T.write_transport_state("streamable-http", "127.0.0.1", cls.port, TOKEN)

    @classmethod
    def tearDownClass(cls):
        cls.uv.should_exit = True
        cls.thread.join(timeout=10)
        T.clear_transport_state(pid=os.getpid())
        for p in cls._patches:
            p.stop()
        actor_identity.set_instance(cls._instance)
        client_session._reset_for_test()
        for k, v in cls._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _run(self, scenario):
        return asyncio.run(asyncio.wait_for(scenario(), timeout=60))

    async def _session(self, stack, name):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        from mcp.types import Implementation

        read, write, _ = await stack.enter_async_context(streamablehttp_client(
            f"http://127.0.0.1:{self.port}/mcp",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ))
        session = await stack.enter_async_context(ClientSession(
            read, write, client_info=Implementation(name=name, version="1.0")))
        await session.initialize()
        return session

    @staticmethod
    async def _call(session, tool, **args):
        result = await session.call_tool(tool, args)
        assert not result.isError, result
        if result.structuredContent:
            return result.structuredContent.get("result", result.structuredContent)
        return json.loads(result.content[0].text)

    def test_token_from_one_client_is_refused_for_another(self):
        from contextlib import AsyncExitStack

        async def scenario():
            async with AsyncExitStack() as stack:
                alice = await self._session(stack, "alice-agent")
                bob = await self._session(stack, "bob-agent")
                minted = await self._call(alice, "mint")
                token = minted["confirm_token"]
                stolen = await self._call(bob, "spend", token=token)
                kept = await self._call(alice, "spend", token=token)
                return stolen, kept

        stolen, kept = self._run(scenario)
        self.assertEqual(stolen["error"]["code"], "CONFIRM_TOKEN_OTHER_CLIENT")
        self.assertIn("alice-agent", stolen["error"]["message"])
        # The refusal did not burn the token: its owner can still spend it.
        self.assertTrue(kept.get("success"), kept)

    def test_a_locked_timeline_refuses_the_other_clients_write(self):
        from contextlib import AsyncExitStack

        import src.server as server
        from src.utils import timeline_locks
        from tests.test_timeline_locks import _Project, _Timeline

        tl = _Timeline("Shared", "uid-shared")
        proj = _Project([tl], current=tl)
        self.addCleanup(timeline_locks._reset_for_test)

        async def scenario():
            async with AsyncExitStack() as stack:
                alice = await self._session(stack, "alice-agent")
                bob = await self._session(stack, "bob-agent")
                locked = await self._call(alice, "lock_current")
                refused = await self._call(bob, "rename_first_clip", name="bob was here")
                allowed = await self._call(alice, "rename_first_clip", name="alice cut")
                return locked, refused, allowed

        with mock.patch.object(server, "_check", return_value=(object(), proj, None)):
            locked, refused, allowed = self._run(scenario)
        self.assertTrue(locked["success"], locked)
        self.assertEqual(refused["error"]["code"], "TIMELINE_LOCKED")
        self.assertNotIn("error", allowed)
        self.assertEqual(tl.items[0].name, "alice cut")

    def test_each_client_has_its_own_actor_and_sees_the_other(self):
        from contextlib import AsyncExitStack

        async def scenario():
            async with AsyncExitStack() as stack:
                alice = await self._session(stack, "alice-agent")
                bob = await self._session(stack, "bob-agent")
                a = await self._call(alice, "whoami")
                b = await self._call(bob, "whoami")
                return a, b

        a, b = self._run(scenario)
        pid = os.getpid()
        self.assertTrue(a["actor"].startswith(f"network-http:{pid}:"), a["actor"])
        self.assertNotEqual(a["actor"], b["actor"])
        self.assertEqual(a["actor_record"]["client"]["name"], "alice-agent")
        self.assertEqual(b["actor_record"]["client"]["name"], "bob-agent")

        listing = b["clients"]
        self.assertTrue(listing["networked"])
        self.assertEqual(listing["you"]["name"], "bob-agent")
        names = {c["name"] for c in listing["clients"]}
        self.assertTrue({"alice-agent", "bob-agent"} <= names, names)
        self.assertEqual(listing["transport"]["url"], f"http://127.0.0.1:{self.port}")
        self.assertNotIn(TOKEN, repr(listing))


class OutsideARequestTests(unittest.TestCase):
    """The control panel and the batch CLI have no MCP session."""

    def test_no_client_outside_a_request(self):
        self.assertIsNone(client_session.current_client_id())
        self.assertIsNone(client_session.current_client())
        self.assertIsNone(client_session.note_request("x"))

    def test_actor_string_is_unchanged_outside_a_request(self):
        saved = actor_identity.get_instance()
        try:
            actor_identity.set_instance("network-http")
            self.assertEqual(actor_identity.actor_string(), f"network-http:{os.getpid()}")
            actor_identity.set_instance("stdio")
            self.assertEqual(actor_identity.actor_string(), f"stdio:{os.getpid()}")
        finally:
            actor_identity.set_instance(saved)

    def test_token_without_a_client_is_unbound(self):
        from src.utils.confirm_tokens import ConfirmTokenStore, plain_error

        store = ConfirmTokenStore(err=plain_error)
        body = store.issue(action="a", params={}, preview={})
        self.assertIsNone(store.consume(
            action="a", params={"confirm_token": body["confirm_token"]}))


class TransportArgsTests(unittest.TestCase):
    def test_defaults_to_stdio(self):
        argv = ["server.py"]
        self.assertEqual(T.parse_transport_args(argv), ("stdio", None, None))

    def test_reads_and_removes_networked_flags(self):
        argv = ["server.py", "--transport", "streamable-http", "--host=0.0.0.0",
                "--port", "9100", "--full"]
        self.assertEqual(T.parse_transport_args(argv), ("streamable-http", "0.0.0.0", 9100))
        self.assertEqual(argv, ["server.py", "--full"])

    def test_rejects_bad_input(self):
        for argv in (["s", "--transport", "websocket"],
                     ["s", "--transport", "sse", "--port", "http"],
                     ["s", "--transport", "sse", "--port", "70000"],
                     ["s", "--host", "0.0.0.0"],
                     ["s", "--transport"]):
            with self.subTest(argv=argv), self.assertRaises(T.TransportArgsError):
                T.parse_transport_args(list(argv))


class StateFileOwnershipTests(unittest.TestCase):
    def tearDown(self):
        T.clear_transport_state()

    def test_clear_with_pid_leaves_another_servers_record(self):
        T.write_transport_state("streamable-http", "127.0.0.1", 8123, "tok")
        T.clear_transport_state(pid=os.getpid() + 1)
        self.assertTrue(os.path.exists(T.TRANSPORT_STATE_PATH))
        T.clear_transport_state(pid=os.getpid())
        self.assertFalse(os.path.exists(T.TRANSPORT_STATE_PATH))


class OccupiedPortTests(unittest.TestCase):
    """A start that never gets its port must not touch the running server's record."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {"DAVINCI_MCP_TOKEN": TOKEN})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(T.clear_transport_state)

    def test_the_running_servers_record_survives(self):
        from mcp.server.fastmcp import FastMCP

        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            with mock.patch.object(os, "getpid", lambda: os.getppid()):  # another live process
                T.write_transport_state("streamable-http", "127.0.0.1", port, "the-running-servers")
            with open(T.TRANSPORT_STATE_PATH, encoding="utf-8") as handle:
                before = handle.read()
            with self.assertRaises(SystemExit):
                T.run_networked(FastMCP("late"), "streamable-http", host="127.0.0.1", port=port)
            self.assertTrue(os.path.exists(T.TRANSPORT_STATE_PATH), "the running server's record is gone")
            with open(T.TRANSPORT_STATE_PATH, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), before)

    def test_the_port_answers_when_the_record_is_written(self):
        from mcp.server.fastmcp import FastMCP

        class Stop(Exception):
            pass

        answered = []

        def write(transport, host, port, token):
            try:
                with socket.create_connection((host, port), timeout=10):
                    answered.append(True)
            except OSError:
                answered.append(False)
            raise Stop

        with mock.patch.object(T, "write_transport_state", write), self.assertRaises(Stop):
            T.run_networked(FastMCP("normal"), "streamable-http", host="127.0.0.1", port=_free_port())
        self.assertEqual(answered, [True])


_SIGTERM_CHILD = r"""
import os, sys
sys.path.insert(0, os.getcwd())
from mcp.server.fastmcp import FastMCP
from src.utils import mcp_transport as T
T.run_networked(FastMCP("sigterm-child"), "streamable-http", host="127.0.0.1", port=int(sys.argv[1]))
"""


@unittest.skipIf(os.name == "nt", "SIGTERM is TerminateProcess on Windows: no handler runs")
class SigtermCleanupTests(unittest.TestCase):
    """uvicorn re-raises SIGTERM after shutdown; the state file must still go."""

    def test_sigterm_removes_the_state_file(self):
        import signal
        import subprocess
        import sys
        import tempfile

        with tempfile.TemporaryDirectory() as state_dir:
            env = dict(os.environ, DAVINCI_RESOLVE_MCP_STATE_DIR=state_dir,
                       DAVINCI_MCP_TOKEN=TOKEN)
            port = _free_port()
            child = subprocess.Popen(
                [sys.executable, "-c", _SIGTERM_CHILD, str(port)], env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                state = os.path.join(state_dir, "mcp_transport.json")
                deadline = time.time() + 30
                while time.time() < deadline:
                    if os.path.exists(state):  # written once the port answers
                        break
                    time.sleep(0.1)
                self.assertTrue(os.path.exists(state), "server never wrote its state file")
                child.send_signal(signal.SIGTERM)
                child.wait(timeout=20)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
            self.assertFalse(os.path.exists(state), "state file (with the token) left behind")


if __name__ == "__main__":
    unittest.main()
