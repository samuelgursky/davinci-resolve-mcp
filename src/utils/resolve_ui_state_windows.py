"""One read-only Windows UI Automation probe, run out of process by resolve_ui_state.

Only a modal window's own title, static labels and button names are read. UIA
providers live in another process and can hang. The caller owns the deadline.
"""
from __future__ import annotations

import ctypes as C
import json
import os
import sys
from contextlib import ExitStack
from ctypes import wintypes as W
from uuid import UUID

if sys.platform == "win32":
    from _ctypes import COMError
else:  # The offline tests exercise snapshot() with a stand-in on any OS.
    COMError = OSError

MAX_WINDOWS = 32
MAX_CONTROLS = 160
MAX_DEPTH = 7
MAX_DIALOGS = 5


def _is_resolve(pid):
    """Check the executable again in the worker, after process discovery."""
    kernel = C.WinDLL("kernel32", use_last_error=True)
    open_process = _native(kernel, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
    image = _native(kernel, "QueryFullProcessImageNameW", W.BOOL, W.HANDLE, W.DWORD,
                    W.LPWSTR, C.POINTER(W.DWORD))
    close = _native(kernel, "CloseHandle", W.BOOL, W.HANDLE)
    handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        length = W.DWORD(32768)
        path = C.create_unicode_buffer(length.value)
        return bool(image(handle, 0, path, C.byref(length)) and
                    os.path.basename(path.value).lower() == "resolve.exe")
    finally:
        close(handle)


def _native(dll, name, result, *arguments):
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = result, arguments
    return fn


def _windows(pid):
    """Collect handles before asking any accessibility provider for details."""
    user = C.WinDLL("user32", use_last_error=True)
    callback = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    enum = _native(user, "EnumWindows", W.BOOL, callback, W.LPARAM)
    thread = _native(user, "GetWindowThreadProcessId", W.DWORD, W.HWND, C.POINTER(W.DWORD))
    visible = _native(user, "IsWindowVisible", W.BOOL, W.HWND)
    iconic = _native(user, "IsIconic", W.BOOL, W.HWND)
    enabled = _native(user, "IsWindowEnabled", W.BOOL, W.HWND)
    style = _native(user, "GetWindowLongW", W.LONG, W.HWND, C.c_int)
    foreground = _native(user, "GetForegroundWindow", W.HWND)

    def belongs(hwnd):
        process = W.DWORD()
        return bool(hwnd and thread(hwnd, C.byref(process)) and process.value == pid)

    windows = {}

    @callback
    def visit(hwnd, _):
        # WS_EX_NOACTIVATE includes Windows' own input indicators and tooltips.
        if (belongs(hwnd) and visible(hwnd) and not iconic(hwnd)
                and not style(hwnd, -20) & 0x08000000):
            windows[hwnd] = bool(enabled(hwnd))
            if len(windows) > MAX_WINDOWS:
                return False
        return True

    # EnumWindows also returns False when our callback reaches the limit.
    if not enum(visit, 0) and len(windows) <= MAX_WINDOWS:
        raise C.WinError(C.get_last_error())
    front = foreground()
    return windows, belongs(front) if front else None


# The small, read-only subset of UIAutomationClient.h used here. These are
# COM interface slots include the three inherited IUnknown methods.
_CLSID = UUID("ff48dba4-60ef-4201-aa87-54103eef594e").bytes_le  # CUIAutomation
_IID = UUID("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee").bytes_le  # IUIAutomation
_PATTERN = UUID("0faef453-9208-43ef-bbb2-3b485177864f").bytes_le  # IUIAutomationWindowPattern
_PTR = C.c_void_p


def _method(slot, name, *args):
    return C.WINFUNCTYPE(C.HRESULT, *args)(slot, name)


class Automation(ExitStack):
    """A fresh MTA in this short-lived worker. Release interfaces before COM."""

    clipped = False

    def __enter__(self):
        ole = C.OleDLL("ole32")
        _native(ole, "CoInitializeEx", C.HRESULT, _PTR, W.DWORD)(None, 0)  # COINIT_MULTITHREADED
        self.callback(_native(C.WinDLL("ole32"), "CoUninitialize", None))
        try:
            root = _PTR()
            create = _native(ole, "CoCreateInstance", C.HRESULT, C.c_char_p, _PTR,
                             W.DWORD, C.c_char_p, C.POINTER(_PTR))
            create(_CLSID, None, 1, _IID, C.byref(root))
            self.root = self._keep(root)
            auto = C.WinDLL("oleaut32")
            self.free = _native(auto, "SysFreeString", None, _PTR)
            self.length = _native(auto, "SysStringLen", W.UINT, _PTR)
            return self
        except Exception:
            self.close()
            raise

    def _keep(self, pointer):
        if pointer:
            self.callback(C.WINFUNCTYPE(W.ULONG)(2, "Release"), pointer)
        return pointer

    def _get(self, obj, index, name, *args, result=_PTR):
        arguments = [kind for kind, _ in args]
        value = result()
        _method(index, name, *arguments, C.POINTER(result))(
            obj, *(arg for _, arg in args), C.byref(value))
        if result is _PTR:
            return self._keep(value)
        return value.value

    def window(self, hwnd):
        return self._get(self.root, 6, "ElementFromHandle", (W.HWND, hwnd))

    def focus(self):
        return self._get(self.root, 8, "GetFocusedElement")

    def walker(self):
        return self._get(self.root, 14, "get_ControlViewWalker")

    def child(self, walker, item):
        return self._get(walker, 4, "GetFirstChildElement", (_PTR, item))

    def sibling(self, walker, item):
        return self._get(walker, 6, "GetNextSiblingElement", (_PTR, item))

    def process(self, item):
        return self._get(item, 20, "get_CurrentProcessId", result=C.c_int)

    def role(self, item):
        return self._get(item, 21, "get_CurrentControlType", result=C.c_int)

    def name(self, item):
        value = _PTR()
        _method(23, "get_CurrentName", C.POINTER(_PTR))(item, C.byref(value))
        try:
            # Limit work even for a very large label. 512 UTF-16 units leave
            # room for the caller's 200 characters including surrogate pairs.
            if not value:
                return ""
            size = self.length(value)
            self.clipped |= size > 512
            return C.wstring_at(value, min(size, 512)).encode("utf-8", "replace").decode("utf-8")
        finally:
            self.free(value)

    def password(self, item):
        return self._get(item, 35, "get_CurrentIsPassword", result=W.BOOL)

    def offscreen(self, item):
        return self._get(item, 38, "get_CurrentIsOffscreen", result=W.BOOL)

    def modal(self, item):
        pattern = self._get(item, 14, "GetCurrentPatternAs", (C.c_int, 10009), (C.c_char_p, _PATTERN))
        if pattern:
            return bool(self._get(pattern, 8, "get_CurrentIsModal", result=W.BOOL))
        return None


# UIA control type IDs. Never ask for the name or value of an input, or
# descend into its editor. In particular the title bar's Close is not a button
# offered by the dialog.
ROLES = {50000: "Button", 50003: "ComboBox", 50004: "Edit", 50007: "ListItem",
         50020: "Text", 50026: "Group", 50030: "Document", 50032: "Window", 50033: "Pane"}
CONTAINERS = {50025, 50026, 50033}  # Custom, Group, Pane


def _dialog(api, root, pid):
    api.clipped = False
    result = {"title": api.name(root), "texts": [], "buttons": [], "truncated": False}
    walker = api.walker()
    remaining = MAX_CONTROLS

    def visit(parent, depth):
        nonlocal remaining
        item = api.child(walker, parent)
        while item:
            if remaining == 0 or depth > MAX_DEPTH:
                result["truncated"] = True
                return
            remaining -= 1
            if api.process(item) == pid and not api.offscreen(item) and not api.password(item):
                role = api.role(item)
                if role in (50000, 50020):
                    result["buttons" if role == 50000 else "texts"].append(api.name(item))
                elif role in CONTAINERS:
                    visit(item, depth + 1)
            item = api.sibling(walker, item)

    visit(root, 1)
    result["truncated"] |= api.clipped
    return result


def snapshot(pid):
    """A single snapshot. A tool palette with an owner is not necessarily modal."""
    dialogs = []
    focus = None
    uncertain = False
    with Automation() as api:
        windows, front = _windows(pid)
        if len(windows) > MAX_WINDOWS:
            return {"reason": "Too many visible Resolve windows to inspect safely."}
        if not windows:
            return {"reason": "No visible Resolve window. It may be minimized or still starting."}

        # GetFocusedElement is desktop-wide. Query only just after checking
        # foreground ownership and before walking a potentially large dialog.
        if front:
            try:
                item = api.focus()
                if item and api.process(item) == pid:
                    focus = ROLES.get(api.role(item))
            except (COMError, OSError):
                pass  # A disappearing focus target need not lose the dialog.

        for hwnd, enabled in windows.items():
            # Resolve marks Project Manager as modal even behind Create New
            # Project. A disabled window cannot be the prompt to answer.
            if not enabled:
                continue
            root = api.window(hwnd)
            if not root or api.process(root) != pid:
                return {"reason": "Resolve's windows changed during the read. Try again."}
            modal = api.modal(root)
            if modal is None:
                uncertain = True
            if modal:
                if len(dialogs) == MAX_DIALOGS:
                    return {"reason": "Too many Resolve dialogs to inspect safely."}
                dialogs.append(_dialog(api, root, pid))
    if not dialogs and (uncertain or not all(windows.values())):
        return {"reason": "Windows could not confirm whether Resolve has a blocking dialog."}
    after, still_front = _windows(pid)
    if after != windows:
        return {"reason": "Resolve's windows changed during the read. Try again."}
    return {"frontmost": still_front, "focus_role": focus if still_front else None,
            "windows": len(windows), "dialogs": dialogs}


if __name__ == "__main__":
    target = int(sys.argv[1])
    if not 0 < target <= 0xffffffff or not _is_resolve(target):
        sys.exit(1)
    answer = snapshot(target)
    if not _is_resolve(target):
        sys.exit(1)
    print(json.dumps(answer, ensure_ascii=True))
