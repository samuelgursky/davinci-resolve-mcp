"""Both Python servers decide "connect, launch, or neither" the same way.

The compound and granular servers each had a `get_resolve()`. The compound one
learned not to launch a second application on top of a Resolve that was already
open; the granular one kept doing it, because the fix lived in one copy. The
decision is now `src.utils.resolve_acquire.decide` and every case below runs
against both servers, so a fix to one is a fix to both.

The offline guard replaces each server's entry points suite-wide. These tests
are about what those functions decide, so they call the originals the guard
keeps reachable, with the connection, the detector and the launcher mocked.
"""

import contextlib
import importlib
import os
import subprocess
import sys
import unittest
from unittest import mock

HOSTS = ("src.server", "src.granular.common")


class _Handle:
    """A stand-in handle that answers what connecting asks of it."""

    def GetVersion(self):
        return [21, 0, 0]

    def GetProductName(self):
        return "DaVinci Resolve"

    def GetVersionString(self):
        return "21.0.0"


def _real(host, name):
    """The server's own function, not the offline guard's stand-in for it."""
    return getattr(host, f"_{name.lstrip('_')}_unpatched", getattr(host, name))


@contextlib.contextmanager
def _clean_handle(host):
    """Run with no cached handle, and put back whatever was cached."""
    cached = host.resolve
    host.resolve = None
    try:
        yield
    finally:
        host.resolve = cached


class _BothServers(unittest.TestCase):
    """Each test body runs once per server, labelled, and one failing does not hide the other."""

    def hosts(self):
        return [importlib.import_module(name) for name in HOSTS]

    def each(self, body):
        for host in self.hosts():
            with self.subTest(server=host.__name__), _clean_handle(host):
                body(host, _real(host, "get_resolve"))


class SharedDecisionTest(_BothServers):

    def test_both_servers_delegate_to_the_one_decision(self):
        from src.utils import resolve_acquire

        def body(host, get_resolve):
            with mock.patch.object(resolve_acquire, "decide", return_value=("sentinel", False)) as decide, \
                    mock.patch.object(host, "_launch_resolve") as launch:
                self.assertEqual(get_resolve(), "sentinel")
            decide.assert_called_once_with(host)
            launch.assert_not_called()

        self.each(body)

    def test_the_launch_call_stays_in_the_server_that_asked(self):
        # The offline guard names the module that reached a launcher by its
        # caller's frame, and so would anyone reading a traceback.
        from src.utils import resolve_acquire

        def body(host, get_resolve):
            callers = []

            def launch():
                # The mock sits between the server and this function; the
                # first frame that is not the mock's is the real caller.
                frame = sys._getframe(1)
                while frame.f_globals.get("__name__", "").startswith("unittest.mock"):
                    frame = frame.f_back
                callers.append(frame.f_globals["__name__"])
                return False

            with mock.patch.object(resolve_acquire, "decide", return_value=(None, True)), \
                    mock.patch.object(host, "_launch_resolve", side_effect=launch):
                self.assertIsNone(get_resolve())
            self.assertEqual(callers, [host.__name__])

        self.each(body)

    def test_a_running_but_unscriptable_resolve_is_not_launched_again(self):
        # The free-edition case: something is up, scripting refuses.
        def body(host, get_resolve):
            for local, expected in ((False, "Either enable Preferences"), (True, "already set to")):
                with mock.patch.object(host, "_try_connect", return_value=None), \
                        mock.patch.object(host, "resolve_is_running", return_value=True), \
                        mock.patch.object(host._resolve_runtime, "scripting_preference",
                                          return_value={"local": local}), \
                        mock.patch.object(host, "_launch_resolve") as launch, \
                        self.assertLogs(host.logger, level="ERROR") as logs:
                    self.assertIsNone(get_resolve())
                launch.assert_not_called()
                self.assertTrue(any("will NOT be launched again" in line and expected in line
                                    for line in logs.output), logs.output)

        self.each(body)

    def test_an_undetermined_state_is_not_treated_as_nothing_running(self):
        def body(host, get_resolve):
            with mock.patch.object(host, "_try_connect", return_value=None), \
                    mock.patch.object(host, "resolve_is_running", return_value=None), \
                    mock.patch.object(host, "_launch_resolve") as launch:
                self.assertIsNone(get_resolve())
            launch.assert_not_called()

        self.each(body)

    def test_nothing_running_is_the_one_case_that_launches(self):
        def body(host, get_resolve):
            handle = _Handle()

            def launched():
                host.resolve = handle
                return True

            with mock.patch.object(host, "_try_connect", return_value=None), \
                    mock.patch.object(host, "resolve_is_running", return_value=False), \
                    mock.patch.object(host, "_launch_resolve", side_effect=launched) as launch:
                self.assertIs(get_resolve(), handle)
            launch.assert_called_once_with()

        self.each(body)

    def test_a_live_cached_handle_is_returned_without_connecting(self):
        def body(host, get_resolve):
            handle = _Handle()
            host.resolve = handle
            with mock.patch.object(host, "_try_connect") as connect, \
                    mock.patch.object(host, "_launch_resolve") as launch:
                self.assertIs(get_resolve(), handle)
            connect.assert_not_called()
            launch.assert_not_called()

        self.each(body)

    def test_a_dead_cached_handle_is_dropped_and_reconnected(self):
        def body(host, get_resolve):
            fresh = _Handle()
            host.resolve = object()  # no GetVersion: not live

            def connect():
                host.resolve = fresh
                return fresh

            with mock.patch.object(host, "_try_connect", side_effect=connect), \
                    mock.patch.object(host, "_launch_resolve") as launch:
                self.assertIs(get_resolve(), fresh)
            launch.assert_not_called()

        self.each(body)


class ConnectAndLaunchParityTest(_BothServers):
    """The connect and launch steps each server keeps, held to the same rules."""

    def each_step(self, name, body):
        for host in self.hosts():
            with self.subTest(server=host.__name__), _clean_handle(host):
                body(host, _real(host, name))

    def test_a_missing_module_still_reaches_the_automatic_bridge_fallback(self):
        # No Blackmagic module and no DAVINCI_RESOLVE_BRIDGE is a free-edition
        # machine in its default state. `connect_resolve(None)` ends in the
        # automatic fallback to a running bridge, so it has to be called.
        def body(host, try_connect):
            handle = _Handle()
            with mock.patch.object(host, "dvr_script", None), \
                    mock.patch.object(host, "_bridge_requested", return_value=False), \
                    mock.patch.object(host, "connect_resolve", return_value=handle) as connect:
                self.assertIs(try_connect(), handle)
            connect.assert_called_once_with(None)

        self.each_step("_try_connect", body)

    def test_a_handle_that_does_not_answer_is_not_cached(self):
        def body(host, try_connect):
            with mock.patch.object(host, "connect_resolve", return_value=object()):
                self.assertIsNone(try_connect())
            self.assertIsNone(host.resolve)

        self.each_step("_try_connect", body)

    def test_launch_refuses_when_the_bridge_is_requested(self):
        # Launching cannot start the in-app bridge; it only opens a window.
        # The install lookup answers with a command, so only the refusal can
        # be what keeps Popen from being called.
        def body(host, launch):
            with mock.patch.object(host, "_bridge_requested", return_value=True), \
                    mock.patch.object(host._resolve_runtime, "launch_command",
                                      return_value=["/x/Resolve"]), \
                    mock.patch.object(host.subprocess, "Popen") as popen:
                self.assertFalse(launch())
            popen.assert_not_called()

        self.each_step("_launch_resolve", body)

    def test_launch_asks_the_shared_install_lookup_and_stops_without_an_install(self):
        def body(host, launch):
            with mock.patch.object(host, "_bridge_requested", return_value=False), \
                    mock.patch.object(host._resolve_runtime, "prefers_headless", return_value=False), \
                    mock.patch.object(host._resolve_runtime, "launch_command",
                                      return_value=None) as lookup, \
                    mock.patch.object(host.subprocess, "Popen") as popen:
                self.assertFalse(launch())
            lookup.assert_called_once_with(False)
            popen.assert_not_called()

        self.each_step("_launch_resolve", body)

    def test_the_launched_application_cannot_write_into_the_protocol_stream(self):
        # stdout is the JSON-RPC channel. A child that inherits it can write
        # into it, and the Resolve binary logs when it is run directly.
        def body(host, launch):
            with mock.patch.object(host, "_bridge_requested", return_value=False), \
                    mock.patch.object(host._resolve_runtime, "prefers_headless", return_value=True), \
                    mock.patch.object(host._resolve_runtime, "launch_command",
                                      return_value=["/x/Resolve", "-nogui"]) as lookup, \
                    mock.patch.object(host.subprocess, "Popen") as popen, \
                    mock.patch.object(host.time, "sleep"), \
                    mock.patch.object(host, "_try_connect", return_value=_Handle()):
                self.assertTrue(launch())
            lookup.assert_called_once_with(True)
            (command,), options = popen.call_args
            self.assertEqual(command, ["/x/Resolve", "-nogui"])
            self.assertIs(options.get("stdin"), subprocess.DEVNULL)
            self.assertIs(options.get("stdout"), subprocess.DEVNULL)
            # #432: the client holds our stderr pipe too, and the launched
            # Resolve outlives this server, so it shares neither.
            self.assertIs(options.get("stderr"), subprocess.DEVNULL)
            if os.name == "nt":
                self.assertTrue(options.get("creationflags"))
            else:
                self.assertTrue(options.get("start_new_session"))

        self.each_step("_launch_resolve", body)


if __name__ == "__main__":
    unittest.main()
