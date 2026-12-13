"""What caller text may reach Fusion.

This server never runs caller-supplied code. Fusion runs code from several
places a caller could otherwise write to:

* an input's expression is evaluated as Lua (a leading ':' makes it a full
  Lua script);
* every tool's Frame / Start / End Render Scripts run at render;
* a user-control button runs its BTNCS_Execute text when pressed;
* a Saver (and the other tools in DENIED_TOOL_TYPES) writes files or runs
  commands from paths and text held in its inputs.

The rule: text that can only compute a value passes; text that runs a script
or calls anything unlisted is refused. So caller expressions are limited to the
language parsed by ``expression_refusal``; the tools and inputs below are
refused; and a .setting or .comp file a caller asks Fusion to load must be
plain data (``settings_text_refusal``). Compositions that already contain any
of these can still be read: only writes are gated.

Fuse tools (``Fuse.<name>``) are allowed: their code is an installed plugin,
and installing one is a separate, confirm-gated action (fuse_plugin).
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

REFUSAL_CODE = "FUSION_CALLER_CODE_REFUSED"

# Tool registry IDs this server will not add, copy, or write inputs on.
# Compared case-insensitively.
DENIED_TOOL_TYPES: Dict[str, str] = {
    "Saver": "writes rendered frames to the file path held in its inputs",
    "uSaver": "writes USD files to the path held in its inputs",
    "RunCommand": "runs a shell command before or after each frame",
    "ExporterFBX": "writes FBX / Alembic geometry files",
}

# The Custom Tool family (and the Expression modifier) evaluate their text
# inputs in Fusion's own small maths language rather than Lua. A string written
# to any of their inputs must pass the same parser, with CUSTOM_TOOL_FUNCTIONS
# added.
EXPRESSION_TOOL_TYPES = frozenset(
    name.lower() for name in ("Custom", "CustomTool", "CustomVertex3D", "pCustom", "pCustomForce", "Expression")
)

# Inputs and attributes that hold Lua: FrameRenderScript(Nest), StartRenderScripts,
# EndRenderScripts, StartEndRenderScripts, BTNCS_Execute, INPS_ExecuteOnChange,
# and anything else whose name says it is a script or runs on an event.
# Case-sensitive on purpose: "Description" contains "script" and is harmless.
_CODE_NAME_RE = re.compile(r"Script|Execute|(?:^|_)(?:script|execute)")

# The documented Fusion simple-expression functions this server lets a caller
# use, with (min, max) argument counts; max None means "or more".
EXPRESSION_FUNCTIONS: Dict[str, Tuple[int, Optional[int]]] = {
    **{name: (1, 1) for name in (
        "abs", "acos", "asin", "atan", "ceil", "cos", "cosh", "deg", "exp",
        "floor", "log", "log10", "rad", "sin", "sinh", "sqrt", "tan", "tanh",
    )},
    "atan2": (2, 2),
    "pow": (2, 2),
    "max": (2, None),
    "min": (2, None),
    "dist": (4, 4),
    "dist3d": (6, 6),
    "iif": (3, 3),
    "Point": (2, 2),
}

# Extra functions of the Custom Tool maths language: if(c, a, b) and the pixel
# reads getr1b(x, y), getg2w(x, y), getz3d(x, y), getr1(x, y), ... (channel
# r/g/b/a/z, image 1-3, edge mode b/d/w or none).
CUSTOM_TOOL_FUNCTIONS: Dict[str, Tuple[int, Optional[int]]] = {"if": (3, 3)}
_CUSTOM_PIXEL_FUNCTION_RE = re.compile(r"get[rgbaz][1-3][bdw]?")

_LUA_KEYWORDS = frozenset({
    "and", "break", "do", "else", "elseif", "end", "false", "for", "function",
    "goto", "if", "in", "local", "nil", "not", "or", "repeat", "return", "then",
    "true", "until", "while",
})

# Lua globals that are functions or libraries, not values. A name in this set
# may not start a read in an expression, and may not be a constructor in a
# settings file (where `name { ... }` is a call).
_LUA_GLOBALS = frozenset({
    "assert", "collectgarbage", "dofile", "error", "getfenv", "getmetatable",
    "ipairs", "load", "loadfile", "loadstring", "module", "next", "pairs",
    "pcall", "print", "rawequal", "rawget", "rawlen", "rawset", "require",
    "select", "setfenv", "setmetatable", "tonumber", "tostring", "type",
    "unpack", "xpcall", "_G", "_ENV", "os", "io", "debug", "string", "table",
    "math", "coroutine", "package", "bit", "bit32", "jit", "ffi", "utf8",
    "bmd", "fu", "fusion", "comp", "composition", "app", "self", "eyeon",
    "resolve", "ui", "dispatcher",
})

# Dotted constructors a settings file may use: Fuse.<name> and ofx.<a>.<b>...
_DOTTED_CONSTRUCTORS = {"Fuse": (1, 1), "ofx": (1, None)}

MAX_EXPRESSION_LENGTH = 4096
MAX_EXPRESSION_DEPTH = 40
_MAX_SETTINGS_DEPTH = 100


def _refusal(reason: str, **where: Any) -> Dict[str, Any]:
    return {"code": REFUSAL_CODE, "reason": reason, **where}


def describe(refusal: Dict[str, Any]) -> str:
    """One line for an error message."""
    where = ""
    if "position" in refusal:
        where = f" at position {refusal['position']}"
    elif "line" in refusal:
        where = f" at line {refusal['line']}, column {refusal['column']}"
    return f"{REFUSAL_CODE}: {refusal['reason']}{where}"


# --------------------------------------------------------------------------
# Expressions
# --------------------------------------------------------------------------

_NUMBER_RE = re.compile(r"(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_OPERATORS = ("==", "~=", "<=", ">=", "<", ">", "+", "-", "*", "/", "%", "^", "(", ")", ",", ".")
_COMPARISONS = ("==", "~=", "<=", ">=", "<", ">")


class _ExpressionError(Exception):
    def __init__(self, reason: str, position: int):
        super().__init__(reason)
        self.reason = reason
        self.position = position


def _tokenize_expression(text: str) -> List[Tuple[str, str, int]]:
    tokens: List[Tuple[str, str, int]] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in " \t":
            i += 1
            continue
        if ch < " " or ch == "\x7f":
            raise _ExpressionError("line breaks and control characters are not allowed", i)
        if text.startswith("--", i):
            raise _ExpressionError("'--' starts a Lua comment and is not allowed; write '- -' with a space", i)
        if text.startswith("..", i):
            raise _ExpressionError("'..' (string concatenation) is not allowed", i)
        if ch == "[":
            raise _ExpressionError("indexing with '[' is not allowed", i)
        if ch in "\"'":
            raise _ExpressionError("strings are not allowed", i)
        if ch == ":":
            raise _ExpressionError("':' is not allowed (method calls; a leading ':' makes a Lua script)", i)
        if ch == "=" and not text.startswith("==", i):
            raise _ExpressionError("assignment is not allowed", i)
        number = _NUMBER_RE.match(text, i)
        if number and (ch.isdigit() or (ch == "." and number.end() > i + 1)):
            end = number.end()
            if end < len(text) and (text[end].isalnum() or text[end] in "_."):
                raise _ExpressionError("malformed number", end)
            tokens.append(("num", number.group(), i))
            i = end
            continue
        name = _NAME_RE.match(text, i)
        if name:
            word = name.group()
            tokens.append(("kw" if word in ("and", "or", "not") else "name", word, i))
            i = name.end()
            continue
        for op in _OPERATORS:
            if text.startswith(op, i):
                tokens.append(("op", op, i))
                i += len(op)
                break
        else:
            raise _ExpressionError(f"character {ch!r} is not part of the expression language", i)
    tokens.append(("end", "", len(text)))
    return tokens


class _ExpressionParser:
    """Recursive descent over Lua's precedence, accepting only value-computing forms.

    or < and < comparison < + - < * / % < unary (not, -) < ^
    """

    def __init__(self, tokens: List[Tuple[str, str, int]], custom_tool: bool):
        self.tokens = tokens
        self.index = 0
        self.depth = 0
        self.custom_tool = custom_tool

    def peek(self) -> Tuple[str, str, int]:
        return self.tokens[self.index]

    def take(self) -> Tuple[str, str, int]:
        token = self.tokens[self.index]
        self.index += 1
        return token

    def at(self, kind: str, *values: str) -> bool:
        k, v, _ = self.peek()
        return k == kind and (not values or v in values)

    def expect_op(self, op: str) -> None:
        kind, value, pos = self.take()
        if kind != "op" or value != op:
            raise _ExpressionError(f"expected {op!r}", pos)

    def enter(self, pos: int) -> None:
        self.depth += 1
        if self.depth > MAX_EXPRESSION_DEPTH:
            raise _ExpressionError(f"the expression nests more than {MAX_EXPRESSION_DEPTH} levels deep", pos)

    def parse(self) -> None:
        if self.at("end"):
            raise _ExpressionError("the expression is empty", 0)
        self.disjunction()
        kind, value, pos = self.peek()
        if kind != "end":
            raise _ExpressionError(f"unexpected {value!r}", pos)

    def disjunction(self) -> None:
        self.enter(self.peek()[2])
        self.conjunction()
        while self.at("kw", "or"):
            self.take()
            self.conjunction()
        self.depth -= 1

    def conjunction(self) -> None:
        self.comparison()
        while self.at("kw", "and"):
            self.take()
            self.comparison()

    def comparison(self) -> None:
        self.additive()
        while self.at("op", *_COMPARISONS):
            self.take()
            self.additive()

    def additive(self) -> None:
        self.multiplicative()
        while self.at("op", "+", "-"):
            self.take()
            self.multiplicative()

    def multiplicative(self) -> None:
        self.unary()
        while self.at("op", "*", "/", "%"):
            self.take()
            self.unary()

    def unary(self) -> None:
        # Iterate over prefix operators rather than recursing, so a long
        # 'not not not ...' or '- - - ...' is counted, not stacked.
        count = 0
        while self.at("op", "-") or self.at("kw", "not"):
            pos = self.take()[2]
            count += 1
            if count > MAX_EXPRESSION_DEPTH:
                raise _ExpressionError(f"more than {MAX_EXPRESSION_DEPTH} prefix operators in a row", pos)
        self.power()

    def power(self) -> None:
        self.primary()
        if self.at("op", "^"):
            pos = self.take()[2]
            self.enter(pos)
            self.unary()
            self.depth -= 1

    def primary(self) -> None:
        kind, value, pos = self.take()
        if kind == "num":
            return
        if kind == "op" and value == "(":
            self.disjunction()
            self.expect_op(")")
            return
        if kind == "name":
            if self.at("op", "("):
                self.call(value, pos)
                return
            self.read(value, pos)
            return
        if kind == "end":
            raise _ExpressionError("the expression ends too early", pos)
        if kind == "kw":
            raise _ExpressionError(f"{value!r} needs a value on its left", pos)
        raise _ExpressionError(f"unexpected {value!r}", pos)

    def function_arity(self, name: str) -> Optional[Tuple[int, Optional[int]]]:
        if name in EXPRESSION_FUNCTIONS:
            return EXPRESSION_FUNCTIONS[name]
        if self.custom_tool:
            if name in CUSTOM_TOOL_FUNCTIONS:
                return CUSTOM_TOOL_FUNCTIONS[name]
            if _CUSTOM_PIXEL_FUNCTION_RE.fullmatch(name):
                return (2, 2)
        return None

    def call(self, name: str, pos: int) -> None:
        arity = self.function_arity(name)
        if arity is None:
            raise _ExpressionError(
                f"{name!r} is not an allowed function (allowed: {', '.join(sorted(EXPRESSION_FUNCTIONS))})", pos)
        self.expect_op("(")
        count = 0
        if not self.at("op", ")"):
            while True:
                self.disjunction()
                count += 1
                if self.at("op", ","):
                    self.take()
                    continue
                break
        self.expect_op(")")
        low, high = arity
        if count < low or (high is not None and count > high):
            wanted = f"{low}" if low == high else (f"{low} or more" if high is None else f"{low}-{high}")
            raise _ExpressionError(f"{name}() takes {wanted} argument(s), got {count}", pos)

    @staticmethod
    def check_name(name: str, pos: int, first: bool) -> None:
        if name in _LUA_KEYWORDS:
            raise _ExpressionError(f"{name!r} is not allowed here", pos)
        if name.startswith("__"):
            raise _ExpressionError("names starting with '__' are not allowed", pos)
        if first and name in _LUA_GLOBALS:
            raise _ExpressionError(f"{name!r} is a Lua library or function, not a value", pos)

    def read(self, name: str, pos: int) -> None:
        # A bare name (an input on the same tool) or a chain of plain
        # identifiers (Tool.Input, Tool.Input.X, A.B.C.Color.Red).
        self.check_name(name, pos, first=True)
        while self.at("op", "."):
            dot = self.take()[2]
            kind, value, at = self.take()
            if kind != "name":
                raise _ExpressionError("expected a name after '.'", at if kind != "end" else dot)
            self.check_name(value, at, first=False)
        if self.at("op", "("):
            raise _ExpressionError("calling an input or tool is not allowed", self.peek()[2])


def expression_refusal(text: Any, *, custom_tool: bool = False) -> Optional[Dict[str, Any]]:
    """None when ``text`` only computes a value in the allowed language, else why not.

    The language: numbers; + - * / % ^; parentheses; comparisons
    (== ~= < <= > >=); and / or / not; the functions in EXPRESSION_FUNCTIONS
    (iif(cond, a, b) is the conditional, Point(x, y) builds a point); bare names
    (another input on the same tool, ``time``, ``pi``); and reads of plain
    identifier chains such as ToolName.InputName.X. The first name of a read
    may not be a Lua library or function, and no name may start with '__'.
    With ``custom_tool`` (the Custom Tool maths language) if(c, a, b) and the
    pixel reads getr1b(x, y)... are also allowed. Everything else (strings,
    indexing, other calls, ':' method calls, assignment, comments) is refused
    with a position.
    """
    if not isinstance(text, str):
        return _refusal("an expression must be a string", position=0)
    if len(text) > MAX_EXPRESSION_LENGTH:
        return _refusal(f"expression refused: longer than {MAX_EXPRESSION_LENGTH} characters",
                        position=MAX_EXPRESSION_LENGTH)
    try:
        _ExpressionParser(_tokenize_expression(text), custom_tool).parse()
    except _ExpressionError as exc:
        return _refusal(f"expression refused: {exc.reason}", position=exc.position)
    except RecursionError:
        return _refusal("expression refused: nested too deeply", position=0)
    return None


# --------------------------------------------------------------------------
# Tools, inputs and attributes
# --------------------------------------------------------------------------

def tool_type_refusal(reg_id: Any) -> Optional[Dict[str, Any]]:
    text = str(reg_id or "").strip()
    lowered = text.lower()
    for name, why in DENIED_TOOL_TYPES.items():
        if lowered == name.lower():
            return _refusal(f"{text!r} is refused: it {why}", tool_type=text)
    return None


def code_name_refusal(name: Any) -> Optional[Dict[str, Any]]:
    text = str(name or "")
    if _CODE_NAME_RE.search(text):
        return _refusal(f"{text!r} holds Lua that Fusion runs, so this server will not write it", input_name=text)
    return None


def is_custom_tool(reg_id: Any) -> bool:
    return str(reg_id or "").strip().lower() in EXPRESSION_TOOL_TYPES


def input_write_refusal(reg_id: Any, input_name: Any, value: Any) -> Optional[Dict[str, Any]]:
    """Why writing ``value`` to ``input_name`` on a tool of type ``reg_id`` is refused, if it is."""
    refusal = tool_type_refusal(reg_id) or code_name_refusal(input_name)
    if refusal:
        return refusal
    if is_custom_tool(reg_id) and isinstance(value, str):
        refusal = expression_refusal(value, custom_tool=True)
        if refusal:
            refusal["reason"] = f"{reg_id} evaluates its text inputs: {refusal['reason']}"
            return refusal
    return None


def attrs_refusal(attrs: Any) -> Optional[Dict[str, Any]]:
    if isinstance(attrs, dict):
        for key in attrs:
            refusal = code_name_refusal(key)
            if refusal:
                return refusal
    return None


def tool_reg_id(tool: Any) -> str:
    try:
        return str((tool.GetAttrs() or {}).get("TOOLS_RegID") or "")
    except Exception:
        return ""


# --------------------------------------------------------------------------
# .setting / .comp files
# --------------------------------------------------------------------------

class _SettingsError(Exception):
    def __init__(self, reason: str, offset: int):
        super().__init__(reason)
        self.reason = reason
        self.offset = offset


_SETTINGS_PUNCT = "{}()[]=,;.-"


def _tokenize_settings(text: str) -> List[Tuple[str, str, int]]:
    tokens: List[Tuple[str, str, int]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n\f\v":
            i += 1
            continue
        if text.startswith("--", i):
            if re.match(r"--\[=*\[", text[i:i + 64]):
                raise _SettingsError("long comments are not accepted", i)
            end = text.find("\n", i)
            i = n if end < 0 else end + 1
            continue
        if ch in "\"'":
            j = i + 1
            chars: List[str] = []
            escaped = False
            while j < n and text[j] != ch:
                if text[j] in "\r\n":
                    raise _SettingsError("unterminated string", i)
                if text[j] == "\\":
                    escaped = True
                    if j + 1 >= n:
                        break
                    chars.append(text[j:j + 2])
                    j += 2
                    continue
                chars.append(text[j])
                j += 1
            if j >= n:
                raise _SettingsError("unterminated string", i)
            # A string holding a backslash escape is marked so that an
            # expression check can refuse it rather than guess its decoding.
            tokens.append(("str" if not escaped else "str\\", "".join(chars), i))
            i = j + 1
            continue
        number = _NUMBER_RE.match(text, i)
        if number and (ch.isdigit() or (ch == "." and number.end() > i + 1)):
            end = number.end()
            if end < n and (text[end].isalnum() or text[end] == "_"):
                raise _SettingsError("malformed number", i)
            tokens.append(("num", number.group(), i))
            i = end
            continue
        name = _NAME_RE.match(text, i)
        if name:
            tokens.append(("name", name.group(), i))
            i = name.end()
            continue
        if text.startswith("..", i):
            raise _SettingsError("'..' (concatenation) is not data", i)
        if ch in _SETTINGS_PUNCT:
            tokens.append(("op", ch, i))
            i += 1
            continue
        raise _SettingsError(f"{ch!r} is not part of a plain-data settings file", i)
    tokens.append(("end", "", n))
    return tokens


class _SettingsParser:
    def __init__(self, tokens: List[Tuple[str, str, int]]):
        self.tokens = tokens
        self.index = 0

    def peek(self, ahead: int = 0) -> Tuple[str, str, int]:
        return self.tokens[min(self.index + ahead, len(self.tokens) - 1)]

    def take(self) -> Tuple[str, str, int]:
        token = self.tokens[self.index]
        self.index += 1
        return token

    def is_op(self, op: str, ahead: int = 0) -> bool:
        kind, value, _ = self.peek(ahead)
        return kind == "op" and value == op

    def expect_op(self, op: str) -> None:
        kind, value, pos = self.take()
        if kind != "op" or value != op:
            raise _SettingsError(f"expected {op!r}, found {value or 'end of file'!r}", pos)

    def parse(self) -> None:
        self.value(depth=0, key=None, custom_tool=False, script_key=None)
        kind, value, pos = self.peek()
        if kind != "end":
            raise _SettingsError(f"unexpected {value!r} after the settings table", pos)

    def value(self, depth: int, key: Optional[str], custom_tool: bool, script_key: Optional[str]) -> None:
        if depth > _MAX_SETTINGS_DEPTH:
            raise _SettingsError("nesting is too deep", self.peek()[2])
        kind, value, pos = self.peek()
        if kind == "op" and value == "{":
            self.table(depth + 1, custom_tool, script_key)
            return
        if kind in ("str", "str\\"):
            self.take()
            if script_key is not None and value != "":
                # An empty toggle (Input { }, Value = 0) is harmless; any text
                # here is a script, a connection or an expression feeding one.
                raise _SettingsError(f"{script_key!r} holds text that Fusion runs as Lua", pos)
            if key == "Expression" or (key == "Value" and custom_tool):
                if kind == "str\\":
                    raise _SettingsError("an expression with a backslash escape is not accepted", pos)
                refusal = expression_refusal(value, custom_tool=custom_tool and key == "Value")
                if refusal:
                    raise _SettingsError(
                        f"{refusal['reason']} (inside the string, position {refusal['position']})", pos)
            return
        if kind == "num":
            self.take()
            return
        if kind == "op" and value == "-":
            self.take()
            kind, value, pos = self.take()
            if kind != "num":
                raise _SettingsError("'-' may only precede a number", pos)
            return
        if kind == "name":
            self.constructor_or_literal(depth, custom_tool, script_key)
            return
        raise _SettingsError(f"unexpected {value or 'end of file'!r}", pos)

    def dotted_name(self, name: str, pos: int) -> str:
        allowed = _DOTTED_CONSTRUCTORS.get(name)
        if allowed is None:
            raise _SettingsError(
                f"'{name}.' reaches into a Lua library or object; only Fuse.<name> and ofx.<id> "
                "constructors may be dotted", pos)
        low, high = allowed
        parts = [name]
        while self.is_op("."):
            self.take()
            kind, value, at = self.take()
            if kind != "name" or value in _LUA_KEYWORDS:
                raise _SettingsError(f"expected a name after '{'.'.join(parts)}.'", at)
            parts.append(value)
        count = len(parts) - 1
        if count < low or (high is not None and count > high):
            raise _SettingsError(f"{'.'.join(parts)!r} is not a Fuse.<name> or ofx.<id> constructor", pos)
        if not self.is_op("{"):
            raise _SettingsError(f"{'.'.join(parts)!r} must be followed by a table", pos)
        return ".".join(parts)

    def constructor_or_literal(self, depth: int, custom_tool: bool, script_key: Optional[str]) -> None:
        kind, name, pos = self.take()
        if name in ("true", "false", "nil"):
            return
        if name in _LUA_KEYWORDS:
            raise _SettingsError(f"{name!r} is Lua code, not data", pos)
        if self.is_op("."):
            name = self.dotted_name(name, pos)
        if self.is_op("(") and not self.is_op(")", 1):
            raise _SettingsError(f"calling {name!r} with arguments is code, not data", pos)
        if self.peek()[0] in ("str", "str\\"):
            raise _SettingsError(f"calling {name!r} with a string is code, not data", pos)
        if self.is_op("("):
            self.take()
            self.take()
        if not self.is_op("{"):
            raise _SettingsError(f"bare name {name!r} is not a value in a settings file", pos)
        if name in _LUA_GLOBALS or name.startswith("__"):
            raise _SettingsError(f"{name!r} is a Lua function or library, not a Fusion constructor", pos)
        refusal = tool_type_refusal(name)
        if refusal:
            raise _SettingsError(refusal["reason"], pos)
        self.table(depth + 1, custom_tool or is_custom_tool(name), script_key)

    def table(self, depth: int, custom_tool: bool, script_key: Optional[str]) -> None:
        if depth > _MAX_SETTINGS_DEPTH:
            raise _SettingsError("nesting is too deep", self.peek()[2])
        self.expect_op("{")
        while not self.is_op("}"):
            self.field(depth, custom_tool, script_key)
            if self.is_op(",") or self.is_op(";"):
                self.take()
                continue
            if not self.is_op("}"):
                kind, value, pos = self.peek()
                raise _SettingsError(f"expected ',' or '}}', found {value or 'end of file'!r}", pos)
        self.take()

    def field(self, depth: int, custom_tool: bool, script_key: Optional[str]) -> None:
        kind, value, pos = self.peek()
        key: Optional[str] = None
        if kind == "op" and value == "[":
            self.take()
            kind, value, pos = self.take()
            if kind == "op" and value == "-":
                kind, value, pos = self.take()
            if kind not in ("num", "str"):
                raise _SettingsError("a [key] must be a literal number or string", pos)
            self.expect_op("]")
            self.expect_op("=")
            key = value if kind == "str" else None
        elif kind == "name" and self.is_op("=", 1):
            self.take()
            self.take()
            key = value
        if key is not None and script_key is None and _CODE_NAME_RE.search(key):
            script_key = key
        self.value(depth, key, custom_tool, script_key)


def settings_text_refusal(text: Any) -> Optional[Dict[str, Any]]:
    """None when a .setting / .comp text is plain data with no code, else why not.

    Plain data: Fusion constructors (including Fuse.<name> and ofx.<id>),
    tables, strings, numbers and booleans. Every ``Expression`` must pass
    ``expression_refusal`` (Custom Tool ``Value`` text its Custom Tool form);
    refused tools may not appear; a script key (FrameRenderScript, BTNCS_Execute,
    ...) may hold only empty toggles, never text.
    """
    if not isinstance(text, str):
        return _refusal("settings text must be a string", line=1, column=1)
    if text.startswith("﻿"):
        text = text[1:]
    try:
        _SettingsParser(_tokenize_settings(text)).parse()
    except _SettingsError as exc:
        line = text.count("\n", 0, exc.offset) + 1
        column = exc.offset - (text.rfind("\n", 0, exc.offset) + 1) + 1
        return _refusal(f"settings file refused: {exc.reason}", line=line, column=column)
    except RecursionError:
        return _refusal("settings file refused: nested too deeply", line=1, column=1)
    return None


def settings_file_refusal(path: Any) -> Optional[Dict[str, Any]]:
    """Read ``path`` and check it as settings text. Unreadable files are refused."""
    try:
        with open(str(path), "r", encoding="utf-8-sig") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        return _refusal(f"settings file could not be read as UTF-8 text: {exc}", line=1, column=1)
    refusal = settings_text_refusal(text)
    if refusal:
        refusal["path"] = str(path)
    return refusal


__all__: Iterable[str] = (
    "REFUSAL_CODE", "DENIED_TOOL_TYPES", "EXPRESSION_TOOL_TYPES", "EXPRESSION_FUNCTIONS",
    "CUSTOM_TOOL_FUNCTIONS", "MAX_EXPRESSION_LENGTH", "MAX_EXPRESSION_DEPTH", "describe",
    "expression_refusal", "tool_type_refusal", "code_name_refusal", "is_custom_tool",
    "input_write_refusal", "attrs_refusal", "tool_reg_id", "settings_text_refusal",
    "settings_file_refusal",
)
