"""Sync tool bodies are moved off the event loop into a worker thread so a
blocking call cannot freeze the transport."""
import threading
import unittest

import anyio

from src.server import _install_threaded_tool_dispatch


class FakeTool:
    def __init__(self, fn, is_async=False, name="t"):
        self.fn = fn
        self.is_async = is_async
        self.name = name


class FakeManager:
    def __init__(self, tools):
        self._tools = tools


class FakeMCP:
    def __init__(self, tools):
        self._tool_manager = FakeManager(tools)


class RealSdkShapeTest(unittest.TestCase):
    """The hook reaches into SDK private attributes; check it still fits the SDK installed.

    The other tests here use stand-ins shaped like the SDK was when they were
    written, so they keep passing on an SDK that has moved on. requirements.txt
    allows any mcp 1.x, and on a mismatch the hook falls back to inline dispatch,
    which looks like a working server until a slow call freezes it.
    """

    def _app(self):
        from mcp.server.fastmcp import FastMCP

        app = FastMCP("threaded-dispatch-shape")

        @app.tool()
        def first(value: int = 0) -> dict:
            return {"value": value}

        @app.tool()
        def second() -> dict:
            return {}

        @app.tool()
        async def already_async() -> dict:
            return {}

        return app

    def test_every_sync_tool_on_a_real_fastmcp_is_wrapped(self):
        app = self._app()
        self.assertEqual(_install_threaded_tool_dispatch(app), 2)
        tools = anyio.run(app.list_tools)
        self.assertEqual(sorted(tool.name for tool in tools), ["already_async", "first", "second"])
        for tool in app._tool_manager._tools.values():
            self.assertTrue(tool.is_async, f"{tool.name} still runs inline")

    def test_a_wrapped_real_tool_runs_off_the_event_loop_thread(self):
        from mcp.server.fastmcp import FastMCP

        app = FastMCP("threaded-dispatch-thread")

        @app.tool()
        def where(value: int = 0) -> str:
            return f"{value}|{threading.current_thread().name}"

        async def call():
            return threading.current_thread().name, await app.call_tool("where", {"value": 7})

        inline_thread, inline = anyio.run(call)
        self.assertIn(f"7|{inline_thread}", repr(inline), "control: an unwrapped tool runs inline")

        self.assertEqual(_install_threaded_tool_dispatch(app), 1)
        loop_thread, offloaded = anyio.run(call)
        self.assertIn("7|", repr(offloaded))
        self.assertNotIn(f"7|{loop_thread}", repr(offloaded),
                         "the wrapped tool still ran on the event-loop thread")

    def test_both_servers_register_tools_the_hook_can_rewrite(self):
        # Not installed here (that would rewrap the shared servers for every
        # later test). The hook needs a dict of tools whose `fn` and `is_async`
        # can be assigned, so assign each its own value back.
        import src.server as server
        from src.granular import mcp as granular_mcp

        for name, app, floor in (("compound", server.mcp, 37), ("granular", granular_mcp, 300)):
            with self.subTest(server=name):
                tools = app._tool_manager._tools
                self.assertIsInstance(tools, dict)
                self.assertGreaterEqual(len(tools), floor)
                for tool in tools.values():
                    self.assertTrue(callable(tool.fn))
                    self.assertIsInstance(tool.is_async, bool)
                    tool.fn = tool.fn
                    tool.is_async = tool.is_async

    def test_an_sdk_that_hides_its_tools_is_reported_not_ignored(self):
        import contextlib
        import io

        stderr, stdout = io.StringIO(), io.StringIO()
        with self.assertLogs("resolve-mcp", level="WARNING") as logs, \
                contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            self.assertEqual(_install_threaded_tool_dispatch(object()), 0)
        self.assertTrue(any("NOT installed" in line for line in logs.output), logs.output)
        # Said where a user can see it, and never on the protocol channel.
        self.assertIn("NOT installed", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")

    def test_a_server_with_no_tools_is_not_reported_as_a_broken_sdk(self):
        with self.assertNoLogs("resolve-mcp", level="WARNING"):
            self.assertEqual(_install_threaded_tool_dispatch(FakeMCP({})), 0)

    def test_a_half_wrapped_tool_is_put_back(self):
        # `fn` took the async wrapper and `is_async` refused: left like that the
        # SDK would call a coroutine function without awaiting it.
        original = lambda **kwargs: "ran"  # noqa: E731

        class RefusesTheFlag:
            name = "refuses"

            @property
            def is_async(self):
                return False

        tool = RefusesTheFlag()
        tool.fn = original
        with self.assertLogs("resolve-mcp", level="WARNING"):
            self.assertEqual(_install_threaded_tool_dispatch(FakeMCP({"refuses": tool})), 0)
        self.assertIs(tool.fn, original)

    def test_a_tool_that_could_not_be_wrapped_is_named(self):
        class Frozen:
            name = "frozen_tool"
            is_async = False

            @property
            def fn(self):
                return lambda **kwargs: None

        with self.assertLogs("resolve-mcp", level="WARNING") as logs:
            self.assertEqual(_install_threaded_tool_dispatch(FakeMCP({"frozen_tool": Frozen()})), 0)
        self.assertTrue(any("left 1 tool" in line and "frozen_tool" in line for line in logs.output),
                        logs.output)


class ThreadedToolDispatchTest(unittest.TestCase):
    def test_wraps_sync_tools_and_skips_async(self):
        sync_tool = FakeTool(lambda **kw: {"ok": True}, is_async=False, name="sync")
        async_fn = sync_tool  # placeholder
        async_tool = FakeTool(async_fn, is_async=True, name="async")
        mcp = FakeMCP({"sync": sync_tool, "async": async_tool})

        wrapped = _install_threaded_tool_dispatch(mcp)
        self.assertEqual(wrapped, 1)
        self.assertTrue(sync_tool.is_async)   # now presented as async
        self.assertTrue(async_tool.is_async)  # untouched

    def test_wrapped_tool_runs_off_thread_and_returns_result(self):
        main_thread = threading.current_thread().name

        def body(**kwargs):
            return {"value": kwargs["x"], "thread": threading.current_thread().name}

        tool = FakeTool(body, is_async=False, name="body")
        _install_threaded_tool_dispatch(FakeMCP({"body": tool}))

        result = anyio.run(lambda: tool.fn(x=42))
        self.assertEqual(result["value"], 42)
        self.assertNotEqual(result["thread"], main_thread)  # ran off the event-loop thread

    def test_cancel_during_body_does_not_kill_the_session(self):
        # #272: the client cancels while the body is still in its worker
        # thread, and the body finishes afterwards. run_sync shields its wait,
        # so without a cancellation checkpoint the result came back normally,
        # the SDK answered the request a second time, and its "Request already
        # responded to" assert took the whole session down. Driven through the
        # real SDK over the in-memory transport, not the fakes above.
        from mcp import types
        from mcp.server.fastmcp import FastMCP
        from mcp.shared.exceptions import McpError
        from mcp.shared.memory import create_connected_server_and_client_session

        app = FastMCP("cancel-probe")
        release = threading.Event()

        @app.tool()
        def slow() -> str:
            release.wait(5)
            return "slow done"

        @app.tool()
        def quick() -> str:
            return "quick done"

        _install_threaded_tool_dispatch(app)
        outcome = {}

        async def scenario():
            async with create_connected_server_and_client_session(
                app._mcp_server, raise_exceptions=False
            ) as client:
                async with anyio.create_task_group() as tg:
                    async def call_slow():
                        try:
                            await client.call_tool("slow", {})
                            outcome["slow"] = "returned"
                        except McpError as exc:
                            outcome["slow"] = exc.error.message

                    tg.start_soon(call_slow)
                    await anyio.sleep(0.3)
                    # id 0 was initialize, so the slow call is request 1.
                    await client.send_notification(types.ClientNotification(
                        types.CancelledNotification(params=types.CancelledNotificationParams(
                            requestId=1, reason="client timeout"))))
                    await anyio.sleep(0.2)
                    release.set()  # the body finishes AFTER the cancellation
                with anyio.fail_after(5):
                    result = await client.call_tool("quick", {})
                outcome["quick"] = result.content[0].text

        try:
            anyio.run(scenario)
        finally:
            release.set()
        self.assertEqual(outcome.get("slow"), "Request cancelled")
        self.assertEqual(outcome.get("quick"), "quick done")  # session still serving

    def test_missing_tool_manager_is_a_noop(self):
        self.assertEqual(_install_threaded_tool_dispatch(object()), 0)

    def test_non_mapping_tools_is_a_noop(self):
        # A future SDK shape that isn't a dict must degrade to inline, not crash.
        self.assertEqual(_install_threaded_tool_dispatch(FakeMCP(["not", "a", "map"])), 0)


if __name__ == "__main__":
    unittest.main()
