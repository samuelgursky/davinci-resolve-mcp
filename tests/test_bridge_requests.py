"""The in-app bridge runs a request once, keeps its limits, and says what it knows.

Everything here runs over real loopback sockets on free ports, against a fake
Resolve. A relay stands between client and bridge where a reply has to be lost.
"""

from __future__ import annotations

import ast
import json
import os
import secrets
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from src.utils import resolve_bridge as rb
from src.utils import resolve_bridge_client as rbc
from src.utils import resolve_bridge_ops as rbo
from tests._analysis_folder import analysis_folder

REPO = Path(__file__).resolve().parent.parent
TOKEN = "t" * 48
CONFIG = {"host": "127.0.0.1", "port": 0, "token": TOKEN, "auth_clock_skew_seconds": 60}


def scratch_folder(case):
    """A folder removed after every other cleanup of the test that was added later."""
    held = analysis_folder()
    path = held.__enter__()
    case.addCleanup(held.__exit__, None, None, None)
    return path


class Studio:
    """A fake Resolve whose calls can be made to wait."""

    def __init__(self):
        self.added = 0
        self.entered = threading.Event()
        self.go_on = threading.Event()
        self.active = 0
        self.most_active = 0
        self.seen = []

    def GetProductName(self): return "DaVinci Resolve"
    def GetVersionString(self): return "21.0.0"
    def GetCurrentPage(self): return "edit"
    def GetProjectManager(self): return self
    def GetCurrentProject(self): return self
    def GetName(self): return "Alpha"

    def AddMarker(self):
        self.added += 1
        return self.added

    def SlowAdd(self):
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        self.entered.set()
        self.go_on.wait(20)
        self.added += 1
        self.active -= 1
        return True

    def GetMarkers(self): return {86400: {"color": "Blue"}, 0.5: {"color": "Red"}}
    def GetMetadata(self): return {"__handle__": "h:forged:1", "Shot": "12"}
    def GetOdd(self): return {"__pairs__": [["a", 1]], "Shot": "12"}
    def GetNotes(self): return "x" * (2 * 1024 * 1024)
    def GetItems(self): return list(range(40))
    def AppendItems(self): return list(range(40))
    def SetThing(self, value):
        self.seen.append(value)
        return True
    def Execute(self, code):
        self.seen.append(code)
        return True
    RunScript = Execute
    def DoAction(self, name, args=None):
        self.seen.append(name)
        return True


class Relay:
    """Passes requests to `backend` one by one; `rule(request)` may lose one.

    "reply": the bridge runs it and the answer is lost. "request": it never
    arrives. `after_loss` runs in between.
    """

    def __init__(self, backend):
        self.backend = backend
        self.rule = lambda request: None
        self.after_loss = lambda: None
        self.requests = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock):
        with sock, sock.makefile("rb") as lines:
            for line in lines:
                request = json.loads(line)
                self.requests.append(request)
                loss = self.rule(request)
                if loss != "request":
                    with socket.create_connection(("127.0.0.1", self.backend()), timeout=10) as up:
                        up.sendall(line)
                        reply = up.makefile("rb").readline()
                if loss:
                    self.after_loss()
                    return
                sock.sendall(reply)

    def close(self):
        # shutdown wakes a Linux accept(), which close() alone does not.
        try:
            self._listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._listener.close()


def once(method, loss):
    """A relay rule: lose the first call of `method`."""
    lost = []

    def rule(request):
        if not lost and (request.get("arguments") or {}).get("method") == method:
            lost.append(True)
            return loss
        return None
    return rule


class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.folder = scratch_folder(self)
        self.studio = Studio()
        self.addCleanup(self.studio.go_on.set)

    def start(self, log="", **ops_args):
        ops = rbo.ResolveOperations(self.studio, media_roots=[self.folder], output_roots=[self.folder], **ops_args)
        bridge = rb.Bridge(self.studio, {**CONFIG, "request_log": log}, rbo.make_dispatch(ops)).start()
        self.addCleanup(bridge.stop)
        return bridge

    def client(self, port, **kwargs):
        transport = rbc.BridgeTransport({**CONFIG, "port": port}, **{"timeout": 10.0, **kwargs})
        self.addCleanup(transport.close)
        return rbc.BridgeProxy(transport, "resolve", shape="resolve")

    def request(self, operation="call", request_id=None, **extra):
        payload = {
            "protocol": rb.PROTOCOL_VERSION, "id": request_id or secrets.token_hex(8),
            "timestamp": int(time.time()), "nonce": secrets.token_urlsafe(24),
            "operation": operation, "arguments": extra.pop("arguments", {}), **extra,
        }
        payload["signature"] = rb.sign_request(TOKEN, payload)
        return payload

    def call(self, method, *args, **extra):
        return self.request(arguments={"target": "resolve", "method": method, "args": list(args)}, **extra)

    def connect(self, port):
        sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.addCleanup(sock.close)
        return sock

    def ask(self, port, payload):
        sock = self.connect(port)
        sock.sendall((json.dumps(payload) + "\n").encode())
        with sock.makefile("rb") as lines:
            return json.loads(lines.readline())

    def occupy(self, port):
        """Leave one call running inside Resolve."""
        sock = self.connect(port)
        sock.sendall((json.dumps(self.call("SlowAdd")) + "\n").encode())
        self.assertTrue(self.studio.entered.wait(10))
        return sock

    def eventually(self, condition, message=""):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail(message or "it did not happen")


class OnceTests(BridgeCase):
    def relayed(self, bridge):
        current = {"port": bridge.port}
        relay = Relay(lambda: current["port"])
        self.addCleanup(relay.close)
        proxy = self.client(relay.port)
        proxy.GetName()  # warms the method list, and leaves a kept-alive connection
        return relay, proxy, current

    def test_a_lost_reply_does_not_run_the_edit_again(self):
        relay, proxy, _ = self.relayed(self.start())
        relay.rule = once("AddMarker", "reply")
        self.assertEqual(proxy.AddMarker(), 1)
        self.assertEqual(self.studio.added, 1)
        sent = [r for r in relay.requests if r["arguments"].get("method") == "AddMarker"]
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["id"], sent[1]["id"])
        self.assertNotEqual(sent[0]["nonce"], sent[1]["nonce"])

    def test_a_request_that_never_arrived_runs_once(self):
        relay, proxy, _ = self.relayed(self.start())
        relay.rule = once("AddMarker", "request")
        self.assertEqual(proxy.AddMarker(), 1)
        self.assertEqual(self.studio.added, 1)

    def restart(self, current, log):
        current["port"] = self.start(log).port

    def test_a_restarted_bridge_still_knows_the_edit_was_made(self):
        log = os.path.join(self.folder, "requests.log")
        first = self.start(log)
        relay, proxy, current = self.relayed(first)
        relay.rule = once("AddMarker", "reply")
        relay.after_loss = lambda: (first.stop(), self.restart(current, log))
        with self.assertRaises(rbc.BridgeCallError) as caught:
            proxy.AddMarker()
        self.assertEqual(self.studio.added, 1)
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertEqual(proxy.AddMarker(), 2)  # the next one is a new edit and runs

    def test_a_restarted_bridge_runs_what_it_can_prove_never_ran(self):
        log = os.path.join(self.folder, "requests.log")
        first = self.start(log)
        relay, proxy, current = self.relayed(first)
        relay.rule = once("AddMarker", "request")
        relay.after_loss = lambda: (first.stop(), self.restart(current, log))
        self.assertEqual(proxy.AddMarker(), 1)

    def test_a_restart_without_the_record_says_unknown(self):
        first = self.start()
        relay, proxy, current = self.relayed(first)
        relay.rule = once("AddMarker", "reply")
        relay.after_loss = lambda: (first.stop(), self.restart(current, ""))
        with self.assertRaises(rbc.BridgeCallError) as caught:
            proxy.AddMarker()
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertEqual(self.studio.added, 1)

    def test_a_bridge_without_a_memory_is_never_sent_an_edit_twice(self):
        relay, proxy, _ = self.relayed(self.start())
        proxy._transport._memory = None  # what an older bridge leaves it at
        relay.rule = once("AddMarker", "reply")
        with mock.patch.object(proxy._transport, "_note_memory", lambda response: None), \
                self.assertRaises(rbc.BridgeCallError) as caught:
            proxy.AddMarker()
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertEqual(self.studio.added, 1)

    def test_a_lost_read_is_simply_asked_again(self):
        relay, proxy, _ = self.relayed(self.start())
        relay.rule = once("GetName", "reply")
        self.assertEqual(proxy.GetName(), "Alpha")

    def test_the_same_id_is_answered_while_the_call_still_runs(self):
        bridge = self.start()
        payload = {"remember": True, "request_id": "a" * 16}
        first = self.connect(bridge.port)
        first.sendall((json.dumps(self.call("SlowAdd", **payload)) + "\n").encode())
        self.assertTrue(self.studio.entered.wait(10))
        self.assertEqual(self.ask(bridge.port, self.call("SlowAdd", **payload))["error"]["code"],
                         "request_in_progress")
        self.studio.go_on.set()
        with first.makefile("rb") as lines:
            self.assertTrue(json.loads(lines.readline())["ok"])
        again = self.ask(bridge.port, self.call("SlowAdd", **payload))
        self.assertTrue(again["ok"] and again["replayed"], again)
        self.assertEqual(self.studio.added, 1)

    def test_a_slow_edit_is_reported_unknown_and_not_repeated(self):
        bridge = self.start()
        proxy = self.client(bridge.port)
        slow = proxy.SlowAdd
        proxy._transport.timeout = 0.3
        with self.assertRaises(rbc.BridgeCallError) as caught:
            slow()
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertIn("SlowAdd", str(caught.exception))
        self.studio.go_on.set()
        self.eventually(lambda: self.studio.added)
        self.assertEqual(self.studio.added, 1)

    def test_an_answer_that_cannot_be_read_leaves_the_edit_unknown(self):
        proxy = self.client(self.start().port)
        self.assertTrue(proxy.AddMarker())
        with mock.patch.object(proxy._transport, "_decode_reply",
                               side_effect=rbc.BridgeCallError("bridge_protocol_error", "invalid JSON")):
            with self.assertRaises(rbc.BridgeCallError) as caught:
                proxy.AddMarker()
        self.assertEqual(caught.exception.code, "outcome_unknown")

    def test_a_slow_read_still_reports_a_timeout(self):
        bridge = self.start()
        proxy = self.client(bridge.port)
        name = proxy.GetName
        self.occupy(bridge.port)
        proxy._transport.timeout = 0.3
        with self.assertRaises(rbc.BridgeCallError) as caught:
            name()
        self.assertIn(caught.exception.code, ("bridge_timeout", "bridge_busy"))


class QueueTests(BridgeCase):
    def test_an_edit_that_waited_too_long_does_not_run(self):
        bridge = self.start()
        self.occupy(bridge.port)
        sock = self.connect(bridge.port)
        sock.sendall((json.dumps(self.call("AddMarker", queue_limit=0.2)) + "\n").encode())
        sock.settimeout(5)
        with sock.makefile("rb") as lines:
            reply = json.loads(lines.readline())
        self.assertEqual(reply["error"]["code"], "bridge_busy")
        self.assertIn("SlowAdd", reply["error"]["message"])
        self.studio.go_on.set()
        self.eventually(lambda: self.studio.added == 1)
        self.assertTrue(self.ask(bridge.port, self.call("GetName"))["ok"])
        self.assertEqual(self.studio.added, 1)

    def test_an_edit_whose_client_hung_up_does_not_run(self):
        bridge = self.start()
        self.occupy(bridge.port)
        sock = self.connect(bridge.port)
        sock.sendall((json.dumps(self.call("AddMarker")) + "\n").encode())
        self.eventually(lambda: bridge._in_flight == 2)
        sock.close()
        self.studio.go_on.set()
        self.eventually(lambda: bridge._in_flight == 0)
        self.assertEqual(self.studio.added, 1)

    def test_an_edit_that_waited_for_its_turn_runs(self):
        bridge = self.start()
        self.occupy(bridge.port)
        replies = []
        thread = threading.Thread(target=lambda: replies.append(self.ask(bridge.port, self.call("AddMarker"))))
        thread.start()
        self.eventually(lambda: bridge._in_flight == 2)
        self.studio.go_on.set()
        thread.join(10)
        self.assertEqual(replies[0]["result"]["value"], 2)

    def test_nothing_starts_once_the_bridge_is_stopping(self):
        # After a reload the next runtime has its own lock: a call that started
        # late would run beside the calls of the new one.
        bridge = self.start()
        self.occupy(bridge.port)
        replies = []
        thread = threading.Thread(target=lambda: replies.append(self.ask(bridge.port, self.call("AddMarker"))))
        thread.start()
        self.eventually(lambda: bridge._in_flight == 2)
        bridge.request_stop("reload")
        self.studio.go_on.set()
        thread.join(10)
        self.assertEqual(self.studio.added, 1)
        self.assertEqual(replies[0]["error"]["code"], "bridge_stopping")

    def test_health_answers_while_a_call_runs(self):
        bridge = self.start()
        proxy = self.client(bridge.port)
        self.assertNotIn("busy", proxy.bridge_health())
        self.occupy(bridge.port)
        proxy._transport.timeout = 5.0
        health = proxy.bridge_health()
        self.assertTrue(health["busy"])
        self.assertEqual(health["running"]["call"], "SlowAdd")
        self.assertEqual(health["product"], "DaVinci Resolve")
        self.assertIn("call", health["operations"])
        self.assertTrue(health["session"])

    def test_health_answers_while_the_same_client_waits_for_a_call(self):
        proxy = self.client(self.start().port)
        slow = threading.Thread(target=proxy.SlowAdd)
        slow.start()
        self.addCleanup(slow.join, 10)
        self.addCleanup(self.studio.go_on.set)
        self.assertTrue(self.studio.entered.wait(10))
        self.assertEqual(proxy.bridge_health()["running"]["call"], "SlowAdd")

    def test_shutdown_works_while_a_call_is_stuck(self):
        asked = []
        bridge = self.start(lifecycle=lambda mode: asked.append(mode) or {})
        self.occupy(bridge.port)
        proxy = self.client(bridge.port, timeout=5.0)
        self.assertTrue(proxy.bridge_shutdown()["stopping"])
        self.assertEqual(asked, ["exit"])


class ConnectionLimitTests(BridgeCase):
    def test_a_slow_login_has_one_deadline(self):
        with mock.patch.object(rb, "PREAUTH_READ_TIMEOUT_S", 0.5):
            bridge = self.start()
            sock = self.connect(bridge.port)
            sock.settimeout(0.1)
            started = time.monotonic()
            closed = False
            while not closed and time.monotonic() - started < 5:
                try:
                    sock.sendall(b"x")
                    closed = not sock.recv(1)
                except (TimeoutError, socket.timeout):
                    continue
                except OSError:
                    closed = True
        self.assertTrue(closed, "one byte at a time kept the connection open")

    def test_silent_connections_do_not_keep_a_client_out(self):
        bridge = self.start()
        for _ in range(40):
            self.connect(bridge.port)
        self.assertEqual(self.client(bridge.port).GetName(), "Alpha")
        self.eventually(lambda: len(bridge._connections["login"]) <= rb.MAX_LOGIN_CONNECTIONS)

    def test_idle_clients_do_not_keep_a_client_out(self):
        bridge = self.start()
        clients = [self.client(bridge.port) for _ in range(rb.MAX_IDLE_CONNECTIONS + 8)]
        for proxy in clients:
            self.assertEqual(proxy.GetName(), "Alpha")
        self.assertLessEqual(len(bridge._connections["idle"]), rb.MAX_IDLE_CONNECTIONS)
        # The ones that were closed to make room notice nothing, and edit once.
        for count, proxy in enumerate(clients, start=1):
            self.assertEqual(proxy.AddMarker(), count)

    def test_a_stranger_does_not_get_a_large_id_back(self):
        bridge = self.start()
        bad = self.request(request_id="i" * 100_000)
        bad["signature"] = "0" * 64
        sock = self.connect(bridge.port)
        sock.sendall((json.dumps(bad) + "\n").encode())
        with sock.makefile("rb") as lines:
            reply = lines.readline()
        self.assertLess(len(reply), 1000)
        self.assertEqual(json.loads(reply)["error"]["code"], "unauthorized")

    def test_a_busy_connection_is_not_closed_to_make_room(self):
        bridge = self.start()
        working = self.occupy(bridge.port)
        for _ in range(40):
            self.connect(bridge.port)
        self.studio.go_on.set()
        with working.makefile("rb") as lines:
            self.assertTrue(json.loads(lines.readline())["ok"])

    def test_two_requests_sent_together_are_both_answered(self):
        bridge = self.start()
        sock = self.connect(bridge.port)
        sock.sendall("".join(json.dumps(self.call("GetName")) + "\n" for _ in range(2)).encode())
        with sock.makefile("rb") as lines:
            self.assertEqual([json.loads(lines.readline())["ok"] for _ in range(2)], [True, True])

    def test_the_handler_never_reads_without_the_total_deadline(self):
        """Guard: a buffered read in the handler would bring back a per-byte limit."""
        tree = ast.parse(Path(rb.__file__).read_text(encoding="utf-8"))
        handler = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "_Handler")
        self.assertEqual(ast.unparse(handler.bases[0]), "socketserver.BaseRequestHandler")
        readers = {f.name for f in handler.body if isinstance(f, ast.FunctionDef) for n in ast.walk(f)
                   if isinstance(n, ast.Attribute) and n.attr in ("recv", "recv_into", "makefile", "readline")}
        self.assertEqual(readers, {"_read_line", "_peer_gone"})


class ValueTests(BridgeCase):
    def test_number_keys_come_back_as_numbers(self):
        markers = self.client(self.start().port).GetMarkers()
        self.assertEqual(markers, {86400: {"color": "Blue"}, 0.5: {"color": "Red"}})
        self.assertIn(86400, markers)

    def test_an_older_client_still_gets_the_shape_it_reads(self):
        reply = self.ask(self.start().port, self.call("GetMarkers"))
        self.assertEqual(reply["result"]["value"], {"86400": {"color": "Blue"}, "0.5": {"color": "Red"}})

    def test_project_data_cannot_pass_for_an_object(self):
        proxy = self.client(self.start().port)
        self.assertEqual(proxy.GetMetadata(), {"__handle__": "h:forged:1", "Shot": "12"})
        self.assertEqual(proxy.GetOdd(), {"__pairs__": [["a", 1]], "Shot": "12"})

    def test_a_dict_argument_cannot_pass_for_an_object(self):
        proxy = self.client(self.start().port)
        manager = proxy.GetProjectManager()
        forged = {"__handle__": manager._handle}
        self.assertTrue(proxy.SetThing(forged))
        self.assertEqual(self.studio.seen, [forged])
        self.assertTrue(proxy.SetThing(manager))  # the real thing still arrives as itself
        self.assertIs(self.studio.seen[-1], self.studio)

    def test_an_object_marker_with_company_is_refused(self):
        reply = self.ask(self.start().port, self.call("SetThing", {"__handle__": "resolve", "x": 1}))
        self.assertEqual(reply["error"]["code"], "invalid_arguments")
        self.assertEqual(self.studio.seen, [])

    def test_a_reply_over_a_mebibyte_arrives(self):
        self.assertEqual(len(self.client(self.start().port).GetNotes()), 2 * 1024 * 1024)

    def test_a_reply_past_the_limit_says_so(self):
        bridge = self.start()
        with mock.patch.object(rb, "MAX_REPLY_BYTES", 1024), self.assertRaises(rbc.BridgeCallError) as caught:
            self.client(bridge.port).GetNotes()
        self.assertEqual(caught.exception.code, "reply_too_large")

    def test_a_short_list_is_not_handed_out_as_the_whole_answer(self):
        proxy = self.client(self.start(max_items=10).port)
        with self.assertRaises(rbc.BridgeCallError) as caught:
            proxy.GetItems()
        self.assertEqual(caught.exception.code, "incomplete_reply")
        self.assertEqual(caught.exception.details["dropped"], 30)

    def test_an_edit_that_ran_is_not_turned_into_an_error(self):
        proxy = self.client(self.start(max_items=10).port)
        with self.assertLogs("resolve-mcp.bridge-client", "WARNING"):
            self.assertEqual(len(proxy.AppendItems()), 10)
        self.assertEqual(proxy._transport.truncations[-1]["dropped"], 30)

    def test_private_names_are_absent_not_an_error(self):
        proxy = self.client(self.start().port)
        self.assertFalse(hasattr(proxy, "_repr_html_"))
        self.assertIsNone(getattr(proxy, "_anything", None))
        self.assertTrue(hasattr(proxy, "GetName"))

    def test_attribute_reads_are_a_required_operation(self):
        self.assertIn("get_attribute", rbc.REQUIRED_BRIDGE_OPERATIONS)

    def test_methods_that_run_code_are_refused(self):
        port = self.start().port
        for method, args in (("Execute", ["print(1)"]), ("RunScript", ["/x.py"]),
                             ("DoAction", ["Execute", {"cmd": "x"}]), ("DoAction", ["runscript"])):
            with self.subTest(method=method, args=args):
                reply = self.ask(port, self.call(method, *args))
                self.assertEqual(reply["error"]["code"], "method_not_allowed")
        self.assertEqual(self.studio.seen, [])
        self.assertTrue(self.ask(port, self.call("DoAction", "Time_Goto_GlobalStart"))["ok"])

    def test_set_current_timeline_reads_back_the_active_one(self):
        from tests.test_resolve_bridge import FakeResolve

        class Stuck(FakeResolve):
            def SetCurrentTimeline(self, timeline):
                return True

        for fake, works in ((FakeResolve(timelines=["A", "B"]), True), (Stuck(timelines=["A", "B"]), False)):
            ops = rbo.ResolveOperations(fake, media_roots=[self.folder], output_roots=[self.folder])
            with self.subTest(works=works):
                if works:
                    self.assertEqual(ops.dispatch("set_current_timeline", {"timeline_name": "B"}),
                                     {"current_timeline": "B"})
                else:
                    with self.assertRaises(rbo.OperationError):
                        ops.dispatch("set_current_timeline", {"timeline_name": "B"})


class MemoryTests(BridgeCase):
    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.folder, "requests.log")

    def memory(self, path=None, **kwargs):
        memory = rb.RequestMemory(self.log if path is None else path, **kwargs)
        self.addCleanup(memory.close)
        return memory

    def run_one(self, memory, request_id, ran=True):
        self.assertIsNone(memory.claim(request_id, None))
        if ran:
            memory.started(request_id)
        memory.finished(request_id, {"ok": True, "result": request_id}, ran=ran)

    def test_the_file_is_private_and_holds_only_ids(self):
        memory = self.memory()
        self.run_one(memory, "request-1")
        text = Path(self.log).read_text(encoding="utf-8")
        self.assertEqual(text.splitlines(), [f"memory {memory.id}", "request-1"])
        if os.name != "nt":
            self.assertEqual(os.stat(self.log).st_mode & 0o777, 0o600)

    def test_a_request_that_did_not_run_may_be_sent_again(self):
        memory = self.memory()
        self.run_one(memory, "request-1", ran=False)
        self.assertIsNone(memory.claim("request-1", memory.id))

    def test_the_file_and_the_memory_stay_small(self):
        memory = self.memory(capacity=8, replies_kept=2)
        for number in range(200):
            self.run_one(memory, f"request-{number}")
        self.assertLessEqual(len(memory._states), 8)
        self.assertEqual(len(memory._replies), 2)
        self.assertLess(len(Path(self.log).read_text(encoding="utf-8").splitlines()), 50)
        memory.close()
        self.assertEqual(self.memory(capacity=8).claim("request-199", memory.id)["error"]["code"], "outcome_unknown")

    def test_a_damaged_file_is_started_again_under_a_new_name(self):
        Path(self.log).write_bytes(b"\xff\x00 not ours\n")
        memory = self.memory()
        self.run_one(memory, "request-1")
        self.assertEqual(Path(self.log).read_text(encoding="utf-8").splitlines()[0], f"memory {memory.id}")

    def test_a_folder_that_cannot_be_written_leaves_a_working_memory(self):
        memory = self.memory(os.path.join(self.folder, "missing", "requests.log"))
        self.run_one(memory, "request-1")
        self.assertTrue(memory.claim("request-1", memory.id)["replayed"])

    def test_a_link_is_not_written_through(self):
        target = Path(self.folder) / "target"
        try:
            os.symlink(target, self.log)
        except (OSError, NotImplementedError):
            self.skipTest("links cannot be made here")
        self.run_one(self.memory(), "request-1")
        self.assertFalse(target.exists())

    def test_an_id_that_is_not_one_is_refused(self):
        reply = self.ask(self.start().port, self.call("AddMarker", request_id="two\nlines-of-it", remember=True))
        self.assertEqual(reply["error"]["code"], "invalid_request")
        self.assertEqual(self.studio.added, 0)

    def test_load_config_names_the_file_beside_the_config(self):
        path = Path(self.folder) / "bridge.json"
        path.write_text(json.dumps({**CONFIG, "port": 49632}), encoding="utf-8")
        os.chmod(path, 0o600)
        log = rb.load_config(str(path))["request_log"]
        self.assertEqual(os.path.dirname(log), os.path.abspath(self.folder))


class PolicyTests(unittest.TestCase):
    def test_every_documented_method_has_the_right_deadline(self):
        """Guard: a documented method that changes something is never read as a read."""
        import re
        from src.utils import bridge_deadlines as deadlines

        text = (REPO / "docs/reference/resolve_scripting_api.txt").read_text(encoding="utf-8")
        methods = set(re.findall(r"^  ([A-Z][A-Za-z0-9]+)\(", text, re.M))
        self.assertGreater(len(methods), 100)
        changing = re.compile(r"^(Set|Add|Delete|Create|Import|Export|Load|Save|Append|Insert|Start|Stop|Apply|Copy|"
                              r"Move|Remove|Rename|Replace|Restore|Archive|Link|Unlink|Grab|Update|Reset|Clear)")
        slow = re.compile(r"^(Transcribe|Analyze|Perform|Detect|Stabilize|SmartReframe|Archive|Restore|RenderWith|"
                          r"CreateMagicMask|RegenerateMagicMask|CreateSubtitles|GenerateSpeech|AutoSync)")
        for method in sorted(methods):
            seconds, changes = deadlines.policy("call", {"method": method})
            with self.subTest(method=method):
                if changing.match(method):
                    self.assertTrue(changes)
                    self.assertGreaterEqual(seconds, deadlines.CHANGE_SECONDS)
                if slow.match(method):
                    self.assertEqual(seconds, deadlines.LONG_SECONDS)
                if method.startswith(("Get", "Is")):
                    self.assertEqual((seconds, changes), (deadlines.READ_SECONDS, False))

    def test_an_unknown_operation_counts_as_a_change(self):
        from src.utils import bridge_deadlines as deadlines

        self.assertTrue(deadlines.policy("something_new", {})[1])
        self.assertTrue(deadlines.policy("set_item", {})[1])
        self.assertTrue(deadlines.policy("call", {"method": "IsolateVoice"})[1])
        self.assertFalse(deadlines.policy("call", {"method": "FindTool"})[1])
        self.assertFalse(deadlines.policy("health", {})[1])


class ServerAnswerTests(unittest.TestCase):
    def test_an_unknown_outcome_is_not_offered_for_retry(self):
        from src import server

        def call():
            raise rbc.BridgeOutcomeUnknown("AddMarker may have run")

        answer = server._call_under_gate("timeline_markers.add", call)
        self.assertEqual(answer["error"]["code"], "OUTCOME_UNKNOWN")
        self.assertFalse(answer["error"]["retryable"])
        self.assertIn("remediation", answer["error"])

    def test_any_other_error_still_reaches_the_caller(self):
        from src import server

        def call():
            raise rbc.BridgeCallError("stale_handle", "gone")

        with self.assertRaises(rbc.BridgeCallError):
            server._call_under_gate("timeline_markers.add", call)


@unittest.skipIf(sys.platform == "win32", "POSIX parent check")
class ParentCheckTests(unittest.TestCase):
    def test_no_process_is_started_to_ask_about_a_parent_that_has_not_changed(self):
        bridge = rb.Bridge(object(), dict(CONFIG), lambda *_: {})
        polls = []

        def parent_pid():
            polls.append(1)
            if len(polls) > 3:
                bridge.request_stop("exit")
            return 4242

        with mock.patch.object(rb.os, "getppid", parent_pid), \
                mock.patch.object(rb, "_process_is_alive", return_value=True), \
                mock.patch.object(rb, "_process_name", return_value="Resolve") as name, \
                mock.patch.dict(rb.parent_has_exited.__kwdefaults__,
                                {"getppid": parent_pid, "is_alive": lambda pid: True, "name_of": name}):
            outcome = bridge.serve(poll_seconds=0.01, host_model={
                "blocking_required": True, "parent_pid": 4242, "parent_name": "Resolve"})
        self.assertEqual(outcome["stop_reason"], "exit")
        name.assert_not_called()

    def test_a_changed_parent_still_ends_the_bridge(self):
        bridge = rb.Bridge(object(), dict(CONFIG), lambda *_: {})
        outcome = bridge.serve(poll_seconds=0.01, host_model={
            "blocking_required": True, "parent_pid": os.getppid() + 1, "parent_name": "Resolve"})
        self.assertEqual(outcome["stop_reason"], "resolve_exited")


if __name__ == "__main__":
    unittest.main()
