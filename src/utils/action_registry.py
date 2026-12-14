"""A tool's actions as one table, instead of the same list written in four places.

A compound tool takes `(action, params)` and has traditionally been one function:
an `if action == "x"` chain, a list of valid names for the unknown-action error,
and a docstring that lists every action with its parameters. Adding an action
means editing all three, and nothing but text-parsing tests holds them together.
The parameter lists in the docstring were held together by nothing at all.

A table makes the action the unit. Each entry names the action, the function
that carries it out, the parameters it needs and may take, and what it returns.
From that one entry come the dispatch, the valid-action list, the description a
client is sent, and the check that a required parameter was given.

    _FOLDERS = ActionTable("project_manager_folders", (
        Action("list", _folders_list, returns="{folders}"),
        Action("create", _folders_create, params=("name",), returns="{success}"),
    ))

    @mcp.tool(description=_FOLDERS.describe("Navigate and manage project folders."))
    @_guard_missing_params
    def project_manager_folders(action, params=None):
        ...
        return _FOLDERS.run(action, p, pm, unknown=_unknown)

Two rules keep the rest of the repository able to see through it:

- **A table is a literal.** The tool name and every action name are plain string
  constants in the `ActionTable(...)` call at module level. The safety guards in
  `tests/` (the write-enforcement ratchet above all) discover a tool's actions by
  reading the source, and they read these calls the same way they read an
  `action == "x"` comparison. A table built in a loop would hide its actions
  from them.
- **A handler takes what it declares.** `tests/test_action_registry.py` reads each
  handler and fails when it uses a parameter its entry does not list, or lists
  one it never uses, so the description cannot drift from the code.

This module knows nothing about Resolve or about MCP. It is a table and the few
things derived from one.
"""

from __future__ import annotations

import ast
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple


class Action(NamedTuple):
    """One action of a tool.

    `handler(params, *context)` carries it out; `context` is whatever the tool
    resolved before dispatching (a project, a gallery) and is the same for every
    action of that tool. `params` are required, `optional` may be omitted, and
    `returns` and `note` are shown to the caller as written.
    """

    name: str
    handler: Callable[..., Any]
    params: Tuple[str, ...] = ()
    optional: Tuple[str, ...] = ()
    returns: str = ""
    note: str = ""

    def signature(self) -> str:
        arguments = list(self.params) + [f"{name}?" for name in self.optional]
        text = f"{self.name}({', '.join(arguments)})"
        if self.returns:
            text += f" -> {self.returns}"
        if self.note:
            text += f"  — {self.note}"
        return text


class ActionTable:
    """Every action of one tool, in the order they are listed to a caller."""

    def __init__(self, tool: str, actions: Iterable[Action]):
        self.tool = tool
        self._actions: Tuple[Action, ...] = tuple(actions)
        self._by_name: Dict[str, Action] = {}
        for action in self._actions:
            if action.name in self._by_name:
                raise ValueError(f"{tool}: action {action.name!r} is listed twice")
            overlap = set(action.params) & set(action.optional)
            if overlap:
                raise ValueError(
                    f"{tool}.{action.name}: {sorted(overlap)} cannot be both required and optional")
            self._by_name[action.name] = action
        if not self._actions:
            raise ValueError(f"{tool}: an action table needs at least one action")

    @property
    def names(self) -> List[str]:
        return [action.name for action in self._actions]

    def __iter__(self):
        return iter(self._actions)

    def __len__(self) -> int:
        return len(self._actions)

    def __contains__(self, name: object) -> bool:
        return name in self._by_name

    def get(self, name: str) -> Optional[Action]:
        return self._by_name.get(name)

    def describe(self, summary: str, footer: str = "") -> str:
        """The tool description a client is sent: summary, the actions, an optional footer."""
        lines = [summary.strip(), "", "Actions:"]
        lines.extend(f"  {action.signature()}" for action in self._actions)
        if footer.strip():
            lines.extend(["", footer.strip()])
        return "\n".join(lines)

    def run(self, name: str, params: Dict[str, Any], *context: Any,
            unknown: Callable[[str, List[str]], Any]) -> Any:
        """Carry out `name`, or answer with `unknown(name, valid names)`.

        A required parameter that was not given fails here, before the handler
        runs, so no handler does part of its work and then finds a later
        argument absent. It fails by reading `params[name]`, not by raising an
        error of this module's own: the server hands tools a dict that raises
        its missing-parameter error on exactly that read, and the call wrapper
        turns that one error type into its reply. Reading the key the same way
        a handler would keeps a table-driven tool's reply identical.

        This fixes an order: a missing required parameter is reported before
        anything the handler would have checked. The if-chain tools report
        whichever their code happens to reach first.
        """
        action = self._by_name.get(name) if isinstance(name, str) else None
        if action is None:
            return unknown(name, self.names)
        for required in action.params:
            params[required]
        return action.handler(params, *context)


def tables_in_source(tree: ast.Module) -> Dict[str, Dict[str, Any]]:
    """Every action table written in a module, read from its syntax tree.

    {tool: {"variable": name of the table, "actions": [names in order],
            "handlers": {action: handler function name}, "line": line number}}

    This is how code that must not import the server (the safety guards, the
    measurement script) learns what a table-driven tool dispatches. It accepts
    only the literal form the module docstring requires, and raises on a table
    it cannot read in full: a table whose actions cannot be seen statically is
    exactly the case the guards exist to refuse, so it must not be skipped.
    """
    found: Dict[str, Dict[str, Any]] = {}
    plain = {id(node.value) for node in tree.body if isinstance(node, ast.Assign)}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and id(node) not in plain
                and "ActionTable" in (getattr(node.func, "id", None), getattr(node.func, "attr", None))):
            raise ValueError(f"line {node.lineno}: an ActionTable must be a plain module-level "
                             "`NAME = ActionTable(...)`, or the guards cannot see its actions")
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)):
            continue
        call = node.value
        where = f"line {node.lineno}"
        if isinstance(call.func, ast.Attribute) and call.func.attr == "ActionTable":
            raise ValueError(f"{where}: call ActionTable by its own name, not through a module")
        if not (isinstance(call.func, ast.Name) and call.func.id == "ActionTable"):
            continue
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            raise ValueError(f"{where}: an ActionTable must be assigned to one module-level name")
        if len(call.args) != 2 or call.keywords:
            raise ValueError(f"{where}: ActionTable takes the tool name and a tuple of Action(...), positionally")
        tool, entries = call.args
        if not (isinstance(tool, ast.Constant) and isinstance(tool.value, str)):
            raise ValueError(f"{where}: the tool name of an ActionTable must be a string literal")
        if not isinstance(entries, (ast.Tuple, ast.List)):
            raise ValueError(f"{where}: the actions of an ActionTable must be a literal tuple of Action(...)")
        names: List[str] = []
        handlers: Dict[str, str] = {}
        for entry in entries.elts:
            ok = (isinstance(entry, ast.Call) and isinstance(entry.func, ast.Name) and entry.func.id == "Action"
                  and len(entry.args) >= 2
                  and isinstance(entry.args[0], ast.Constant) and isinstance(entry.args[0].value, str)
                  and isinstance(entry.args[1], ast.Name))
            if not ok:
                raise ValueError(
                    f"{where}: every entry of the {tool.value!r} table must be "
                    "Action(\"name\", handler_function, ...) with a literal name")
            names.append(entry.args[0].value)
            handlers[entry.args[0].value] = entry.args[1].id
        if tool.value in found:
            raise ValueError(f"{where}: a second ActionTable for {tool.value!r}")
        found[tool.value] = {"variable": node.targets[0].id, "actions": names,
                             "handlers": handlers, "line": node.lineno}
    return found


def _list_constants(tree: ast.Module) -> Dict[str, List[str]]:
    """Module-level `NAME = ["a", "b", *OTHER]` lists of strings, resolved in file order."""
    constants: Dict[str, List[str]] = {}
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and isinstance(node.value, (ast.List, ast.Tuple))):
            continue
        values: List[str] = []
        for element in node.value.elts:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                values.append(element.value)
            elif (isinstance(element, ast.Starred) and isinstance(element.value, ast.Name)
                  and element.value.id in constants):
                values.extend(constants[element.value.id])
            else:
                break
        else:
            constants[node.targets[0].id] = values
    return constants


def tool_bodies_in_source(tree: ast.Module) -> Dict[str, List[ast.AST]]:
    """{tool: the function nodes that make up its body}, for every `@mcp.tool` function.

    Usually just the decorated function. An async tool that runs its work in a
    worker thread (media_analysis) is a thin wrapper around a module-level
    ``_<tool>_sync`` function, so that function's body is the tool's too: code that
    reads a tool's dispatch from source must read both.
    """
    functions = {node.name: node for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    bodies: Dict[str, List[ast.AST]] = {}
    for name, node in functions.items():
        if not any(ast.unparse(decorator).startswith("mcp.tool") for decorator in node.decorator_list):
            continue
        bodies[name] = [node] + ([functions[f"_{name}_sync"]] if f"_{name}_sync" in functions else [])
    return bodies


def advertised_actions_in_source(tree: ast.Module) -> Dict[str, List[str]]:
    """{tool: the actions it names as valid}, for every `@mcp.tool` function in a module.

    For a table-driven tool that is its table. For any other it is the list the
    tool passes to `_unknown(action, [...])`, which is the list a caller is shown
    when it asks for an action that does not exist, and which
    `tests/test_action_list_drift.py` already holds equal to the tool's dispatch.
    A tool with no such list, or one that cannot be read as literals, is left
    out: nothing is advertised for it, which is safer than advertising a guess.
    """
    tables = tables_in_source(tree)
    constants = _list_constants(tree)
    found: Dict[str, List[str]] = {}
    for name, nodes in tool_bodies_in_source(tree).items():
        if name in tables:
            found[name] = list(tables[name]["actions"])
            continue
        calls = [call for body in nodes for call in ast.walk(body)]
        for call in calls:
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == "_unknown" and len(call.args) >= 2):
                continue
            listed = call.args[1]
            names: Optional[List[str]] = None
            if isinstance(listed, ast.Name):
                names = constants.get(listed.id)
            elif isinstance(listed, ast.List):
                names = []
                for element in listed.elts:
                    if isinstance(element, ast.Constant) and isinstance(element.value, str):
                        names.append(element.value)
                    elif (isinstance(element, ast.Starred) and isinstance(element.value, ast.Name)
                          and element.value.id in constants):
                        names.extend(constants[element.value.id])
                    else:
                        names = None
                        break
            if names:
                # Keep the order written, drop repeats.
                found[name] = list(dict.fromkeys(names))
            break
    return found
