"""The opt-in Lua mailbox bridge for free Resolve 21.1 (`resolve_lua_bridge.lua`).

Two layers:

- **Static checks that always run**: the Lua operation names match
  `resolve_bridge_ops`, the Lua source calls no code-running primitive on
  request content, the runtime ships in the npm package, and the Python client's
  signing, reply checks, privacy checks and installer gates.
- **The Lua itself, run in LuaJIT** through `lupa` (the same LuaJIT 2.1 family
  Resolve embeds) when it is installed — CI installs it. SHA-256 and HMAC
  against NIST and RFC 4231 vectors and against `hashlib`; canonical JSON
  against `json.dumps`; requests signed by `resolve_bridge.sign_request`
  verified, tampered, replayed and expired; hostile request files; and the full
  loop end to end, the real client against the real Lua with a fake Resolve.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from src.utils import resolve_bridge as rb  # noqa: E402
from src.utils import resolve_bridge_ops as rbo  # noqa: E402
from src.utils import resolve_lua_mailbox as lua  # noqa: E402
from src.utils.resolve_bridge_client import BridgeCallError, BridgeUnavailable  # noqa: E402

LUA_SOURCE_PATH = REPO / "src" / "utils" / "resolve_lua_bridge.lua"
LUA_SOURCE = LUA_SOURCE_PATH.read_text(encoding="utf-8")

try:  # optional: runs the Lua in LuaJIT
    from lupa import luajit21 as _lupa_luajit
except ImportError:  # pragma: no cover - depends on the environment
    _lupa_luajit = None

needs_luajit = unittest.skipIf(
    _lupa_luajit is None,
    "needs LuaJIT 2.1 through lupa (pip install lupa==2.9; lupa ships no LuaJIT on macOS)")

#: On Windows LuaJIT raises Lua errors as SEH exceptions (code 0xe24c4a02),
#: which it catches itself; faulthandler, which pytest turns on, still prints a
#: "Windows fatal exception" and a full stack for each. Off for this module only.
_FAULTHANDLER_WAS_ON = False


def setUpModule() -> None:
    global _FAULTHANDLER_WAS_ON
    import faulthandler

    if os.name == "nt" and faulthandler.is_enabled():
        _FAULTHANDLER_WAS_ON = True
        faulthandler.disable()


def tearDownModule() -> None:
    import faulthandler

    # A Lua loop thread left running keeps calling time.sleep for the rest of
    # the pytest process, which breaks any later test that patches time.sleep
    # process-wide (test_resolve_quit_and_remote's fake clock did, in CI).
    alive = [harness.dir.name for harness in list(_HARNESSES) if harness.thread.is_alive()]
    _HARNESSES.clear()
    if alive:
        # faulthandler stays off: with a LuaJIT thread still running it would
        # turn LuaJIT's own SEH exceptions into a crash of the whole run, and
        # this message would never be seen.
        raise AssertionError(f"Lua loop threads still running after the module: {alive}")
    if _FAULTHANDLER_WAS_ON:
        faulthandler.enable(file=sys.__stderr__)


def _lua_list(name: str) -> list:
    match = re.search(rf"^M\.{name}\s*=\s*\{{([^}}]*)\}}", LUA_SOURCE, re.MULTILINE)
    if not match:
        raise AssertionError(f"M.{name} not found in the Lua source")
    return re.findall(r'"([a-z_]+)"', match.group(1))


def _code_only(source: str) -> str:
    """The Lua source without comments or string literals."""
    source = re.sub(r"--\[(=*)\[.*?\]\1\]", "", source, flags=re.DOTALL)
    source = re.sub(r"\[(=*)\[.*?\]\1\]", '""', source, flags=re.DOTALL)
    source = re.sub(r'"(?:\\.|[^"\\\n])*"', '""', source)
    source = re.sub(r"'(?:\\.|[^'\\\n])*'", "''", source)
    return re.sub(r"--[^\n]*", "", source)


# ── static: always run ───────────────────────────────────────────────────────


class OperationParityTests(unittest.TestCase):
    """The Lua surface is a named subset of the Python one, class for class."""

    def test_every_lua_operation_exists_in_python_with_the_same_class(self) -> None:
        ops = rbo.ResolveOperations
        for lua_name, py_names in (
            ("READ_OPERATIONS", ops.READ_OPERATIONS),
            ("WRITE_OPERATIONS", ops.WRITE_OPERATIONS),
            ("LIFECYCLE_OPERATIONS", ops.LIFECYCLE_OPERATIONS),
        ):
            for name in _lua_list(lua_name):
                with self.subTest(op=name):
                    self.assertIn(name, py_names, f"Lua {lua_name} has {name!r}, Python's does not")

    def test_every_listed_operation_has_a_handler_and_no_handler_is_unlisted(self) -> None:
        listed = set(_lua_list("READ_OPERATIONS") + _lua_list("WRITE_OPERATIONS") + _lua_list("LIFECYCLE_OPERATIONS"))
        handlers = set(re.findall(r"^function OPS\.([a-z_]+)\(", LUA_SOURCE, re.MULTILINE))
        self.assertEqual(listed, handlers)

    def test_the_client_names_the_same_operations(self) -> None:
        listed = sorted(_lua_list("READ_OPERATIONS") + _lua_list("WRITE_OPERATIONS") + _lua_list("LIFECYCLE_OPERATIONS"))
        self.assertEqual(sorted(lua.OPERATIONS), listed)

    def test_the_first_surface_is_read_only(self) -> None:
        self.assertEqual(_lua_list("WRITE_OPERATIONS"), [])
        for name in lua.OPERATIONS:
            self.assertNotRegex(name, r"delete|remove|import|export|archive|close|set_|save")

    def test_protocol_constants_match_the_python_bridge(self) -> None:
        def const(name: str) -> str:
            match = re.search(rf'^M\.{name}\s*=\s*"?([^"\s]+)"?', LUA_SOURCE, re.MULTILINE)
            assert match, name
            return match.group(1)

        self.assertEqual(const("PROTOCOL_VERSION"), rb.PROTOCOL_VERSION)
        self.assertEqual(int(const("MAX_REQUEST_BYTES")), rb.MAX_REQUEST_BYTES)
        self.assertEqual(int(const("NONCE_RETENTION_FACTOR")), rb._NONCE_RETENTION_FACTOR)
        self.assertEqual(int(const("MAX_ITEMS")), rbo.ResolveOperations.DEFAULT_MAX_ITEMS)
        self.assertEqual(const("SURFACE_VERSION"), rbo.PROTOCOL_SURFACE_VERSION)
        self.assertEqual(int(const("LOOKAHEAD")), lua.LUA_LOOKAHEAD)


class NoCodeExecutionInLuaTests(unittest.TestCase):
    """The Lua side of tests/test_no_caller_code_execution.py: requests are data.

    `loadfile` is the only way left to read a file inside Resolve, so it appears
    exactly once — in the data loader, which runs the chunk with an empty
    environment. Nothing else that turns text into code is called anywhere.
    """

    def setUp(self) -> None:
        self.code = _code_only(LUA_SOURCE)

    def test_no_code_running_primitive_is_called(self) -> None:
        forbidden = [
            r"\bloadstring\s*\(", r"\bdofile\s*\(", r"(?<![\w.])load\s*\(", r"\brequire\s*\(",
            r"[:.]Execute\s*\(", r"\bRunScript\b", r"\bDoAction\b", r"\bos\.execute\b", r"\bio\.\w+\s*\(",
            r"\bffi\.\w+\s*\(", r"\bdebug\.sethook\b", r"\bcoroutine\.\w+\s*\(",
        ]
        for pattern in forbidden:
            with self.subTest(pattern=pattern):
                self.assertIsNone(re.search(pattern, self.code), pattern)

    def test_string_dump_only_inspects_bytecode(self) -> None:
        # It turns a function into bytes, never bytes into code; it is used once,
        # to read what a compiled chunk would do before it is allowed to run.
        uses = [m.start() for m in re.finditer(r"\bstring\.dump\b", self.code)]
        inspector = re.search(r"local function bytecode_shape\(.*?\nend\n", self.code, re.DOTALL)
        self.assertTrue(uses)
        for at in uses:
            self.assertTrue(inspector.start() <= at < inspector.end())

    def test_loadfile_is_called_once_and_only_under_an_empty_environment(self) -> None:
        calls = re.findall(r"\bloadfile\s*\(", self.code)
        self.assertEqual(len(calls), 1)
        loader = re.search(r"local function load_data_file\(.*?\nend\n", self.code, re.DOTALL)
        self.assertIsNotNone(loader)
        body = loader.group(0)
        # Text only (LuaJIT does not verify bytecode), proven a literal table before it runs.
        raw = re.search(r"local function load_data_file\(.*?\nend\n", LUA_SOURCE, re.DOTALL).group(0)
        self.assertRegex(raw, r'loadfile\(path,\s*"t"\)')
        self.assertRegex(body, r"setfenv\(chunk,\s*\{\}\)")
        self.assertLess(body.index("is_literal_table(chunk)"), body.index("setfenv(chunk"))
        self.assertLess(body.index("setfenv(chunk"), body.index("pcall(chunk)"))

    def test_dispatch_is_by_name_from_the_fixed_table(self) -> None:
        self.assertRegex(self.code, r"rawget\(OPS,\s*operation\)")
        # No other way to reach a function named by the request.
        self.assertNotRegex(self.code, r"_G\s*\[")
        self.assertNotRegex(self.code, r"ctx\.resolve\s*\[\s*operation")

    def test_the_signature_is_checked_before_the_request_is_parsed(self) -> None:
        body = re.search(r"function M\.authenticate\(.*?\nend\n", self.code, re.DOTALL).group(0)
        self.assertLess(body.index("digest_equal("), body.index("decode_canonical("))


#: Text that ends in, or contains, what a fixed-level long bracket would close on.
LONG_STRING_CASES = ("plain", "]]", "a]=]b]]", "]==]]=]]", "x" * 10, "x]", "x]=]", "x]=", "]", "]=", "]==]",
                     "trailing ]=]]", "é 😀 ]", "")


class PackagingTests(unittest.TestCase):
    def test_the_lua_runtime_ships_in_the_npm_package(self) -> None:
        files = json.loads((REPO / "package.json").read_text(encoding="utf-8"))["files"]
        self.assertTrue(any(pattern in ("src/**/*.lua", "src/utils/resolve_lua_bridge.lua") for pattern in files), files)

    def test_the_runtime_names_its_mailbox_exactly_once(self) -> None:
        self.assertEqual(LUA_SOURCE.count(lua.MAILBOX_PLACEHOLDER), 1)
        folder = Path("C:/Users/x/.davinci-resolve-mcp/lua-bridge")
        rendered = lua.render_runtime(folder)
        self.assertNotIn(lua.MAILBOX_PLACEHOLDER, rendered)
        self.assertIn(f"M.MAILBOX = {lua.lua_long_string(str(folder))}\n", rendered)

    def test_a_path_with_a_line_break_is_refused(self) -> None:
        for path in ("/tmp/a\nb", "C:/x/a\rb"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                lua.render_runtime(Path(path))

    def test_text_lua_would_not_read_back_is_refused(self) -> None:
        for text in ("a\rb", "\nleading", "\r\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                lua.lua_long_string(text)

    def test_lua_long_string_cannot_be_closed_early(self) -> None:
        for text in LONG_STRING_CASES:
            literal = lua.lua_long_string(text)
            level = re.match(r"\[(=*)\[", literal).group(1)
            closing = f"]{level}]"
            self.assertNotIn(closing, text + "]", text)
            self.assertTrue(literal.endswith(closing))

    @needs_luajit
    def test_lua_reads_every_long_string_back_exactly(self) -> None:
        runtime = _lupa_luajit.LuaRuntime(unpack_returned_tuples=True)
        for text in LONG_STRING_CASES:
            with self.subTest(text=text):
                self.assertEqual(runtime.execute("return " + lua.lua_long_string(text)), text)

    @needs_luajit
    def test_the_rendered_runtime_watches_exactly_the_mailbox_it_was_given(self) -> None:
        for folder in ("C:/x/mb]==", "C:/x/mb]==]", "/tmp/a]", "/tmp/a]=", "C:/Users/é 😀/lua-bridge"):
            with self.subTest(folder=folder):
                runtime = _lupa_luajit.LuaRuntime(unpack_returned_tuples=True)
                runtime.execute("RESOLVE_MCP_LUA_BRIDGE_LIBRARY = true")
                module = runtime.execute(lua.render_runtime(Path(folder)))
                self.assertEqual(module.MAILBOX, str(Path(folder)))

    def test_config_lua_only_accepts_a_urlsafe_token(self) -> None:
        good = secrets.token_urlsafe(32)
        self.assertEqual(lua.render_config_lua(good, 60), f'return {{ token = "{good}", skew = 60 }}\n')
        for bad in ("short", good + '"', good + "]]", good + "\n"):
            with self.assertRaises(ValueError):
                lua.render_config_lua(bad, 60)


def _signed_prefs(token: str, value: dict, *, key: str = "Reply") -> str:
    body = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    mac = hmac.new(token.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return ("{\n\tGlobal = {\n\t\tResolveMCPLuaBridge = {\n\t\t\t%s = \"v1:%s:%s\"\n\t\t},\n"
            "\t\tPaths = { Map = { [\"Temp:\"] = \"C:\\\\x\" } }\n\t}\n}\n") % (key, mac, body.hex())


class SignedPrefsTests(unittest.TestCase):
    """Replies and the heartbeat are signed: a dropped-in file is refused."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.token = secrets.token_urlsafe(32)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_the_heartbeat_is_read_across_fusions_rewrite_gap(self) -> None:
        # Measured live: SavePrefs deletes status.prefs and writes it again.
        text = _signed_prefs(self.token, {"state": "running", "session": "abcd1234", "time": 1})
        timer = threading.Timer(0.05, self.write, args=(lua.STATUS_FILE, text))
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual(lua.read_status(self.dir, self.token)["session"], "abcd1234")

    def test_a_missing_heartbeat_still_fails_soon(self) -> None:
        started = time.monotonic()
        with self.assertRaises(lua.MailboxError):
            lua.read_status(self.dir, self.token)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_a_signed_payload_is_read(self) -> None:
        path = self.write("r.prefs", _signed_prefs(self.token, {"ok": True, "result": {"name": "é"}}))
        self.assertEqual(lua.read_signed_prefs(path, self.token)["result"]["name"], "é")

    def test_another_token_is_refused(self) -> None:
        path = self.write("r.prefs", _signed_prefs(secrets.token_urlsafe(32), {"ok": True}))
        with self.assertRaises(lua.MailboxError) as caught:
            lua.read_signed_prefs(path, self.token)
        self.assertEqual(caught.exception.code, "unauthorized_reply")

    def test_a_flipped_byte_is_refused(self) -> None:
        text = _signed_prefs(self.token, {"ok": True, "result": 1})
        body = re.search(r':([0-9a-f]+)"', text).group(1)
        flipped = body[:-1] + ("0" if body[-1] != "0" else "1")
        path = self.write("r.prefs", text.replace(body, flipped))
        with self.assertRaises(lua.MailboxError):
            lua.read_signed_prefs(path, self.token)

    def test_a_file_still_being_written_is_incomplete_not_forged(self) -> None:
        path = self.write("r.prefs", "{\n\tGlobal = {\n")
        with self.assertRaises(lua.MailboxError) as caught:
            lua.read_signed_prefs(path, self.token)
        self.assertEqual(caught.exception.code, "mailbox_incomplete")

    def test_a_reply_must_answer_this_request(self) -> None:
        request = {"nonce": "n" * 32}
        check = lua.LuaMailboxTransport._check_binding
        check({"session": "s1", "seq": 3, "reply_to": "n" * 32, "ok": True}, request, "s1", 3)
        for reply in (
            {"session": "s2", "seq": 3, "reply_to": "n" * 32, "ok": True},
            {"session": "s1", "seq": 4, "reply_to": "n" * 32, "ok": True},
            {"session": "s1", "seq": 3, "reply_to": "m" * 32, "ok": True},
            {"session": "s1", "seq": 3, "reply_to": None, "ok": True},
        ):
            with self.subTest(reply=reply), self.assertRaises(lua.MailboxError):
                check(reply, request, "s1", 3)
        # A refusal of a request that could not be read names no request.
        check({"session": "s1", "seq": 3, "reply_to": None, "ok": False}, request, "s1", 3)


class PrivacyTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_a_group_readable_mailbox_is_refused(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        os.chmod(folder, 0o750)
        self.assertFalse(lua.check_privacy(folder)[0])
        os.chmod(folder, 0o700)
        self.assertTrue(lua.check_privacy(folder)[0])

    def test_the_windows_dacl_rule(self) -> None:
        me = "S-1-5-21-1-2-3-1001"
        allow = lambda sid, flags=0: (0, flags, sid)  # noqa: E731
        cases = [
            ("only me", True, [allow(me)], True),
            ("me plus what Python 3.13 mkdir(0o700) writes", True,
             [allow(me), allow("S-1-5-18"), allow("S-1-5-32-544"), allow("S-1-3-4")], True),
            ("a deny entry only narrows", True, [allow(me), (1, 0, "S-1-1-0")], True),
            ("Users can read", True, [allow(me), allow("S-1-5-32-545")], False),
            ("Everyone can read", True, [allow(me), allow("S-1-1-0")], False),
            ("Authenticated Users", True, [allow(me), allow("S-1-5-11")], False),
            ("another account", True, [allow("S-1-5-21-1-2-3-1002")], False),
            ("still inheriting", False, [allow(me)], False),
            ("an inherited entry", True, [allow(me, 0x10)], False),
            ("an object ACE", True, [allow(me), (5, 0, "")], False),
            ("null DACL", True, None, False),
            ("nobody grants me", True, [allow("S-1-5-18")], False),
        ]
        for name, protected, aces, expected in cases:
            with self.subTest(name):
                self.assertEqual(lua.judge_dacl(me, protected, aces)[0], expected)
        self.assertFalse(lua.judge_dacl(None, True, [allow(me)])[0])
        self.assertFalse(lua.judge_dacl(me, True, [allow(me)], "S-1-5-21-1-2-3-1002")[0], "another owner")
        self.assertFalse(lua.judge_dacl(me, True, [allow(me)], "")[0], "an unreadable owner")
        for owner in (me, "S-1-5-18", "S-1-5-32-544"):
            self.assertTrue(lua.judge_dacl(me, True, [allow(me)], owner)[0], owner)

    @unittest.skipUnless(os.name == "nt", "Windows ACLs")
    def test_a_restricted_folder_reads_back_private_and_a_widened_one_does_not(self) -> None:
        import subprocess
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        self.assertFalse(lua.check_privacy(folder)[0], "a fresh temp folder inherits its parent's ACL")
        self.assertTrue(lua.restrict_folder(folder)[0])
        self.assertEqual(lua.check_privacy(folder), (True, "ACL: this account, plus SYSTEM/Administrators at most"))
        subprocess.run(["icacls", str(folder), "/grant", "*S-1-5-32-545:(R)"], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=10, check=True)
        private, why = lua.check_privacy(folder)
        self.assertFalse(private)
        self.assertIn("S-1-5-32-545", why)
        self.assertTrue(lua.restrict_folder(folder)[0], "re-running the installer narrows it again")
        self.assertTrue(lua.check_privacy(folder)[0])

    def test_a_file_inside_may_inherit_but_may_not_grant_anyone_else(self) -> None:
        user = "S-1-5-21-1-2-3-1001"
        inherited, explicit = 0x10, 0
        self.assertTrue(lua.judge_file_dacl(user, [(0, inherited, user), (0, inherited, "S-1-5-18")], user)[0])
        self.assertTrue(lua.judge_file_dacl(user, [(1, explicit, "S-1-1-0"), (0, inherited, user)], user)[0])
        for aces, owner in (
            ([(0, explicit, "S-1-1-0")], user),            # Everyone, explicit
            ([(0, inherited, "S-1-5-32-545")], user),      # Users, even inherited
            ([(0, explicit, user)], "S-1-5-21-9-9-9-500"),  # another owner
            (None, user),                                  # null DACL
            ([(5, explicit, user)], user),                 # an ACE type the check does not know
        ):
            with self.subTest(aces=aces, owner=owner):
                self.assertFalse(lua.judge_file_dacl(user, aces, owner)[0])

    @unittest.skipUnless(os.name == "nt", "Windows ACLs")
    def test_files_already_inside_are_reset_and_checked(self) -> None:
        import subprocess

        def icacls(*arguments):
            subprocess.run(["icacls", *arguments], stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                           check=True)

        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        self.assertTrue(lua.restrict_folder(folder)[0])
        granted, protected = folder / "client-seq", folder / "status.prefs"
        granted.write_text("x", encoding="utf-8")
        protected.write_text("x", encoding="utf-8")
        icacls(str(granted), "/grant", "*S-1-1-0:(R)")                       # Everyone, explicit
        icacls(str(protected), "/inheritance:r", "/grant", "*S-1-5-32-545:(R)")  # its own ACL
        private, why = lua.check_privacy(folder)
        self.assertFalse(private, "a file another account can open by path is not private")
        self.assertIn(granted.name, why)
        self.assertEqual(lua.restrict_folder(folder), (True, "ACL: this account only"))
        self.assertTrue(lua.check_privacy(folder)[0], lua.check_privacy(folder))

    @unittest.skipUnless(os.name == "nt", "Windows ACLs")
    def test_restricting_an_already_private_folder_succeeds(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        for _ in range(3):
            self.assertEqual(lua.restrict_folder(folder), (True, "ACL: this account only"))
        self.assertTrue(lua.check_privacy(folder)[0])

    def test_connect_refuses_a_mailbox_that_is_not_private(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / lua.ENABLED_MARKER).write_text("x", encoding="utf-8")
        with mock.patch.object(lua, "check_privacy", return_value=(False, "shared")):
            with self.assertRaisesRegex(BridgeUnavailable, "not private"):
                lua.connect(mailbox=folder)

    def test_connect_refuses_when_not_opted_in(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        with self.assertRaisesRegex(BridgeUnavailable, "opt-in"):
            lua.connect(mailbox=folder)

    def test_status_of_a_fresh_machine_is_off_and_says_how_to_opt_in(self) -> None:
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        folder = base / "absent"
        report = lua.status(folder)
        self.assertEqual(report["tier"], "unsupported")
        self.assertFalse(report["enabled"])
        self.assertFalse(report["alive"])
        self.assertIn("--lua-bridge", report["remediation"])
        self.assertIn("UNSUPPORTED", report["warning"])


# ── the Lua, run in LuaJIT ───────────────────────────────────────────────────


def _runtime(*, encoding: str | None = "utf-8"):
    runtime = _lupa_luajit.LuaRuntime(unpack_returned_tuples=True, encoding=encoding)
    runtime.execute("RESOLVE_MCP_LUA_BRIDGE_LIBRARY = true")
    module = runtime.execute(LUA_SOURCE)
    return runtime, module


def _first(value):
    return value[0] if isinstance(value, tuple) else value


@needs_luajit
class CryptoVectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.L, cls.M = _runtime(encoding=None)

    def sha(self, data: bytes) -> str:
        return self.M.hex(self.M.sha256(data)).decode("ascii")

    def mac(self, key: bytes, data: bytes) -> str:
        return self.M.hex(self.M.hmac_sha256(key, data)).decode("ascii")

    def test_nist_sha256_vectors(self) -> None:
        vectors = {
            b"": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            b"abc": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq":
                "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1",
            b"a" * 1_000_000: "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0",
        }
        for data, expected in vectors.items():
            with self.subTest(length=len(data)):
                self.assertEqual(self.sha(data), expected)

    def test_rfc4231_hmac_sha256_vectors(self) -> None:
        long_key = b"\xaa" * 131
        vectors = [
            (b"\x0b" * 20, b"Hi There", "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"),
            (b"Jefe", b"what do ya want for nothing?", "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"),
            (b"\xaa" * 20, b"\xdd" * 50, "773ea91e36800e46854db8ebd09181a72959098b3ef8c122d9635514ced565fe"),
            (bytes(range(1, 26)), b"\xcd" * 50, "82558a389a443c0ea4cc819899f2083a85f0faa3e578f8077a2e3ff46729665b"),
            (long_key, b"Test Using Larger Than Block-Size Key - Hash Key First",
             "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54"),
            (long_key, b"This is a test using a larger than block-size key and a larger than block-size data. "
                       b"The key needs to be hashed before being used by the HMAC algorithm.",
             "9b09ffa71b942fcb27635fbcd5b0e944bfdc63644f0713938a7f51535c3a35e2"),
        ]
        for index, (key, data, expected) in enumerate(vectors, 1):
            with self.subTest(case=index):
                self.assertEqual(self.mac(key, data), expected)

    def test_every_padding_boundary_and_key_length_against_hashlib(self) -> None:
        rng = random.Random(203)
        for length in list(range(0, 200)) + [447, 448, 512, 4095, 4096, 65537]:
            data = bytes(rng.getrandbits(8) for _ in range(length))
            key = bytes(rng.getrandbits(8) for _ in range(rng.choice([0, 1, 32, 43, 63, 64, 65, 200])))
            with self.subTest(length=length):
                self.assertEqual(self.sha(data), hashlib.sha256(data).hexdigest())
                self.assertEqual(self.mac(key, data), hmac.new(key, data, hashlib.sha256).hexdigest())

    def test_digest_compare(self) -> None:
        self.assertTrue(self.M.digest_equal(b"a" * 64, b"a" * 64))
        self.assertFalse(self.M.digest_equal(b"a" * 64, b"a" * 63 + b"b"))
        self.assertFalse(self.M.digest_equal(b"a" * 64, b"a" * 63))


_ALPHABET = ["a", "Z", "~", " ", '"', "\\", "/", "\n", "\t", "\x7f", "\x00", "\x1f", "é", "日", "😀", "\u2028", "\ud7ff", "\ufffd"]


def _random_value(rng: random.Random, depth: int = 0):
    roll = rng.random()
    if depth > 3 or roll < 0.35:
        return rng.choice([
            "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 6))),
            rng.randint(-(2 ** 53) + 1, 2 ** 53 - 1), rng.randint(-1000, 1000), True, False, None,
            rng.uniform(-1e6, 1e6), rng.choice([0.1, 1e-05, 1e16, 1.5e300, 23.999, 0.5, 2.5e-7, 123456789.125, -0.0001]),
        ])
    if roll < 0.7:
        return {"".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 5))): _random_value(rng, depth + 1)
                for _ in range(rng.randint(0, 4))}
    return [_random_value(rng, depth + 1) for _ in range(rng.randint(0, 4))]


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@needs_luajit
class CanonicalJsonTests(unittest.TestCase):
    """Lua's JSON is Python's canonical_request JSON, byte for byte."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.L, cls.M = _runtime()

    def to_lua(self, value):
        if isinstance(value, dict):
            table = self.L.table()
            for k, v in value.items():
                table[k] = self.to_lua(v)
            return table
        if isinstance(value, list):
            return self.M.array(self.L.table(*[self.to_lua(v) for v in value]))
        if value is None:
            return self.M.NULL
        return value

    @staticmethod
    def same(python: str, lua_text: str) -> bool:
        # Lua has one number type, so an integral float (24.0) comes out as 24.
        return lua_text == python or re.sub(r"(?<=\d)\.0(?=[,\]}]|$)", "", python) == lua_text

    def test_encoding_matches_json_dumps(self) -> None:
        rng = random.Random(2031)
        for _ in range(2000):
            value = _random_value(rng)
            with self.subTest(value=repr(value)[:80]):
                self.assertTrue(self.same(_canonical(value), self.M.encode(self.to_lua(value))))

    def test_python_canonical_text_decodes_and_reencodes_to_itself(self) -> None:
        rng = random.Random(2032)
        for _ in range(2000):
            text = _canonical(_random_value(rng))
            value = _first(self.M.decode_canonical(text))
            with self.subTest(text=text[:80]):
                self.assertIsNotNone(value)
                self.assertTrue(self.same(text, self.M.encode(value)))

    def test_float_repr_matches_python(self) -> None:
        rng = random.Random(7)
        samples = [0.1, 1e-05, 1e16, 1.5e300, 2.5e-7, 5e-324, 1.7976931348623157e308, 123.456, -0.000123, 0.3]
        samples += [rng.uniform(-1e20, 1e20) * 10 ** rng.randint(-30, 30) for _ in range(3000)]
        for value in samples:
            if value == int(value) and abs(value) < 2 ** 53:
                continue
            with self.subTest(value=value):
                self.assertEqual(self.M.encode_number(value), repr(value))

    def test_non_canonical_text_is_refused(self) -> None:
        for text in (
            '{"b":1,"a":2}', '{"a":1,"a":2}', '{"a": 1}', ' {"a":1}', '{"a":1} ', '"\u00e9"', '"\\u0041"',
            '"\\/"', '"\\u00E9"', '01', '1.50', '1e5', '[1,]', 'NaN', 'Infinity', '{"a":1}x', '"\\ud800"',
            '"\\udc00"', '"\x7f"', '"\\u000a"', "{'a':1}", "[1 ,2]", "tru", "", "-0", '{"a":-0}',
        ):
            with self.subTest(text=text):
                result = self.M.decode_canonical(text)
                self.assertIsNone(_first(result), text)

    def test_integral_floats_are_canonical_only_where_repr_writes_point_zero(self) -> None:
        self.assertEqual(json.dumps(123.0), "123.0")
        self.assertEqual(json.dumps(1e16), "1e+16")
        self.assertIsNotNone(_first(self.M.decode_canonical('{"a":123.0}')))
        self.assertIsNotNone(_first(self.M.decode_canonical('{"a":9999999999999998.0}')))
        self.assertIsNotNone(_first(self.M.decode_canonical('{"a":1e+16}')))
        for text in ('{"a":10000000000000000.0}', '{"a":-10000000000000000.0}', '{"a":100000000000000000000.0}'):
            with self.subTest(text=text):
                self.assertIsNone(_first(self.M.decode_canonical(text)))

    def test_negative_zero_follows_python(self) -> None:
        # json.dumps writes the float as -0.0 and never writes the int -0.
        self.assertEqual(json.dumps(-0.0), "-0.0")
        self.assertIsNotNone(_first(self.M.decode_canonical('{"a":-0.0}')))

    def test_nesting_is_bounded(self) -> None:
        self.assertIsNone(_first(self.M.decode_canonical("[" * 40 + "]" * 40)))
        self.assertIsNotNone(_first(self.M.decode_canonical("[" * 20 + "]" * 20)))


def _envelope(canonical: bytes, signature: str) -> str:
    return ("return { v = 1, canonical = " + lua.lua_long_string(canonical.decode("ascii"))
            + f', signature = "{signature}" }}\n')


@needs_luajit
class AuthenticationTests(unittest.TestCase):
    """Requests signed by resolve_bridge.sign_request, checked by the Lua side."""

    TOKEN = "t" * 48
    NOW = 1_800_000_000

    def setUp(self) -> None:
        self.L, self.M = _runtime()
        self.nonces = self.M.new_nonce_cache(60)
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def request(self, **overrides) -> dict:
        payload = {"protocol": rb.PROTOCOL_VERSION, "id": "req-" + secrets.token_hex(4), "timestamp": self.NOW,
                   "nonce": secrets.token_urlsafe(24), "operation": "health", "arguments": {},
                   "queue_limit": 23.999}
        payload.update(overrides)
        return payload

    def authenticate(self, payload: dict, *, token: str | None = None, now: int | None = None, tamper=None):
        signature = rb.sign_request(token or self.TOKEN, payload)
        canonical = rb.canonical_request(payload)
        if tamper:
            canonical, signature = tamper(canonical, signature)
        envelope = self.L.table_from({"v": 1, "canonical": canonical.decode("latin-1"), "signature": signature})
        result = self.M.authenticate(envelope, self.TOKEN, 60, self.nonces, now or self.NOW)
        if isinstance(result, tuple):
            return result[0], result[1] if len(result) > 1 else None
        return result, None

    def test_a_python_signed_request_is_accepted(self) -> None:
        payload = self.request(arguments={"timeline_name": "Montage é 😀", "n": [1, 2.5, None, True]})
        request, code = self.authenticate(payload)
        self.assertIsNone(code)
        self.assertEqual(request["operation"], "health")
        self.assertEqual(request["arguments"]["timeline_name"], "Montage é 😀")

    def test_python_rejects_and_accepts_the_same_signatures(self) -> None:
        payload = self.request()
        signature = rb.sign_request(self.TOKEN, payload)
        self.assertTrue(rb.signature_is_valid(self.TOKEN, payload, signature))
        self.assertEqual(self.M.sign(self.TOKEN, rb.canonical_request(payload).decode("ascii")), signature)

    def test_the_wrong_token_is_unauthorized(self) -> None:
        self.assertEqual(self.authenticate(self.request(), token="u" * 48)[1], "unauthorized")

    def test_any_changed_byte_is_unauthorized(self) -> None:
        payload = self.request()
        canonical = rb.canonical_request(payload)
        for index in range(0, len(canonical), 7):
            def tamper(c, s, index=index):
                flipped = c[:index] + bytes([c[index] ^ 0x01]) + c[index + 1:]
                return flipped, s
            with self.subTest(byte=index):
                self.nonces = self.M.new_nonce_cache(60)
                self.assertEqual(self.authenticate(payload, tamper=tamper)[1], "unauthorized")

    def test_a_malformed_signature_is_unauthorized(self) -> None:
        for signature in ("", "A" * 64, "0" * 63, "g" * 64):
            with self.subTest(signature=signature):
                self.assertEqual(self.authenticate(self.request(), tamper=lambda c, s, sig=signature: (c, sig))[1],
                                 "unauthorized")

    def test_skew_window(self) -> None:
        self.assertIsNone(self.authenticate(self.request(), now=self.NOW + 60)[1])
        self.assertEqual(self.authenticate(self.request(), now=self.NOW + 61)[1], "stale_request")
        self.assertEqual(self.authenticate(self.request(), now=self.NOW - 61)[1], "stale_request")

    def test_a_replay_is_refused(self) -> None:
        payload = self.request()
        self.assertIsNone(self.authenticate(payload)[1])
        self.assertEqual(self.authenticate(payload)[1], "replayed_request")

    def test_a_future_dated_replay_stays_refused_for_the_whole_window(self) -> None:
        # resolve_bridge._NONCE_RETENTION_FACTOR: pruning at one skew would forget
        # the nonce while its timestamp is still fresh.
        payload = self.request(timestamp=self.NOW + 60)
        self.assertIsNone(self.authenticate(payload, now=self.NOW)[1])
        self.assertEqual(self.authenticate(payload, now=self.NOW + 119)[1], "replayed_request")

    def test_protocol_and_wire_token_checks(self) -> None:
        self.assertEqual(self.authenticate(self.request(protocol="0.9"))[1], "protocol_mismatch")
        self.assertEqual(self.authenticate(self.request(token=self.TOKEN))[1], "unauthorized")
        self.assertEqual(self.authenticate(self.request(timestamp="1800000000"))[1], "unauthorized")
        self.assertEqual(self.authenticate(self.request(timestamp=1.5e9))[1], "unauthorized")
        self.assertEqual(self.authenticate(self.request(nonce="short"))[1], "unauthorized")

    def test_an_oversized_request_is_refused_before_hashing(self) -> None:
        payload = self.request(arguments={"pad": "x" * rb.MAX_REQUEST_BYTES})
        self.assertEqual(self.authenticate(payload)[1], "request_too_large")


@needs_luajit
class DataFileTests(unittest.TestCase):
    """A request file is data. Whatever it tries, nothing in it is called."""

    def setUp(self) -> None:
        self.L, self.M = _runtime()
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        # Everything a hostile file might reach for, recording any touch.
        self.L.execute("""
          touched = {}
          resolve = setmetatable({}, { __index = function(_, k) touched[#touched + 1] = 'resolve.' .. k end })
          bmd = { fileexists = function() return true end, wait = function() end }
          sentinel = function() touched[#touched + 1] = 'sentinel' end
        """)
        self.ctx = self.L.table_from({"token": "t" * 48, "skew": 60, "nonces": self.M.new_nonce_cache(60),
                                      "session": "abc", "primitives": self.L.table()})

    def handle(self, source: str) -> dict:
        path = self.dir / f"req-{secrets.token_hex(4)}.lua"
        path.write_text(source, encoding="utf-8")
        reply = self.M.handle(self.ctx, str(path), 1_800_000_000)
        return json.loads(self.M.encode(reply))

    def assert_refused(self, source: str, code: str = "invalid_request") -> None:
        reply = self.handle(source)
        self.assertFalse(reply["ok"], reply)
        self.assertEqual(reply["error"]["code"], code, reply)
        self.assertEqual(len(self.L.eval("touched")), 0, "a request file reached a global")

    def test_hostile_files_are_refused_without_side_effects(self) -> None:
        sig = '"' + "0" * 64 + '"'
        cases = [
            "sentinel() return {}",
            "return resolve.GetProjectManager",
            "return function() end",
            "return { v = 1, canonical = 'x', signature = %s, extra = 1 }" % sig,
            "return { v = 1, canonical = 'x' }",
            "return { v = '1', canonical = 'x', signature = %s }" % sig,
            "return { v = 1, canonical = sentinel, signature = %s }" % sig,
            "return setmetatable({}, {})",
            "return { v = 1, canonical = ('x'):rep(%d), signature = %s }" % (rb.MAX_REQUEST_BYTES + 1, sig),
            "local x = 0 while true do x = x + 1 end",
            "this is not lua",
            "",
            "return 42",
            "return { v = 1, canonical = print, signature = %s }" % sig,
            "return { v = 1, canonical = _G, signature = %s }" % sig,
        ]
        for source in cases:
            with self.subTest(source=source[:60]):
                reply = self.handle(source)
                self.assertFalse(reply["ok"])
                self.assertIn(reply["error"]["code"], {"invalid_request", "request_too_large", "unauthorized"})
                self.assertEqual(len(self.L.eval("touched")), 0)

    def test_anything_but_a_table_of_literals_is_refused_before_it_runs(self) -> None:
        # Each of these would do something if run: hang in C (pattern
        # backtracking), allocate gigabytes, loop, reach a string method.
        # The bytecode check refuses them unrun, and quickly.
        sig = '"' + "0" * 64 + '"'
        cases = [
            "local s=('a'):rep(1000) return { v = 1, canonical = s:find(('.-'):rep(60)..'b') and 'x' or 'y', "
            "signature = %s }" % sig,
            "local s = 'xxxxxxxx' for i = 1, 40 do s = s .. s end return { v = 1, canonical = s, signature = %s }" % sig,
            "while true do end",
            "return { v = 1, canonical = 'a' .. 'b', signature = %s }" % sig,
            "return { v = 1, canonical = ('x'):upper(), signature = %s }" % sig,
            "return { v = 1, canonical = 'x', signature = %s }, 2" % sig,
            "return { v = 1, canonical = 'x', signature = { 1 } }",
            "return { v = 1, canonical = 'x', signature = function() end }",
            "return { v = 1, canonical = x, signature = %s }" % sig,
            "local t = {} t.v = 1 return t",
        ]
        for source in cases:
            with self.subTest(source=source[:60]):
                started = time.monotonic()
                reply = self.handle(source)
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertEqual(reply["error"]["code"], "invalid_request", reply)
                self.assertIn("refused", reply["error"]["message"])

    def test_a_literal_table_in_any_key_order_reaches_the_signature_check(self) -> None:
        for source in ("return { signature = %s, canonical = 'x', v = 1 }", "local t = { v = 1, canonical = 'x', "
                       "signature = %s } return t"):
            with self.subTest(source=source):
                reply = self.handle(source % ('"' + "0" * 64 + '"'))
                self.assertEqual(reply["error"]["code"], "unauthorized", reply)

    def test_precompiled_bytecode_is_refused_unloaded(self) -> None:
        dump = self.L.eval("string.dump(function() return { v = 1, canonical = 'x', signature = 's' } end)")
        path = self.dir / "req-bytecode.lua"
        path.write_bytes(dump if isinstance(dump, bytes) else dump.encode("latin-1"))
        reply = json.loads(self.M.encode(self.M.handle(self.ctx, str(path), 1_800_000_000)))
        self.assertEqual(reply["error"]["code"], "invalid_request")
        self.assertIn("cannot load", reply["error"]["message"])

    def test_handling_leaves_no_hook_behind(self) -> None:
        self.handle("while true do end")
        self.assertIsNone(_first(self.L.eval("debug.gethook()")))

    def test_handle_never_raises(self) -> None:
        self.L.execute("bmd = nil")  # an operation-level failure deep inside
        reply = self.M.handle(self.L.table(), str(self.dir / "missing.lua"), 1)
        self.assertFalse(json.loads(self.M.encode(reply))["ok"])

    def test_a_well_formed_file_with_a_bad_signature_is_unauthorized(self) -> None:
        payload = {"protocol": "1.0", "id": "x1", "timestamp": 1_800_000_000, "nonce": "n" * 32,
                   "operation": "health", "arguments": {}}
        self.assert_refused(_envelope(rb.canonical_request(payload), "0" * 64), "unauthorized")

    def test_an_unknown_operation_is_refused_by_name(self) -> None:
        self.L.execute("ctx_resolve = {}")
        for operation in ("call", "__index", "list_media", "OPS", "dispatch"):
            payload = {"protocol": "1.0", "id": "x1", "timestamp": 1_800_000_000, "nonce": secrets.token_urlsafe(24),
                       "operation": operation, "arguments": {}}
            source = _envelope(rb.canonical_request(payload), rb.sign_request("t" * 48, payload))
            with self.subTest(operation=operation):
                reply = self.handle(source)
                self.assertEqual(reply["error"]["code"], "operation_not_allowed")
                self.assertEqual(sorted(reply["error"]["details"]["available"]), sorted(lua.OPERATIONS))

    def test_a_changing_request_is_refused_not_run_unprotected(self) -> None:
        payload = {"protocol": "1.0", "id": "x1234567", "timestamp": 1_800_000_000, "nonce": secrets.token_urlsafe(24),
                   "operation": "get_project", "arguments": {}, "remember": True}
        reply = self.handle(_envelope(rb.canonical_request(payload), rb.sign_request("t" * 48, payload)))
        self.assertEqual(reply["error"]["code"], "capability_unavailable")


# A fake Resolve in Lua, the same shape as the Python FakeTimeline below.
_FAKE_RESOLVE_LUA = r"""
local function timeline(name, i)
  return { GetName = function() return name end, GetStartFrame = function() return 86400 end,
           GetEndFrame = function() return 86400 + i * 100 end }
end
fake_timelines = {}
for i, name in ipairs(FAKE_TIMELINE_NAMES) do fake_timelines[i] = timeline(name, i) end
local project = { GetName = function() return FAKE_PROJECT end, GetTimelineCount = function() return #fake_timelines end,
  GetTimelineByIndex = function(_, i) return fake_timelines[i] end,
  GetCurrentTimeline = function() return fake_timelines[#fake_timelines] end }
local pm = { GetCurrentProject = function() if py_no_project() then return nil end return project end }
fake_prefs = {}
fakefu = { SetPrefs = function(_, k, v) fake_prefs[k] = v end,
           SavePrefs = function(_, path) py_save_prefs(path, fake_prefs["Global.ResolveMCPLuaBridge.Reply"] or "") end }
resolve = { GetProjectManager = function() return pm end, GetProductName = function() return "DaVinci Resolve" end,
  GetVersionString = function() return "21.1.1.10" end, GetCurrentPage = function() return "edit" end,
  Fusion = function() return fakefu end }
bmd = { fileexists = function(p) return py_exists(p) end, wait = function(s) py_wait(s) end,
        createuuid = function() return py_uuid() end }
"""


class _FakeTimeline:
    def __init__(self, name: str, index: int) -> None:
        self._name, self._index = name, index

    def GetName(self):
        return self._name

    def GetStartFrame(self):
        return 86400

    def GetEndFrame(self):
        return 86400 + self._index * 100


class _FakeProject:
    def __init__(self, name: str, timelines: list) -> None:
        self._name, self._timelines = name, timelines

    def GetName(self):
        return self._name

    def GetTimelineCount(self):
        return len(self._timelines)

    def GetTimelineByIndex(self, index):
        return self._timelines[index - 1]

    def GetCurrentTimeline(self):
        return self._timelines[-1] if self._timelines else None


class _FakeManager:
    def __init__(self, project) -> None:
        self._project = project

    def GetCurrentProject(self):
        return self._project


class _FakeResolve:
    def __init__(self, project) -> None:
        self._manager = _FakeManager(project)

    def GetProjectManager(self):
        return self._manager

    def GetProductName(self):
        return "DaVinci Resolve"

    def GetVersionString(self):
        return "21.1.1.10"

    def GetCurrentPage(self):
        return "edit"


#: Every harness made, so tearDownModule can prove no loop thread outlived it.
_HARNESSES: list = []


class LoopHarness:
    """The real Lua loop in LuaJIT on a thread, a temp mailbox, a fake Resolve.

    Register `stop` as a cleanup *before* `start`: start can fail after the
    thread is running (no heartbeat in time), and a loop left running would
    keep calling time.sleep for the rest of the test process.
    """

    def __init__(self, *, project: str = "Demo Project", timelines=("Edit 1", "Montage é 😀"),
                 no_project: bool = False, token: str | None = None) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.token = token or secrets.token_urlsafe(32)
        self.timelines = list(timelines)
        self.saves = 0
        self.status_delay = 0.0  # seconds a heartbeat takes to land
        (self.dir / lua.CONFIG_JSON).write_text(json.dumps({"token": self.token, "auth_clock_skew_seconds": 60}),
                                                encoding="utf-8")
        (self.dir / lua.CONFIG_LUA).write_text(lua.render_config_lua(self.token, 60), encoding="utf-8")
        (self.dir / lua.RUNTIME_FILE).write_text(lua.render_runtime(self.dir), encoding="utf-8")
        (self.dir / lua.ENABLED_MARKER).write_text("on", encoding="utf-8")
        (self.dir / lua.key_marker_name(self.token)).write_text("current", encoding="utf-8")
        self.L = _lupa_luajit.LuaRuntime(unpack_returned_tuples=True)
        g = self.L.globals()
        g.py_exists = lambda p: os.path.exists(p)
        g.py_wait = lambda s: time.sleep(s)
        g.py_uuid = lambda: secrets.token_hex(8)
        g.py_save_prefs = self._save_prefs
        g.FAKE_PROJECT = project
        # A Python flag, read through a callback: while the loop runs, its thread
        # holds the runtime, so setting a Lua global from another thread would block.
        self.no_project = no_project
        g.py_no_project = lambda: self.no_project
        g.FAKE_TIMELINE_NAMES = self.L.table(*self.timelines)
        self.L.execute(_FAKE_RESOLVE_LUA)
        self.L.execute("RESOLVE_MCP_LUA_BRIDGE_LIBRARY = true")
        self.M = self.L.execute((self.dir / lua.RUNTIME_FILE).read_text(encoding="utf-8"))
        self.stopped = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        _HARNESSES.append(self)

    def _save_prefs(self, path, value) -> None:
        self.saves += 1
        if self.status_delay and os.path.basename(path) == lua.STATUS_FILE:
            time.sleep(self.status_delay)
        text = ('{\n\tGlobal = {\n\t\tResolveMCPLuaBridge = {\n\t\t\tReply = "%s"\n\t\t},\n'
                '\t\tPaths = { Map = { ["Temp:"] = "C:\\\\Users\\\\me\\\\AppData" } }\n\t}\n}\n') % value
        temp = path + ".writing"
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, path)

    def _run(self) -> None:
        self.stopped = self.M.main(str(self.dir))

    def start(self) -> "LoopHarness":
        self.thread.start()
        deadline = time.monotonic() + 10
        while not (self.dir / lua.STATUS_FILE).exists():
            if time.monotonic() > deadline:
                raise AssertionError("the Lua loop never wrote a heartbeat")
            time.sleep(0.01)
        return self

    def client(self, **kwargs) -> lua.LuaBridgeClient:
        with mock.patch.object(lua, "check_privacy", return_value=(True, "test")):
            return lua.connect(mailbox=self.dir, **kwargs)

    def stop(self) -> None:
        try:
            (self.dir / lua.ENABLED_MARKER).unlink()
        except FileNotFoundError:
            pass
        if self.thread.is_alive():
            self.thread.join(10)
        shutil.rmtree(self.dir, ignore_errors=True)
        if self.thread.is_alive():
            raise AssertionError("the Lua loop did not stop within 10 s of losing its marker")


@needs_luajit
class EndToEndTests(unittest.TestCase):
    """The real client, the real Lua loop, files in between."""

    def setUp(self) -> None:
        self.loop = LoopHarness()
        self.addCleanup(self.loop.stop)
        self.loop.start()
        self.client = self.loop.client(timeout=10)

    def test_read_operations(self) -> None:
        project = self.client.get_project()
        self.assertEqual(project, {"name": "Demo Project", "timeline_count": 2, "current_timeline": "Montage é 😀"})
        timelines = self.client.list_timelines()
        self.assertEqual([t["name"] for t in timelines["timelines"]], ["Edit 1", "Montage é 😀"])
        self.assertFalse(timelines["truncated"])

    def test_health_reports_the_unsupported_tier_and_the_build(self) -> None:
        health = self.client.health()
        self.assertEqual(health["tier"], "unsupported")
        self.assertEqual(health["transport"], "lua_mailbox")
        self.assertEqual(health["edition"], "free")
        self.assertEqual(health["version"], "21.1.1.10")
        self.assertEqual(sorted(health["operations"]), sorted(lua.OPERATIONS))
        self.assertIn("loadfile", health["primitives"])

    def leftovers(self) -> list:
        return [p.name for p in self.loop.dir.iterdir() if p.name.startswith(("req-", "rep-", ".tmp-"))]

    def test_the_mailbox_is_left_empty(self) -> None:
        for _ in range(5):
            self.client.get_project()
        self.assertEqual(self.leftovers(), [])

    def test_a_call_that_gives_up_after_its_reply_arrived_removes_both_files(self) -> None:
        # The reply is on disk when the caller gives up: its own cleanup removes
        # request and reply. (A reply written *after* the caller left is
        # AbandonedCallTests' case.)
        seen = []

        def give_up_once_answered(transport, path, *_args):
            deadline = time.monotonic() + 5
            while not path.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            seen.append(path.exists())
            raise lua._ReplyTimeout

        with mock.patch.object(lua.LuaMailboxTransport, "_await_reply", give_up_once_answered):
            with self.assertRaises(BridgeCallError) as caught:
                self.client.transport.request("get_project", {})
        self.assertEqual(caught.exception.code, "bridge_timeout")
        self.assertEqual(seen, [True], "the loop answered before the caller gave up")
        self.assertEqual(self.leftovers(), [])

    def test_status_is_signed_and_alive(self) -> None:
        report = lua.status(self.loop.dir)
        self.assertTrue(report["alive"], report)
        self.assertEqual(report["tier"], "unsupported")
        self.assertEqual(report["version"], "21.1.1.10")

    def test_an_operation_error_keeps_its_code(self) -> None:
        self.loop.no_project = True
        with self.assertRaises(BridgeCallError) as caught:
            self.client.get_project()
        self.assertEqual(caught.exception.code, "no_project")

    def test_shutdown_stops_the_loop(self) -> None:
        self.assertEqual(self.client.shutdown(), {"stopping": True, "mode": "exit"})
        self.loop.thread.join(5)
        self.assertEqual(self.loop.stopped, "shutdown")
        self.assertFalse(lua.status(self.loop.dir)["alive"])

    def test_deleting_the_marker_stops_the_loop(self) -> None:
        (self.loop.dir / lua.ENABLED_MARKER).unlink()
        self.loop.thread.join(5)
        self.assertEqual(self.loop.stopped, "disabled")

    def test_a_forged_request_file_is_answered_with_unauthorized_and_runs_nothing(self) -> None:
        status = lua.read_status(self.loop.dir, self.loop.token)
        payload = {"protocol": "1.0", "id": "forged", "timestamp": int(time.time()), "nonce": secrets.token_urlsafe(24),
                   "operation": "shutdown", "arguments": {}}
        forged = _envelope(rb.canonical_request(payload), rb.sign_request("x" * 48, payload))
        seq = status["next"]
        # Atomic, like any writer: a half-written file is refused as invalid_request
        # before its signature is even looked at, which is not what this checks.
        lua._write_mailbox_file(self.loop.dir / f"req-{status['session']}-{seq}.lua", forged)
        reply_path = self.loop.dir / f"rep-{status['session']}-{seq}.prefs"
        deadline = time.monotonic() + 5
        while not reply_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)
        reply = lua.read_signed_prefs(reply_path, self.loop.token)
        self.assertEqual(reply["error"]["code"], "unauthorized")
        self.assertTrue(self.loop.thread.is_alive())
        # The next real request still gets through.
        self.assertEqual(self.client.get_project()["name"], "Demo Project")

    def test_a_forged_reply_is_refused_by_the_client(self) -> None:
        transport = self.client.transport
        real = lua.read_signed_prefs

        def forged(path, token):
            if path.name.startswith("rep-"):
                return real(path, "y" * 48)
            return real(path, token)

        with mock.patch.object(lua, "read_signed_prefs", forged):
            with self.assertRaises(lua.MailboxError):
                transport.request("get_project", {})
        leftovers = [p.name for p in self.loop.dir.iterdir() if p.name.startswith(("req-", "rep-"))]
        self.assertEqual(leftovers, [], "a refused reply is still deleted: it holds the user's Fusion prefs")

    def test_a_gap_in_request_numbers_is_skipped(self) -> None:
        status = lua.read_status(self.loop.dir, self.loop.token)
        (self.loop.dir / lua.SEQUENCE_FILE).write_text(f"{status['session']} {status['next'] + 3}\n", encoding="ascii")
        self.assertEqual(self.client.get_project()["name"], "Demo Project")
        self.assertEqual(self.client.get_project()["name"], "Demo Project")

    def test_an_answered_number_is_not_reused_while_the_heartbeat_lags(self) -> None:
        # The reply lands before the heartbeat that counts it. After a gap, a
        # quick second call used to get the answered number again and time out.
        self.client.transport.timeout = 3
        status = lua.read_status(self.loop.dir, self.loop.token)
        (self.loop.dir / lua.SEQUENCE_FILE).write_text(f"{status['session']} {status['next'] + 3}\n", encoding="ascii")
        self.loop.status_delay = 0.5
        for _ in range(3):
            self.assertEqual(self.client.get_project()["name"], "Demo Project")

    def test_leftovers_of_other_sessions_are_swept(self) -> None:
        stale = self.loop.dir / "rep-0123456789abcdef-4.prefs"
        stale.write_text("old", encoding="utf-8")
        self.client.get_project()
        self.assertFalse(stale.exists())

    def test_requests_from_two_threads_are_serialised(self) -> None:
        errors, names = [], []

        def worker() -> None:
            try:
                for _ in range(5):
                    names.append(self.client.get_project()["name"])
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(names, ["Demo Project"] * 15)


@needs_luajit
class AbandonedCallTests(unittest.TestCase):
    """Calls that time out while Resolve is busy must not wedge or litter the mailbox."""

    def test_many_timeouts_during_a_stall_do_not_wedge_the_loop(self) -> None:
        # Each abandoned request is deleted unseen; numbering must stay within
        # the loop's look-ahead or no later request is ever found.
        loop = LoopHarness()
        stall, stalled = threading.Event(), threading.Event()
        loop.L.globals().py_wait = lambda s: _stalled_wait(stall, stalled, s)
        self.addCleanup(loop.stop)
        self.addCleanup(stall.clear)  # cleanups run last-in first-out: unstall, then stop
        loop.start()
        client = loop.client(timeout=5)
        stall.set()
        # Only once the loop is provably inside its stalled wait: before that it
        # could still pick the first request up and answer it in time.
        self.assertTrue(stalled.wait(10), "the loop never reached its wait")
        impatient = lua.LuaMailboxTransport(lua.load_config(loop.dir), timeout=0.2)
        for _ in range(lua.LUA_LOOKAHEAD + 2):
            with self.assertRaises(BridgeCallError):
                impatient.request("health", {})
        stall.clear()
        for _ in range(3):
            self.assertEqual(client.get_project()["name"], "Demo Project")

    def test_a_reply_written_after_the_caller_left_is_removed(self) -> None:
        loop = LoopHarness()
        slow = threading.Event()
        save = loop._save_prefs

        def slow_save(path, value):
            if slow.is_set() and "rep-" in path:
                time.sleep(1.0)
            save(path, value)

        loop.L.globals().py_save_prefs = slow_save
        self.addCleanup(loop.stop)
        loop.start()
        client = loop.client(timeout=5)
        slow.set()
        with self.assertRaises(BridgeCallError):
            lua.LuaMailboxTransport(lua.load_config(loop.dir), timeout=0.5).request("get_project", {})
        slow.clear()
        time.sleep(1.5)
        client.get_project()
        replies = [p.name for p in loop.dir.iterdir() if p.name.startswith("rep-")]
        self.assertEqual(replies, [])

    def test_status_removes_abandoned_replies_with_no_loop_running(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "rep-abcd1234-7.prefs").write_text("{ Paths = {} }", encoding="utf-8")
        (folder / "rep-abcd1234-8.prefs").write_text("{ Paths = {} }", encoding="utf-8")
        (folder / "req-abcd1234-8.lua").write_text("return {}", encoding="utf-8")  # still awaited
        lua.sweep_abandoned(folder)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["rep-abcd1234-8.prefs", "req-abcd1234-8.lua"])


def _stalled_wait(stall: threading.Event, stalled: threading.Event, seconds: float) -> None:
    """The loop's bmd.wait while Resolve is "busy". Bounded, so a failing test
    can never leave a thread here for the rest of the process."""
    if stall.is_set():
        stalled.set()
        give_up = time.monotonic() + 30
        while stall.is_set() and time.monotonic() < give_up:
            time.sleep(0.01)
    time.sleep(seconds)


@needs_luajit
class NotRunningTests(unittest.TestCase):
    def test_no_heartbeat_is_unavailable_with_the_start_line(self) -> None:
        loop = LoopHarness()  # never started
        self.addCleanup(loop.stop)
        with self.assertRaises(BridgeUnavailable) as caught:
            loop.client(timeout=2)
        self.assertIn("Workspace > Console", str(caught.exception))
        self.assertIn("dofile([[", str(caught.exception))

    def test_a_stopped_loop_is_reported_stopped(self) -> None:
        loop = LoopHarness()
        self.addCleanup(loop.stop)
        loop.start()
        client = loop.client(timeout=5)
        client.shutdown()
        loop.thread.join(5)
        report = lua.status(loop.dir)
        self.assertFalse(report["alive"])
        self.assertEqual(report["state"], "stopped")
        with self.assertRaises(BridgeUnavailable):
            client.get_project()


@needs_luajit
class ShapeParityTests(unittest.TestCase):
    """Same fake project, both bridges: the replies are the same data."""

    def test_get_project_and_list_timelines_match_the_python_surface(self) -> None:
        names = ["Edit 1", "Montage é 😀", "Third"]
        python = rbo.ResolveOperations(
            _FakeResolve(_FakeProject("Demo Project", [_FakeTimeline(n, i) for i, n in enumerate(names, 1)])),
            media_roots=[tempfile.gettempdir()], output_roots=[tempfile.gettempdir()])
        loop = LoopHarness(timelines=names)
        self.addCleanup(loop.stop)
        loop.start()
        client = loop.client(timeout=10)
        roundtrip = lambda value: json.loads(json.dumps(value))  # noqa: E731
        self.assertEqual(client.get_project(), roundtrip(python.dispatch("get_project", {})))
        self.assertEqual(client.list_timelines(), roundtrip(python.dispatch("list_timelines", {})))
        lua_health, py_health = client.health(), python.dispatch("health", {})
        # The Lua bridge has no path policy (no operation takes a path) and adds
        # what only it knows; everything else is the same key with the same value.
        for key in set(py_health) - {"policy", "operations", "read_operations", "write_operations", "session",
                                     "lifecycle_available"}:
            with self.subTest(key=key):
                self.assertEqual(lua_health[key], py_health[key])
        self.assertTrue(set(lua_health["operations"]) <= set(py_health["operations"]))


class InstallerOptInTests(unittest.TestCase):
    """`--lua-bridge` / `--disable-lua-bridge` against a throwaway state folder."""

    def setUp(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("install_resolve_bridge_optin",
                                                      REPO / "scripts/install_resolve_bridge.py")
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)
        self.state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.state, True)
        patcher = mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_MCP_STATE_DIR": str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.folder = lua.mailbox_dir()

    def tokens(self):
        bridge = json.loads((self.folder / lua.CONFIG_JSON).read_text(encoding="utf-8"))["token"]
        config = re.search(r'token = "([^"]+)"', (self.folder / lua.CONFIG_LUA).read_text(encoding="utf-8")).group(1)
        return bridge, config

    def test_install_is_private_enabled_and_consistent(self) -> None:
        result = self.installer.install_lua_bridge(rotate=False)["lua_bridge"]
        self.assertEqual(result["tier"], "unsupported")
        self.assertTrue(lua.check_privacy(self.folder)[0])
        self.assertTrue(lua.enabled(self.folder) and lua.installed(self.folder))
        bridge, config = self.tokens()
        self.assertEqual(bridge, config)
        runtime = (self.folder / lua.RUNTIME_FILE).read_text(encoding="utf-8")
        self.assertIn(str(self.folder), runtime)
        self.assertNotIn(lua.MAILBOX_PLACEHOLDER, runtime)

    def test_reinstall_keeps_the_key_and_rotate_replaces_it(self) -> None:
        self.installer.install_lua_bridge(rotate=False)
        first = self.tokens()[0]
        self.installer.install_lua_bridge(rotate=False)
        self.assertEqual(self.tokens()[0], first)
        result = self.installer.install_lua_bridge(rotate=True)["lua_bridge"]
        self.assertNotEqual(self.tokens()[0], first)
        self.assertEqual(len(set(self.tokens())), 1)
        self.assertEqual(result["old_loop"], "stopped", "no loop was alive, so it counts as stopped")
        self.assertTrue(result["enabled"])
        self.assertTrue(lua.enabled(self.folder))
        markers = sorted(p.name for p in self.folder.glob(lua.KEY_MARKER_PREFIX + "*"))
        self.assertEqual(markers, [lua.key_marker_name(self.tokens()[0])], "only the current key is marked")

    def test_disable_removes_only_the_marker(self) -> None:
        self.installer.install_lua_bridge(rotate=False)
        result = self.installer.disable_lua_bridge()["lua_bridge"]
        self.assertTrue(result["was_enabled"])
        self.assertFalse(lua.enabled(self.folder))
        self.assertTrue(lua.installed(self.folder))
        with self.assertRaisesRegex(BridgeUnavailable, "opt-in"):
            lua.connect(mailbox=self.folder)

    def test_a_mailbox_that_cannot_be_made_private_is_disabled(self) -> None:
        self.installer.install_lua_bridge(rotate=False)
        with mock.patch.object(lua, "check_privacy", return_value=(False, "Users can read it")):
            with self.assertRaises(SystemExit) as caught:
                self.installer.install_lua_bridge(rotate=False)
        self.assertIn("disabled", str(caught.exception))
        self.assertFalse(lua.enabled(self.folder))


def _doctor():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_doctor_for_lua_tests", REPO / "scripts" / "doctor.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DiagnosticsTests(unittest.TestCase):
    """doctor and observe mention the tier only to someone who opted in, and then honestly."""

    def test_doctor_says_nothing_before_opt_in(self) -> None:
        absent = {"installed": False, "enabled": False, "alive": False}
        with mock.patch.object(lua, "status", return_value=absent):
            self.assertEqual(_doctor().lua_bridge_checks(), [])

    def test_doctor_reports_a_widened_mailbox_as_a_failure(self) -> None:
        report = {"installed": True, "enabled": True, "alive": False,
                  "privacy": {"private": False, "detail": "BUILTIN\\Users can read it"},
                  "remediation": "start the loop"}
        with mock.patch.object(lua, "status", return_value=report):
            checks = _doctor().lua_bridge_checks()
        self.assertEqual([c["status"] for c in checks], ["FAIL", "WARN"])
        self.assertIn("not private", checks[0]["detail"])

    def test_doctor_carries_the_warning_age_and_notes_when_alive(self) -> None:
        report = {"installed": True, "enabled": True, "alive": True, "privacy": {"private": True},
                  "product": "DaVinci Resolve", "version": "21.1.1.10", "warning": lua.WARNING,
                  "tier": "unsupported", "heartbeat_age_s": 1.2, "notes": ["ffi is present"]}
        with mock.patch.object(lua, "status", return_value=report) as status:
            checks = _doctor().lua_bridge_checks()
        status.assert_called_once_with(read_only=True)
        self.assertEqual([c["status"] for c in checks], ["OK", "INFO"])
        self.assertIn("UNSUPPORTED", checks[0]["detail"])
        self.assertIn("1.2 s old", checks[0]["detail"])
        self.assertIn("ffi", checks[1]["detail"])

    def test_doctor_survives_a_broken_status(self) -> None:
        with mock.patch.object(lua, "status", side_effect=RuntimeError("boom")):
            self.assertEqual(_doctor().lua_bridge_checks()[0]["status"], "WARN")

    def test_observe_adds_the_section_only_once_installed(self) -> None:
        from src.utils import resolve_observer as observer
        with mock.patch.object(observer, "configured_remote_host", return_value="far-away"), \
                mock.patch.object(observer.resolve_isolated, "enabled", return_value=False):
            with mock.patch.object(lua, "installed", return_value=False):
                self.assertNotIn("lua_bridge", observer.observe())
            with mock.patch.object(lua, "installed", return_value=True), \
                    mock.patch.object(lua, "status", return_value={"tier": "unsupported"}) as status:
                self.assertEqual(observer.observe()["lua_bridge"], {"tier": "unsupported"})
            status.assert_called_once_with(read_only=True)



class ReadOnlyStatusTests(unittest.TestCase):
    """doctor and observe read; only the client and the CLI clean up."""

    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.token = secrets.token_urlsafe(32)
        (self.folder / lua.CONFIG_JSON).write_text(json.dumps({"token": self.token}), encoding="utf-8")
        (self.folder / lua.RUNTIME_FILE).write_text("-- runtime", encoding="utf-8")
        (self.folder / lua.ENABLED_MARKER).write_text("on", encoding="utf-8")
        (self.folder / lua.key_marker_name(self.token)).write_text("current", encoding="utf-8")
        self.abandoned = self.folder / "rep-abcd1234-7.prefs"
        self.abandoned.write_text("{ Paths = {} }", encoding="utf-8")
        patcher = mock.patch.object(lua, "check_privacy", return_value=(True, "test"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_read_only_status_removes_nothing_and_never_waits(self) -> None:
        with mock.patch.object(lua.time, "sleep", side_effect=AssertionError("read-only status slept")):
            report = lua.status(self.folder, read_only=True)
        self.assertTrue(self.abandoned.exists())
        self.assertFalse(report["alive"])
        self.assertIn("Workspace > Console", report["remediation"], "no heartbeat at all: never started")

    def test_a_heartbeat_caught_mid_rewrite_is_reported_unknown_not_stopped(self) -> None:
        (self.folder / lua.STATUS_FILE).write_text("{ Global = {", encoding="utf-8")  # half-written
        with mock.patch.object(lua.time, "sleep", side_effect=AssertionError("read-only status slept")):
            report = lua.status(self.folder, read_only=True)
        self.assertEqual(report["state"], "unknown")
        self.assertIn("resolve_lua_bridge.py status", report["remediation"])

    def test_the_default_status_still_sweeps(self) -> None:
        lua.status(self.folder)
        self.assertFalse(self.abandoned.exists())


class ClientSequenceAndLockTests(unittest.TestCase):
    """The parts of the exchange that decide which file is written, if any."""

    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.config = {"token": secrets.token_urlsafe(32), "auth_clock_skew_seconds": 60, "mailbox": self.folder}
        self.transport = lua.LuaMailboxTransport(self.config, timeout=0.3)

    def note(self, seq: int) -> None:
        (self.folder / lua.SEQUENCE_FILE).write_text(f"abcd1234 {seq}\n", encoding="ascii")

    def test_the_noted_number_is_capped_never_reset_to_the_heartbeat(self) -> None:
        half = lua.LUA_LOOKAHEAD // 2
        for noted, expected in ((4, 5), (6, 7), (7, 8), (8, 5 + half), (9, 5 + half), (500, 5 + half)):
            with self.subTest(noted=noted):
                self.note(noted)
                seq = self.transport._next_seq("abcd1234", 5)
                self.assertEqual(seq, expected)
                if noted >= 5:
                    self.assertNotEqual(seq, 5, "5 may be the request the loop is still working on")

    def test_an_answered_number_is_never_given_out_again(self) -> None:
        # The heartbeat still says 2 after request 6 was answered: the cap
        # measured from 2 would hand out 6 again, which the loop has passed.
        heartbeat = {"session": "abcd1234", "next": 2, "state": "running", "time": time.time()}
        sent = []

        def reply(path, request, session, seq, deadline):
            sent.append(seq)
            return {"ok": True}

        line = json.dumps({"signature": "x"}).encode("utf-8")
        self.note(5)
        aside = self.transport._aside(0.3)
        with mock.patch.object(lua, "read_status", return_value=heartbeat), \
                mock.patch.object(lua._bridge, "canonical_request", return_value=b"{}"):
            for transport in (self.transport, self.transport, aside, self.transport):
                with mock.patch.object(transport, "_await_reply", side_effect=reply):
                    transport._exchange(line, 0.3)
        self.assertEqual(sent, [6, 7, 8, 9])
        self.assertEqual(self.transport._next_seq("another1", 2), 2, "a new loop session starts over")

    def test_a_held_lock_is_reported_as_busy_and_nothing_is_sent(self) -> None:
        holder = lua._MailboxLock(self.folder / lua.LOCK_FILE)
        holder.acquire(time.monotonic() + 1)
        self.addCleanup(holder.release)
        heartbeat = {"session": "abcd1234", "next": 3, "state": "running", "time": time.time()}
        with mock.patch.object(lua, "read_status", return_value=heartbeat):
            for operation in ("health", "shutdown"):
                with self.subTest(operation=operation):
                    with self.assertRaises(lua.MailboxError) as caught:
                        self.transport.request(operation, {})
                    self.assertEqual(caught.exception.code, "mailbox_busy")
                    self.assertIn("nothing was sent", str(caught.exception))
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [lua.LOCK_FILE])

    def test_the_lock_is_free_again_once_its_holder_is_gone(self) -> None:
        # A client that dies closes its descriptor; the OS drops its lock. A
        # lock *file* left behind holds nothing, however fresh.
        (self.folder / lua.LOCK_FILE).write_text("4242 0\n", encoding="ascii")
        first = lua._MailboxLock(self.folder / lua.LOCK_FILE)
        first.acquire(time.monotonic() + 1)
        second = lua._MailboxLock(self.folder / lua.LOCK_FILE)
        with self.assertRaises(lua.MailboxError):
            second.acquire(time.monotonic() + 0.1)
        os.close(first.fd)  # what the OS does for a client that died
        first.fd = None
        second.acquire(time.monotonic() + 1)
        second.release()

    @unittest.skipUnless(getattr(os, "O_NOFOLLOW", 0), "needs O_NOFOLLOW")
    def test_the_lock_does_not_follow_a_link(self) -> None:
        target = self.folder / "elsewhere"
        (self.folder / lua.LOCK_FILE).symlink_to(target)
        with self.assertRaises(OSError):
            lua._MailboxLock(self.folder / lua.LOCK_FILE).acquire(time.monotonic() + 0.1)
        self.assertFalse(target.exists())

    def test_the_lock_holds_across_processes(self) -> None:
        import subprocess

        holder = lua._MailboxLock(self.folder / lua.LOCK_FILE)
        holder.acquire(time.monotonic() + 1)
        self.addCleanup(holder.release)
        probe = ("import sys, time; sys.path.insert(0, sys.argv[1]); from pathlib import Path; "
                 "from src.utils import resolve_lua_mailbox as lua\n"
                 "try:\n    lua._MailboxLock(Path(sys.argv[2])).acquire(time.monotonic() + 0.2); print('got')\n"
                 "except lua.MailboxError as exc:\n    print(exc.code)")
        done = subprocess.run([sys.executable, "-c", probe, str(REPO), str(self.folder / lua.LOCK_FILE)],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.stdout.strip(), "mailbox_busy", done.stderr)


@needs_luajit
class ReplyPrefTests(unittest.TestCase):
    """The reply pref never stays set in Fusion's own prefs."""

    def setUp(self) -> None:
        self.loop = LoopHarness()
        self.addCleanup(self.loop.stop)

    def test_the_pref_is_blanked_even_when_savePrefs_fails(self) -> None:
        g = self.loop.L.globals()
        self.loop.L.execute(
            'fakefu.SavePrefs = function() error("disk full") end')
        ctx = self.loop.L.table_from({"fu": g.fakefu, "token": self.loop.token})
        with self.assertRaises(Exception):
            self.loop.M.emit(ctx, str(self.loop.dir / "x.prefs"), self.loop.L.table_from({"a": 1}), False)
        self.assertEqual(g.fake_prefs["Global.ResolveMCPLuaBridge.Reply"], "")

    def test_a_pref_left_set_is_blanked_even_by_a_loop_that_refuses_to_start(self) -> None:
        # No current-key file, so main() returns before the loop's first emit
        # (which would blank the pref anyway): only the start-up clear can.
        g = self.loop.L.globals()
        g.fake_prefs["Global.ResolveMCPLuaBridge.Reply"] = "v1:left:over"
        (self.loop.dir / lua.key_marker_name(self.loop.token)).unlink()
        self.assertIsNone(self.loop.M.main(str(self.loop.dir)))
        self.assertEqual(g.fake_prefs["Global.ResolveMCPLuaBridge.Reply"], "")


class InstallerLoopTests(unittest.TestCase):
    """Rotation and removal wait for the loop itself, not for the marker."""

    def setUp(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("install_resolve_bridge_loop",
                                                      REPO / "scripts/install_resolve_bridge.py")
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)

    @needs_luajit
    def test_the_wait_ends_only_once_the_loop_says_it_stopped(self) -> None:
        loop = LoopHarness()
        self.addCleanup(loop.stop)
        loop.start()
        self.assertFalse(self.installer._wait_for_loop_to_stop(lua, loop.dir, seconds=0.3),
                         "the marker is still there, so the loop is still running")
        (loop.dir / lua.ENABLED_MARKER).unlink()
        self.assertTrue(self.installer._wait_for_loop_to_stop(lua, loop.dir, seconds=10))
        self.assertEqual(lua.read_status(loop.dir, loop.token)["state"], "stopped")

    def test_a_stale_running_heartbeat_is_not_taken_as_stopped(self) -> None:
        # A loop blocked by a busy Resolve stops beating; it has not stopped.
        beat = {"session": "abcd1234", "state": "running", "time": time.time() - 3600}
        with mock.patch.object(lua, "load_config", return_value={"token": "t" * 43}), \
                mock.patch.object(lua, "read_status", return_value=beat):
            self.assertFalse(self.installer._wait_for_loop_to_stop(lua, Path("."), seconds=0.2))

    def test_rotation_retires_the_old_key_even_if_its_loop_has_not_answered(self) -> None:
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state, True)
        with mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_MCP_STATE_DIR": str(state)}):
            self.installer.install_lua_bridge(rotate=False)
            folder = lua.mailbox_dir()
            old = lua.load_config(folder)["token"]
            with mock.patch.object(self.installer, "_wait_for_loop_to_stop", return_value=False):
                result = self.installer.install_lua_bridge(rotate=True)["lua_bridge"]
            new = lua.load_config(folder)["token"]
            self.assertNotEqual(old, new)
            self.assertEqual(result["old_loop"], "stops_on_next_poll")
            self.assertTrue(result["enabled"])
            self.assertFalse((folder / lua.key_marker_name(old)).exists(), "the old loop's key file is gone")
            self.assertTrue((folder / lua.key_marker_name(new)).exists())
            text = "\n".join(self.installer.lua_next_steps({"lua_bridge": result}))
            self.assertIn("stops the moment it looks", text)

    def test_remove_deletes_the_folder_and_everything_in_it(self) -> None:
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state, True)
        with mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_MCP_STATE_DIR": str(state)}):
            self.installer.install_lua_bridge(rotate=False)
            folder = lua.mailbox_dir()
            (folder / lua.STATUS_FILE).write_text("{ copy of the user's prefs }", encoding="utf-8")
            result = self.installer.remove_lua_bridge()["lua_bridge"]
            self.assertTrue(result["removed"], result)
            self.assertFalse(folder.exists())
            self.assertFalse(self.installer.remove_lua_bridge()["lua_bridge"]["removed"])


@needs_luajit
class KeyMarkerTests(unittest.TestCase):
    """A loop serves only while its own key's file exists."""

    def test_python_and_lua_name_the_key_file_alike(self) -> None:
        _runtime_l, module = _runtime()
        for token in (secrets.token_urlsafe(32), "a" * 43, secrets.token_urlsafe(64)):
            with self.subTest(token=token[:6]):
                self.assertEqual(module.key_marker_name(token), lua.key_marker_name(token))
                self.assertNotIn(token, lua.key_marker_name(token))

    def test_removing_its_key_file_stops_the_loop(self) -> None:
        loop = LoopHarness()
        self.addCleanup(loop.stop)
        loop.start()
        (loop.dir / lua.key_marker_name(loop.token)).unlink()
        loop.thread.join(10)
        self.assertEqual(loop.stopped, "key_rotated")

    def test_a_loop_blocked_through_a_rotation_stops_when_it_wakes(self) -> None:
        # The case a heartbeat wait cannot settle: the loop is stuck inside
        # Resolve while the key is rotated and the bridge re-enabled.
        loop = LoopHarness()
        stall, stalled = threading.Event(), threading.Event()
        loop.L.globals().py_wait = lambda s: _stalled_wait(stall, stalled, s)
        self.addCleanup(loop.stop)
        self.addCleanup(stall.clear)
        loop.start()
        stall.set()
        self.assertTrue(stalled.wait(10))
        new_token = secrets.token_urlsafe(32)
        (loop.dir / lua.key_marker_name(loop.token)).unlink()
        (loop.dir / lua.key_marker_name(new_token)).write_text("current", encoding="utf-8")
        self.assertTrue((loop.dir / lua.ENABLED_MARKER).exists(), "re-enabled, as after a rotation")
        stall.clear()
        loop.thread.join(10)
        self.assertEqual(loop.stopped, "key_rotated")

    def test_status_says_when_the_key_is_not_marked_current(self) -> None:
        loop = LoopHarness()
        self.addCleanup(loop.stop)
        (loop.dir / lua.key_marker_name(loop.token)).unlink()
        with mock.patch.object(lua, "check_privacy", return_value=(True, "test")):
            report = lua.status(loop.dir)
        self.assertIn("not marked current", report["remediation"])

    def test_the_start_line_parses_for_any_mailbox_path(self) -> None:
        runtime = _lupa_luajit.LuaRuntime(unpack_returned_tuples=True)
        seen = []
        runtime.globals().dofile = lambda path: seen.append(path)
        for folder in ("C:/a]]b", "C:/x/mb]==", "/tmp/plain", "C:/Users/é 😀"):
            with self.subTest(folder=folder):
                runtime.execute(lua.start_line(Path(folder)))
                self.assertEqual(seen[-1], str(Path(folder) / lua.RUNTIME_FILE))


class RestrictFolderLogicTests(unittest.TestCase):
    """restrict_folder's Windows decisions, with icacls and the ACL reader faked
    (so every platform's CI runs them)."""

    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.user = "S-1-5-21-1-2-3-1001"
        self.calls = []
        for patcher in (
            mock.patch.object(lua.sys, "platform", "win32"),
            mock.patch.object(lua, "_windows_user_sid", return_value=self.user),
            mock.patch.object(lua, "_icacls", side_effect=self.icacls),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def icacls(self, arguments):
        self.calls.append(arguments)
        return None

    def test_inherited_entries_are_not_removed_a_second_time(self) -> None:
        # Read after /inheritance:r: an inherited entry still listed is already
        # gone, and asking icacls to remove an unresolvable SID fails (1332).
        aces = [(0, 0x10, "S-1-15-3-1024-1"), (0, 0, "S-1-5-32-545"), (0, 0, self.user)]
        with mock.patch.object(lua, "_windows_dacl", return_value=(True, aces, self.user)):
            self.assertEqual(lua.restrict_folder(self.folder), (True, "ACL: this account only"))
        removed = [call[-1] for call in self.calls if "/remove:g" in call]
        self.assertEqual(removed, ["*S-1-5-32-545"])

    def test_a_file_removed_while_resetting_does_not_stop_the_rest(self) -> None:
        for name in ("f0", "f1", "f2"):
            (self.folder / name).write_text("x", encoding="utf-8")
        (self.folder / "sub").mkdir()

        def icacls(arguments):
            self.calls.append(arguments)
            if arguments[0].endswith("f0"):
                os.remove(arguments[0])  # a reply removed by its client meanwhile
                return "icacls exited with 2"
            return None

        with mock.patch.object(lua, "_icacls", side_effect=icacls), \
                mock.patch.object(lua, "_windows_dacl", return_value=(True, [(0, 0, self.user)], self.user)):
            self.assertEqual(lua.restrict_folder(self.folder), (True, "ACL: this account only"))
        resets = {Path(call[0]).name: call[1:] for call in self.calls if "/reset" in call}
        self.assertEqual(sorted(resets), ["f0", "f1", "f2", "sub"])
        self.assertEqual(resets["sub"], ["/reset", "/T", "/C"])

    def test_a_reset_that_fails_on_a_file_still_there_names_it(self) -> None:
        (self.folder / "stuck.prefs").write_text("x", encoding="utf-8")
        with mock.patch.object(lua, "_icacls", side_effect=lambda a: "icacls exited with 5" if "/reset" in a else None), \
                mock.patch.object(lua, "_windows_dacl", return_value=(True, [(0, 0, self.user)], self.user)):
            self.assertEqual(lua.restrict_folder(self.folder), (False, "stuck.prefs: icacls exited with 5"))

    def test_check_privacy_passes_a_file_whose_delete_is_pending_and_checks_subfolders(self) -> None:
        (self.folder / "rep-x-1.prefs").write_text("x", encoding="utf-8")
        (self.folder / "sub").mkdir()
        (self.folder / "sub" / "inner.txt").write_text("x", encoding="utf-8")
        mine = (True, [(0, 0, self.user)], self.user)

        def dacl(path):
            if path.name == "rep-x-1.prefs":
                raise OSError(5, "GetNamedSecurityInfoW")
            if path.name == "inner.txt":
                return (True, [(0, 0, "S-1-1-0")], self.user)
            return mine

        real_stat = os.stat

        def stat(path, *args, **kwargs):
            if str(path).endswith("rep-x-1.prefs"):
                raise PermissionError(5, "delete pending")
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(lua.os, "stat", side_effect=stat), mock.patch.object(lua, "_windows_dacl", side_effect=dacl):
            private, why = lua.check_privacy(self.folder)
        self.assertFalse(private)
        self.assertIn("sub/inner.txt", why, "a file in a subfolder is checked too")
        with mock.patch.object(lua.os, "stat", side_effect=stat), \
                mock.patch.object(lua, "_windows_dacl", side_effect=lambda p: mine if p.name != "rep-x-1.prefs" else dacl(p)):
            self.assertTrue(lua.check_privacy(self.folder)[0], "a pending delete is not a privacy failure")


if __name__ == "__main__":
    unittest.main()
