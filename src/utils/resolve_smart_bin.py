"""Make a Smart Bin with Resolve's own New Smart Bin dialog, and read a project's Smart Bins (macOS for the first).

The scripting API cannot create or list a Smart Bin. Measured on Studio 19.1.3.7 (2026-12-25):

- An exported project holds each Smart Bin as Sm2MpSmartFolder, its rule in SearchFilter (a
  Qt map). Resolve saves a new bin by itself: an export showed it 2.4 to 2.7 s later (8 of 8).
- A Smart Bin written into a .drb or .drt is ignored on import. In a .drp it arrives and
  filters, but a .drp is a new project. So the open project needs the dialog.
- File > New Smart Bin... opens the dialog on the Media page. On Deliver, Color and Fairlight
  the item is disabled, or enabled and nothing opens; on Edit it did not open either.
- The dialog starts with one rule: MediaPool Properties, File Name, contains. Its fields take
  a value through accessibility with Resolve in the background. The name field silently
  refuses a name with any of NAME_REFUSES and keeps the old one.
- While it is open, scripting calls answer None. So every way out of the script here closes it.

The texts reach AppleScript as arguments, never as script text, and no key is sent.
"""
from __future__ import annotations

import re
import struct
import subprocess
from typing import Any, Callable, Dict, List, Optional
from xml.sax.saxutils import unescape

from src.utils import resolve_focus
from src.utils.input_limits import BoundedZipFile, read_zip_xml

WINDOW = "Smart Bin"
NAME_REFUSES = '"/\\:*?<>|'
MAX_TEXT = 200

#: What SearchFilter holds for the one rule made here.
FILE_NAME, CONTAINS = 180, 5

#: Closed means a window can be seen and none is the dialog. With the screen locked, Resolve
#: has no windows here at all (19.1.3.7), and an open dialog must not pass for a closed one.
_CLOSE = (
    '  tell application "System Events"\n'
    '    repeat 5 times\n'
    f'      set ds to (windows of p whose name is "{WINDOW}")\n'
    '      if (count of ds) is 0 and (count of windows of p) > 0 then return true\n'
    '      try\n'
    '        click (first button of item 1 of ds whose name is "Cancel")\n'
    '      end try\n'
    '      delay 0.3\n'
    '    end repeat\n'
    f'    return (count of (windows of p whose name is "{WINDOW}")) is 0 and (count of windows of p) > 0\n'
    '  end tell\n'
)

_CREATE = (
    'on closed(p)\n' + _CLOSE + 'end closed\n'
    'on run argv\n'
    '  set theName to item 2 of argv\n'
    '  set theText to item 3 of argv\n'
    '  set clicked to false\n'
    '  tell application "System Events"\n'
    '    set p to first process whose unix id is (item 1 of argv as integer)\n'
    '    if (count of windows of p) is 0 then return "no_window"\n'
    '    repeat with w0 in (every window of p)\n'
    '      set w to contents of w0\n'
    '      set m to false\n'
    '      try\n'
    '        set m to ((value of attribute "AXModal" of w) is true)\n'
    '      end try\n'
    '      if m then return "modal" & tab & ((name of w) as text)\n'
    '    end repeat\n'
    '    try\n'
    '      set f to menu 1 of menu bar item "File" of menu bar 1 of p\n'
    '      set i to first menu item of f whose name starts with "New Smart Bin"\n'
    '    on error\n'
    '      return "no_menu"\n'
    '    end try\n'
    '    if enabled of i is false then return "disabled"\n'
    '    try\n'
    '      click i\n'
    '      set d to missing value\n'
    '      repeat 40 times\n'
    '        delay 0.2\n'
    f'        set ds to (windows of p whose name is "{WINDOW}")\n'
    '        if (count of ds) > 0 then\n'
    '          set d to item 1 of ds\n'
    '          exit repeat\n'
    '        end if\n'
    '      end repeat\n'
    '      if d is missing value then return "not_open"\n'
    '      set shape to ((count of text fields of d) as text)\n'
    '      repeat with c0 in (combo boxes of d)\n'
    '        set shape to shape & "/" & ((name of (contents of c0)) as text)\n'
    '      end repeat\n'
    '      set shape to shape & "/" & ((value of (first checkbox of d whose name is "Show in all projects")) as text)\n'
    '      if shape is not "2/All/MediaPool Properties/File Name/contains/0" then\n'
    '        set gone to my closed(p)\n'
    '        return "shape" & tab & shape & tab & gone\n'
    '      end if\n'
    '      set value of text field 1 of d to theName\n'
    '      set value of text field 2 of d to theText\n'
    '      delay 0.1\n'
    '      considering case, diacriticals, hyphens, punctuation and white space\n'
    '        set same to (((value of text field 1 of d) as text) is theName) and '
    '(((value of text field 2 of d) as text) is theText)\n'
    '      end considering\n'
    '      if not same then\n'
    '        set gone to my closed(p)\n'
    '        return "refused" & tab & tab & gone\n'
    '      end if\n'
    '      set clicked to true\n'
    '      click (first button of d whose name is "Create")\n'
    '      repeat 15 times\n'
    '        delay 0.2\n'
    f'        if (count of (windows of p whose name is "{WINDOW}")) is 0 then return "created"\n'
    '      end repeat\n'
    '      set gone to my closed(p)\n'
    '      return "stayed" & tab & tab & gone\n'
    '    on error msg\n'
    '      set gone to my closed(p)\n'
    '      return "error" & tab & msg & tab & gone & tab & clicked\n'
    '    end try\n'
    '  end tell\n'
    'end run'
)

_CANCEL = (
    'on run argv\n'
    '  tell application "System Events" to set p to first process whose unix id is (item 1 of argv as integer)\n'
    + _CLOSE +
    'end run'
)

_REASONS = {
    "modal": "a dialog is open in DaVinci Resolve ({0}). Close it first",
    "no_menu": "File > New Smart Bin was not found. Resolve's menus must be in English",
    "disabled": "File > New Smart Bin is disabled",
    "no_window": "DaVinci Resolve's window cannot be seen. The screen may be locked",
    "not_open": "the New Smart Bin dialog did not open",
    "shape": "the New Smart Bin dialog does not look as expected ({0}), so it was cancelled",
    "refused": "the dialog did not take the name or the text as given, so it was cancelled",
    "stayed": "the dialog stayed open after Create was clicked, so it was cancelled",
    "error": "the dialog could not be worked: {0}",
}


def _osascript(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["osascript", "-e", script, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=25, stdin=subprocess.DEVNULL,
    )


def problem(name: Any, contains: Any) -> Optional[str]:
    """Why these cannot make a Smart Bin, or None."""
    for label, value in (("name", name), ("contains", contains)):
        if not isinstance(value, str) or not value.strip():
            return f"{label} must be text and not empty."
        if value != value.strip():
            return f"{label} must not start or end with a space."
        if len(value) > MAX_TEXT:
            return f"{label} is longer than {MAX_TEXT} characters."
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            return f"{label} must be one line, without control characters."
    bad = sorted(set(name) & set(NAME_REFUSES))
    if bad:
        return f"Resolve does not accept {' '.join(bad)} in a Smart Bin's name."
    return None


def create(name: str, contains: str,
           pids_reader: Optional[Callable[[], Optional[set]]] = None,
           run: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """Fill the dialog in and click Create. Resolve must be on the Media page.

    {created, error, dialog_open, may_exist}: `created` means Create was clicked and the
    dialog closed, which is not yet proof of a bin. `may_exist`: the click may have landed.
    """
    out: Dict[str, Any] = {"created": False, "error": None, "dialog_open": False, "may_exist": False}
    pid, why = resolve_focus.target_pid(pids_reader)
    if pid is None:
        out["error"] = why
        return out
    runner = run or _osascript
    try:
        proc = runner(_CREATE, str(pid), name, contains)
    except subprocess.TimeoutExpired:
        out.update(error="Resolve's window did not answer in time.", may_exist=True, dialog_open=True)
        try:
            closed = runner(_CANCEL, str(pid))
            out["dialog_open"] = not (closed.returncode == 0 and (closed.stdout or "").strip() == "true")
        except (OSError, subprocess.SubprocessError):
            pass
        return out
    except OSError as exc:
        out["error"] = f"osascript could not be run: {exc}"
        return out
    if proc.returncode != 0:
        out["error"] = (proc.stderr or "").strip() or "osascript failed"
        return out
    parts = (proc.stdout or "").strip("\r\n").split("\t")
    kind = parts[0]
    if kind == "created":
        out["created"] = True
        return out
    detail = parts[1] if len(parts) > 1 else ""
    out["error"] = _REASONS.get(kind, "unexpected answer: " + kind[:200]).format(detail) + "."
    out["dialog_open"] = len(parts) > 2 and parts[2] != "true"
    out["may_exist"] = kind == "stayed" or (kind == "error" and parts[3:4] == ["true"])
    return out


# -- reading them from an exported project ------------------------------------------


class _Reader:
    """The parts of Qt's QVariantMap stream that SearchFilter uses."""

    def __init__(self, data: bytes) -> None:
        self.data, self.at = data, 0

    def take(self, count: int) -> bytes:
        if count < 0 or self.at + count > len(self.data):
            raise ValueError("the rule ends early")
        self.at += count
        return self.data[self.at - count:self.at]

    def number(self) -> int:
        return struct.unpack(">I", self.take(4))[0]

    def text(self) -> Optional[str]:
        size = self.number()
        return None if size == 0xFFFFFFFF else self.take(size).decode("utf-16-be")

    def value(self, depth: int = 0) -> Any:
        if depth > 20:
            raise ValueError("the rule is nested too deeply")
        kind = self.number()
        self.take(1)
        if kind == 0:
            return self.text()
        if kind == 1:
            return self.take(1) != b"\x00"
        if kind == 2:
            return struct.unpack(">i", self.take(4))[0]
        if kind == 10:
            return self.text()
        if kind == 9:
            return [self.value(depth + 1) for _ in range(self.number())]
        if kind == 12:
            self.number()
            return self.mapping(depth + 1)
        raise ValueError(f"the rule holds a value of an unknown kind ({kind})")

    def mapping(self, depth: int = 0) -> Dict[Optional[str], Any]:
        if self.number() != 1:
            raise ValueError("the rule has an unknown version")
        return {self.text(): self.value(depth) for _ in range(self.number())}


def decode_rule(data: bytes) -> Dict[Optional[str], Any]:
    reader = _Reader(data)
    rule = reader.mapping()
    if reader.at != len(data):
        raise ValueError("the rule has data after its end")
    return rule


def file_name_contains(rule: Any) -> Optional[str]:
    """The text, when the whole rule is "File Name contains <text>"; otherwise None."""
    try:
        (only,) = rule["FILTER_LIST"]
        test = only["COND"]
        if only["FILTER_LIST"] or (test["PARAMID"], test["OP"]) != (FILE_NAME, CONTAINS):
            return None
        return test["VAL"] if isinstance(test["VAL"], str) else None
    except (KeyError, TypeError, ValueError):
        return None


_FOLDER = re.compile(r'<Sm2MpSmartFolder DbId="([^"]*)">')
_RULE = re.compile(r"<SearchFilter>([0-9a-fA-F]*)</SearchFilter>")
_NAME = re.compile(r"<Name>(.*?)</Name>", re.S)


def in_project_file(path: str) -> List[Dict[str, Any]]:
    """The Smart Bins of an exported project: [{id, name, file_name_contains}].

    `file_name_contains` is None for a rule this module cannot put into words.
    """
    with BoundedZipFile(path) as archive:
        xml = read_zip_xml(archive, "project.xml")
    bins = []
    pieces = _FOLDER.split(xml)[1:]  # id, what follows it, id, what follows it...
    for uid, body in zip(pieces[::2], pieces[1::2]):
        named, rule = _NAME.search(body), _RULE.search(body)
        try:
            text = file_name_contains(decode_rule(bytes.fromhex(rule.group(1) if rule else "")))
        except ValueError:
            text = None
        bins.append({"id": uid, "name": unescape(named.group(1), {"&quot;": '"', "&apos;": "'"}) if named else "",
                     "file_name_contains": text})
    return bins
