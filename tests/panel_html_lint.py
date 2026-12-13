"""Finds values that reach the control panel's HTML without being escaped.

The page is one script that builds markup from template literals. This reads that
script and follows every value that ends up in markup: each `${...}` in a template
that contains a tag, and each value given to innerHTML, insertAdjacentHTML or
setHtml. A value is fine when it is a literal, goes through an escaping function,
or is itself built only from such values (a local variable, a list joined
together, the result of a function in the page, or a parameter whose every caller
passes one). Anything it cannot prove is reported, so new markup fails by default.
"""
from __future__ import annotations

import re
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

# These return text with no markup characters, or a number.
ESCAPERS = {"escapeHtml", "escapeAttribute", "encodeURIComponent", "cssToken", "Number", "parseInt",
            "parseFloat", "Boolean"}
KEYWORDS = {"return", "typeof", "case", "in", "of", "do", "else", "void", "delete", "throw", "new", "await", "yield"}
PUNCTUATION = ("...", "===", "!==", "**=", "&&=", "||=", "??=", "=>", "==", "!=", "<=", ">=", "&&", "||", "??",
               "?.", "+=", "-=", "*=", "/=", "++", "--")
OPEN, CLOSE = set("([{"), set(")]}")
SAME_ITEMS = {"filter", "slice", "sort", "reverse", "concat", "flat"}
TAG = re.compile(r"<([a-z/!]|[A-Z]{2}|$)", re.M)    # "<N>" in a prompt is not a tag
WORD = re.compile(r"[\w$]+")


class Token(NamedTuple):
    kind: str            # word, number, string, template, regex, punct
    text: str
    pos: int
    parts: tuple = ()    # template: (chunks, expressions)


class Problem(NamedTuple):
    line: int
    text: str
    pos: int
    end: int


def _tokens(src: str, i: int = 0, until: Optional[str] = None) -> Tuple[List[Token], int]:
    out: List[Token] = []
    depth = 0
    while i < len(src):
        c = src[i]
        if c.isspace():
            i += 1
            continue
        if src.startswith("//", i):
            i = src.find("\n", i)
            if i < 0:
                break
            continue
        if src.startswith("/*", i):
            i = src.index("*/", i) + 2
            continue
        if c in "\"'":
            j = i + 1
            while src[j] != c:
                j += 2 if src[j] == "\\" else 1
            out.append(Token("string", src[i:j + 1], i))
            i = j + 1
            continue
        if c == "`":
            token, i = _template(src, i)
            out.append(token)
            continue
        prev = out[-1] if out else None
        if c == "/" and (prev is None or (prev.kind == "punct" and prev.text not in (")", "]", "}"))
                         or (prev.kind == "word" and prev.text in KEYWORDS)):
            j, in_class = i + 1, False
            while src[j] != "/" or in_class:
                if src[j] == "\\":
                    j += 1
                elif src[j] == "[":
                    in_class = True
                elif src[j] == "]":
                    in_class = False
                j += 1
            j += 1
            while src[j].isalpha():
                j += 1
            out.append(Token("regex", src[i:j], i))
            i = j
            continue
        word = WORD.match(src, i)
        if word:
            end = word.end()
            if c.isdigit() and re.match(r"\.\d+", src[end:end + 8]):
                end += re.match(r"\.\d+", src[end:]).end()
            out.append(Token("number" if c.isdigit() else "word", src[i:end], i))
            i = end
            continue
        text = next((p for p in PUNCTUATION if src.startswith(p, i)), c)
        if text == "?." and src[i + 2].isdigit():
            text = "?"
        if text in CLOSE:
            if depth == 0 and text == until:
                return out, i
            depth -= 1
        elif text in OPEN:
            depth += 1
        out.append(Token("punct", text, i))
        i += len(text)
    return out, i


def _template(src: str, start: int) -> Tuple[Token, int]:
    chunks, exprs = [], []
    i = mark = start + 1
    while src[i] != "`":
        if src[i] == "\\":
            i += 2
        elif src.startswith("${", i):
            chunks.append(src[mark:i])
            tokens, end = _tokens(src, i + 2, "}")
            exprs.append((tokens, i + 2, end))
            i = mark = end + 1
        else:
            i += 1
    chunks.append(src[mark:i])
    return Token("template", src[start:i + 1], start, (tuple(chunks), tuple(exprs))), i + 1


def _split(tokens: List[Token], *texts: str) -> List[List[Token]]:
    """Split at these operators, outside any brackets."""
    parts: List[List[Token]] = [[]]
    depth = 0
    for t in tokens:
        if t.kind == "punct":
            if depth == 0 and t.text in texts:
                parts.append([])
                continue
            depth += (t.text in OPEN) - (t.text in CLOSE)
        parts[-1].append(t)
    return parts


def _close(tokens: List[Token], i: int) -> int:
    """Index of the bracket that closes the one at `i`."""
    depth = 0
    for j in range(i, len(tokens)):
        if tokens[j].kind == "punct":
            depth += (tokens[j].text in OPEN) - (tokens[j].text in CLOSE)
            if depth == 0:
                return j
    raise ValueError("unbalanced brackets")


def _is(token: Optional[Token], text: str) -> bool:
    return token is not None and token.kind in ("punct", "word") and token.text == text


class _Scope(NamedTuple):
    name: Optional[str]          # set for `function name(...)`
    params: Tuple[str, ...]
    tokens: List[Token]


class Linter:
    def __init__(self, script: str) -> None:
        self.src = script
        self.all, _ = _tokens(script)
        self.scopes = self._top_level()
        self.functions: Dict[str, _Scope] = {}
        self.duplicates: Set[str] = set()
        for s in self.scopes:
            if s.name:
                if s.name in self.functions:
                    self.duplicates.add(s.name)
                self.functions[s.name] = s
        self.busy: Set[tuple] = set()
        self.memo: Dict[tuple, bool] = {}

    # ── structure ────────────────────────────────────────────────────────
    def _top_level(self) -> List[_Scope]:
        scopes, i, n = [], 0, len(self.all)
        while i < n:
            start = i
            j = i + 1 if _is(self.all[i], "async") else i
            if j < n and _is(self.all[j], "function") and self.all[j + 1].kind == "word":
                shut = _close(self.all, j + 2)
                params = tuple(p[0].text if len(p) == 1 or _is(p[1], "=") else ""
                               for p in _split(self.all[j + 3:shut], ",") if p)
                i = _close(self.all, shut + 1) + 1
                scopes.append(_Scope(self.all[j + 1].text, params, self.all[start:i]))
                continue
            while i < n and not _is(self.all[i], ";"):
                i = _close(self.all, i) if self.all[i].kind == "punct" and self.all[i].text in OPEN else i
                i += 1
            i += 1
            scopes.append(_Scope(None, (), self.all[start:i]))
        return scopes

    def _walk(self, tokens):
        """Every token list: this one and the ones inside templates."""
        yield tokens
        for t in tokens:
            if t.kind == "template":
                for inner, _, _ in t.parts[1]:
                    yield from self._walk(inner)

    # ── findings ─────────────────────────────────────────────────────────
    def problems(self) -> List[Problem]:
        found: Dict[int, Problem] = {}

        def report(pos: int, end: int, why: str = "") -> None:
            text = " ".join(self.src[pos:end].split())
            found.setdefault(pos, Problem(self.src.count("\n", 0, pos) + 1, why + text, pos, end))

        for scope in self.scopes:
            for tokens in self._walk(scope.tokens):
                for i, t in enumerate(tokens):
                    if t.kind == "template":
                        chunks, exprs = t.parts
                        if not TAG.search("".join(chunks)):
                            continue
                        so_far = ""
                        for before, (expr, pos, end) in zip(chunks, exprs):
                            so_far += before
                            in_tag = so_far.rfind("<") > so_far.rfind(">")
                            if in_tag and before.endswith("="):
                                report(pos, end, "unquoted attribute: ")
                            elif not self.safe(expr, scope):
                                report(pos, end)
                    elif t.kind == "word" and t.text in ("outerHTML", "srcdoc", "write", "eval") \
                            and (_is(tokens[i - 1], ".") or t.text == "eval"):
                        report(t.pos, t.pos + len(t.text), "not allowed: ")
                    else:
                        value = self._sink_value(tokens, i, scope)
                        if value and not self.safe(value, scope):
                            report(value[0].pos, value[-1].pos + len(value[-1].text), "written as HTML: ")
        # Markup around a bad value is bad too; only the innermost place helps.
        rows = sorted(found.values(), key=lambda p: p.pos)
        return [p for p in rows if not any(q is not p and p.pos <= q.pos and q.end <= p.end for q in rows)]

    def _sink_value(self, tokens: List[Token], i: int, scope: _Scope) -> Optional[List[Token]]:
        t, after = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else None
        if t.kind != "word":
            return None
        if t.text in ("innerHTML",) and after and after.text in ("=", "+="):
            return self._statement(tokens, i + 2)
        if t.text in ("setHtml", "insertAdjacentHTML") and _is(after, "(") and not _is(tokens[i - 1], "function"):
            args = _split(tokens[i + 2:_close(tokens, i + 1)], ",")
            return args[1]
        return None

    @staticmethod
    def _statement(tokens: List[Token], i: int) -> List[Token]:
        out, j = [], i
        while j < len(tokens) and not (tokens[j].kind == "punct" and tokens[j].text in (";", ",", ")", "]", "}")):
            if tokens[j].kind == "punct" and tokens[j].text in OPEN:
                shut = _close(tokens, j)
                out.extend(tokens[j:shut + 1])
                j = shut + 1
                continue
            out.append(tokens[j])
            j += 1
        return out

    # ── is this expression free of unescaped values? ─────────────────────
    def safe(self, e: List[Token], scope: _Scope, items: bool = False) -> bool:
        """`items`: the expression is a list, and every entry must be fine."""
        if not e:
            return False
        if _is(e[0], "(") and _close(e, 0) == len(e) - 1:
            return self.safe(e[1:-1], scope, items)
        if _is(e[0], "await"):
            return self.safe(e[1:], scope, items)
        question = _split(e, "?")
        if len(question) > 1:
            rest = e[len(question[0]) + 1:]
            depth = level = 0
            for i, t in enumerate(rest):
                if t.kind != "punct":
                    continue
                if level == 0 and t.text == "?":
                    depth += 1
                elif level == 0 and t.text == ":":
                    if depth == 0:
                        return self.safe(rest[:i], scope, items) and self.safe(rest[i + 1:], scope, items)
                    depth -= 1
                level += (t.text in OPEN) - (t.text in CLOSE)
            return False
        parts = _split(e, "||", "??")
        if len(parts) > 1:
            return all(self.safe(p, scope, items) for p in parts)
        parts = _split(e, "&&")
        if len(parts) > 1:
            return self.safe(parts[-1], scope, items)
        if len(_split(e, "===", "!==", "==", "!=", "<", ">", "<=", ">=")) > 1:
            return True
        parts = _split(e, "+")
        if len(parts) > 1:
            return all(self.safe(p, scope) for p in parts)
        if len(_split(e, "-", "*", "/", "%")) > 1 or _is(e[0], "!"):
            return True
        return self._value(e, scope, items)

    def _value(self, e: List[Token], scope: _Scope, items: bool) -> bool:
        head = e[0]
        if len(e) == 1:
            if head.kind in ("string", "number"):
                return True
            if head.kind == "template":
                return all(self.safe(x, scope) for x, _, _ in head.parts[1])
            if head.text in ("true", "false", "null", "undefined"):
                return True
            return head.kind == "word" and self._name(head.text, scope, items)
        if _is(head, "[") and _close(e, 0) == len(e) - 1:
            return all(self.safe(p[1:] if _is(p[0], "...") else p, scope, _is(p[0], "..."))
                       for p in _split(e[1:-1], ",") if p)
        if _is(e[-1], ")"):
            start = next(i for i in range(len(e)) if _is(e[i], "(") and _close(e, i) == len(e) - 1)
            args = [a for a in _split(e[start + 1:-1], ",") if a]
            callee = e[:start]
            if len(callee) == 1:
                return self._function(callee[0].text, scope, items)
            if len(callee) == 3 and _is(callee[0], "Math"):
                return True
            if len(callee) < 2 or callee[-1].kind != "word":
                return False
            base, method = callee[:-2], callee[-1].text
            if method == "toFixed":
                return True
            if method == "replace" and len(args) == 2 and len(args[1]) == 1 and args[1][0].kind == "string":
                return self.safe(base, scope)    # fixed markup put around text already escaped
            if method == "repeat":
                return self.safe(base, scope)
            if method == "join":
                return (not args or self.safe(args[0], scope)) and self.safe(base, scope, True)
            if items and method in ("map", "flatMap"):
                return self._callback(args[0], scope)
            if items and method in SAME_ITEMS:
                return self.safe(base, scope, True) and (method != "concat" or all(
                    self.safe(a, scope, True) for a in args))
            return False
        # CONSTANT.key / CONSTANT[key], where every value in the constant is fine.
        if head.kind == "word" and e[1].text in (".", "[", "?."):
            table = self._constant_table(head.text)
            return table is not None and all(self.safe(v, scope) for v in table)
        return False

    def _function(self, name: str, scope: _Scope, items: bool) -> bool:
        if name in ESCAPERS:
            return True
        for tokens in self._walk(scope.tokens):
            for i in range(len(tokens) - 2):
                if _is(tokens[i], "const") and tokens[i + 1].text == name and _is(tokens[i + 2], "="):
                    value = self._statement(tokens, i + 3)
                    return not items and len(_split(value, "=>")) > 1 and self._once(
                        ("local", id(scope), name), lambda: self._callback(value, scope))
        return self._returns(name, items)

    def _callback(self, arg: List[Token], scope: _Scope) -> bool:
        if len(arg) == 1:
            return self._function(arg[0].text, scope, False)
        arrow = _split(arg, "=>")
        if len(arrow) < 2:
            return False
        body = arg[len(arrow[0]) + 1:]
        return self._all_returns(body[1:-1], scope) if _is(body[0], "{") else self.safe(body, scope)

    def _all_returns(self, body: List[Token], scope: _Scope) -> bool:
        seen = False
        i = 0
        while i < len(body):
            if _is(body[i], "=>") and _is(body[i + 1], "{"):
                i = _close(body, i + 1)    # another function's returns
            elif _is(body[i], "return"):
                value = self._statement(body, i + 1)
                if value:
                    seen = True
                    if not self.safe(value, scope):
                        return False
            i += 1
        return seen

    def _once(self, key: tuple, check) -> bool:
        if key in self.memo:
            return self.memo[key]
        if key in self.busy:
            return True      # decided by the other branches of the loop
        self.busy.add(key)
        try:
            result = check()
        finally:
            self.busy.discard(key)
        if not self.busy:
            self.memo[key] = result
        return result

    def _returns(self, name: str, items: bool) -> bool:
        fn = self.functions.get(name)
        if fn is None or name in self.duplicates or items:
            return False
        body_start = next(i for i, t in enumerate(fn.tokens) if _is(t, "("))
        body = fn.tokens[_close(fn.tokens, body_start) + 2:-1]
        return self._once(("returns", name), lambda: self._all_returns(body, fn))

    def _constant_table(self, name: str) -> Optional[List[List[Token]]]:
        for s in self.scopes:
            t = s.tokens
            if len(t) > 4 and _is(t[0], "const") and t[1].text == name and _is(t[3], "{"):
                pairs = _split(t[4:_close(t, 3)], ",")
                return [p[2:] for p in pairs if len(p) > 2 and _is(p[1], ":")]
        return None

    def _name(self, name: str, scope: _Scope, items: bool) -> bool:
        return self._once((id(scope), name, items), lambda: self._check_name(name, scope, items))

    def _check_name(self, name: str, scope: _Scope, items: bool) -> bool:
        values: List[List[Token]] = []
        known = False
        for tokens in self._walk(scope.tokens):
            for i, t in enumerate(tokens):
                if t.kind != "word" or t.text != name:
                    continue
                before, after = tokens[i - 1] if i else None, tokens[i + 1] if i + 1 < len(tokens) else None
                if _is(before, ".") or _is(before, "?."):
                    continue
                if after and after.text in ("=", "+=") and after.kind == "punct":
                    if _is(before, "(") or _is(before, ","):
                        continue    # a parameter's default; handled below
                    known = True
                    values.append(self._statement(tokens, i + 2))
                elif _is(before, "let") and _is(after, ";"):
                    known = True
                elif _is(after, "=>") or self._is_arrow_param(tokens, i):
                    if not (self._is_index_param(tokens, i) or self._walks_literals(tokens, i)):
                        return False
                    known = True
                elif before and before.text in ("const", "let") and after and after.text in ("of", "in"):
                    return False
                elif items and _is(after, ".") and tokens[i + 2].text in ("push", "unshift"):
                    for arg in _split(tokens[i + 4:_close(tokens, i + 3)], ","):
                        spread = _is(arg[0], "...")
                        if not self.safe(arg[1:] if spread else arg, scope, spread):
                            return False
        if self._destructured(name, scope):
            return False
        if name in scope.params:
            if scope.name is None or not self._callers_pass_safe(scope, scope.params.index(name)):
                return False
            known = True
        if known:
            return all(self.safe(v, scope, items) for v in values)
        for s in self.scopes:     # a top-level constant
            t = s.tokens
            if s is not scope and len(t) > 3 and _is(t[0], "const") and t[1].text == name and _is(t[2], "="):
                return self.safe(t[3:-1] if _is(t[-1], ";") else t[3:], s, items)
        return False

    @staticmethod
    def _param_list(tokens: List[Token], i: int) -> Optional[int]:
        """Index of the `(` when the token at `i` sits in `( ... ) =>`."""
        depth = 0
        for j in range(i - 1, -1, -1):
            if tokens[j].kind != "punct":
                continue
            depth += (tokens[j].text in CLOSE) - (tokens[j].text in OPEN)
            if depth < 0:
                if tokens[j].text != "(":
                    depth = 0
                    continue
                shut = _close(tokens, j)
                return j if shut + 1 < len(tokens) and _is(tokens[shut + 1], "=>") else None
        return None

    def _is_arrow_param(self, tokens: List[Token], i: int) -> bool:
        start = self._param_list(tokens, i)
        return start is not None

    def _is_index_param(self, tokens: List[Token], i: int) -> bool:
        """The second parameter of a list callback is a number."""
        start = self._param_list(tokens, i)
        return (start is not None and start >= 2 and _is(tokens[start - 1], "(")
                and tokens[start - 2].text in ("map", "forEach", "flatMap")
                and _is(tokens[i - 1], ",") and _is(tokens[i + 1], ")")
                and len(_split(tokens[start + 1:i], ",")) == 2)

    @staticmethod
    def _walks_literals(tokens: List[Token], i: int) -> bool:
        """`[1, 2, 3].map(n => ...)`: the parameter is one of the literals."""
        if i < 5 or [t.text for t in tokens[i - 4:i]] != ["]", ".", "map", "("]:
            return False
        j = i - 5
        while j >= 0 and (tokens[j].kind in ("number", "string") or tokens[j].text == ","):
            j -= 1
        return _is(tokens[j], "[")

    def _destructured(self, name: str, scope: _Scope) -> bool:
        t = scope.tokens
        for i in range(len(t) - 1):
            if t[i].text in ("const", "let") and t[i + 1].kind == "punct" and t[i + 1].text in ("{", "["):
                if any(x.text == name for x in t[i + 1:_close(t, i + 1)]):
                    return True
        return False

    def _callers_pass_safe(self, fn: _Scope, index: int) -> bool:
        if fn.name in self.duplicates:
            return False
        called = False
        for scope in self.scopes:
            for tokens in self._walk(scope.tokens):
                for i, t in enumerate(tokens):
                    if t.kind != "word" or t.text != fn.name or _is(tokens[i - 1] if i else None, "function"):
                        continue
                    if i + 1 >= len(tokens) or not _is(tokens[i + 1], "("):
                        return False        # passed around; callers unknown
                    called = True
                    args = _split(tokens[i + 2:_close(tokens, i + 1)], ",")
                    if index < len(args) and args[index] and not self.safe(args[index], scope):
                        return False
        return called


def page_script(html: str) -> Tuple[str, int]:
    """The page's script and the line of the page it starts on."""
    start = html.index("<script>") + len("<script>")
    return html[start:html.index("</script>", start)], html.count("\n", 0, start)


def lint(script: str) -> List[Problem]:
    return Linter(script).problems()
