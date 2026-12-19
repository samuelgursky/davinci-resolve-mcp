"""What Resolve's window shows, read through the macOS accessibility tree. Read-only.

The scripting API cannot say that a dialog is open. While one is, calls do not hang:
they return None at once (Resolve Studio 19.1.3.7, measured 2026-12-16: GetCurrentPage
gave None instead of 'deliver', SetCurrentRenderFormatAndCodec None instead of True).
Resolve's own dialogs (Project Settings, New Timeline Properties) do show in the
accessibility tree, as a second window whose AXModal is true, with readable static
texts and buttons. So when calls come back None, this tells whether a dialog is the
reason, and which one.

It reads, through System Events and the process id of the one running Resolve: whether
Resolve is in front, how many windows it has, the role of the focused control, and for
a modal window its title, static texts and button names. It never clicks, types,
presses a button or closes anything. Texts and buttons are capped in number and length,
and they can carry what the dialog shows (a project or file name).

macOS only; it needs the Accessibility permission for the app that runs the server, the
same one Shift+I already needs (resolve_focus). The window's subrole is not used: the
main window reported AXDialog on one launch and AXStandardWindow on another.
"""
from __future__ import annotations

import platform
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional

from src.utils import resolve_focus

SOURCE = "accessibility (System Events)"
RS, US = "\x1e", "\x1f"
MAX_TEXTS = 40
MAX_BUTTONS = 20
MAX_CHARS = 200
TIMEOUT_SECONDS = 6.0

_PERMISSION_MARKERS = ("-1719", "-25211", "-1743", "assistive access", "not allowed", "not authorized")


def script(pid: int) -> str:
    """Records separated by RS, fields by US: front, windows, focus, then per modal window
    "modal" with its title, followed by its "button" and "text" records.

    Buttons and texts are read a whole list per Apple event, from the window and from its
    groups one level down. Walking every element one by one took over 6 s on Project
    Settings (19.1.3.7, 2026-12-19); these list reads took 0.3 to 1 s there.

    The handler is not called `rows`: inside the System Events block, `my rows(...)` is
    read as that dictionary's `row` element, and every call failed inside its try.
    """
    return (
        'on joinRecords(kind, xs, RS, US)\n'
        '    set out to ""\n'
        '    repeat with x in xs\n'
        '        try\n'
        '            set out to out & kind & US & (x as text) & RS\n'
        '        end try\n'
        '    end repeat\n'
        '    return out\n'
        'end joinRecords\n'
        'set RS to character id 30\n'
        'set US to character id 31\n'
        'tell application "System Events"\n'
        f'    set p to first process whose unix id is {int(pid)}\n'
        '    set out to "front" & US & (frontmost of p as text) & RS\n'
        '    set ws to windows of p\n'
        '    set out to out & "windows" & US & ((count of ws) as text) & RS\n'
        '    try\n'
        '        set out to out & "focus" & US & (role of (value of attribute "AXFocusedUIElement" of p)) & RS\n'
        '    end try\n'
        '    repeat with w in ws\n'
        '        set m to false\n'
        '        try\n'
        '            set m to ((value of attribute "AXModal" of w) is true)\n'
        '        end try\n'
        '        if m then\n'
        '            set t to ""\n'
        '            try\n'
        '                set t to (name of w) as text\n'
        '            end try\n'
        '            set out to out & "modal" & US & t & RS\n'
        '            try\n'
        '                set out to out & my joinRecords("button", name of buttons of w, RS, US)\n'
        '            end try\n'
        '            try\n'
        '                set out to out & my joinRecords("text", value of static texts of w, RS, US)\n'
        '            end try\n'
        '            try\n'
        '                repeat with g in (groups of w)\n'
        '                    try\n'
        '                        set out to out & my joinRecords("button", name of buttons of g, RS, US)\n'
        '                        set out to out & my joinRecords("text", value of static texts of g, RS, US)\n'
        '                    end try\n'
        '                end repeat\n'
        '            end try\n'
        '        end if\n'
        '    end repeat\n'
        '    return out\n'
        'end tell'
    )


def _clean(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS - 1] + "…"


def parse(answer: str) -> Dict[str, Any]:
    """The facts in one script answer. A modal window starts a dialog; later texts and
    buttons belong to it. Empty texts and 'missing value' are dropped."""
    facts: Dict[str, Any] = {"frontmost": None, "windows": None, "focus_role": None, "dialogs": []}
    dialog: Optional[Dict[str, Any]] = None
    for record in answer.split(RS):
        kind, sep, value = record.strip("\n").partition(US)
        if not sep:
            continue
        if kind == "front":
            facts["frontmost"] = {"true": True, "false": False}.get(value.strip())
        elif kind == "windows":
            facts["windows"] = int(value) if value.strip().isdigit() else None
        elif kind == "focus":
            facts["focus_role"] = value.strip() or None
        elif kind == "modal":
            dialog = {"title": _clean(value), "texts": [], "buttons": [], "truncated": False}
            facts["dialogs"].append(dialog)
        elif kind in ("text", "button") and dialog is not None:
            value = _clean(value)
            if not value or value == "missing value":
                continue
            bucket, cap = (dialog["texts"], MAX_TEXTS) if kind == "text" else (dialog["buttons"], MAX_BUTTONS)
            if len(bucket) < cap:
                bucket.append(value)
            else:
                dialog["truncated"] = True
    return facts


def _osascript(text: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["osascript", "-e", text],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=TIMEOUT_SECONDS, stdin=subprocess.DEVNULL,
    )


def _unknown(reason: str) -> Dict[str, Any]:
    return {"status": "unknown", "reason": reason, "source": SOURCE, "age_seconds": None}


def _sentence(facts: Dict[str, Any]) -> str:
    dialogs: List[Dict[str, Any]] = facts["dialogs"]
    if facts["windows"] == 0:
        return ("DaVinci Resolve shows no window right now; it may be minimized or redrawing "
                "(seen for a moment after a dialog closed). Read again in a second.")
    if dialogs:
        first = dialogs[0]
        named = f" ({first['title']!r})" if first["title"] else ""
        buttons = f" Its buttons: {', '.join(first['buttons'])}." if first["buttons"] else ""
        return (f"A dialog is open in DaVinci Resolve{named}. While it is open, scripting calls "
                f"return None.{buttons} It has to be closed in Resolve; this server does not close it.")
    return "No dialog is open in DaVinci Resolve's window."


def read(pids_reader: Optional[Callable[[], Optional[set]]] = None,
         run: Optional[Callable[[str], Any]] = None,
         system: Optional[str] = None) -> Dict[str, Any]:
    """{status, source, age_seconds, frontmost, windows, focus_role, dialog_open, dialogs, summary}
    or {status: "unknown", reason}."""
    if (system or platform.system()).lower() != "darwin":
        return _unknown("Resolve's window is read through the macOS accessibility tree, so only on macOS.")
    pid, why = resolve_focus.target_pid(pids_reader)
    if pid is None:
        return _unknown(why)
    started = time.monotonic()
    try:
        proc = (run or _osascript)(script(pid))
    except subprocess.TimeoutExpired:
        return _unknown(f"The accessibility tree did not answer within {TIMEOUT_SECONDS:g} s.")
    except OSError as exc:
        return _unknown(f"osascript could not be run: {exc}")
    if proc.returncode != 0:
        error = (proc.stderr or "").strip() or "osascript failed"
        if any(marker in error.lower() for marker in _PERMISSION_MARKERS):
            return _unknown("The app that runs this server does not have the Accessibility permission "
                            "(System Settings > Privacy & Security > Accessibility), so Resolve's "
                            f"window cannot be read. osascript said: {error}")
        return _unknown(f"Resolve's window could not be read: {error}")
    facts = parse(proc.stdout or "")
    if facts["windows"] is None:
        return _unknown(f"Unexpected answer from osascript: {(proc.stdout or '')[:200]!r}")
    return {"status": "ok", "source": SOURCE, "age_seconds": 0.0, "pid": pid,
            "read_seconds": round(time.monotonic() - started, 2),
            "frontmost": facts["frontmost"], "windows": facts["windows"],
            "focus_role": facts["focus_role"], "dialog_open": bool(facts["dialogs"]),
            "dialogs": facts["dialogs"], "summary": _sentence(facts)}
