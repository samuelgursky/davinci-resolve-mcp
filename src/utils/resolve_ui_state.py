"""What Resolve's window shows, read through the platform accessibility APIs. Read-only.

The scripting API cannot say whether a dialog is open. With Project Settings
or New Timeline Properties open on macOS (Studio 19.1.3.7), GetCurrentPage and
SetCurrentRenderFormatAndCodec returned None at once. On Windows (21.2.2.9),
Project Manager itself reports IsModal. Opening Create New Project leaves it
visible but disabled behind the new dialog.

Read only the one running Resolve. Modal labels can include file and project
names. Never type, click, close a dialog, or connect to the scripting API.

Windows uses UI Automation in a time-limited worker. On macOS, the app that
runs the server needs Accessibility permission for System Events. The window's
subrole is unreliable: the main window reported AXDialog on one launch and
AXStandardWindow on another.
"""
from __future__ import annotations

import json
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.utils import resolve_focus

SOURCE = "accessibility (System Events)"
WINDOWS_SOURCE = "accessibility (Windows UI Automation)"
RS, US = "\x1e", "\x1f"
MAX_TEXTS = 40
MAX_BUTTONS = 20
MAX_CHARS = 200
TIMEOUT_SECONDS = 6.0

#: Dialogs `resolve_control close_dialog` can cancel on macOS: title -> the button beside
#: Cancel. Measured one by one (see resolve_dialog_close); add none without measuring it.
CANCELS = {
    "New Timeline Properties": "Create",
    "Preferences": "Save",
    "Project Settings": "Save",
    "Smart Bin": "Create",
}

NO_PERMISSION = ("The app that runs this server does not have the Accessibility permission "
                 "(System Settings > Privacy & Security > Accessibility), so Resolve's "
                 "window cannot be read.")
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


def permission_missing(error: str) -> bool:
    return any(marker in error.lower() for marker in _PERMISSION_MARKERS)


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


def _windows(pid: str) -> subprocess.CompletedProcess:
    from src.utils import proc

    worker = Path(__file__).with_name("resolve_ui_state_windows.py")
    return proc.safe_run(
        [sys.executable, "-I", "-B", "-S", str(worker), pid],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
        timeout=TIMEOUT_SECONDS, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _windows_dialog(row: Dict[str, Any]) -> Dict[str, Any]:
    # Only forward known fields. A dialog can contain path or project names.
    if not isinstance(row["truncated"], bool):
        raise ValueError("invalid truncation flag")
    truncated = row["truncated"]

    def label(value: str) -> str:
        nonlocal truncated
        text = " ".join(value.split())
        if len(text) > MAX_CHARS:
            truncated = True
        return _clean(text)

    dialog: Dict[str, Any] = {"title": label(row["title"])}
    for field, cap in (("texts", MAX_TEXTS), ("buttons", MAX_BUTTONS)):
        if not isinstance(row[field], list):
            raise ValueError("invalid dialog labels")
        labels = [label(s) for s in row[field] if s.strip()]
        if len(labels) > cap:
            truncated = True
        dialog[field] = labels[:cap]
    dialog["truncated"] = truncated
    return dialog


def _read_windows(pid: int, run: Callable[[str], Any], started: float) -> Dict[str, Any]:
    from src.utils import resolve_ui_state_windows as win

    try:
        result = run(str(pid))
        if result.returncode:
            return _unknown("Windows could not inspect Resolve. Check that both apps run at "
                            "the same privilege level.", WINDOWS_SOURCE)
        facts = json.loads(result.stdout)
        if "reason" in facts:
            if len(facts) != 1 or not isinstance(facts["reason"], str) or not facts["reason"].strip():
                raise ValueError("invalid failure reason")
            return _unknown(_clean(facts["reason"]), WINDOWS_SOURCE)
        if (type(facts["windows"]) is not int or not 1 <= facts["windows"] <= win.MAX_WINDOWS
                or (facts["frontmost"] is not None and not isinstance(facts["frontmost"], bool))
                or (facts["focus_role"] is not None and facts["focus_role"] not in win.ROLES.values())
                or not isinstance(facts["dialogs"], list)
                or len(facts["dialogs"]) > min(facts["windows"], win.MAX_DIALOGS)):
            raise ValueError("invalid window information")
        if not facts["frontmost"]:
            facts["focus_role"] = None
        facts["dialogs"] = [_windows_dialog(d) for d in facts["dialogs"]]
        return _result(facts, pid, WINDOWS_SOURCE, started)
    except subprocess.TimeoutExpired:
        return _unknown(f"Windows UI Automation did not answer within {TIMEOUT_SECONDS:g} s.", WINDOWS_SOURCE)
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return _unknown("Windows UI Automation could not read Resolve's windows.", WINDOWS_SOURCE)


def _unknown(reason: str, source: str = SOURCE) -> Dict[str, Any]:
    return {"status": "unknown", "reason": reason, "source": source, "age_seconds": None}


def _sentence(facts: Dict[str, Any], source: str) -> str:
    dialogs: List[Dict[str, Any]] = facts["dialogs"]
    if facts["windows"] == 0:
        return ("DaVinci Resolve shows no window right now; it may be minimized or redrawing "
                "(seen for a moment after a dialog closed). Read again in a second.")
    if dialogs:
        first = dialogs[0]
        named = f" ({first['title']!r})" if first["title"] else ""
        buttons = f" Its buttons: {', '.join(first['buttons'])}." if first["buttons"] else ""
        end = "This server does not close it."
        if source == SOURCE and len(dialogs) == 1 and first["title"] in CANCELS:
            end = ("If the user wants it cancelled, resolve_control close_dialog can do that; "
                   "anything typed in it is lost.")
        return (f"A dialog is open in DaVinci Resolve{named}. While it is open, scripting calls "
                f"can return None.{buttons} Check it in Resolve. {end}")
    return "No dialog is open in DaVinci Resolve's window."


def read(pids_reader: Optional[Callable[[], Optional[set]]] = None,
         run: Optional[Callable[[str], Any]] = None,
         system: Optional[str] = None) -> Dict[str, Any]:
    """{status, source, age_seconds, frontmost, windows, focus_role, dialog_open, dialogs, summary}
    or {status: "unknown", reason}."""
    name = (system or platform.system()).lower()
    if name not in ("darwin", "windows"):
        return _unknown("Resolve window inspection is available on macOS and Windows only.")
    pid, why = resolve_focus.target_pid(pids_reader)
    if pid is None:
        return _unknown(why, WINDOWS_SOURCE if name == "windows" else SOURCE)
    started = time.monotonic()
    if name == "windows":
        return _read_windows(pid, run or _windows, started)
    try:
        proc = (run or _osascript)(script(pid))
    except subprocess.TimeoutExpired:
        return _unknown(f"The accessibility tree did not answer within {TIMEOUT_SECONDS:g} s.")
    except OSError as exc:
        return _unknown(f"osascript could not be run: {exc}")
    if proc.returncode != 0:
        error = (proc.stderr or "").strip() or "osascript failed"
        if permission_missing(error):
            return _unknown(f"{NO_PERMISSION} osascript said: {error}")
        return _unknown(f"Resolve's window could not be read: {error}")
    facts = parse(proc.stdout or "")
    if facts["windows"] is None:
        return _unknown(f"Unexpected answer from osascript: {(proc.stdout or '')[:200]!r}")
    return _result(facts, pid, SOURCE, started)


def _result(facts: Dict[str, Any], pid: int, source: str, started: float) -> Dict[str, Any]:
    return {"status": "ok", "source": source, "age_seconds": 0.0, "pid": pid,
            "read_seconds": round(time.monotonic() - started, 2),
            "frontmost": facts["frontmost"], "windows": facts["windows"],
            "focus_role": facts["focus_role"], "dialog_open": bool(facts["dialogs"]),
            "dialogs": facts["dialogs"], "summary": _sentence(facts, source)}
