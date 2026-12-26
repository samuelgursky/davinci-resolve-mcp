"""Client of the opt-in Lua mailbox bridge for FREE Resolve 21.1 — an UNSUPPORTED tier.

Resolve 21.1 moved Python scripting to Studio (#203), so on the free edition the
Python bridge (`resolve_bridge.py`) has no way to start. The Console still runs
Lua with the full `resolve` object, but without sockets, `io` or `require`. So
`resolve_lua_bridge.lua` runs a loop inside Resolve that talks through files in
a private folder ("the mailbox"):

- this client writes ``req-<session>-<seq>.lua``: ``return { v = 1, canonical =
  [[<signed bytes>]], signature = "<hex>" }`` — a data file. The loop loads it
  only after proving its compiled bytecode is a single table of literals, then
  with an empty environment, and accepts only that exact table shape;
- the loop answers with ``rep-<session>-<seq>.prefs``, written by Fusion's
  ``SavePrefs(path)``; the reply rides in one pref as ``v1:<hmac>:<hex json>``;
- ``status.prefs`` is the loop's signed heartbeat: its session, the next request
  number, the Resolve version and which Lua primitives the build has.

## Same guarantees as the socket bridge

Requests are built and signed by `BridgeTransport._line` unchanged: HMAC-SHA256
over `resolve_bridge.canonical_request`, timestamp, one-use nonce. Only the
bytes on the "wire" differ: the file carries the canonical bytes themselves, so
the Lua side verifies the signature *before* it parses anything and never has to
re-serialise a value to check it. Replies and the heartbeat are signed with the
same token and bound to the request's nonce, so a file another program drops in
the folder is refused here too.

Operations are named, from a fixed table; the names are those of
`resolve_bridge_ops.ResolveOperations` (a test holds them equal). This first
surface is read-only: `health`, `get_project`, `list_timelines`, plus `shutdown`.

## Why "unsupported"

Writing a reply through ``SavePrefs`` to a path we choose is undocumented, and
Blackmagic moved scripting to Studio on purpose; any point release may close it
(free 21.1.2 on macOS reportedly has no ``dofile`` and no ``ffi`` in the
Console). So it is off by default — the installer's ``--lua-bridge`` creates the
mailbox and its ``enabled`` marker — and everything that reports it says
``tier: "unsupported"`` with `WARNING`.

## Not hidden

- **Latency.** A call is a file round trip through Resolve's UI thread: about
  26 ms median and under 60 ms measured on an idle free 21.1.1.10, more while
  Resolve is busy. Fine for orienting, wrong for enumerating.
- **No `call` proxy yet.** The MCP tools need the generic `call` operation, so
  they do not run over this transport; it is reachable through `connect()` and
  `scripts/resolve_lua_bridge.py`.
- **Prefs side effects.** Each reply passes through one Fusion pref, which is
  blanked afterwards (``""``, because ``SetPrefs(key, nil)`` does not clear one),
  and ``SavePrefs`` writes the user's whole Fusion prefs into the reply file.
  That is one reason the folder is private and replies are deleted when the
  call ends.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import hashlib
import hmac
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils import private_state
from src.utils import resolve_bridge as _bridge
from src.utils.resolve_bridge_client import (
    BridgeCallError,
    BridgeTransport,
    BridgeUnavailable,
    _ReplyTimeout,
)

logger = logging.getLogger("resolve-mcp.lua-mailbox")

#: The folder, under the private state dir (`~/.davinci-resolve-mcp`).
MAILBOX_DIRNAME = "lua-bridge"
ENABLED_MARKER = "enabled"
CONFIG_JSON = "bridge.json"
CONFIG_LUA = "config.lua"
STATUS_FILE = "status.prefs"
RUNTIME_FILE = "resolve_lua_bridge.lua"
SEQUENCE_FILE = "client-seq"
LOCK_FILE = "client.lock"
#: `key-<id>`: the loop serves only while the file for its own key exists.
KEY_MARKER_PREFIX = "key-"
RUNTIME_SOURCE = Path(__file__).with_name("resolve_lua_bridge.lua")
#: What the installer writes into the runtime copy in place of this.
MAILBOX_PLACEHOLDER = "@@MAILBOX_DIR@@"

TIER = "unsupported"
WARNING = (
    "UNSUPPORTED: the Lua mailbox bridge relies on Fusion's SavePrefs writing to a path "
    "of our choosing, which is undocumented. Blackmagic moved scripting to the Studio "
    "edition on purpose (Resolve 21.1), and any point release may remove what this uses; "
    "free 21.1.2 on macOS is reported to have no dofile at all. Do not build anything "
    "you cannot lose on it."
)
#: The operations this transport serves. Equal to the Lua OPERATIONS tables;
#: a test checks both against each other and against resolve_bridge_ops.
OPERATIONS = ("get_project", "health", "list_timelines", "shutdown")

#: How long a heartbeat may be old before the loop counts as not running. The
#: loop beats every 2 s while idle; a long call inside Resolve delays it.
ALIVE_SECONDS = 10.0
#: Reply polling: fast at first, then backing off.
POLL_FIRST_S = 0.005
POLL_MAX_S = 0.05
#: A temp file, or a reply below the loop's next number, older than this was
#: left by a client that died.
LEFTOVER_S = 120.0
#: Request numbers the Lua loop looks ahead past the one it expects.
LUA_LOOKAHEAD = 8
#: The prefs file around a reply carries the user's whole Fusion prefs.
MAX_PREFS_BYTES = 256 * 1_048_576

_PAYLOAD_RE = re.compile(
    r'ResolveMCPLuaBridge\s*=\s*\{[^{}]*?\bReply\s*=\s*"v1:([0-9a-f]{64}):((?:[0-9a-f]{2})*)"'
)
_SESSION_RE = re.compile(r"^[0-9a-z]{4,32}\Z")


class MailboxError(BridgeCallError):
    """A mailbox file was missing, unreadable, or not signed by this token."""


def mailbox_dir() -> Path:
    return Path(private_state.private_state_dir()) / MAILBOX_DIRNAME


def installed(mailbox: Optional[Path] = None) -> bool:
    folder = mailbox or mailbox_dir()
    return (folder / CONFIG_JSON).is_file() and (folder / RUNTIME_FILE).is_file()


def enabled(mailbox: Optional[Path] = None) -> bool:
    """Opt-in: true only after `install_resolve_bridge.py --lua-bridge`."""
    return ((mailbox or mailbox_dir()) / ENABLED_MARKER).is_file()


def start_line(mailbox: Optional[Path] = None) -> str:
    """What to paste into Workspace > Console to start the loop."""
    return f"dofile({lua_long_string(str((mailbox or mailbox_dir()) / RUNTIME_FILE))})"


def key_marker_name(token: str) -> str:
    """`key-<16 hex>`: the file that says this key is current. Same rule as the
    Lua `M.key_marker_name`; names the key without revealing it."""
    digest = hashlib.sha256(("resolve-mcp-lua-key:" + token).encode("utf-8")).hexdigest()
    return KEY_MARKER_PREFIX + digest[:16]


def lua_long_string(text: str) -> str:
    """`text` as a Lua long-bracket literal that reads back as exactly `text`.

    The level is raised until its closing bracket appears nowhere in the text,
    nor where the text's own end meets it (``x]`` would close ``[[x]]]`` early).
    Lua drops a newline right after the opening bracket and turns CR, CR LF and
    LF CR inside the literal into LF, so text with a CR, or starting with a
    newline, cannot round-trip and is refused.
    """
    if "\r" in text or text.startswith("\n"):
        raise ValueError("text with a carriage return, or starting with a newline, cannot be a Lua long string")
    level = 0
    while f"]{'=' * level}]" in text + "]":
        level += 1
    eq = "=" * level
    return f"[{eq}[{text}]{eq}]"


#: The literal in the runtime source that the installer replaces.
_MAILBOX_LITERAL = f"[==[{MAILBOX_PLACEHOLDER}]==]"


def render_runtime(mailbox: Path) -> str:
    """The runtime with the mailbox path written in, as the installer copies it."""
    source = RUNTIME_SOURCE.read_text(encoding="utf-8")
    path = str(mailbox)
    if "\n" in path or "\r" in path:
        raise ValueError("the mailbox path cannot contain a line break")
    if source.count(MAILBOX_PLACEHOLDER) != 1 or source.count(_MAILBOX_LITERAL) != 1:
        raise ValueError("the runtime must name its mailbox exactly once")
    return source.replace(_MAILBOX_LITERAL, lua_long_string(path))


def render_config_lua(token: str, skew: int) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,256}", token):
        raise ValueError("token must be url-safe base64 of at least 43 characters")
    return f'return {{ token = "{token}", skew = {int(skew)} }}\n'


# ── privacy ──────────────────────────────────────────────────────────────────


#: Who may hold an allow entry on the Windows mailbox besides the user: the same
#: set Python 3.13+ itself writes for a private `os.mkdir(mode=0o700)`
#: (CVE-2024-4030), and that OpenSSH accepts on a private key. SYSTEM and
#: Administrators can read every file on the machine regardless; OWNER RIGHTS
#: only ever applies to the folder's owner.
_WINDOWS_ALLOWED_SIDS = {
    "S-1-5-18": "SYSTEM",
    "S-1-5-32-544": "Administrators",
    "S-1-3-4": "OWNER RIGHTS",
}
_ACCESS_ALLOWED_ACE = 0
_ACCESS_DENIED_ACE = 1
_INHERITED_ACE = 0x10
_SE_DACL_PROTECTED = 0x1000


def judge_dacl(user_sid: Optional[str], protected: bool,
               aces: Optional[List[Tuple[int, int, str]]], owner_sid: Optional[str] = None) -> Tuple[bool, str]:
    """Is a folder private to `user_sid`? ``aces`` is (type, flags, sid); None is a null DACL.

    The owner can rewrite the DACL, so it must be this account (or SYSTEM or
    Administrators, who can take ownership anyway). Kept free of Windows calls
    so every platform's CI tests the rule itself.
    """
    if not user_sid:
        return False, "cannot tell which account this is"
    if owner_sid is not None and owner_sid != user_sid and owner_sid not in ("S-1-5-18", "S-1-5-32-544"):
        return False, f"the mailbox is owned by another account ({owner_sid})"
    if aces is None:
        return False, "the mailbox has a null DACL: everyone has full access"
    if not protected:
        return False, "the mailbox ACL still inherits from its parent; re-run the installer with --lua-bridge"
    others = []
    user_allowed = False
    for ace_type, flags, sid in aces:
        if ace_type == _ACCESS_DENIED_ACE:
            continue  # a deny entry only takes access away
        if ace_type != _ACCESS_ALLOWED_ACE:
            return False, f"the mailbox ACL has an entry of a kind this check does not know (type {ace_type})"
        if flags & _INHERITED_ACE:
            return False, "the mailbox ACL still has inherited entries; re-run the installer with --lua-bridge"
        if sid == user_sid:
            user_allowed = True
        elif sid not in _WINDOWS_ALLOWED_SIDS:
            others.append(sid)
    if others:
        return False, f"the mailbox ACL also grants {sorted(others)}; it must grant only this account"
    if not user_allowed:
        return False, "the mailbox ACL does not grant this account"
    return True, "ACL: this account, plus SYSTEM/Administrators at most"


def judge_file_dacl(user_sid: Optional[str], aces: Optional[List[Tuple[int, int, str]]],
                    owner_sid: Optional[str] = None) -> Tuple[bool, str]:
    """Is a file inside the mailbox private? Inherited entries are fine here
    (they come from the folder, judged by `judge_dacl`); any allow entry for
    another account is not, inherited or explicit."""
    if not user_sid:
        return False, "cannot tell which account this is"
    if owner_sid is not None and owner_sid != user_sid and owner_sid not in ("S-1-5-18", "S-1-5-32-544"):
        return False, f"owned by another account ({owner_sid})"
    if aces is None:
        return False, "null DACL: everyone has full access"
    for ace_type, _flags, sid in aces:
        if ace_type == _ACCESS_DENIED_ACE:
            continue
        if ace_type != _ACCESS_ALLOWED_ACE:
            return False, f"an ACL entry of a kind this check does not know (type {ace_type})"
        if sid != user_sid and sid not in _WINDOWS_ALLOWED_SIDS:
            return False, f"also grants {sid}"
    return True, "this account only"


def _windows_security():  # pragma: no cover - Windows only
    """ctypes bindings for the few advapi32 calls the ACL check needs."""
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)]
    advapi.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int]
    advapi.GetAclInformation.restype = wintypes.BOOL
    advapi.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi.GetAce.restype = wintypes.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    return ctypes, wintypes, advapi, kernel


def _sid_string(ctypes, wintypes, advapi, kernel, psid) -> str:  # pragma: no cover - Windows only
    text = wintypes.LPWSTR()
    if not advapi.ConvertSidToStringSidW(psid, ctypes.byref(text)):
        raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW")
    try:
        return text.value
    finally:
        kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))


def _windows_user_sid() -> Optional[str]:  # pragma: no cover - Windows only
    ctypes, wintypes, advapi, kernel = _windows_security()
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        return None
    try:
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            return None
        psid = ctypes.c_void_p.from_buffer(buffer).value  # TOKEN_USER.User.Sid
        return _sid_string(ctypes, wintypes, advapi, kernel, psid)
    finally:
        kernel.CloseHandle(token)


def _windows_dacl(path: Path) -> Tuple[bool, Optional[List[Tuple[int, int, str]]], Optional[str]]:  # pragma: no cover
    """(protected, [(ace type, ace flags, sid)] or None for a null DACL, owner sid) for `path`."""
    ctypes, wintypes, advapi, kernel = _windows_security()

    class _AclSize(ctypes.Structure):
        _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD),
                    ("AclBytesFree", wintypes.DWORD)]

    owner, dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    code = advapi.GetNamedSecurityInfoW(str(path), 1, 0x1 | 0x4,  # SE_FILE_OBJECT; OWNER and DACL
                                        ctypes.byref(owner), None, ctypes.byref(dacl), None,
                                        ctypes.byref(descriptor))
    if code:
        raise OSError(code, "GetNamedSecurityInfoW")
    try:
        control, revision = wintypes.WORD(), wintypes.DWORD()
        if not advapi.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorControl")
        protected = bool(control.value & _SE_DACL_PROTECTED)
        owner_sid = _sid_string(ctypes, wintypes, advapi, kernel, owner.value) if owner.value else None
        if not dacl.value:
            return protected, None, owner_sid
        size = _AclSize()
        if not advapi.GetAclInformation(dacl, ctypes.byref(size), ctypes.sizeof(size), 2):  # AclSizeInformation
            raise OSError(ctypes.get_last_error(), "GetAclInformation")
        aces = []
        for index in range(size.AceCount):
            ace = ctypes.c_void_p()
            if not advapi.GetAce(dacl, index, ctypes.byref(ace)):
                raise OSError(ctypes.get_last_error(), "GetAce")
            ace_type = ctypes.c_ubyte.from_address(ace.value).value
            flags = ctypes.c_ubyte.from_address(ace.value + 1).value
            sid = ""
            if ace_type in (_ACCESS_ALLOWED_ACE, _ACCESS_DENIED_ACE):
                # ACE_HEADER (4 bytes), ACCESS_MASK (4 bytes), then the SID.
                sid = _sid_string(ctypes, wintypes, advapi, kernel, ace.value + 8)
            aces.append((ace_type, flags, sid))
        return protected, aces, owner_sid
    finally:
        kernel.LocalFree(descriptor)


def restrict_folder(path: Path) -> Tuple[bool, str]:
    """Make `path` readable and writable by the current user only.

    POSIX: 0700. Windows: inheritance removed, one full-control entry for the
    current user inherited by everything created inside (so files Resolve and
    this client create there are private without a per-file step), and every
    other allow entry except SYSTEM/Administrators removed. Principals are
    named by SID, so this does not depend on the system language.
    """
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            return False, f"chmod 700 failed: {exc}"
        return True, "mode 0700"
    try:
        user_sid = _windows_user_sid()
    except OSError as exc:
        return False, f"cannot read this account's SID: {exc}"
    if not user_sid:
        return False, "cannot read this account's SID"
    # 1. The folder: inheritance off, this account's entry inherited by what is inside.
    failed = _icacls([str(path), "/inheritance:r", "/grant:r", f"*{user_sid}:(OI)(CI)F"])
    if failed:
        return False, failed
    # 2. Explicit grants that remain (read *after* step 1, which already removed
    # the inherited ones; asking icacls to remove a SID that is gone fails).
    try:
        _protected, aces, _owner = _windows_dacl(path)
    except OSError as exc:
        return False, f"cannot read the mailbox ACL back ({exc})"
    for _type, flags, sid in aces or []:
        if sid and not flags & _INHERITED_ACE and sid != user_sid and sid not in _WINDOWS_ALLOWED_SIDS:
            failed = _icacls([str(path), "/remove:g", f"*{sid}"])
            if failed:
                return False, failed
    # 3. Files already inside keep any explicit or protected ACL of their own,
    # and Windows lets anyone open a file by its full path without listing the
    # folder ("bypass traverse checking"). Reset each to inherit the folder's,
    # subfolders with everything in them.
    for child in _children(path):
        arguments = [str(child), "/reset"] + (["/T", "/C"] if child.is_dir() else [])
        failed = _icacls(arguments)
        if failed and os.path.lexists(child):  # a request or reply removed meanwhile is fine
            return False, f"{child.name}: {failed}"
    return True, "ACL: this account only"


def _icacls(arguments: List[str]) -> Optional[str]:  # pragma: no cover - Windows only
    """Run icacls; the failure as text, or None."""
    try:
        done = subprocess.run(["icacls", *arguments], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"icacls: {type(exc).__name__}"
    if done.returncode != 0:
        return f"icacls exited with {done.returncode}"
    return None


def _children(path: Path) -> List[Path]:
    try:
        return sorted(child for child in path.iterdir() if not child.is_symlink())
    except OSError:
        return []


def _everything_inside(path: Path) -> List[Path]:
    """Every file and folder under `path`, not following links."""
    found = []
    for root, folders, files in os.walk(path, followlinks=False):
        found.extend(Path(root) / name for name in sorted(folders) + sorted(files))
    return found


def _gone_or_pending_delete(path: Path) -> bool:
    """Windows answers access-denied for a file whose delete is pending (still
    listed until the last handle closes); stat fails on it the same way."""
    try:
        os.stat(path)
        return False
    except OSError:
        return True


def check_privacy(path: Path) -> Tuple[bool, str]:
    """Is the mailbox reachable by this user only? (True/False, why).

    POSIX checks the mode and owner. Windows reads the DACL back by SID: it must
    be protected from inheritance and allow nobody but this account, SYSTEM and
    Administrators. Anything else is refused, not warned about: a request file
    another account can write is a request this bridge would act on.
    """
    try:
        info = os.stat(path)
    except OSError as exc:
        return False, f"mailbox missing: {exc}"
    if sys.platform != "win32":
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            return False, "mailbox is owned by another user"
        if info.st_mode & 0o077:
            return False, f"mailbox mode is {oct(info.st_mode & 0o777)}; it must be 0700"
        return True, "mode 0700"
    try:
        user_sid = _windows_user_sid()
        protected, aces, owner_sid = _windows_dacl(path)
    except OSError as exc:
        return False, f"cannot read the mailbox ACL ({exc})"
    private, why = judge_dacl(user_sid, protected, aces, owner_sid or "")
    if not private:
        return private, why
    # The folder alone is not enough on Windows: a file with an ACL of its own
    # can be opened by full path by an account that cannot list the folder.
    for child in _everything_inside(path):
        name = child.relative_to(path).as_posix()
        try:
            _protected, child_aces, child_owner = _windows_dacl(child)
        except OSError as exc:
            # Windows error codes: 2/3, removed while we looked (requests and
            # replies come and go); 5, a file whose delete is pending.
            if exc.errno in (2, 3) or (exc.errno == 5 and _gone_or_pending_delete(child)):
                continue
            return False, f"cannot read the ACL of {name} ({exc})"
        ok, detail = judge_file_dacl(user_sid, child_aces, child_owner or "")
        if not ok:
            return False, f"{name} in the mailbox: {detail}; re-run the installer with --lua-bridge"
    return True, why


# ── files ────────────────────────────────────────────────────────────────────


def _write_mailbox_file(path: Path, text: str) -> None:
    """Write atomically inside the mailbox: Resolve never sees a half-written file.

    The temp file is created in the private folder (and takes its ACL on
    Windows), then renamed into place.
    """
    fd, temp = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        for attempt in range(5):
            try:
                os.replace(temp, str(path))
                return
            except PermissionError:
                # Windows refuses while the other side has the old file open.
                if sys.platform != "win32" or attempt == 4:
                    raise
                time.sleep(0.02)
    except BaseException:
        try:
            os.remove(temp)
        except OSError:
            pass
        raise


def _remove(path: Path) -> None:
    for attempt in range(5):
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            # Resolve may still hold the file it just wrote or read.
            if attempt == 4:
                logger.debug("could not remove %s", path)
                return
            time.sleep(0.02)
        except OSError:
            return


def read_signed_prefs(path: Path, token: str) -> Dict[str, Any]:
    """The JSON object a mailbox .prefs file carries, after checking its HMAC.

    Raises `MailboxError` when the file has no payload yet (Fusion is still
    writing it), is not signed with `token`, or is not an object.
    """
    try:
        size = path.stat().st_size
        if size > MAX_PREFS_BYTES:
            raise MailboxError("reply_too_large", f"{path.name} is {size} bytes")
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError as exc:
        raise MailboxError("mailbox_missing", f"{path.name} does not exist") from exc
    except OSError as exc:
        raise MailboxError("mailbox_unreadable", f"{path.name}: {exc}") from exc
    match = _PAYLOAD_RE.search(text)
    if not match:
        raise MailboxError("mailbox_incomplete", f"{path.name} has no bridge payload (yet)")
    mac, body_hex = match.group(1), match.group(2)
    body = bytes.fromhex(body_hex)
    expected = hmac.new(token.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, mac):
        raise MailboxError("unauthorized_reply", f"{path.name} is not signed by this bridge's token")
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise MailboxError("bridge_protocol_error", f"{path.name} is not JSON") from exc
    if not isinstance(value, dict):
        raise MailboxError("bridge_protocol_error", f"{path.name} is not a JSON object")
    return value


def load_config(mailbox: Optional[Path] = None) -> Dict[str, Any]:
    """The mailbox's token and skew, checked the way `resolve_bridge.load_config` checks."""
    folder = mailbox or mailbox_dir()
    path = folder / CONFIG_JSON
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BridgeUnavailable(
            f"Lua bridge config unusable ({exc}). Run "
            "`python scripts/install_resolve_bridge.py --lua-bridge` first.") from exc
    token = raw.get("token") if isinstance(raw, dict) else None
    skew = raw.get("auth_clock_skew_seconds", 60) if isinstance(raw, dict) else None
    if not isinstance(token, str) or len(token) < 43:
        raise BridgeUnavailable("Lua bridge token is missing or too short; re-run the installer with --lua-bridge")
    if not isinstance(skew, int) or isinstance(skew, bool) or not 10 <= skew <= 300:
        raise BridgeUnavailable("auth_clock_skew_seconds must be 10..300")
    return {"token": token, "auth_clock_skew_seconds": skew, "mailbox": folder}


#: Fusion's SavePrefs deletes a prefs file and writes it afresh: on free
#: 21.1.1.10 (Windows 11) status.prefs was absent for about 0.4 ms of every
#: 2 s rewrite, and now and then held open (a sharing violation). A reader
#: that lands in that gap waits it out instead of calling a running loop stopped.
STATUS_REREAD_TRIES = 20
#: Absent, half-written, or (Windows) held open by Fusion: all seen live.
_STATUS_GAP_CODES = ("mailbox_missing", "mailbox_incomplete", "mailbox_unreadable")
STATUS_REREAD_S = 0.01


def read_status(mailbox: Path, token: str, *, tries: int = STATUS_REREAD_TRIES) -> Dict[str, Any]:
    """The loop's signed heartbeat. `tries=1` reads once and never sleeps."""
    tries = max(1, int(tries))
    for attempt in range(tries):
        try:
            status = read_signed_prefs(mailbox / STATUS_FILE, token)
            break
        except MailboxError as exc:
            if exc.code not in _STATUS_GAP_CODES or attempt == tries - 1:
                raise
            time.sleep(STATUS_REREAD_S)
    session = status.get("session")
    if not isinstance(session, str) or not _SESSION_RE.match(session):
        raise MailboxError("bridge_protocol_error", "status names no valid session")
    return status


def _heartbeat_age(status: Dict[str, Any]) -> Optional[float]:
    beat = status.get("time")
    if not isinstance(beat, (int, float)) or isinstance(beat, bool):
        return None
    return time.time() - float(beat)


def explain_primitives(primitives: Any) -> List[str]:
    """What the Lua side reported about its build, as advice. Observations only."""
    if not isinstance(primitives, dict):
        return []
    notes = []
    if primitives.get("literal_check") is not True:
        notes.append("this Console cannot prove request files are plain tables of literals (needs "
                     "string.dump and LuaJIT 2.1), so the loop refuses to serve")
    if primitives.get("ffi") == "table":
        notes.append("LuaJIT ffi is present in this Console: a loopback-socket transport could replace the "
                     "file mailbox (not implemented; see the docs)")
    if primitives.get("jit_enabled") is False:
        notes.append("the LuaJIT compiler is off here, so signing runs interpreted (slower, still bounded)")
    return notes


def status(mailbox: Optional[Path] = None, *, read_only: bool = False) -> Dict[str, Any]:
    """Everything a caller should know before relying on this tier. Never raises.

    Fields are observations: `alive` comes from a signed heartbeat and its age,
    `privacy` from reading the folder back. By default it also removes replies
    nobody will read and waits out a heartbeat rewrite (up to ~0.2 s).
    `read_only=True` (doctor, observe) does neither: it reads the heartbeat
    once, as it finds it, and changes nothing.
    """
    folder = mailbox or mailbox_dir()
    report: Dict[str, Any] = {
        "transport": "lua_mailbox", "tier": TIER, "warning": WARNING,
        "enabled": enabled(folder), "installed": installed(folder), "mailbox": str(folder),
        "alive": False,
    }
    if not report["installed"]:
        report["remediation"] = ("Opt in with `python scripts/install_resolve_bridge.py --lua-bridge` "
                                 "(free Resolve 21.1+, Windows measured).")
        return report
    report["start_line"] = start_line(folder)
    private, why = check_privacy(folder)
    report["privacy"] = {"private": private, "detail": why}
    if private and not read_only:
        sweep_abandoned(folder)  # also when no loop runs: nothing else would
    if not report["enabled"]:
        report["remediation"] = "Installed but disabled: re-run the installer with --lua-bridge to enable it."
        return report
    try:
        config = load_config(folder)
    except BridgeUnavailable as exc:
        report["remediation"] = str(exc)
        return report
    if not (folder / key_marker_name(config["token"])).is_file():
        report["remediation"] = ("The key in bridge.json is not marked current (no key-* file for it), so no loop "
                                 "will serve it: re-run the installer with --lua-bridge.")
        return report
    try:
        heartbeat = read_status(folder, config["token"], tries=1 if read_only else STATUS_REREAD_TRIES)
    except (BridgeUnavailable, BridgeCallError) as exc:
        # Half-written or held open: Fusion is rewriting it right now. (Missing
        # is far more likely "never started" than the 0.4 ms gap, so it is not.)
        if read_only and getattr(exc, "code", None) in ("mailbox_incomplete", "mailbox_unreadable"):
            report["state"] = "unknown"
            report["remediation"] = (f"The heartbeat could not be read just now ({exc}); Fusion rewrites it every "
                                     "2 s. Run `python scripts/resolve_lua_bridge.py status` for a settled answer.")
            return report
        report["remediation"] = (f"No signed heartbeat ({exc}). In Resolve open Workspace > Console and run "
                                 f"{report['start_line']}")
        return report
    age = _heartbeat_age(heartbeat)
    report.update({
        "state": heartbeat.get("state"), "session": heartbeat.get("session"),
        "version": heartbeat.get("version"), "product": heartbeat.get("product"),
        "served": heartbeat.get("served"), "heartbeat_age_s": None if age is None else round(age, 1),
        "primitives": heartbeat.get("primitives"),
        "notes": explain_primitives(heartbeat.get("primitives")),
    })
    report["alive"] = heartbeat.get("state") == "running" and age is not None and -ALIVE_SECONDS < age < ALIVE_SECONDS
    if not report["alive"]:
        report["remediation"] = ("The loop is not running (last heartbeat "
                                 f"{report['heartbeat_age_s']} s ago, state {heartbeat.get('state')!r}). "
                                 f"In Workspace > Console run {report['start_line']}")
    return report


# ── the transport ────────────────────────────────────────────────────────────


def sweep_abandoned(mailbox: Path) -> None:
    """Remove replies nobody will read, whether or not a loop is running.

    A caller keeps its request file until it has read its reply (or given up),
    so a reply whose request is gone was abandoned: typically the answer to a
    call that timed out, written after the caller left. It holds a copy of the
    user's Fusion prefs, so it goes at once.
    """
    try:
        names = [path.name for path in mailbox.iterdir()]
    except OSError:
        return
    present = set(names)
    for name in names:
        match = re.match(r"^rep-([0-9a-z]+)-(\d+)\.prefs$", name)
        if match and f"req-{match.group(1)}-{match.group(2)}.lua" not in present:
            _remove(mailbox / name)


def _older_than(path: Path, now: float, seconds: float) -> bool:
    try:
        return now - path.stat().st_mtime > seconds
    except OSError:
        return False


class _MailboxLock:
    """One request in the mailbox at a time, across processes.

    An OS lock on `client.lock` (flock on POSIX, a byte-range lock on Windows),
    held only while a number is chosen and two small files are written. The OS
    drops it when the holder exits or dies, so there is no stale lock to judge
    and take over. The file itself stays. Failing to get the lock raises
    `MailboxError("mailbox_busy")`, never a timeout: no request was written.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: Optional[int] = None

    @staticmethod
    def _try(fd: int) -> bool:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return False
            raise

    def acquire(self, deadline: float) -> None:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR | no_follow, 0o600)
        try:
            while not self._try(fd):
                if time.monotonic() >= deadline:
                    raise MailboxError(
                        "mailbox_busy",
                        f"another client held {self.path.name} for the whole call; nothing was sent.")
                time.sleep(0.01)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd

    def release(self) -> None:
        if self.fd is None:
            return
        fd, self.fd = self.fd, None
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass  # closing the descriptor releases it anyway
        finally:
            os.close(fd)


class LuaMailboxTransport(BridgeTransport):
    """`BridgeTransport` over the file mailbox: only the exchange differs.

    Signing, ids, retries and the deadline policy are the base class's, so the
    signed bytes are `resolve_bridge.canonical_request` by construction.
    """

    def __init__(self, config: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        super().__init__({"host": "127.0.0.1", "port": 0, "token": config["token"]}, timeout=timeout)
        self.mailbox = Path(config["mailbox"])
        self._config = config
        self._thread_lock = threading.Lock()
        #: Per loop session, the number after the last request it answered.
        self._reached: Dict[str, int] = {}
        #: (seconds, served by the loop) of the last exchanges, for `bench`.
        self.last_exchange_s: Optional[float] = None

    # no socket to keep, reuse or drop
    def _reusable(self) -> bool:
        return False

    def _drop(self) -> None:
        return None

    def _aside(self, seconds: Optional[float]) -> "LuaMailboxTransport":
        # One mailbox, one loop: a second "connection" would queue behind the
        # first anyway, so `control` waits for its turn under the same lock.
        aside = LuaMailboxTransport(self._config, timeout=seconds)
        aside._reached = self._reached  # one loop, so what either learns holds for both
        return aside

    def _unavailable(self, exc: Exception) -> BridgeUnavailable:
        return BridgeUnavailable(
            f"The Lua mailbox bridge is not running ({exc}). In Resolve open Workspace > Console and run "
            f"{start_line(self.mailbox)}: it is an opt-in, unsupported tier for free 21.1."
        )

    def _session(self) -> Dict[str, Any]:
        try:
            heartbeat = read_status(self.mailbox, self._token)
        except MailboxError as exc:
            raise self._unavailable(exc) from exc
        age = _heartbeat_age(heartbeat)
        if heartbeat.get("state") != "running" or age is None or not -ALIVE_SECONDS < age < ALIVE_SECONDS:
            raise self._unavailable(f"last heartbeat state {heartbeat.get('state')!r}, "
                                    f"{'unknown' if age is None else round(age, 1)} s old")
        return heartbeat

    def _next_seq(self, session: str, expected: int) -> int:
        """The loop's next number, past anything already in the folder.

        The heartbeat can lag a request or two behind, so the last number used
        is kept beside it. But never more than the loop's look-ahead past the
        heartbeat: requests abandoned on timeout are deleted unseen, and a
        number the loop will never reach would wedge every later call. Half the
        look-ahead leaves room for the files the scan below steps over.

        The loop writes a reply before the heartbeat that counts it, so right
        after a reply the heartbeat is still behind. The cap measured from there
        could give out the number just answered, which the loop never looks at
        again; an answered number is proof the loop is past it.
        """
        seq = max(1, int(expected), self._reached.get(session, 1))
        try:
            noted = (self.mailbox / SEQUENCE_FILE).read_text(encoding="ascii").split()
            if len(noted) == 2 and noted[0] == session:
                # Capped, not reset: going back to `expected` could reuse the
                # number of a request the loop is still working on.
                candidate = int(noted[1]) + 1
                seq = max(seq, min(candidate, seq + LUA_LOOKAHEAD // 2))
        except (OSError, ValueError):
            pass
        while (self._request_path(session, seq).exists() or self._reply_path(session, seq).exists()):
            seq += 1
        return seq

    def _request_path(self, session: str, seq: int) -> Path:
        return self.mailbox / f"req-{session}-{seq}.lua"

    def _reply_path(self, session: str, seq: int) -> Path:
        return self.mailbox / f"rep-{session}-{seq}.prefs"

    def _sweep(self, session: str, next_seq: int) -> None:
        """Remove what earlier calls left behind.

        Other sessions' files go at once. This session's go once the loop is
        past them: right away when well behind (another client may still be
        reading a reply just under `next_seq`), otherwise once they are old. A
        late reply to a call that timed out is removed here, as is a temp file
        a killed client left mid-write.
        """
        now = time.time()
        for path in self.mailbox.iterdir():
            name = path.name
            if name.startswith(".tmp-") and name.endswith(".part"):
                if _older_than(path, now, LEFTOVER_S):
                    _remove(path)
                continue
            match = re.match(r"^re[qp]-([0-9a-z]+)-(\d+)\.(lua|prefs)$", name)
            if not match:
                continue
            seq = int(match.group(2))
            if (match.group(1) != session or seq < next_seq - LUA_LOOKAHEAD
                    or (seq < next_seq and _older_than(path, now, LEFTOVER_S))):
                _remove(path)

    def _exchange(self, line: bytes, seconds: float) -> Tuple[bool, bytes]:
        payload = json.loads(line.decode("utf-8"))
        signature = payload.get("signature")
        canonical = _bridge.canonical_request(payload)
        if len(canonical) > _bridge.MAX_REQUEST_BYTES:
            raise BridgeCallError("request_too_large", "request exceeds the bridge limit")
        envelope = (
            "return { v = 1, canonical = " + lua_long_string(canonical.decode("ascii"))
            + f', signature = "{signature}" }}\n'
        )
        deadline = time.monotonic() + seconds
        lock = _MailboxLock(self.mailbox / LOCK_FILE)
        with self._thread_lock:
            sweep_abandoned(self.mailbox)
            heartbeat = self._session()
            session = heartbeat["session"]
            request_path = reply_path = None
            try:
                try:
                    lock.acquire(deadline)
                    try:
                        self._sweep(session, int(heartbeat.get("next") or 1))
                        seq = self._next_seq(session, heartbeat.get("next") or 1)
                        request_path, reply_path = self._request_path(session, seq), self._reply_path(session, seq)
                        started = time.monotonic()
                        _write_mailbox_file(request_path, envelope)
                        _write_mailbox_file(self.mailbox / SEQUENCE_FILE, f"{session} {seq}\n")
                    finally:
                        lock.release()
                except OSError as exc:
                    raise MailboxError("mailbox_unwritable", f"cannot write to the mailbox: {exc}") from exc
                reply = self._await_reply(reply_path, payload, session, seq, deadline)
                self._reached[session] = max(self._reached.get(session, 1), seq + 1)
                self.last_exchange_s = time.monotonic() - started
            finally:
                # Answered, refused or abandoned, nothing of this request stays:
                # a reply file holds a copy of the user's whole Fusion prefs.
                for leftover in (request_path, reply_path):
                    if leftover is not None:
                        _remove(leftover)
        return True, json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n"

    def _activity(self) -> str:
        # The socket bridge asks a second connection what Resolve is busy with;
        # here that would be one more request file behind the one that timed out.
        return ""

    def _await_reply(self, path: Path, request: Dict[str, Any], session: str, seq: int,
                     deadline: float) -> Dict[str, Any]:
        wait = POLL_FIRST_S
        last_problem: Optional[MailboxError] = None
        while True:
            if path.exists():
                try:
                    reply = read_signed_prefs(path, self._token)
                except MailboxError as exc:
                    if exc.code == "unauthorized_reply":
                        raise
                    last_problem = exc  # Fusion may still be writing it
                else:
                    self._check_binding(reply, request, session, seq)
                    return reply
            if time.monotonic() >= deadline:
                if last_problem is not None:
                    logger.debug("reply %s never became readable: %s", path.name, last_problem)
                raise _ReplyTimeout
            time.sleep(wait)
            wait = min(POLL_MAX_S, wait * 1.5)

    @staticmethod
    def _check_binding(reply: Dict[str, Any], request: Dict[str, Any], session: str, seq: int) -> None:
        """A signed reply must also be the answer to *this* request."""
        if reply.get("session") != session or reply.get("seq") != seq:
            raise MailboxError("bridge_protocol_error", "reply belongs to another request number")
        reply_to = reply.get("reply_to")
        if reply_to is not None and reply_to != request.get("nonce"):
            raise MailboxError("bridge_protocol_error", "reply answers another request")
        if reply_to is None and reply.get("ok") is not False:
            raise MailboxError("bridge_protocol_error", "a successful reply must name its request")


class LuaBridgeClient:
    """The named operations, over `LuaMailboxTransport`."""

    def __init__(self, transport: LuaMailboxTransport, health: Dict[str, Any]) -> None:
        self.transport = transport
        self.health_at_connect = health

    def request(self, operation: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
        return self.transport.request(operation, arguments or {})

    def health(self) -> Dict[str, Any]:
        return self.request("health")

    def get_project(self) -> Dict[str, Any]:
        return self.request("get_project")

    def list_timelines(self) -> Dict[str, Any]:
        return self.request("list_timelines")

    def shutdown(self) -> Dict[str, Any]:
        return self.request("shutdown")


def connect(*, timeout: Optional[float] = None, mailbox: Optional[Path] = None) -> LuaBridgeClient:
    """A client for the running Lua loop. Raises `BridgeUnavailable` with the fix."""
    folder = mailbox or mailbox_dir()
    if not enabled(folder):
        raise BridgeUnavailable(
            "The Lua mailbox bridge is off (it is opt-in and unsupported). Enable it with "
            "`python scripts/install_resolve_bridge.py --lua-bridge`.")
    private, why = check_privacy(folder)
    if not private:
        raise BridgeUnavailable(f"The Lua mailbox is not private ({why}); refusing to use it.")
    config = load_config(folder)
    transport = LuaMailboxTransport(config, timeout=timeout)
    health = transport.request("health", {})
    if not isinstance(health, dict) or health.get("tier") != TIER:
        raise BridgeUnavailable("The Lua loop did not identify itself as the unsupported mailbox tier.")
    logger.warning("%s", WARNING)
    logger.info("connected to the Lua mailbox bridge: %s %s (%s)",
                health.get("product"), health.get("version"), health.get("edition"))
    return LuaBridgeClient(transport, health)
