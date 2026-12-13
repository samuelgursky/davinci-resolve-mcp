"""Write caller values into generated source as data, one serializer per language.

The Fuse, DCTL and script templates build source text from caller options. A
value that is meant to be data (a title, a label, a number, a rule) goes through
the function for the target language here, so quotes, newlines and brackets in
it stay part of the value. Anything that cannot be written faithfully raises
ValueError, which the tools report as a failed template.

Options documented as source code (`expression`, `shader`, `kernel`, `body`,
`rules_lua`, `rules_py`) are code by design and are not escaped.
"""

from __future__ import annotations

import math
import re
from typing import Any

_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LUA_KEYWORDS = frozenset(
    "and break do else elseif end false for function goto if in local nil not or repeat "
    "return then true until while".split()
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")


def identifier(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value) or value in _LUA_KEYWORDS:
        raise ValueError(f"{what} must be an identifier ([A-Za-z_][A-Za-z0-9_]*), got {value!r}")
    return value


def plain_name(value: Any, what: str) -> str:
    """A template name: it lands inside comments, docstrings and quoted messages."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_ \-]{0,127}", value):
        raise ValueError(f"{what} may hold only letters, digits, '_', '-' and spaces, got {value!r}")
    return value


def number(value: Any, what: str) -> str:
    """A finite number, or text that is one ("0.5"), written the same in Lua, C and Python."""
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            try:
                value = float(value)
            except ValueError:
                raise ValueError(f"{what} must be a number, got {value!r}") from None
    try:
        ok = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    except OverflowError:  # an int too large for a float
        ok = False
    if not ok:
        raise ValueError(f"{what} must be a finite number, got {value!r}")
    return repr(value)


def lua_string(value: str) -> str:
    value.encode("utf-8")  # a lone surrogate could not be saved; UnicodeEncodeError is a ValueError
    out = []
    for ch in value:
        code = ord(ch)
        if ch in '\\"':
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\{code:03d}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def lua_block(text: str) -> str:
    """A long-bracket string no `]]` inside the text can close (`a[b[0]]` is ordinary GLSL)."""
    level = 0
    while f"]{'=' * level}]" in text:
        level += 1
    return f"[{'=' * level}[\n{text}\n]{'=' * level}]"


def lua_value(value: Any, what: str = "value") -> str:
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return lua_string(value)
    if isinstance(value, (int, float)):
        return number(value, what)
    if isinstance(value, (list, tuple)):
        if any(item is None for item in value):
            raise ValueError(f"{what}: a list cannot hold null")
        return "{" + ", ".join(lua_value(item, f"{what}[{i}]") for i, item in enumerate(value)) + "}"
    if isinstance(value, dict):
        return "{" + ", ".join(
            f"[{lua_string(_key(key, what))}] = {lua_value(item, f'{what}.{key}')}"
            for key, item in value.items()) + "}"
    raise ValueError(f"{what} cannot be written as data: {type(value).__name__}")


def python_value(value: Any, what: str = "value") -> str:
    if value is None or isinstance(value, (bool, str)):
        return repr(value)
    if isinstance(value, (int, float)):
        return number(value, what)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(python_value(item, f"{what}[{i}]") for i, item in enumerate(value)) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(
            f"{_key(key, what)!r}: {python_value(item, f'{what}.{key}')}" for key, item in value.items()) + "}"
    raise ValueError(f"{what} cannot be written as data: {type(value).__name__}")


def _key(key: Any, what: str) -> str:
    if not isinstance(key, str):
        raise ValueError(f"{what}: keys must be text, got {key!r}")
    return key


def dctl_argument(value: Any, what: str) -> str:
    """Unquoted text in a DCTL macro: a label, a combo entry or a LUT path.

    The macro has no escapes, so text that would end the argument or the line is
    refused rather than changed.
    """
    text = value if isinstance(value, str) else ""
    depth = 0
    for ch in text:
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth < 0:
            break
    if (not text.strip() or depth or _CONTROL_RE.search(text)
            or any(bad in text for bad in (",", '"', "{", "}", ";", "//", "/*"))):
        raise ValueError(
            f"{what} must be one line of text without commas, quotes, braces, ';', '//' or "
            f"unbalanced parentheses (DCTL cannot escape them), got {value!r}")
    return text


def dctl_string(value: Any, what: str) -> str:
    if not isinstance(value, str) or _CONTROL_RE.search(value.replace("\n", "")):
        raise ValueError(f"{what} must be text without control characters, got {value!r}")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def cube_title(value: str) -> str:
    """A .cube TITLE has no escapes: quotes become apostrophes and line breaks spaces."""
    return _CONTROL_RE.sub(" ", value.replace('"', "'")).strip()
