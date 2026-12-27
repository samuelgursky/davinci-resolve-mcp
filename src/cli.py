"""Agent-friendly CLI alternative to the DaVinci Resolve MCP server.

Exposes all compound tools and actions from ``src.server`` directly over the
command line with predictable JSON output, strict stdout/stderr separation,
semantic exit codes, ``--dry-run`` safety validation, ``--describe`` schema
introspection, and ``openapi`` specification export.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import functools
import hashlib
import inspect
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils import confirm_tokens, private_state, resolve_gate

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_CONNECTED = 3
EXIT_NOT_FOUND = 4
EXIT_BLOCKED = 5
EXIT_UNKNOWN = 6
EXIT_TIMEOUT = 124


# For the commands that read live objects themselves instead of calling a tool.
# Waiting too long raises ResolveGateBusy, which main() answers.
_RESOLVE_GATE = resolve_gate.GateLock("davinci-resolve-cli")


class UsageError(ValueError):
    """The command line or batch input is wrong. Nothing was run."""


_ACTION_LINE_RE = re.compile(
    r"^\s{2,}([a-z0-9_]+)\(([^)]*)\)(?:\s*->\s*([^—\n]+?))?(?:\s+—\s+(.*))?$"
)

# Ergonomic shortcuts mapping friendly verbs to (tool, action) pairs.
ALIASES: Dict[str, Tuple[str, str, str]] = {
    "status": ("resolve_control", "runtime_mode", "Show Resolve runtime and connection status."),
    "reframe": ("timeline_item_color", "smart_reframe", "Apply Smart Reframe to a timeline item."),
    "timeline-new": ("media_pool", "create_timeline", "Create a new empty timeline."),
    "render-start": ("render", "start", "Start render jobs: name job_ids, or all=true for the whole queue."),
    "analyze": ("media_analysis", "analyze_file", "Run source-safe media analysis on a file."),
}


@dataclass(frozen=True)
class ActionSpec:
    """Structured specification of a single compound tool action."""

    name: str
    required: Tuple[str, ...] = ()
    optional: Tuple[str, ...] = ()
    returns: str = ""
    note: str = ""

    def to_dict(self, tool_name: str) -> Dict[str, Any]:
        """Return machine-readable schema and example usage for this action."""
        properties: Dict[str, Any] = {}
        schema_required: List[str] = []
        example_parts: List[str] = []
        for param in self.required:
            alts = _expand_alternatives(param)
            if len(alts) == 1:
                schema_required.append(alts[0])
            for alt in alts:
                properties[alt] = {"type": "string", "required": len(alts) == 1}
            first_alt = alts[0]
            example_parts.append(f"--{first_alt.replace('_', '-')} <{first_alt}>")
        for param in self.optional:
            for alt in _expand_alternatives(param):
                properties.setdefault(alt, {"type": "string", "required": False})
        cmd = f"davinci-resolve-cli {tool_name} {self.name}"
        if example_parts:
            cmd += " " + " ".join(example_parts)
        return {
            "tool": tool_name,
            "action": self.name,
            "required_params": list(self.required),
            "optional_params": list(self.optional),
            "returns": self.returns or None,
            "description": self.note or None,
            "input_schema": {
                "type": "object",
                "properties": properties,
                "required": schema_required,
                "additionalProperties": True,
            },
            "example": cmd,
        }


@dataclass
class ToolSpec:
    """Metadata and callable binding for a compound tool."""

    name: str
    summary: str
    actions: Dict[str, ActionSpec] = field(default_factory=dict)
    conventions: Tuple[str, ...] = ()
    fn: Any = None
    is_async: bool = False


_CONVENTION_HINTS = ("0-based", "1-based", "track_index", "item_index", "confirm_token", "never modify")


def _extract_conventions(description: str) -> Tuple[str, ...]:
    """Extract key indexing/safety convention lines from a tool description."""
    found: List[str] = []
    for line in (description or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("Actions:", "<")):
            continue
        low = stripped.lower()
        if any(hint in low for hint in _CONVENTION_HINTS):
            found.append(stripped)
        if len(found) >= 3:
            break
    return tuple(found)


def _load_server():
    """Import ``src.server`` while keeping stdout completely clean."""
    with contextlib.redirect_stdout(sys.stderr):
        import src.server as server_module
        from src.utils.tool_action_index import TOOL_ACTIONS

    server_module._destructive_hook.require_safety_providers()
    return server_module, TOOL_ACTIONS


def _split_params(raw: str) -> List[str]:
    """Split a signature on its commas, leaving ``source={scope, ...}`` in one piece."""
    parts, depth = [""], 0
    for char in raw:
        depth += (char in "{[") - (char in "}]")
        if char == "," and depth <= 0:
            parts.append("")
        else:
            parts[-1] += char
    return parts


def _parse_action_params(raw_params: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Split an action signature's parameter list into required and optional names."""
    required: List[str] = []
    optional: List[str] = []
    for part in _split_params(raw_params):
        declared, _, default = re.sub(r"\s*\|\s*", "|", part.strip()).partition("=")
        for token in declared.split():
            # `dry_run?/dryRun?` is one parameter under two spellings.
            names = [n.strip("?") for n in re.split(r"[|/]", token)]
            name = "|".join(n for n in names if n.isidentifier())
            if not name:
                continue
            # `key={...}` describes the shape of a required object; any other `=` is a default.
            is_optional = "?" in token or (default and not default.lstrip().startswith("{"))
            (optional if is_optional else required).append(name)
    return tuple(required), tuple(optional)


def _expand_alternatives(token: str) -> List[str]:
    """Expand 'a|b' or 'a | b' parameter tokens into individual names."""
    return [part.strip().rstrip("?") for part in token.split("|") if part.strip()]


def _missing_required(required: Tuple[str, ...], params: Dict[str, Any]) -> List[str]:
    """Return required parameter specs not satisfied by params."""
    missing: List[str] = []
    for req in required:
        alts = _expand_alternatives(req)
        if not any(alt in params for alt in alts):
            missing.append(req)
    return missing


def _parse_actions_from_description(description: str, known_actions: List[str]) -> Dict[str, ActionSpec]:
    """Extract ActionSpec entries from a tool's docstring/description."""
    parsed: Dict[str, ActionSpec] = {}
    for line in (description or "").splitlines():
        match = _ACTION_LINE_RE.match(line)
        if not match:
            continue
        name, raw_params, returns, note = match.groups()
        if known_actions and name not in known_actions:
            continue
        req, opt = _parse_action_params(raw_params)
        parsed[name] = ActionSpec(
            name=name,
            required=req,
            optional=opt,
            returns=(returns or "").strip(),
            note=(note or "").strip(),
        )
    for action_name in known_actions:
        parsed.setdefault(action_name, ActionSpec(name=action_name))
    return parsed


def build_registry() -> Dict[str, ToolSpec]:
    """Build the complete tool and action registry from ``src.server``."""
    server_module, tool_actions = _load_server()
    tool_map = server_module.mcp._tool_manager._tools
    registry: Dict[str, ToolSpec] = {}
    for name in sorted(tool_map):
        tool_obj = tool_map[name]
        desc = tool_obj.description or ""
        first_line = next((ln.strip() for ln in desc.splitlines() if ln.strip()), "")
        known = list(tool_actions.get(name, []))
        actions = _parse_actions_from_description(desc, known)
        registry[name] = ToolSpec(
            name=name,
            summary=first_line,
            actions=actions,
            conventions=_extract_conventions(desc),
            fn=tool_obj.fn,
            is_async=inspect.iscoroutinefunction(tool_obj.fn),
        )
    return registry


def build_openapi_spec(registry: Dict[str, ToolSpec]) -> Dict[str, Any]:
    """Generate an OpenAPI 3.1.0 specification covering all tools and actions."""
    paths: Dict[str, Any] = {}
    for tool_name, spec in sorted(registry.items()):
        for action_name, action in sorted(spec.actions.items()):
            props: Dict[str, Any] = {}
            req_list: List[str] = []
            for p in action.required:
                alts = _expand_alternatives(p)
                if len(alts) == 1:
                    req_list.append(alts[0])
                for alt in alts:
                    props[alt] = {"type": "string", "description": f"Parameter '{alt}'"}
            for p in action.optional:
                for alt in _expand_alternatives(p):
                    props.setdefault(alt, {"type": "string", "description": f"Optional parameter '{alt}'"})
            path_key = f"/tools/{tool_name}/{action_name}"
            paths[path_key] = {
                "post": {
                    "operationId": f"{tool_name}__{action_name}",
                    "tags": [tool_name],
                    "summary": action.note or f"{tool_name}.{action_name}",
                    "requestBody": {
                        "required": bool(req_list),
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": props,
                                    "required": req_list,
                                    "additionalProperties": True,
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": action.returns or "Structured CLI response envelope",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/CliResponse"}
                                }
                            },
                        }
                    },
                }
            }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "DaVinci Resolve CLI / MCP API",
            "version": _read_package_version(),
            "description": "Auto-generated specification for all DaVinci Resolve compound tools and actions.",
        },
        "paths": paths,
        "components": {
            "schemas": {
                "CliResponse": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "enum": ["ok", "error"]},
                        "tool": {"type": ["string", "null"]},
                        "action": {"type": ["string", "null"]},
                        "dry_run": {"type": "boolean"},
                        "data": {},
                        "error": {"type": ["object", "string", "null"]},
                        "next_actions": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["status", "dry_run"],
                }
            }
        },
    }


def _read_package_version() -> str:
    pkg_path = Path(__file__).resolve().parent.parent / "package.json"
    if pkg_path.exists():
        try:
            return str(json.loads(pkg_path.read_text(encoding="utf-8")).get("version", "0.0.0"))
        except Exception:
            pass
    return "0.0.0"


#: Parameters that name or describe something. Their value is text whatever it looks
#: like: a timeline called `001` or `true` is not the number 1 or a boolean.
_TEXT_PARAM_RE = re.compile(
    r"(?:^|_)(?:id|name|path|dir|folder|file|text|note|notes|label|title|comment|description"
    r"|reason|query|token|prefix|suffix|custom_data)$"
)


def _is_text_param(key: str) -> bool:
    snake = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", key).lower()
    # A marker's frame_id is a frame number, and require_temp_path is a switch.
    if snake == "frame_id" or snake.startswith(("require_", "allow_", "include_", "is_", "use_")):
        return False
    return bool(_TEXT_PARAM_RE.search(snake))


def _coerce_value(raw: str, key: str = "") -> Any:
    """Coerce CLI flag values into bool, int, float, JSON, or string."""
    if _is_text_param(key):
        return raw
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if raw.startswith(("{", "[")):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    # A leading zero is part of a reel or scene number, not of a quantity.
    if re.fullmatch(r"-?(0|[1-9]\d*)", raw):
        try:
            return int(raw)
        except ValueError:
            return raw
    if re.fullmatch(r"-?\d+\.\d+", raw):
        try:
            return float(raw)
        except ValueError:
            return raw
    return raw


#: Options that are on or off. `--yes=false` is not a way to say no.
_SWITCHES = ("-h", "--help", "--describe", "--if-not-exists", "--yes", "-y", "--json", "--human")


def _number(raw: str, flag: str, kind: Any = float, minimum: Optional[float] = None) -> Any:
    try:
        value = kind(raw)
    except ValueError:
        raise UsageError(f"{flag} needs a number, not {raw!r}") from None
    if minimum is not None and not value >= minimum:
        raise UsageError(f"{flag} must be >= {minimum:g}")
    return value


def _timeout_value(raw: str) -> float:
    value = _number(raw, "--timeout")
    if not value > 0:
        raise UsageError("--timeout must be greater than 0")
    return value


def _parse_action_flags(tokens: List[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Parse ``--params``, ``--dry-run``, ``--yes``, ``--json``, ``--human``, and ``--key value`` flags."""
    meta: Dict[str, Any] = {
        "dry_run": False,
        "yes": False,
        "json_override": None,
        "describe": False,
        "timeout": None,
        "fields": None,
        "limit": None,
        "offset": 0,
        "pick": None,
        "if_not_exists": False,
    }
    params: Dict[str, Any] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--describe":
            meta["describe"] = True
        elif tok == "--dry-run":
            meta["dry_run"] = True
        elif tok == "--if-not-exists":
            meta["if_not_exists"] = True
        elif tok in ("--yes", "--force", "-y"):
            meta["yes"] = True
        elif tok == "--json":
            meta["json_override"] = True
        elif tok == "--human":
            meta["json_override"] = False
        elif tok == "--fields" or tok.startswith("--fields="):
            raw_f = tok.split("=", 1)[1] if "=" in tok else _next_val(tokens, i, "--fields")
            if "=" not in tok:
                i += 1
            fields_list = [f.strip() for f in raw_f.split(",") if f.strip()]
            if not fields_list:
                raise ValueError("--fields requires at least one field name")
            meta["fields"] = fields_list
        elif tok == "--limit" or tok.startswith("--limit="):
            raw_l = tok.split("=", 1)[1] if "=" in tok else _next_val(tokens, i, "--limit")
            if "=" not in tok:
                i += 1
            meta["limit"] = _number(raw_l, "--limit", int, 1)
        elif tok == "--offset" or tok.startswith("--offset="):
            raw_o = tok.split("=", 1)[1] if "=" in tok else _next_val(tokens, i, "--offset")
            if "=" not in tok:
                i += 1
            meta["offset"] = _number(raw_o, "--offset", int, 0)
        elif tok == "--pick" or tok.startswith("--pick="):
            raw_p = tok.split("=", 1)[1] if "=" in tok else _next_val(tokens, i, "--pick")
            if "=" not in tok:
                i += 1
            if not raw_p.strip():
                raise ValueError("--pick requires a dotted path")
            meta["pick"] = raw_p.strip()
        elif tok == "--timeout" or tok.startswith("--timeout="):
            raw_t = tok.split("=", 1)[1] if "=" in tok else _next_val(tokens, i, "--timeout")
            if "=" not in tok:
                i += 1
            meta["timeout"] = _timeout_value(raw_t)
        elif tok == "--params" or tok.startswith("--params="):
            raw_json = tok.split("=", 1)[1] if "=" in tok else _next_val(tokens, i, "--params")
            if "=" not in tok:
                i += 1
            if raw_json == "-":
                raw_json = _read_stdin()
            loaded = json.loads(raw_json)
            if not isinstance(loaded, dict):
                raise ValueError("--params must decode to a JSON object")
            params.update(loaded)
        elif tok.split("=", 1)[0] in _SWITCHES:
            raise UsageError(f"{tok.split('=', 1)[0]} takes no value")
        elif tok.startswith("--"):
            if "=" in tok:
                key, val = tok[2:].split("=", 1)
                key = key.replace("-", "_")
                params[key] = _coerce_value(val, key)
            else:
                key = tok[2:].replace("-", "_")
                if i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
                    params[key] = _coerce_value(tokens[i + 1], key)
                    i += 1
                elif _is_text_param(key):
                    raise UsageError(f"Missing value after {tok}")
                else:
                    params[key] = True
        else:
            raise UsageError(f"Unexpected positional argument: {tok!r}. Use --flag value or --params '{{...}}'.")
        i += 1
    return meta, params


def _read_stdin() -> str:
    # JSON is UTF-8. On Windows `sys.stdin` decodes a pipe with the ANSI code page,
    # which garbles every non-ASCII name without an error.
    raw = getattr(sys.stdin, "buffer", None)
    return sys.stdin.read() if raw is None else raw.read().decode("utf-8-sig")


def _next_val(tokens: List[str], idx: int, flag: str) -> str:
    # `--pick --dry-run` is a missing value, not a path called "--dry-run": taking it
    # would turn a preview into a real run. `--pick=--x` still passes such a value.
    if idx + 1 >= len(tokens) or tokens[idx + 1].startswith("--"):
        raise UsageError(f"Missing value after {flag}")
    return tokens[idx + 1]


#: Options of this command line that no tool action reads. Passed to an action they
#: would be dropped, and the edit made without the snapshot or the range asked for.
_CLI_ONLY_OPTIONS = frozenset({
    "snapshot", "continue_on_error", "if_not_exists", "describe", "help", "yes",
    "from_item", "to_item",
})
#: A misspelling of one of these is an edit the caller believed was guarded.
_GUARD_OPTIONS = ("dry_run", "snapshot", "if_not_exists", "continue_on_error", "describe", "confirm_token")


@functools.lru_cache(maxsize=1)
def _server_words() -> frozenset:
    """Every identifier in the server's source.

    Action docs leave out some parameters and aliases, so an undocumented name is
    not proof of a mistake. A name that appears nowhere in the code that would have
    to read it is.
    """
    words: set = set()
    for path in Path(__file__).resolve().parent.rglob("*.py"):
        if path.name != Path(__file__).name:
            words.update(re.findall(r"[A-Za-z_]\w*", path.read_text(encoding="utf-8", errors="replace")))
    return frozenset(words)


def _documented(action: ActionSpec) -> set:
    return {alt for param in action.required + action.optional for alt in _expand_alternatives(param)}


def _check_param_names(action: ActionSpec, params: Dict[str, Any]) -> None:
    """Refuse a parameter nothing reads, before the action runs without it."""
    documented = _documented(action)
    folded = {name.replace("_", "").lower() for name in documented}
    for key in params:
        if key.replace("_", "").lower() in folded:
            continue
        if key in _CLI_ONLY_OPTIONS:
            raise UsageError(f"{key!r} is an option of the command line, not of {action.name!r}. "
                             "Nothing was run. See 'davinci-resolve-cli --help' for where it goes.")
        guard = [] if key in _GUARD_OPTIONS or key == "dryRun" else [
            g for g in _GUARD_OPTIONS
            if difflib.SequenceMatcher(None, key.replace("_", "").lower(), g.replace("_", "")).ratio() >= 0.8]
        if guard or key not in _server_words():
            close = guard or difflib.get_close_matches(
                key, documented | {"track_type", "track_index", "item_index", "timeline_item_id"}, 1)
            hint = f" Did you mean {close[0]!r}?" if close else ""
            raise UsageError(f"Unknown option {key!r} for {action.name!r}.{hint} Nothing was run.")


def _unwrap(result: Any) -> Any:
    """The action's own answer, when the operator chose the `pure` result envelope."""
    if isinstance(result, dict) and {"operation", "execution_id", "verification", "result"} <= set(result):
        return result["result"]
    return result


#: Error categories and codes that mean the call was refused before it changed anything.
_USAGE_CATEGORIES = ("validation", "invalid_argument", "invalid_input", "invalid_params", "dry_run_unavailable")
_TARGET_MOVED_CODES = ("project_changed", "timeline_changed", "timeline_pin_lost")


def _classify_exit_code(result: Any) -> int:
    """Map a tool result dictionary to a semantic CLI exit code."""
    result = _unwrap(result)
    if not isinstance(result, dict):
        return EXIT_OK
    if result.get("status") == "confirmation_required" or (
        # A write that turned itself into a preview because nobody confirmed it.
        result.get("confirmation_required") is True and "dry_run" in result
    ):
        return EXIT_BLOCKED
    if not result.get("error"):
        if result.get("success", True) is None or result.get("finished", True) is None:
            return EXIT_UNKNOWN
        if result.get("success", True):
            return EXIT_OK
    err_obj = result.get("error") if isinstance(result.get("error"), dict) else result
    category = str(err_obj.get("category") or result.get("category") or "").lower()
    code = str(err_obj.get("code") or result.get("code") or "").lower()
    err_text = str(err_obj.get("message") or result.get("error") or "").lower()
    if category == "not_connected" or "not_connected" in code or "bridge_unavailable" in code:
        return EXIT_NOT_CONNECTED
    if (
        result.get("confirm_token")
        or result.get("requires_confirmation")
        or "confirm" in category
        or "blocked" in category
    ):
        return EXIT_BLOCKED
    if code in _TARGET_MOVED_CODES:
        # Found while checking the token, nothing had run. Found later, part of the edit may have.
        stage = (err_obj.get("state") or {}).get("stage")
        return EXIT_BLOCKED if stage == "confirm_token validation" else EXIT_UNKNOWN
    if category == "timeout":
        return EXIT_TIMEOUT
    if category == "not_found" or "not found" in err_text:
        return EXIT_NOT_FOUND
    if category in _USAGE_CATEGORIES or "missing required" in err_text:
        return EXIT_USAGE
    return EXIT_ERROR


def _emit(
    payload: Dict[str, Any],
    *,
    json_mode: bool,
    exit_code: int,
) -> int:
    if json_mode or payload.get("status") == "ok":
        shown = payload if json_mode else payload.get("data")
        text = json.dumps(shown, indent=2, ensure_ascii=False, default=str)
        try:
            text.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
        except UnicodeEncodeError:
            # Redirected output on Windows uses the ANSI code page. Failing here would
            # report an edit that has already been made as an error.
            text = json.dumps(shown, indent=2, default=str)
        sys.stdout.write(text + "\n")
        if not json_mode:
            for warning in payload.get("warnings") or ():
                sys.stderr.write(f"Warning: {warning}\n")
    else:
        sys.stderr.write(f"Error ({exit_code}): {payload.get('error')}\n")
        for command in payload.get("next_actions") or ():
            sys.stderr.write(f"Next: {command}\n")
    sys.stdout.flush()
    return exit_code


def _envelope(
    *,
    ok: bool,
    tool: Optional[str] = None,
    action: Optional[str] = None,
    dry_run: bool = False,
    data: Any = None,
    error: Any = None,
    next_actions: Optional[List[str]] = None,
    pagination: Optional[Dict[str, Any]] = None,
    warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    env: Dict[str, Any] = {
        "status": "ok" if ok else "error",
        "tool": tool,
        "action": action,
        "dry_run": dry_run,
        "data": data,
        "error": error,
        "next_actions": next_actions or [],
    }
    if pagination is not None:
        env["pagination"] = pagination
    if warnings:
        env["warnings"] = warnings
    return env


def _slice_list(items: List[Any], limit: Optional[int], offset: int) -> Tuple[List[Any], Dict[str, Any]]:
    """Slice a sequence for pagination and return standard pagination metadata."""
    total = len(items)
    sliced = items[offset : offset + limit] if limit is not None else items[offset:]
    end_idx = offset + len(sliced)
    has_more = end_idx < total
    return sliced, {
        "total": total,
        "limit": limit,
        "offset": offset,
        "count": len(sliced),
        "has_more": has_more,
        "next_offset": end_idx if has_more else None,
    }


def _paginate_data(data: Any, limit: Optional[int], offset: int) -> Tuple[Any, Optional[Dict[str, Any]]]:
    """Apply defensive pagination to a list or the primary list inside a result dict."""
    if limit is None and offset == 0:
        return data, None
    if isinstance(data, list):
        return _slice_list(data, limit, offset)
    if isinstance(data, dict):
        for key, val in data.items():
            if isinstance(val, list):
                sliced, page_meta = _slice_list(val, limit, offset)
                updated = dict(data)
                updated[key] = sliced
                return updated, page_meta
    return data, None


def _project_fields(obj: Any, fields: Optional[List[str]]) -> Any:
    """Recursively project selected field names to keep agent context lean."""
    if not fields:
        return obj
    field_set = set(fields)
    if isinstance(obj, list):
        return [_project_fields(item, fields) for item in obj]
    if isinstance(obj, dict):
        if any(k in obj for k in field_set):
            return {k: v for k, v in obj.items() if k in field_set}
        projected: Dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(v, (list, dict)):
                projected[k] = _project_fields(v, fields)
            else:
                projected[k] = v
        return projected
    return obj


def _pick_path(data: Any, dotted_path: str) -> Any:
    """Extract a nested value from data using a dotted path (supports list indices)."""
    parts = [p for p in dotted_path.split(".") if p != ""]
    if parts and parts[0] == "data":
        parts = parts[1:]
    cur = data
    for part in parts:
        if isinstance(cur, dict):
            if part not in cur:
                raise KeyError(f"Path segment {part!r} not found in object")
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                idx = int(part)
            except ValueError as exc:
                raise KeyError(f"Expected integer index for list, got {part!r}") from exc
            if idx < 0 or idx >= len(cur):
                raise KeyError(f"List index {idx} out of range (len={len(cur)})")
            cur = cur[idx]
        else:
            raise KeyError(f"Cannot traverse segment {part!r} on {type(cur).__name__}")
    return cur


def _apply_output_transforms(
    data: Any,
    *,
    fields: Optional[List[str]],
    limit: Optional[int],
    offset: int,
    pick: Optional[str],
) -> Tuple[Any, Optional[Dict[str, Any]]]:
    """Apply pagination, field projection, and path picking to action output."""
    transformed, pagination = _paginate_data(data, limit, offset)
    transformed = _project_fields(transformed, fields)
    if pick is not None:
        transformed = _pick_path(transformed, pick)
    return transformed, pagination


_USAGE: Dict[str, str] = {
    "tools": "Usage: davinci-resolve-cli tools [--json]\n",
    "doctor": "Usage: davinci-resolve-cli doctor [--json]\n",
    "inspect": "Usage: davinci-resolve-cli inspect [--json]\n",
    "capabilities": "Usage: davinci-resolve-cli capabilities [--json]\n",
    "search": "Usage: davinci-resolve-cli search <query> [--limit N] [--json]\n",
    "openapi": "Usage: davinci-resolve-cli openapi [--out FILE] [--json]\n",
    "batch": (
        "Usage: davinci-resolve-cli batch [--file PATH | --stdin] "
        "[--snapshot] [--continue-on-error] [--dry-run] [--timeout SEC] [--json]\n"
        "Each step is {\"tool\": ..., \"action\": ..., \"params\": {...}}. A failed snapshot or project\n"
        "switch stops the run. A step that needs confirming carries its own params.confirm_token.\n"
    ),
    "for-each": (
        "Usage: davinci-resolve-cli for-each <tool> <action> "
        "[--track-type video|audio|subtitle] [--track-index N] [--from-item N] [--to-item N] "
        "[--snapshot] [--continue-on-error] [--dry-run] [--timeout SEC] [--flag val ...]\n"
        "The action must be one that works on a single timeline item.\n"
    ),
    "ai-status": (
        "Usage: davinci-resolve-cli ai-status "
        "[--job reframe|transcribe|subtitles|scene_cuts|slate|quick_export|all] "
        "[--watch] [--interval SEC] [--timeout SEC] [--json]\n"
    ),
}


def _print_usage(command: str, json_mode: bool) -> int:
    text = _USAGE[command]
    if json_mode:
        return _emit(_envelope(ok=True, tool=command, data={"help": text}), json_mode=True, exit_code=EXIT_OK)
    sys.stdout.write(text)
    return EXIT_OK


def _no_options(command: str, args: List[str]) -> None:
    extra = [a for a in args if a not in ("--json", "--human")]
    if extra:
        raise UsageError(f"Unknown option {extra[0]!r} for {command!r}")


def _root_help() -> str:
    alias_lines = "\n".join(
        f"  {name:<16} -> {tool} {action}  ({desc})"
        for name, (tool, action, desc) in sorted(ALIASES.items())
    )
    return (
        "Usage:\n"
        "  davinci-resolve-cli tools [--json]\n"
        "  davinci-resolve-cli search <query> [--limit N] [--json]\n"
        "  davinci-resolve-cli doctor [--json]\n"
        "  davinci-resolve-cli inspect [--json]\n"
        "  davinci-resolve-cli capabilities [--json]\n"
        "  davinci-resolve-cli <tool> --help\n"
        "  davinci-resolve-cli <tool> <action> --describe\n"
        "  davinci-resolve-cli <tool> <action> [--flag value ...] [--params JSON|-] [--fields a,b] [--limit N] [--offset N] [--pick path] [--if-not-exists] [--dry-run] [--yes] [--json]\n"
        "  davinci-resolve-cli batch [--file PATH | --stdin] [--snapshot] [--continue-on-error] [--dry-run]\n"
        "  davinci-resolve-cli for-each <tool> <action> [--track-type video|audio|subtitle] [--track-index N] [--from-item N] [--to-item N] [--snapshot] [--continue-on-error] [--dry-run]\n"
        "  davinci-resolve-cli ai-status [--job reframe|transcribe|subtitles|scene_cuts|slate|quick_export|all] [--watch] [--interval SEC] [--timeout SEC] [--json]\n"
        "  davinci-resolve-cli api methods <object> [--pattern REGEX]   (read-only listing)\n"
        "  davinci-resolve-cli openapi [--out FILE]\n\n"
        "Shortcuts:\n"
        f"{alias_lines}\n\n"
        "--help in any position prints help and runs nothing.\n\n"
        "Exit codes:\n"
        "  0   Success\n"
        "  1   Failed: the action ran, or tried to, and reported an error\n"
        "  2   Invalid usage: unknown option, bad value, or missing parameter; nothing was run\n"
        "  3   DaVinci Resolve not running or bridge disconnected\n"
        "  4   Target resource not found\n"
        "  5   Refused by the confirmation gate or safe mode; nothing was changed\n"
        "  6   Cannot tell whether it worked; check in Resolve before running it again\n"
        "  124 Timed out; cannot tell whether it finished\n"
    )


def _wants_json(args: List[str], default_json: bool) -> bool:
    """Resolve consistent JSON output preference from CLI flags and TTY state."""
    if "--json" in args:
        return True
    if "--human" in args:
        return False
    return default_json


def _command_line(tool: str, action: str, params: Optional[Dict[str, Any]], *extra: str) -> str:
    """The command that repeats this call, quoted for the shell of this platform."""
    words = ["davinci-resolve-cli", tool, action]
    params = {k: v for k, v in (params or {}).items() if k not in confirm_tokens.TOKEN_PARAM_KEYS}
    if params:
        words += ["--params", json.dumps(params, ensure_ascii=False)]
    words += extra
    return subprocess.list2cmdline(words) if sys.platform == "win32" else shlex.join(words)


def _suggest_next_actions(
    tool: str, action: str, exit_code: int, result: Any, params: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Build actionable CLI follow-up commands for common error exit codes."""
    result = _unwrap(result)
    if exit_code == EXIT_NOT_CONNECTED:
        return ["davinci-resolve-cli status --json"]
    if exit_code == EXIT_BLOCKED:
        if isinstance(result, dict) and result.get("confirm_token"):
            token = result["confirm_token"]
            return [_command_line(tool, action, params, "--confirm-token", token)]
        if isinstance(result, dict) and result.get("confirmation_required") is True:
            return [_command_line(tool, action, params, "--yes")]
        error = result.get("error") if isinstance(result, dict) else None
        if isinstance(error, dict) and str(error.get("code") or "").startswith(("CONFIRM_TOKEN", "PROJECT_", "TIMELINE_")):
            return [_command_line(tool, action, params)]  # a fresh preview and token
        return []
    if exit_code == EXIT_USAGE:
        return [f"davinci-resolve-cli {tool} {action} --describe"]
    return []


@contextlib.contextmanager
def _execution_timeout(seconds: Optional[float]):
    """Enforce an optional execution timeout on platforms with SIGALRM."""
    sigalrm = getattr(signal, "SIGALRM", None)
    if seconds is None or sigalrm is None:
        yield
        return

    def _on_alarm(signum, frame):  # noqa: ARG001 - signal handler signature
        raise TimeoutError(f"Command timed out after {seconds:g}s")

    prev_handler = signal.signal(sigalrm, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(sigalrm, prev_handler)


def _token_file(token: str) -> Path:
    # Named by digest: a token is a one-time password, and one typed by the caller
    # must not choose the path that is read.
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return Path(private_state.private_state_dir()) / "cli-confirm-tokens" / f"{digest}.json"


@contextlib.contextmanager
def _confirm_tokens_between_runs(params: Dict[str, Any]):
    """Let a token one command printed be spent by the next command.

    The server keeps its tokens in memory and each command is its own process, so
    without this a gated action could be previewed here and never confirmed. Only the
    record moves: the server's own check still decides whether the token is live and
    matches this action, these params, this project and timeline.
    """
    import src.server as server_module

    store = server_module._CONFIRM_TOKEN_STORE
    token = confirm_tokens.usable_token(params)
    if token is not None:
        path = _token_file(token)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            path.unlink()  # of two commands with one token, only the one that removes it has it
        except (OSError, ValueError):
            record = None
        if isinstance(record, dict):
            with store.lock:
                store.tokens[token] = record
    try:
        yield
    finally:
        with store.lock:
            left = dict(store.tokens)
        for issued, record in left.items():
            path = _token_file(issued)
            try:
                for old in path.parent.glob("*.json"):
                    if time.time() - old.stat().st_mtime > store.ttl_seconds:
                        old.unlink()
                private_state.write_private_json(str(path), record)
            except OSError as exc:
                sys.stderr.write(f"The confirm token could not be saved, so a later command cannot use it: {exc}\n")
                continue
            with store.lock:
                store.tokens.pop(issued, None)


def _invoke_tool(
    spec: ToolSpec,
    action: str,
    params: Dict[str, Any],
    timeout: Optional[float] = None,
) -> Any:
    """Invoke a compound tool synchronously, guarding stdout from noisy prints.

    This is a process of its own beside any running server, so a tool body takes
    the Resolve gate here as it does in the server's own dispatch.
    """
    from src.server import _call_under_gate
    from src.utils.execution_lifecycle import is_connection_free

    def call():
        return spec.fn(action=action, params=params or None)

    with contextlib.redirect_stdout(sys.stderr), _confirm_tokens_between_runs(params):
        if spec.is_async:
            coro = spec.fn(action=action, params=params or None)
            if timeout is not None:
                coro = asyncio.wait_for(coro, timeout=timeout)
            return asyncio.run(coro)
        with _execution_timeout(timeout):
            if is_connection_free(spec.name, action):
                return call()
            return _call_under_gate(f"{spec.name}.{action}", call)


def _call(spec: ToolSpec, action: str, params: Dict[str, Any], timeout: Optional[float]) -> Tuple[Any, int]:
    """Run one action. Returns its result, or a description of what was raised, and the exit code."""
    try:
        result = _invoke_tool(spec, action, params, timeout=timeout)
        return result, _classify_exit_code(result)
    except (TimeoutError, asyncio.TimeoutError) as exc:  # two classes before Python 3.11
        what = str(exc) or f"Timed out after {timeout:g}s"
        return f"{what}. {spec.name}.{action} may have finished: check before running it again.", EXIT_TIMEOUT
    except Exception as exc:
        return str(exc) or type(exc).__name__, EXIT_ERROR


def _cmd_tools(registry: Dict[str, ToolSpec], json_mode: bool) -> int:
    """List all available compound tools and their action counts."""
    tools_data = [
        {"tool": name, "actions_count": len(spec.actions), "summary": spec.summary}
        for name, spec in sorted(registry.items())
    ]
    if json_mode:
        return _emit(_envelope(ok=True, data={"tools": tools_data}), json_mode=True, exit_code=EXIT_OK)
    for item in tools_data:
        sys.stdout.write(f"{item['tool']:<24} ({item['actions_count']:>2} actions)  {item['summary']}\n")
    return EXIT_OK


def _may_write_export(path: Path) -> bool:
    """A new file, or an earlier export to refresh. Never a file that is something else."""
    if not os.path.lexists(path):
        return bool(path.name)
    try:
        return path.is_file() and "openapi" in json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False


def _cmd_openapi(registry: Dict[str, ToolSpec], args: List[str], json_mode: bool) -> int:
    """Export an OpenAPI 3.1.0 JSON specification covering all compound tools."""
    out_path: Optional[str] = None
    i = 0
    while i < len(args):
        if args[i] == "--out":
            out_path = _next_val(args, i, "--out")
            i += 1
        elif args[i].startswith("--out="):
            out_path = args[i].split("=", 1)[1]
        else:
            _no_options("openapi", [args[i]])
        i += 1
    if out_path is not None and not _may_write_export(Path(out_path)):
        raise UsageError(f"{out_path!r} exists and is not an OpenAPI export, so it was not replaced. "
                         "Choose a new file name.")

    spec_doc = build_openapi_spec(registry)
    rendered = json.dumps(spec_doc, indent=2, ensure_ascii=False)
    if out_path:
        Path(out_path).write_text(rendered + "\n", encoding="utf-8")
        return _emit(
            _envelope(ok=True, data={"written": out_path, "paths_count": len(spec_doc["paths"])}),
            json_mode=json_mode,
            exit_code=EXIT_OK,
        )
    sys.stdout.write(rendered + "\n")
    return EXIT_OK


def _cmd_tool_help(tool_name: str, tool_spec: ToolSpec, json_mode: bool) -> int:
    """Render all actions and signatures for a single compound tool."""
    actions_list = [act.to_dict(tool_name) for act in tool_spec.actions.values()]
    if json_mode:
        return _emit(
            _envelope(ok=True, tool=tool_name, data={"summary": tool_spec.summary, "actions": actions_list}),
            json_mode=True,
            exit_code=EXIT_OK,
        )
    sys.stdout.write(f"{tool_name}: {tool_spec.summary}\n\nActions:\n")
    for act in tool_spec.actions.values():
        req = ", ".join(act.required)
        opt = ", ".join(f"{o}?" for o in act.optional)
        sig = ", ".join(x for x in (req, opt) if x)
        sys.stdout.write(f"  {act.name}({sig})\n")
    return EXIT_OK


# Idempotent creation checks: (tool, action) -> (list_tool, list_action, list_key, name_param)
# gallery.create_still_album is not here: Resolve names the album itself, so there is
# no name to look for and every run would add another one.
_IDEMPOTENT_CHECKS: Dict[Tuple[str, str], Tuple[str, str, str, str]] = {
    ("media_pool", "create_timeline"): ("timeline", "list", "timelines", "name"),
    ("project_manager_folders", "create"): ("project_manager_folders", "list", "folders", "name"),
}


def _check_already_exists(
    registry: Dict[str, ToolSpec],
    tool_name: str,
    action_name: str,
    params: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Any, int]:
    """(existing resource or None, error, exit code) for --if-not-exists.

    An error means the list could not be read, so nothing may be created.
    """
    list_tool, list_action, list_key, name_param = _IDEMPOTENT_CHECKS[(tool_name, action_name)]
    res, exit_code = _call(registry[list_tool], list_action, {}, None)
    if exit_code != EXIT_OK:
        return None, res, exit_code
    items = (_unwrap(res) or {}).get(list_key)
    if not isinstance(items, list):
        return None, f"{list_tool}.{list_action} did not list {list_key}, so nothing was created.", EXIT_UNKNOWN
    target_name = params.get(name_param)
    for item in items:
        item_name = item.get("name") if isinstance(item, dict) else str(item)
        if item_name == target_name:
            return {"already_exists": True, "skipped": True, "name": target_name, "existing": item}, None, EXIT_OK
    return None, None, EXIT_OK


def _parse_batch_payload(raw_text: str) -> List[Dict[str, Any]]:
    """Parse a JSON array or NDJSON stream into a list of batch step dicts."""
    stripped = raw_text.strip()
    if not stripped:
        raise ValueError("Batch input is empty")
    if stripped.startswith("["):
        data = json.loads(stripped)
        if not isinstance(data, list):
            raise ValueError("Batch JSON payload must be an array of step objects")
        return data
    steps: List[Dict[str, Any]] = []
    for line_no, line in enumerate(stripped.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if not isinstance(obj, dict):
            raise ValueError(f"Batch NDJSON line {line_no} must be a JSON object")
        steps.append(obj)
    return steps


#: Keys a step may carry for the person reading the file.
_STEP_ANNOTATIONS = {"comment", "description", "id", "label", "name", "note"}


def _validate_batch_steps(
    registry: Dict[str, ToolSpec],
    steps: List[Dict[str, Any]],
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Validate all batch steps upfront before executing anything."""
    validated: List[Tuple[str, str, Dict[str, Any]]] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise UsageError(f"Step #{idx}: must be an object")
        t_name = step.get("tool")
        a_name = step.get("action")
        if t_name in ALIASES and not a_name:
            t_name, a_name, _ = ALIASES[t_name]
        if not t_name or t_name not in registry:
            raise UsageError(f"Step #{idx}: unknown tool {t_name!r}")
        t_spec = registry[t_name]
        if not a_name or a_name not in t_spec.actions:
            raise UsageError(f"Step #{idx}: unknown action {a_name!r} for tool {t_name!r}")
        raw_params = step.get("params") or {}
        if not isinstance(raw_params, dict):
            raise UsageError(f"Step #{idx}: 'params' must be an object")
        p = dict(raw_params)
        act_spec = t_spec.actions[a_name]
        documented = _documented(act_spec)
        for key in step:
            if key not in {"tool", "action", "params"} and (key in documented or key not in _STEP_ANNOTATIONS):
                raise UsageError(f"Step #{idx} ({t_name}.{a_name}): unknown key {key!r}. "
                                 "What the action reads goes inside 'params'.")
        try:
            _check_param_names(act_spec, p)
        except UsageError as exc:
            raise UsageError(f"Step #{idx} ({t_name}.{a_name}): {exc}") from None
        missing = _missing_required(act_spec.required, p)
        if missing:
            raise UsageError(f"Step #{idx} ({t_name}.{a_name}): missing required parameter(s): {', '.join(missing)}")
        validated.append((t_name, a_name, p))
    return validated


_NO_BLANKET_YES = (
    "--yes would confirm every step at once. Confirm each step that needs it instead: put the "
    "confirm_token from its preview, or \"confirm\": true where the action takes it, in its own params."
)

#: Actions that choose what the steps after them act on.
_TARGET_SWITCHES: Dict[Tuple[str, str], str] = {
    ("project_manager", "load"): "project",
    ("project_manager", "create"): "project",
    ("project_manager", "close"): "project",
    ("project_manager", "apply_spec"): "project",
    ("project_manager", "safe_project_create"): "project",
    ("project_manager", "safe_set_current_database"): "project",
    ("project_manager_cloud", "load"): "project",
    ("project_manager_cloud", "create"): "project",
    ("project_manager_database", "set_current"): "project",
    ("project_manager_folders", "open"): "project",
    ("project_manager_folders", "goto_root"): "project",
    ("project_manager_folders", "goto_parent"): "project",
    ("timeline", "set_current"): "timeline",
    ("timeline", "duplicate"): "timeline",
    ("timeline", "create_variant_from_ranges"): "timeline",
    ("timeline", "import_timeline_checked"): "timeline",
    ("timeline", "import_from_drp"): "timeline",
    ("media_pool", "create_timeline"): "timeline",
    ("media_pool", "create_timeline_from_clips"): "timeline",
    ("media_pool", "import_timeline"): "timeline",
    ("media_pool", "setup_multicam_timeline"): "timeline",
    ("timeline_versioning", "rollback"): "timeline",
    ("edit_engine", "execute_selects"): "timeline",
    ("edit_engine", "execute_tighten"): "timeline",
    ("edit_engine", "execute_silence_ripple"): "timeline",
    ("media_pool", "set_current_folder"): "bin",
    ("gallery", "set_current_album"): "album",
}


def _run_steps(
    registry: Dict[str, ToolSpec],
    plan: List[Tuple[str, str, Dict[str, Any]]],
    *,
    snapshot_reason: Optional[str],
    continue_on_error: bool,
    timeout: Optional[float],
) -> Tuple[Dict[str, Any], int, List[str]]:
    """Run a validated plan. Returns (report, exit code, next actions)."""
    results: List[Dict[str, Any]] = []
    report: Dict[str, Any] = {"total": len(plan), "executed": 0, "success_count": 0, "failure_count": 0,
                              "snapshot": None, "results": results}
    if snapshot_reason is not None:
        report["snapshot"], exit_code = _call(
            registry["timeline_versioning"], "archive_current", {"reason": snapshot_reason}, timeout)
        if exit_code != EXIT_OK:
            # A failed archive can also leave the archive copy as the current timeline.
            report["stopped"] = "The snapshot failed, so no step was run."
            return report, exit_code, []

    final_exit, next_actions = EXIT_OK, []
    lost: Optional[Tuple[str, int]] = None  # (what could not be selected, by which step)
    for idx, (tool, action, params) in enumerate(plan):
        entry: Dict[str, Any] = {"index": idx, "tool": tool, "action": action}
        results.append(entry)
        switches = _TARGET_SWITCHES.get((tool, action))
        if lost and switches not in (lost[0], "project") and not (lost[0] == "timeline" and params.get("timeline_id")):
            entry.update(status="skipped", exit_code=None, data=None,
                         error=f"Step #{lost[1]} did not select its {lost[0]}, so this would act on another one.")
            continue
        result, exit_code = _call(registry[tool], action, params, timeout)
        ok = exit_code == EXIT_OK
        entry.update(status="ok" if ok else "error", exit_code=exit_code,
                     data=result if ok else None, error=None if ok else result)
        report["executed"] += 1
        report["success_count" if ok else "failure_count"] += 1
        if ok:
            lost = None if switches else lost
            continue
        if final_exit == EXIT_OK:
            final_exit = exit_code
            next_actions = _suggest_next_actions(tool, action, exit_code, result, params)
        if not continue_on_error:
            break
        if switches == "project":
            report["stopped"] = (f"Step #{idx} did not open its project, so the steps after it would "
                                 "have changed the project that was open before.")
            break
        if switches:
            lost = (switches, idx)
    return report, final_exit, next_actions


def _cmd_batch(registry: Dict[str, ToolSpec], args: List[str], json_mode: bool) -> int:
    """Execute a multi-step edit batch in one Python process with optional timeline snapshot."""
    file_path: Optional[str] = None
    use_stdin = False
    snapshot = False
    continue_on_error = False
    dry_run = False
    timeout: Optional[float] = None

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--file" or tok.startswith("--file="):
            file_path = tok.split("=", 1)[1] if "=" in tok else _next_val(args, i, "--file")
            if "=" not in tok:
                i += 1
        elif tok == "--stdin":
            use_stdin = True
        elif tok == "--snapshot":
            snapshot = True
        elif tok == "--continue-on-error":
            continue_on_error = True
        elif tok == "--dry-run":
            dry_run = True
        elif tok in ("--yes", "--force", "-y"):
            raise UsageError(_NO_BLANKET_YES)
        elif tok == "--timeout" or tok.startswith("--timeout="):
            raw_t = tok.split("=", 1)[1] if "=" in tok else _next_val(args, i, "--timeout")
            if "=" not in tok:
                i += 1
            timeout = _timeout_value(raw_t)
        elif tok in ("--json", "--human"):
            pass
        else:
            return _emit(_envelope(ok=False, tool="batch", error=f"Unknown batch flag: {tok!r}"), json_mode=json_mode, exit_code=EXIT_USAGE)
        i += 1

    try:
        if file_path:
            raw_input = Path(file_path).read_text(encoding="utf-8-sig")
        elif use_stdin or not sys.stdin.isatty():
            raw_input = _read_stdin()
        else:
            raise ValueError("Provide --file PATH or pipe JSON/NDJSON with --stdin")
        raw_steps = _parse_batch_payload(raw_input)
        plan = _validate_batch_steps(registry, raw_steps)
    except Exception as exc:
        return _emit(_envelope(ok=False, tool="batch", error=str(exc)), json_mode=json_mode, exit_code=EXIT_USAGE)

    if dry_run:
        return _emit(
            _envelope(
                ok=True,
                tool="batch",
                dry_run=True,
                data={
                    "validated": True,
                    "total": len(plan),
                    "snapshot_planned": snapshot,
                    "steps": [{"index": idx, "tool": t, "action": a, "params": p} for idx, (t, a, p) in enumerate(plan)],
                },
            ),
            json_mode=json_mode,
            exit_code=EXIT_OK,
        )

    report, exit_code, next_actions = _run_steps(
        registry, plan, snapshot_reason="davinci-resolve-cli batch --snapshot" if snapshot else None,
        continue_on_error=continue_on_error, timeout=timeout)
    ok = exit_code == EXIT_OK
    return _emit(
        _envelope(ok=ok, tool="batch", data=report if ok else None, error=None if ok else report,
                  next_actions=next_actions),
        json_mode=json_mode,
        exit_code=exit_code,
    )


def _cmd_search(registry: Dict[str, ToolSpec], args: List[str], json_mode: bool) -> int:
    """Search across all CLI tool actions and local Resolve knowledge guides."""
    if not args:
        return _print_usage("search", json_mode)

    limit = 20
    terms: List[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--limit" or tok.startswith("--limit="):
            raw_l = tok.split("=", 1)[1] if "=" in tok else _next_val(args, i, "--limit")
            if "=" not in tok:
                i += 1
            limit = _number(raw_l, "--limit", int, 1)
        elif tok in ("--json", "--human"):
            pass
        elif tok.startswith("--"):
            _no_options("search", [tok])
        else:
            terms.append(tok.lower())
        i += 1

    if not terms:
        return _emit(_envelope(ok=False, tool="search", error="Search query is required"), json_mode=json_mode, exit_code=EXIT_USAGE)

    query = " ".join(terms)
    matches: List[Dict[str, Any]] = []
    for t_name, t_spec in sorted(registry.items()):
        for a_name, act in sorted(t_spec.actions.items()):
            haystack = " ".join([t_name, a_name, act.note, act.returns, *act.required, *act.optional]).lower()
            if all(term in haystack for term in terms):
                matches.append({
                    "kind": "action",
                    "tool": t_name,
                    "action": a_name,
                    "required": list(act.required),
                    "optional": list(act.optional),
                    "command": f"davinci-resolve-cli {t_name} {a_name}",
                })

    repo_root = Path(__file__).resolve().parent.parent
    for doc_dir in (repo_root / "docs" / "guides", repo_root / "docs" / "kernels", repo_root / ".agents" / "skills"):
        if not doc_dir.exists():
            continue
        for md in sorted(doc_dir.rglob("*.md")):
            rel = str(md.relative_to(repo_root))
            if all(term in rel.lower() for term in terms):
                matches.append({"kind": "doc", "path": rel, "query": query})

    sliced, page = _slice_list(matches, limit, 0)
    if json_mode:
        return _emit(
            _envelope(ok=True, tool="search", data={"query": query, "results": sliced}, pagination=page),
            json_mode=True,
            exit_code=EXIT_OK,
        )
    for m in sliced:
        if m["kind"] == "action":
            sys.stdout.write(f"[action] {m['command']}  ({', '.join(m['required'])})\n")
        else:
            sys.stdout.write(f"[doc]    {m['path']}\n")
    return EXIT_OK


def _cmd_doctor(json_mode: bool) -> int:
    """Inspect local Resolve runtime, Python environment, and companion video editing tools."""
    checks: Dict[str, Any] = {
        "python": sys.version.split()[0],
        "binaries": {
            name: shutil.which(name)
            for name in ("ffmpeg", "ffprobe", "node")
        },
        "env": {
            "DAVINCI_RESOLVE_BRIDGE": os.environ.get("DAVINCI_RESOLVE_BRIDGE"),
            "RESOLVE_SCRIPT_HOST": os.environ.get("RESOLVE_SCRIPT_HOST"),
        },
    }
    try:
        from src.utils import resolve_runtime

        checks["resolve_scripting_preference"] = resolve_runtime.scripting_preference()
    except Exception as exc:
        checks["resolve_scripting_preference"] = {"error": str(exc)}
    try:
        from src.utils import running_servers

        checks["running_servers"] = running_servers.report()
    except Exception as exc:
        checks["running_servers"] = {"error": str(exc)}

    if json_mode:
        return _emit(_envelope(ok=True, tool="doctor", data=checks), json_mode=True, exit_code=EXIT_OK)
    sys.stdout.write(json.dumps(checks, indent=2, ensure_ascii=False) + "\n")
    return EXIT_OK


def _cmd_inspect(registry: Dict[str, ToolSpec], json_mode: bool) -> int:
    """Return a compact snapshot of the active DaVinci Resolve project and timeline."""
    proj_res = _invoke_tool(registry["project_manager"], "get_current", {})
    proj_exit = _classify_exit_code(proj_res)
    if proj_exit != EXIT_OK:
        return _emit(
            _envelope(
                ok=False,
                tool="inspect",
                error=proj_res,
                next_actions=_suggest_next_actions("inspect", "inspect", proj_exit, proj_res),
            ),
            json_mode=json_mode,
            exit_code=proj_exit,
        )

    page_res = _invoke_tool(registry["resolve_control"], "get_page", {})
    tl_res = _invoke_tool(registry["timeline"], "get_current", {})
    tracks: Dict[str, Any] = {}
    if isinstance(tl_res, dict) and tl_res.get("success", True) and not tl_res.get("error"):
        for ttype in ("video", "audio", "subtitle"):
            t_count = _invoke_tool(registry["timeline"], "get_track_count", {"track_type": ttype})
            if isinstance(t_count, dict) and t_count.get("success", True):
                tracks[ttype] = t_count.get("count", t_count.get("track_count"))

    snapshot = {
        "page": page_res.get("page") if isinstance(page_res, dict) else None,
        "project": {
            "name": proj_res.get("name") or (proj_res.get("project") or {}).get("name") if isinstance(proj_res, dict) else None,
            "raw": proj_res,
        },
        "timeline": tl_res if isinstance(tl_res, dict) else None,
        "tracks": tracks,
    }
    return _emit(_envelope(ok=True, tool="inspect", data=snapshot), json_mode=json_mode, exit_code=EXIT_OK)


_CAPABILITY_PROBES: Tuple[Tuple[str, str], ...] = (
    ("TimelineItem", "SmartReframe"),
    ("TimelineItem", "PerformMulticamSmartSwitch"),
    ("TimelineItem", "SetProperties"),
    ("TimelineItem", "GetVoiceIsolationState"),
    ("MediaPoolItem", "TranscribeAudio"),
    ("MediaPoolItem", "SetAudioMapping"),
    ("MediaPool", "CreateEmptyPhotoAlbum"),
    ("MediaStorage", "StartCloneMedia"),
    ("Project", "UpdateRenderPreset"),
    ("Project", "GetSmartReframeStatus"),
    ("Project", "GetTranscribeAudioStatus"),
    ("Project", "GetCreateSubtitlesFromAudioStatus"),
    ("Project", "GetDetectSceneCutsStatus"),
    ("Project", "GetRenderWithQuickExportStatus"),
    ("Resolve", "GetFairlightPresets"),
    ("Resolve", "GetLayoutPresetList"),
    ("Resolve", "GetEffectsList"),
    ("Resolve", "GetExtrasPackages"),
)

_CLASS_TO_HANDLE_KEY: Dict[str, str] = {
    "Resolve": "resolve",
    "Project": "project",
    "MediaPool": "media_pool",
    "MediaStorage": "media_storage",
    "TimelineItem": "timeline_item",
}


def _collect_live_handles() -> Dict[str, Any]:
    """Gather live Resolve object handles when Resolve is connected."""
    handles: Dict[str, Any] = {}
    for handle_key in ("resolve", "project", "media_pool", "media_storage", "timeline_item"):
        obj, _ = _resolve_live_api_object(handle_key)
        if obj is not None:
            handles[handle_key] = obj
    return handles


def _cmd_capabilities(registry: Dict[str, ToolSpec], json_mode: bool) -> int:
    """Report Resolve version, typed API surface, and live/version-gated feature support."""
    from src.utils.resolve_probe import has_method
    from src.utils.resolve_versions import availability, gate_for

    surface = _invoke_tool(registry["resolve_control"], "api_surface", {})
    ver_res = _invoke_tool(registry["resolve_control"], "get_version", {})
    studio_res = _invoke_tool(registry["resolve_control"], "is_studio", {})

    connected = _classify_exit_code(ver_res) == EXIT_OK
    resolve_version = ver_res.get("version") if isinstance(ver_res, dict) and connected else None
    live_handles = _collect_live_handles() if connected else {}

    features: Dict[str, Any] = {}
    for cls_name, method_name in _CAPABILITY_PROBES:
        symbol = f"{cls_name}.{method_name}"
        gate = gate_for(symbol) or gate_for(method_name)
        entry: Dict[str, Any] = {"object": cls_name}

        handle_key = _CLASS_TO_HANDLE_KEY.get(cls_name)
        live_obj = live_handles.get(handle_key) if handle_key else None
        if live_obj is not None:
            entry["status"] = "available" if has_method(live_obj, method_name) else "unavailable"
            entry["probe"] = "live"
        elif connected:
            avail = availability(symbol, resolve_version)
            entry["status"] = avail.get("status", "unknown") if isinstance(avail, dict) else "unknown"
            entry["probe"] = "version_gate"
        else:
            entry["status"] = "offline"

        if isinstance(gate, dict) and gate.get("introduced_in"):
            entry["min_version"] = gate["introduced_in"]
        features[method_name] = entry

    payload = {
        "connected": connected,
        "resolve_version": resolve_version,
        "is_studio": studio_res.get("is_studio") if isinstance(studio_res, dict) and connected else None,
        "api_surface": {
            "methods": surface.get("methods") if isinstance(surface, dict) else None,
            "stub_source": surface.get("stub_source") if isinstance(surface, dict) else None,
        },
        "features": features,
    }
    return _emit(_envelope(ok=True, tool="capabilities", data=payload), json_mode=json_mode, exit_code=EXIT_OK)


def _cmd_ai_status(args: List[str], json_mode: bool) -> int:
    """Query Resolve 21.2+ asynchronous AI/QuickExport job status methods (version-safe)."""
    from src.utils.resolve_ai_jobs import STATUS_METHODS, is_running, state_of

    job = "all"
    watch = False
    interval = 1.0
    timeout = 120.0

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--job" or tok.startswith("--job="):
            job = tok.split("=", 1)[1] if "=" in tok else _next_val(args, i, "--job")
            if "=" not in tok:
                i += 1
        elif tok == "--watch":
            watch = True
        elif tok == "--interval" or tok.startswith("--interval="):
            raw_i = tok.split("=", 1)[1] if "=" in tok else _next_val(args, i, "--interval")
            if "=" not in tok:
                i += 1
            interval = max(0.1, _number(raw_i, "--interval"))
        elif tok == "--timeout" or tok.startswith("--timeout="):
            raw_t = tok.split("=", 1)[1] if "=" in tok else _next_val(args, i, "--timeout")
            if "=" not in tok:
                i += 1
            timeout = max(0.1, _timeout_value(raw_t))
        elif tok in ("--json", "--human"):
            pass
        else:
            return _emit(_envelope(ok=False, tool="ai-status", error=f"Unknown flag {tok!r}"), json_mode=json_mode, exit_code=EXIT_USAGE)
        i += 1

    if job != "all" and job not in STATUS_METHODS:
        return _emit(
            _envelope(
                ok=False,
                tool="ai-status",
                error=f"Unknown --job {job!r}. Valid: all, {', '.join(STATUS_METHODS)}",
            ),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    with _RESOLVE_GATE:
        project_obj, err = _resolve_live_api_object("project")
    if project_obj is None:
        code = EXIT_NOT_CONNECTED if err == "DaVinci Resolve is not connected" else EXIT_NOT_FOUND
        return _emit(
            _envelope(
                ok=False,
                tool="ai-status",
                error=err,
                next_actions=["davinci-resolve-cli status --json"] if code == EXIT_NOT_CONNECTED else [],
            ),
            json_mode=json_mode,
            exit_code=code,
        )

    from src.utils.resolve_probe import has_method

    targets = STATUS_METHODS if job == "all" else {job: STATUS_METHODS[job]}
    available = {k: m for k, m in targets.items() if has_method(project_obj, m)}
    if not available:
        return _emit(
            _envelope(
                ok=False,
                tool="ai-status",
                error={
                    "code": "UNSUPPORTED_RESOLVE_VERSION",
                    "message": "AI/QuickExport status methods require DaVinci Resolve 21.2+.",
                    "min_version": "21.2",
                    "checked_methods": list(targets.values()),
                },
            ),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    deadline = time.monotonic() + timeout
    seen_running: set = set()
    missed = 0
    while True:
        statuses: Dict[str, Any] = {}
        any_running = False
        unreadable: List[str] = []
        for key, method_name in available.items():
            try:
                with _RESOLVE_GATE:
                    val = getattr(project_obj, method_name)()
            except resolve_gate.ResolveGateBusy:
                raise
            except Exception as exc:
                val = None
                sys.stderr.write(f"{method_name} failed: {exc}\n")
            statuses[key] = val
            if is_running(val):
                any_running = True
                seen_running.add(key)
            elif val is None or (not isinstance(val, dict) and not state_of(val)):
                unreadable.append(key)

        # A job that was running and now answers nothing has not been seen to end:
        # this is what a Resolve that quit or lost its connection looks like.
        if len(unreadable) == len(available) or seen_running.intersection(unreadable):
            missed += 1
            if watch and missed < 3 and time.monotonic() < deadline:
                time.sleep(interval)
                continue
            return _emit(
                _envelope(
                    ok=False,
                    tool="ai-status",
                    error={"code": "STATUS_UNREADABLE",
                           "message": f"Resolve gave no status for {', '.join(unreadable)}, so it cannot be "
                                      "told whether the job has finished.",
                           "statuses": statuses},
                ),
                json_mode=json_mode,
                exit_code=EXIT_UNKNOWN,
            )
        missed = 0

        if not watch or not any_running:
            return _emit(
                _envelope(
                    ok=True,
                    tool="ai-status",
                    data={"job": job, "in_progress": any_running, "statuses": statuses},
                ),
                json_mode=json_mode,
                exit_code=EXIT_OK,
            )

        if time.monotonic() >= deadline:
            return _emit(
                _envelope(
                    ok=False,
                    tool="ai-status",
                    error={"code": "TIMEOUT", "message": f"Timed out waiting for {job} after {timeout:g}s", "statuses": statuses},
                ),
                json_mode=json_mode,
                exit_code=EXIT_TIMEOUT,
            )
        time.sleep(min(interval, max(0.05, deadline - time.monotonic())))


#: Tools whose actions work on the one item that track_type, track_index and item_index name.
_ITEM_TOOLS = ("timeline_item", "timeline_item_markers", "timeline_item_color",
               "timeline_item_fusion", "timeline_item_takes")
#: Their actions that take a list, a plan or nothing. Run per item, each would repeat the whole
#: job; the grade copies would write every clip's grade over the same targets in turn.
_NOT_ITEM_ACTIONS = frozenset({
    ("timeline_item_color", "grade_capabilities"),
    ("timeline_item_color", "color_group_capabilities"),
    ("timeline_item_color", "gallery_capabilities"),
    ("timeline_item_color", "bulk_match_to_hero"),
    ("timeline_item_color", "propose_grade"),
    ("timeline_item_color", "apply_trace_plan"),
    ("timeline_item_color", "copy_grades"),
    ("timeline_item_color", "safe_copy_grade"),
    ("timeline_item_color", "action_help"),
})


def _works_on_one_item(tool: str, action: ActionSpec, params: Dict[str, Any]) -> bool:
    if tool in _ITEM_TOOLS:
        return (tool, action.name) not in _NOT_ITEM_ACTIONS
    if tool == "graph":
        return params.get("source") == "item" and action.name != "action_help"
    return "item_index" in _documented(action)


def _cmd_for_each(registry: Dict[str, ToolSpec], args: List[str], json_mode: bool) -> int:
    """Apply any timeline-item action across items on a track with optional range and snapshot."""
    if not args:
        return _print_usage("for-each", json_mode)

    if args[0] in ALIASES:
        a_tool, a_action, _ = ALIASES[args[0]]
        rest = args[1:]
    else:
        if len(args) < 2:
            return _emit(_envelope(ok=False, tool="for-each", error="Provide <tool> <action>"), json_mode=json_mode, exit_code=EXIT_USAGE)
        a_tool, a_action = args[0], args[1]
        rest = args[2:]

    if a_tool not in registry or a_action not in registry[a_tool].actions:
        return _emit(
            _envelope(ok=False, tool="for-each", error=f"Unknown tool/action: {a_tool}.{a_action}"),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    track_type = "video"
    track_index = 1
    from_item = 0
    to_item: Optional[int] = None
    snapshot = False
    continue_on_error = False
    passthrough: List[str] = []

    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--track-type" or tok.startswith("--track-type="):
            track_type = tok.split("=", 1)[1] if "=" in tok else _next_val(rest, i, "--track-type")
            if "=" not in tok:
                i += 1
        elif tok == "--track-index" or tok.startswith("--track-index="):
            raw_ti = tok.split("=", 1)[1] if "=" in tok else _next_val(rest, i, "--track-index")
            if "=" not in tok:
                i += 1
            track_index = _number(raw_ti, "--track-index", int)
        elif tok == "--from-item" or tok.startswith("--from-item="):
            raw_fi = tok.split("=", 1)[1] if "=" in tok else _next_val(rest, i, "--from-item")
            if "=" not in tok:
                i += 1
            from_item = _number(raw_fi, "--from-item", int, 0)
        elif tok == "--to-item" or tok.startswith("--to-item="):
            raw_ti2 = tok.split("=", 1)[1] if "=" in tok else _next_val(rest, i, "--to-item")
            if "=" not in tok:
                i += 1
            to_item = _number(raw_ti2, "--to-item", int, 0)
        elif tok == "--snapshot":
            snapshot = True
        elif tok == "--continue-on-error":
            continue_on_error = True
        else:
            passthrough.append(tok)
        i += 1

    meta, base_params = _parse_action_flags(passthrough)
    action_spec = registry[a_tool].actions[a_action]
    if meta["describe"]:
        return _describe_action(a_tool, registry[a_tool], action_spec, json_mode)
    if meta["yes"]:
        raise UsageError(_NO_BLANKET_YES)
    for option, unused in (("fields", None), ("limit", None), ("offset", 0), ("pick", None), ("if_not_exists", False)):
        if meta[option] != unused:
            raise UsageError(f"for-each does not take --{option.replace('_', '-')}")
    for key in ("track_type", "track_index", "item_index", "timeline_item_id", "timelineItemId"):
        if key in base_params:
            raise UsageError(f"for-each chooses the item itself and cannot take {key!r}. "
                             "Use --track-type, --track-index, --from-item and --to-item.")
    if not _works_on_one_item(a_tool, action_spec, base_params):
        raise UsageError(f"{a_tool}.{a_action} does not work on a single timeline item, so for-each would "
                         "repeat the same call once per clip. Run it on its own.")
    _validate_batch_steps(registry, [{"tool": a_tool, "action": a_action, "params": base_params}])

    items_res, items_exit = _call(
        registry["timeline"],
        "get_items_in_track",
        {"track_type": track_type, "track_index": track_index},
        meta["timeout"],
    )
    if items_exit != EXIT_OK:
        return _emit(
            _envelope(
                ok=False,
                tool="for-each",
                error=items_res,
                next_actions=_suggest_next_actions("for-each", a_action, items_exit, items_res),
            ),
            json_mode=json_mode,
            exit_code=items_exit,
        )

    raw_items = (_unwrap(items_res) or {}).get("items") or []
    total_items = len(raw_items or [])
    upper = total_items - 1 if to_item is None else min(to_item, total_items - 1)
    indices = [idx for idx in range(from_item, upper + 1)] if total_items > 0 and upper >= from_item else []

    steps = [
        {
            "tool": a_tool,
            "action": a_action,
            "params": {
                **base_params,
                "track_type": track_type,
                "track_index": track_index,
                "item_index": idx,
            },
        }
        for idx in indices
    ]

    if meta["dry_run"]:
        return _emit(
            _envelope(
                ok=True,
                tool="for-each",
                action=f"{a_tool}.{a_action}",
                dry_run=True,
                data={
                    "validated": True,
                    "track_type": track_type,
                    "track_index": track_index,
                    "matched_count": len(steps),
                    "snapshot_planned": snapshot,
                    "steps": steps,
                },
            ),
            json_mode=json_mode,
            exit_code=EXIT_OK,
        )

    if not steps:
        return _emit(
            _envelope(
                ok=True,
                tool="for-each",
                action=f"{a_tool}.{a_action}",
                data={"matched_count": 0, "executed": 0, "results": []},
            ),
            json_mode=json_mode,
            exit_code=EXIT_OK,
        )

    plan = _validate_batch_steps(registry, steps)
    report, exit_code, next_actions = _run_steps(
        registry, plan, snapshot_reason=f"davinci-resolve-cli for-each {a_tool}.{a_action} --snapshot" if snapshot else None,
        continue_on_error=continue_on_error, timeout=meta["timeout"])
    for entry in report["results"]:
        entry["item_index"] = plan[entry["index"]][2]["item_index"]
    payload = {"target": f"{a_tool}.{a_action}", "track_type": track_type, "track_index": track_index,
               "matched_count": report.pop("total"), **report}
    ok = exit_code == EXIT_OK
    return _emit(
        _envelope(ok=ok, tool="for-each", action=f"{a_tool}.{a_action}",
                  data=payload if ok else None, error=None if ok else payload, next_actions=next_actions),
        json_mode=json_mode,
        exit_code=exit_code,
    )


_SUPPORTED_API_OBJECTS = (
    "resolve",
    "project_manager",
    "project",
    "media_pool",
    "media_storage",
    "current_folder",
    "timeline",
    "gallery",
    "timeline_item",
)


def _resolve_live_api_object(
    obj_name: str,
    *,
    track_type: str = "video",
    track_index: int = 1,
    item_index: int = 0,
) -> Tuple[Optional[Any], Optional[str]]:
    """Resolve a live DaVinci Resolve Scripting API handle by name."""
    with contextlib.redirect_stdout(sys.stderr):
        import src.server as server_module

    resolve = server_module.get_resolve()
    if resolve is None:
        return None, "DaVinci Resolve is not connected"
    if obj_name == "resolve":
        return resolve, None
    if obj_name == "media_storage":
        return resolve.GetMediaStorage(), None
    pm = resolve.GetProjectManager()
    if obj_name == "project_manager":
        return pm, None
    project = pm.GetCurrentProject() if pm else None
    if obj_name == "project":
        return project, None if project else "No current project"
    if project is None:
        return None, "No current project"
    if obj_name == "media_pool":
        return project.GetMediaPool(), None
    if obj_name == "current_folder":
        mp = project.GetMediaPool()
        return (mp.GetCurrentFolder() if mp else None), None
    if obj_name == "gallery":
        return project.GetGallery(), None
    timeline = project.GetCurrentTimeline()
    if obj_name == "timeline":
        return timeline, None if timeline else "No current timeline"
    if obj_name == "timeline_item":
        if timeline is None:
            return None, "No current timeline"
        items = timeline.GetItemListInTrack(track_type, track_index) or []
        if item_index < 0 or item_index >= len(items):
            return None, f"Timeline item index {item_index} out of range for {track_type} track {track_index}"
        return items[item_index], None
    return None, f"Unsupported object {obj_name!r}. Valid: {', '.join(_SUPPORTED_API_OBJECTS)}"


_USAGE["api"] = (
    "Usage:\n"
    "  davinci-resolve-cli api methods <object> [--pattern REGEX] "
    "[--track-type video] [--track-index 1] [--item-index 0] [--json]\n"
    f"Objects: {', '.join(_SUPPORTED_API_OBJECTS)}\n"
    "Lists what the connected Resolve build exposes. It does not call anything:\n"
    "use a tool action (davinci-resolve-cli search <query>) to do work.\n"
)


def _cmd_api(args: List[str], json_mode: bool) -> int:
    """List the methods a live Resolve object has on the connected build. Read-only.

    There is deliberately no way to CALL one from here. Every operation this
    project performs is a typed tool action, because that is what safe mode, the
    confirmation gates, the audit log and output-path confinement are attached
    to. A generic "call this method with these arguments" goes around all of
    them and cannot be risk-rated at all. A Resolve method with no tool action
    is a missing action: open an issue or a PR for it.
    """
    if not args:
        return _print_usage("api", json_mode)

    subcmd = args[0]
    if subcmd == "call":
        return _emit(
            _envelope(
                ok=False,
                tool="api",
                error={
                    "code": "RAW_API_CALL_NOT_OFFERED",
                    "message": (
                        "This CLI does not call Resolve API methods directly: a raw call would skip safe mode, "
                        "the confirmation gates, the audit log and output-path confinement. Use a tool action."
                    ),
                },
                next_actions=["davinci-resolve-cli search <query> --json", "davinci-resolve-cli tools --json"],
            ),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )
    if subcmd != "methods":
        return _emit(
            _envelope(ok=False, tool="api", error=f"Unknown api subcommand {subcmd!r}. Use 'methods'."),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )
    if len(args) < 2:
        return _emit(
            _envelope(ok=False, tool="api", error="Missing <object>. Run 'davinci-resolve-cli api --help'."),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    obj_name = args[1]
    if obj_name not in _SUPPORTED_API_OBJECTS:
        return _emit(
            _envelope(
                ok=False,
                tool="api",
                error=f"Unknown object {obj_name!r}. Valid: {', '.join(_SUPPORTED_API_OBJECTS)}",
            ),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    from src.utils.caller_regex import find_spans

    pattern: Optional[str] = None
    track_type = "video"
    track_index = 1
    item_index = 0
    tail = args[2:]
    try:
        i = 0
        while i < len(tail):
            tok = tail[i]
            name, has_value, inline = tok.partition("=")
            if name in ("--pattern", "--track-type", "--track-index", "--item-index"):
                value = inline if has_value else _next_val(tail, i, name)
                if not has_value:
                    i += 1
                if name == "--pattern":
                    pattern = value
                elif name == "--track-type":
                    track_type = value
                elif name == "--track-index":
                    track_index = int(value)
                else:
                    item_index = int(value)
            elif tok in ("--json", "--human"):
                pass
            else:
                raise ValueError(f"Unknown flag {tok!r}")
            i += 1
        if pattern:
            find_spans(pattern, [], first_only=True)  # report a broken pattern before connecting to Resolve
    except ValueError as exc:
        return _emit(_envelope(ok=False, tool="api", error=str(exc)), json_mode=json_mode, exit_code=EXIT_USAGE)

    target_obj, err = _resolve_live_api_object(
        obj_name,
        track_type=track_type,
        track_index=track_index,
        item_index=item_index,
    )
    if target_obj is None:
        code = EXIT_NOT_CONNECTED if err == "DaVinci Resolve is not connected" else EXIT_NOT_FOUND
        return _emit(
            _envelope(
                ok=False,
                tool="api",
                action=f"{obj_name}.methods",
                error=err,
                next_actions=["davinci-resolve-cli status --json"] if code == EXIT_NOT_CONNECTED else [],
            ),
            json_mode=json_mode,
            exit_code=code,
        )

    from src.utils.resolve_bridge_client import BridgeProxy
    from src.utils.resolve_probe import has_method

    if isinstance(target_obj, BridgeProxy):
        # dir() of a proxy shows the proxy's own helpers, not what Resolve offers.
        methods = sorted(target_obj._methods(refresh=True))
    else:
        methods = sorted(
            name for name in dir(target_obj)
            if not name.startswith("_") and has_method(target_obj, name)
        )
    if pattern:
        try:
            spans = find_spans(pattern, methods, first_only=True)
        except ValueError as exc:
            return _emit(_envelope(ok=False, tool="api", error=str(exc)), json_mode=json_mode, exit_code=EXIT_USAGE)
        methods = [m for m, found in zip(methods, spans) if found]
    return _emit(
        _envelope(ok=True, tool="api", action=f"{obj_name}.methods",
                  data={"object": obj_name, "count": len(methods), "methods": methods}),
        json_mode=json_mode,
        exit_code=EXIT_OK,
    )


def _describe_action(tool_name: str, tool_spec: ToolSpec, action_spec: ActionSpec, json_mode: bool) -> int:
    describe_payload = action_spec.to_dict(tool_name)
    if tool_spec.conventions:
        describe_payload["conventions"] = list(tool_spec.conventions)
    return _emit(
        _envelope(ok=True, tool=tool_name, action=action_spec.name, data=describe_payload),
        json_mode=json_mode,
        exit_code=EXIT_OK,
    )


def _changes_something(tool_name: str, action_name: str) -> bool:
    from src.utils.destructive_hook import DESTRUCTIVE_ACTIONS_BY_TOOL

    return action_name in DESTRUCTIVE_ACTIONS_BY_TOOL.get(tool_name, frozenset())


def _execute_action(
    registry: Dict[str, ToolSpec],
    tool_name: str,
    tool_spec: ToolSpec,
    action_name: str,
    tail_args: List[str],
    default_json: bool,
) -> int:
    """Parse flags, validate inputs/safety rails, invoke the tool, and emit structured output."""
    action_spec = tool_spec.actions[action_name]
    documented = _documented(action_spec)
    fallback_json = _wants_json(tail_args, default_json)
    try:
        meta, params = _parse_action_flags(tail_args)
        if not meta["describe"]:
            _check_param_names(action_spec, params)
            if meta["if_not_exists"] and (tool_name, action_name) not in _IDEMPOTENT_CHECKS:
                supported = ", ".join(" ".join(pair) for pair in _IDEMPOTENT_CHECKS)
                raise UsageError(f"--if-not-exists works only with: {supported}")
    except Exception as exc:
        return _emit(
            _envelope(ok=False, tool=tool_name, action=action_name, error=str(exc)),
            json_mode=fallback_json,
            exit_code=EXIT_USAGE,
        )

    json_mode = default_json if meta["json_override"] is None else bool(meta["json_override"])
    if meta["describe"]:
        return _describe_action(tool_name, tool_spec, action_spec, json_mode)

    if meta["fields"] and "fields" in documented:
        # Here `fields` chooses what is written. Trimming the output with it instead
        # would write every field and show only the ones that were asked for.
        params.setdefault("fields", meta["fields"])
        meta["fields"] = None

    missing = _missing_required(action_spec.required, params)
    if missing:
        return _emit(
            _envelope(
                ok=False,
                tool=tool_name,
                action=action_name,
                dry_run=meta["dry_run"],
                error=f"Missing required parameter(s): {', '.join(missing)}",
                next_actions=[f"davinci-resolve-cli {tool_name} {action_name} --describe"],
            ),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    if meta["yes"]:
        if "confirm" in documented:
            params.setdefault("confirm", True)
        if "force" in documented:
            params.setdefault("force", True)

    if meta["if_not_exists"] and not meta["dry_run"]:
        existing, problem, exit_code = _check_already_exists(registry, tool_name, action_name, params)
        if problem is not None:
            return _emit(
                _envelope(ok=False, tool=tool_name, action=action_name, error=problem,
                          next_actions=_suggest_next_actions(tool_name, action_name, exit_code, problem)),
                json_mode=json_mode,
                exit_code=exit_code,
            )
        if existing is not None:
            return _emit(
                _envelope(ok=True, tool=tool_name, action=action_name, data=existing),
                json_mode=json_mode,
                exit_code=EXIT_OK,
            )

    if meta["dry_run"]:
        if "dry_run" in documented:
            params["dry_run"] = True
        else:
            return _emit(
                _envelope(
                    ok=True,
                    tool=tool_name,
                    action=action_name,
                    dry_run=True,
                    data={
                        "validated": True,
                        "would_call": {"tool": tool_name, "action": action_name, "params": params},
                    },
                ),
                json_mode=json_mode,
                exit_code=EXIT_OK,
            )

    result, exit_code = _call(tool_spec, action_name, params, meta["timeout"])
    ok = exit_code == EXIT_OK
    pagination: Optional[Dict[str, Any]] = None
    out_data = result if ok else None
    warnings: List[str] = []
    ignored = _unwrap(result).get("ignored_params") if ok and isinstance(_unwrap(result), dict) else None
    if ignored:
        warnings.append(f"{tool_name}.{action_name} does not read: {', '.join(map(str, ignored))}")
    error = None if ok else result
    if ok:
        try:
            out_data, pagination = _apply_output_transforms(
                result,
                fields=meta["fields"],
                limit=meta["limit"],
                offset=meta["offset"],
                pick=meta["pick"],
            )
        except KeyError as exc:
            # The action has run. An edit reported as a usage error would be run again.
            out_data, pagination, problem = result, None, f"--pick error: {exc}"
            if _changes_something(tool_name, action_name):
                warnings.append(f"{problem}. The action itself succeeded; its whole result is shown.")
            else:
                ok, exit_code, error = False, EXIT_USAGE, problem

    return _emit(
        _envelope(
            ok=ok,
            tool=tool_name,
            action=action_name,
            dry_run=meta["dry_run"],
            data=out_data,
            error=error,
            next_actions=[] if ok else _suggest_next_actions(tool_name, action_name, exit_code, result, params),
            pagination=pagination,
            warnings=warnings,
        ),
        json_mode=json_mode,
        exit_code=exit_code,
    )


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint."""
    args = list(sys.argv[1:] if argv is None else argv)
    json_mode = _wants_json(args, not sys.stdout.isatty())
    try:
        return _dispatch(args, json_mode)
    except UsageError as exc:
        return _emit(_envelope(ok=False, error=str(exc)), json_mode=json_mode, exit_code=EXIT_USAGE)
    except resolve_gate.ResolveGateBusy as exc:
        return _emit(_envelope(ok=False, error={"code": "RESOLVE_BUSY", "message": str(exc)}),
                     json_mode=json_mode, exit_code=EXIT_ERROR)
    except BrokenPipeError:
        raise
    except Exception as exc:
        return _emit(
            _envelope(ok=False, error={"code": "UNEXPECTED_ERROR", "message": f"{type(exc).__name__}: {exc}"}),
            json_mode=json_mode,
            exit_code=EXIT_ERROR,
        )


def _dispatch(args: List[str], json_mode: bool) -> int:
    default_json = not sys.stdout.isatty()
    # Anywhere on the line, and before anything else is looked at: someone who typed
    # --help after an edit command must not get the edit.
    wants_help = any(a in ("-h", "--help") for a in args)
    words = [a for a in args if a not in ("-h", "--help", "--json", "--human")] if wants_help else args
    if wants_help and words and words[0] in _USAGE:
        return _print_usage(words[0], json_mode)

    if not words or (wants_help and words[0].startswith("-")):
        if "--json" in args:
            return _emit(
                _envelope(ok=True, data={"help": _root_help(), "aliases": list(ALIASES)}),
                json_mode=True,
                exit_code=EXIT_OK,
            )
        sys.stdout.write(_root_help())
        return EXIT_OK

    if args[0] == "--version":
        ver = _read_package_version()
        if json_mode:
            return _emit(_envelope(ok=True, data={"version": ver}), json_mode=True, exit_code=EXIT_OK)
        sys.stdout.write(f"davinci-resolve-cli {ver}\n")
        return EXIT_OK

    if args[0] == "doctor":
        _no_options("doctor", args[1:])
        return _cmd_doctor(json_mode)

    args = words
    # Built from the server itself on every run, so it cannot disagree with it.
    try:
        registry = build_registry()
    except ImportError as exc:
        # The server's dependencies live in the managed install's environment.
        # Run with any other Python and the import fails; say what to do
        # instead of printing a traceback where JSON was expected.
        return _emit(
            _envelope(
                ok=False,
                error={
                    "code": "DEPENDENCIES_MISSING",
                    "message": (
                        f"The server's Python dependencies are not available to this interpreter ({exc}). "
                        "Run 'npx davinci-resolve-mcp setup' once, then start the CLI as "
                        "'davinci-resolve-cli' or 'davinci-resolve-mcp cli' so it uses that install."
                    ),
                },
                next_actions=["npx davinci-resolve-mcp setup"],
            ),
            json_mode=json_mode,
            exit_code=EXIT_ERROR,
        )
    except RuntimeError as exc:
        from src.utils.destructive_hook import SafetyNotInstalled

        if not isinstance(exc, SafetyNotInstalled):
            raise
        # The safety layer did not install: run nothing rather than run unguarded.
        return _emit(
            _envelope(ok=False, error={"code": "SAFETY_NOT_INSTALLED", "message": str(exc)}),
            json_mode=json_mode,
            exit_code=EXIT_ERROR,
        )

    if args[0] == "tools":
        _no_options("tools", args[1:])
        return _cmd_tools(registry, json_mode)

    if args[0] == "inspect":
        _no_options("inspect", args[1:])
        return _cmd_inspect(registry, json_mode)

    if args[0] == "capabilities":
        _no_options("capabilities", args[1:])
        with _RESOLVE_GATE:
            return _cmd_capabilities(registry, json_mode)

    if args[0] == "search":
        return _cmd_search(registry, args[1:], json_mode)

    if args[0] == "openapi":
        return _cmd_openapi(registry, args[1:], json_mode)

    if args[0] == "batch":
        return _cmd_batch(registry, args[1:], json_mode)

    if args[0] == "for-each":
        return _cmd_for_each(registry, args[1:], json_mode)

    if args[0] == "ai-status":
        return _cmd_ai_status(args[1:], json_mode)

    if args[0] == "api":
        with _RESOLVE_GATE:
            return _cmd_api(args[1:], json_mode)

    if args[0] in ALIASES:
        alias_tool, alias_action, _ = ALIASES[args[0]]
        args = [alias_tool, alias_action, *args[1:]]

    tool_name = args[0]
    if tool_name not in registry:
        return _emit(
            _envelope(
                ok=False,
                tool=tool_name,
                error=f"Unknown tool {tool_name!r}. Run 'davinci-resolve-cli tools' to list valid tools.",
                next_actions=["davinci-resolve-cli tools --json"],
            ),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    tool_spec = registry[tool_name]
    if wants_help and len(args) > 1 and args[1] in tool_spec.actions:
        return _describe_action(tool_name, tool_spec, tool_spec.actions[args[1]], json_mode)
    if wants_help or len(args) < 2 or args[1] == "actions":
        return _cmd_tool_help(tool_name, tool_spec, json_mode)

    action_name = args[1]
    if action_name not in tool_spec.actions:
        return _emit(
            _envelope(
                ok=False,
                tool=tool_name,
                action=action_name,
                error=f"Unknown action {action_name!r} for tool {tool_name!r}.",
                next_actions=[f"davinci-resolve-cli {tool_name} --help --json"],
            ),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    return _execute_action(registry, tool_name, tool_spec, action_name, args[2:], default_json)


if __name__ == "__main__":
    raise SystemExit(main())
