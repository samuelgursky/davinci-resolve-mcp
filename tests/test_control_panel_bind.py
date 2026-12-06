"""The control panel starts listening without waiting on a reverse-DNS lookup.

`http.server.HTTPServer.server_bind` calls `socket.getfqdn(host)` between
binding and listening. Where that lookup is slow the panel is bound but refuses
connections for as long as it takes, and the launcher, which waits four seconds,
reports that the panel never started. On the macOS CI runner three panel tests
failed that way on every run while passing everywhere else.
"""

import socket
import time
import unittest
from http.server import BaseHTTPRequestHandler
from unittest import mock

from src import analysis_dashboard


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep the test output quiet
        pass


def _free_port(family, address):
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.bind((address, 0))
        return probe.getsockname()[1]


def _ipv6_loopback_available():
    try:
        _free_port(socket.AF_INET6, "::1")
        return True
    except OSError:
        return False


class PanelBindTest(unittest.TestCase):

    def _serve(self, host, family, address):
        port = _free_port(family, address)

        def slow_lookup(*_args, **_kwargs):
            time.sleep(8)
            return "never-used"

        started = time.monotonic()
        with mock.patch.object(socket, "getfqdn", side_effect=slow_lookup) as lookup:
            server = analysis_dashboard.make_panel_server(host, port, _Handler)
        self.addCleanup(server.server_close)
        elapsed = time.monotonic() - started
        return server, port, lookup, elapsed

    def test_binding_does_not_look_the_address_up(self):
        server, port, lookup, elapsed = self._serve("127.0.0.1", socket.AF_INET, "127.0.0.1")
        lookup.assert_not_called()
        self.assertLess(elapsed, 2, "the panel waited on a name lookup before listening")
        self.assertEqual(server.server_name, "127.0.0.1")
        self.assertEqual(server.server_port, port)
        # Listening, not merely bound: a connection is accepted straight away.
        socket.create_connection(("127.0.0.1", port), timeout=2).close()

    @unittest.skipUnless(_ipv6_loopback_available(), "no IPv6 loopback on this machine")
    def test_the_ipv6_server_does_not_either(self):
        server, port, lookup, elapsed = self._serve("[::1]", socket.AF_INET6, "::1")
        lookup.assert_not_called()
        self.assertLess(elapsed, 2)
        self.assertEqual(server.address_family, socket.AF_INET6)
        socket.create_connection(("::1", port), timeout=2).close()

    def test_the_standard_server_is_the_one_that_looks_it_up(self):
        # The control: the plain class this replaced does make the call.
        from http.server import ThreadingHTTPServer

        port = _free_port(socket.AF_INET, "127.0.0.1")
        with mock.patch.object(socket, "getfqdn", return_value="x") as lookup:
            server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
        server.server_close()
        lookup.assert_called_once()


if __name__ == "__main__":
    unittest.main()
