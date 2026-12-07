"""Agent-friendly CLI alternative to the DaVinci Resolve MCP server.

Exposes all compound tools and actions from ``src.server`` directly over the
command line with predictable JSON output, strict stdout/stderr separation,
semantic exit codes, ``--dry-run`` safety validation, ``--describe`` schema
introspection, and ``openapi`` specification export.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_CONNECTED = 3
EXIT_NOT_FOUND = 4
EXIT_BLOCKED = 5
EXIT_TIMEOUT = 124

_ACTION_LINE_RE = re.compile(
    r"^\s{2,}([a-z0-9_]+)\(([^)]*)\)(?:\s*->\s*([^—\n]+?))?(?:\s+—\s+(.*))?$"
)

# Ergonomic shortcuts mapping friendly verbs to (tool, action) pairs.
ALIASES: Dict[str, Tuple[str, str, str]] = {
    "status": ("resolve_control", "runtime_mode", "Show Resolve runtime and connection status."),
    "reframe": ("timeline_item_color", "smart_reframe", "Apply Smart Reframe to a timeline item."),
    "timeline-new": ("media_pool", "create_timeline", "Create a new empty timeline."),
    "render-start": ("render", "start", "Start rendering queued jobs."),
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


SCHEMA_CACHE_PATH = Path(__file__).resolve().parent / "utils" / "cli_schema_cache.json"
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

    return server_module, TOOL_ACTIONS


def _parse_action_params(raw_params: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Split an action signature's parameter list into required and optional names."""
    if not raw_params.strip():
        return (), ()
    required: List[str] = []
    optional: List[str] = []
    for token in raw_params.split(","):
        cleaned = token.strip()
        if not cleaned or cleaned == "...":
            continue
        if cleaned.endswith("?"):
            opt_name = cleaned[:-1].strip()
            if opt_name and opt_name != "...":
                optional.append(opt_name)
        elif "=" in cleaned:
            opt_name = cleaned.split("=", 1)[0].strip()
            if opt_name and opt_name != "...":
                optional.append(opt_name)
        else:
            required.append(cleaned)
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


def _registry_to_cache_dict(registry: Dict[str, ToolSpec]) -> Dict[str, Any]:
    """Serialize registry metadata for fast startup without importing src.server."""
    tools_obj: Dict[str, Any] = {}
    for name, spec in sorted(registry.items()):
        tools_obj[name] = {
            "summary": spec.summary,
            "conventions": list(spec.conventions),
            "actions": {
                a_name: {
                    "required": list(a.required),
                    "optional": list(a.optional),
                    "returns": a.returns,
                    "note": a.note,
                }
                for a_name, a in sorted(spec.actions.items())
            },
        }
    return {"version": _read_package_version(), "tools": tools_obj}


def write_schema_cache(
    registry: Optional[Dict[str, ToolSpec]] = None,
    cache_path: Optional[Path] = None,
) -> Path:
    """Write lightweight CLI schema cache to disk."""
    reg = registry if registry is not None else build_registry()
    payload = _registry_to_cache_dict(reg)
    target = cache_path or SCHEMA_CACHE_PATH
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target


def build_metadata_registry(*, use_cache: bool = True) -> Dict[str, ToolSpec]:
    """Load tool metadata from cache when fresh, falling back to build_registry()."""
    if use_cache and SCHEMA_CACHE_PATH.exists():
        try:
            cached = json.loads(SCHEMA_CACHE_PATH.read_text(encoding="utf-8"))
            if cached.get("version") == _read_package_version() and isinstance(cached.get("tools"), dict):
                reg: Dict[str, ToolSpec] = {}
                for t_name, t_data in cached["tools"].items():
                    actions = {
                        a_name: ActionSpec(
                            name=a_name,
                            required=tuple(a_info.get("required") or ()),
                            optional=tuple(a_info.get("optional") or ()),
                            returns=str(a_info.get("returns") or ""),
                            note=str(a_info.get("note") or ""),
                        )
                        for a_name, a_info in (t_data.get("actions") or {}).items()
                    }
                    reg[t_name] = ToolSpec(
                        name=t_name,
                        summary=str(t_data.get("summary") or ""),
                        actions=actions,
                        conventions=tuple(t_data.get("conventions") or ()),
                    )
                if reg:
                    return reg
        except Exception:
            pass
    return build_registry()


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


def _coerce_value(raw: str) -> Any:
    """Coerce CLI flag values into bool, int, float, JSON, or string."""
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
    if re.fullmatch(r"-?\d+", raw):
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


def _parse_action_flags(tokens: List[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Parse ``--params``, ``--dry-run``, ``--yes``, ``--json``, ``--human``, and ``--key value`` flags."""
    meta: Dict[str, Any] = {
        "dry_run": False,
        "yes": False,
        "json_override": None,
        "describe": False,
        "help": False,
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
        if tok in ("-h", "--help"):
            meta["help"] = True
        elif tok == "--describe":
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
            limit_val = int(raw_l)
            if limit_val < 1:
                raise ValueError("--limit must be >= 1")
            meta["limit"] = limit_val
        elif tok == "--offset" or tok.startswith("--offset="):
            raw_o = tok.split("=", 1)[1] if "=" in tok else _next_val(tokens, i, "--offset")
            if "=" not in tok:
                i += 1
            offset_val = int(raw_o)
            if offset_val < 0:
                raise ValueError("--offset must be >= 0")
            meta["offset"] = offset_val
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
            timeout_val = float(raw_t)
            if timeout_val <= 0:
                raise ValueError("--timeout must be greater than 0")
            meta["timeout"] = timeout_val
        elif tok == "--params" or tok.startswith("--params="):
            raw_json = tok.split("=", 1)[1] if "=" in tok else _next_val(tokens, i, "--params")
            if "=" not in tok:
                i += 1
            if raw_json == "-":
                raw_json = sys.stdin.read()
            loaded = json.loads(raw_json)
            if not isinstance(loaded, dict):
                raise ValueError("--params must decode to a JSON object")
            params.update(loaded)
        elif tok.startswith("--"):
            if "=" in tok:
                key, val = tok[2:].split("=", 1)
                params[key.replace("-", "_")] = _coerce_value(val)
            else:
                key = tok[2:].replace("-", "_")
                if i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
                    params[key] = _coerce_value(tokens[i + 1])
                    i += 1
                else:
                    params[key] = True
        else:
            raise ValueError(f"Unexpected positional argument: {tok!r}. Use --flag value or --params '{{...}}'.")
        i += 1
    return meta, params


def _next_val(tokens: List[str], idx: int, flag: str) -> str:
    if idx + 1 >= len(tokens):
        raise ValueError(f"Missing value after {flag}")
    return tokens[idx + 1]


def _classify_exit_code(result: Any) -> int:
    """Map a tool result dictionary to a semantic CLI exit code."""
    if not isinstance(result, dict):
        return EXIT_OK
    if result.get("success", True) and not result.get("error"):
        return EXIT_OK
    err_obj = result.get("error") if isinstance(result.get("error"), dict) else result
    category = str(err_obj.get("category") or result.get("category") or "").lower()
    code = str(err_obj.get("code") or result.get("code") or "").lower()
    err_text = str(err_obj.get("message") or result.get("error") or "").lower()
    if category == "not_connected" or "not_connected" in code or "bridge_unavailable" in code:
        return EXIT_NOT_CONNECTED
    if category == "not_found" or "not found" in err_text:
        return EXIT_NOT_FOUND
    if (
        result.get("confirm_token")
        or result.get("requires_confirmation")
        or "confirm" in category
        or "blocked" in category
    ):
        return EXIT_BLOCKED
    if category in ("validation", "invalid_argument") or "missing required" in err_text:
        return EXIT_USAGE
    return EXIT_ERROR


def _emit(
    payload: Dict[str, Any],
    *,
    json_mode: bool,
    exit_code: int,
) -> int:
    if json_mode:
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n")
    else:
        if payload.get("status") == "ok":
            sys.stdout.write(json.dumps(payload.get("data"), indent=2, ensure_ascii=False, default=str) + "\n")
        else:
            sys.stderr.write(f"Error ({exit_code}): {payload.get('error')}\n")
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
        "  davinci-resolve-cli refresh-schema [--json]\n"
        "  davinci-resolve-cli <tool> --help\n"
        "  davinci-resolve-cli <tool> <action> --describe\n"
        "  davinci-resolve-cli <tool> <action> [--flag value ...] [--params JSON|-] [--fields a,b] [--limit N] [--offset N] [--pick path] [--if-not-exists] [--dry-run] [--yes] [--json]\n"
        "  davinci-resolve-cli batch [--file PATH | --stdin] [--snapshot] [--continue-on-error] [--dry-run] [--yes]\n"
        "  davinci-resolve-cli for-each <tool> <action> [--track-type video|audio|subtitle] [--track-index N] [--from-item N] [--to-item N] [--snapshot] [--continue-on-error] [--dry-run] [--yes]\n"
        "  davinci-resolve-cli ai-status [--job reframe|transcribe|subtitles|scene_cuts|slate|quick_export|all] [--watch] [--interval SEC] [--timeout SEC] [--json]\n"
        "  davinci-resolve-cli api <call|methods> <object> [method] [--args JSON] [--dry-run] [--yes]\n"
        "  davinci-resolve-cli openapi [--out FILE]\n\n"
        "Shortcuts:\n"
        f"{alias_lines}\n\n"
        "Exit codes:\n"
        "  0   Success\n"
        "  1   General/application error\n"
        "  2   Invalid usage, syntax, or missing required parameter\n"
        "  3   DaVinci Resolve not running or bridge disconnected\n"
        "  4   Target resource not found\n"
        "  5   Blocked by safety/confirmation gate (retry with --yes)\n"
        "  124 Timeout\n"
    )


def _wants_json(args: List[str], default_json: bool) -> bool:
    """Resolve consistent JSON output preference from CLI flags and TTY state."""
    if "--json" in args:
        return True
    if "--human" in args:
        return False
    return default_json


def _suggest_next_actions(tool: str, action: str, exit_code: int, result: Any) -> List[str]:
    """Build actionable CLI follow-up commands for common error exit codes."""
    if exit_code == EXIT_NOT_CONNECTED:
        return ["davinci-resolve-cli status --json"]
    if exit_code == EXIT_BLOCKED:
        if isinstance(result, dict) and result.get("confirm_token"):
            token = result["confirm_token"]
            return [f"davinci-resolve-cli {tool} {action} --confirm-token {token}"]
        return [f"davinci-resolve-cli {tool} {action} --yes"]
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


def _invoke_tool(
    spec: ToolSpec,
    action: str,
    params: Dict[str, Any],
    timeout: Optional[float] = None,
) -> Any:
    """Invoke a compound tool synchronously, guarding stdout from noisy prints."""
    with contextlib.redirect_stdout(sys.stderr):
        if spec.is_async:
            coro = spec.fn(action=action, params=params or None)
            if timeout is not None:
                coro = asyncio.wait_for(coro, timeout=timeout)
            return asyncio.run(coro)
        with _execution_timeout(timeout):
            return spec.fn(action=action, params=params or None)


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


def _cmd_openapi(registry: Dict[str, ToolSpec], args: List[str], json_mode: bool) -> int:
    """Export an OpenAPI 3.1.0 JSON specification covering all compound tools."""
    if "-h" in args or "--help" in args:
        help_text = "Usage: davinci-resolve-cli openapi [--out FILE] [--json]\n"
        if json_mode:
            return _emit(_envelope(ok=True, data={"help": help_text}), json_mode=True, exit_code=EXIT_OK)
        sys.stdout.write(help_text)
        return EXIT_OK

    out_path: Optional[str] = None
    if "--out" in args:
        idx = args.index("--out")
        if idx + 1 >= len(args):
            return _emit(
                _envelope(ok=False, error="Missing path after --out"),
                json_mode=json_mode,
                exit_code=EXIT_USAGE,
            )
        out_path = args[idx + 1]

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
_IDEMPOTENT_CHECKS: Dict[Tuple[str, str], Tuple[str, str, str, str]] = {
    ("media_pool", "create_timeline"): ("timeline", "list", "timelines", "name"),
    ("project_manager_folders", "create"): ("project_manager_folders", "list", "folders", "name"),
    ("gallery", "create_still_album"): ("gallery", "get_still_albums", "albums", "name"),
}


def _check_already_exists(
    registry: Dict[str, ToolSpec],
    tool_name: str,
    action_name: str,
    params: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Return existing resource metadata when --if-not-exists finds a matching name."""
    spec_info = _IDEMPOTENT_CHECKS.get((tool_name, action_name))
    if not spec_info:
        return None
    list_tool, list_action, list_key, name_param = spec_info
    target_name = params.get(name_param)
    if not target_name or list_tool not in registry:
        return None
    res = _invoke_tool(registry[list_tool], list_action, {})
    if not isinstance(res, dict) or not res.get("success", True):
        return None
    items = res.get(list_key) or []
    for item in items:
        item_name = item.get("name") if isinstance(item, dict) else str(item)
        if item_name == target_name:
            return {"already_exists": True, "skipped": True, "name": target_name, "existing": item}
    return None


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


def _validate_batch_steps(
    registry: Dict[str, ToolSpec],
    steps: List[Dict[str, Any]],
    *,
    force_yes: bool,
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Validate all batch steps upfront before executing anything."""
    validated: List[Tuple[str, str, Dict[str, Any]]] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Step #{idx}: must be an object")
        t_name = step.get("tool")
        a_name = step.get("action")
        if t_name in ALIASES and not a_name:
            t_name, a_name, _ = ALIASES[t_name]
        if not t_name or t_name not in registry:
            raise ValueError(f"Step #{idx}: unknown tool {t_name!r}")
        t_spec = registry[t_name]
        if not a_name or a_name not in t_spec.actions:
            raise ValueError(f"Step #{idx}: unknown action {a_name!r} for tool {t_name!r}")
        raw_params = step.get("params") or {}
        if not isinstance(raw_params, dict):
            raise ValueError(f"Step #{idx}: 'params' must be an object")
        p = dict(raw_params)
        act_spec = t_spec.actions[a_name]
        missing = _missing_required(act_spec.required, p)
        if missing:
            raise ValueError(f"Step #{idx} ({t_name}.{a_name}): missing required parameter(s): {', '.join(missing)}")
        if force_yes:
            known = set(act_spec.required) | set(act_spec.optional)
            if "confirm" in known:
                p.setdefault("confirm", True)
            if "force" in known:
                p.setdefault("force", True)
        validated.append((t_name, a_name, p))
    return validated


def _cmd_batch(registry: Dict[str, ToolSpec], args: List[str], json_mode: bool) -> int:
    """Execute a multi-step edit batch in one Python process with optional timeline snapshot."""
    if "-h" in args or "--help" in args:
        help_text = (
            "Usage: davinci-resolve-cli batch [--file PATH | --stdin] "
            "[--snapshot] [--continue-on-error] [--dry-run] [--yes] [--timeout SEC] [--json]\n"
        )
        if json_mode:
            return _emit(_envelope(ok=True, tool="batch", data={"help": help_text}), json_mode=True, exit_code=EXIT_OK)
        sys.stdout.write(help_text)
        return EXIT_OK

    file_path: Optional[str] = None
    use_stdin = False
    snapshot = False
    continue_on_error = False
    dry_run = False
    yes = False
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
            yes = True
        elif tok == "--timeout" or tok.startswith("--timeout="):
            raw_t = tok.split("=", 1)[1] if "=" in tok else _next_val(args, i, "--timeout")
            if "=" not in tok:
                i += 1
            timeout = float(raw_t)
            if timeout <= 0:
                return _emit(_envelope(ok=False, tool="batch", error="--timeout must be > 0"), json_mode=json_mode, exit_code=EXIT_USAGE)
        elif tok in ("--json", "--human"):
            pass
        else:
            return _emit(_envelope(ok=False, tool="batch", error=f"Unknown batch flag: {tok!r}"), json_mode=json_mode, exit_code=EXIT_USAGE)
        i += 1

    try:
        if file_path:
            raw_input = Path(file_path).read_text(encoding="utf-8")
        elif use_stdin or not sys.stdin.isatty():
            raw_input = sys.stdin.read()
        else:
            raise ValueError("Provide --file PATH or pipe JSON/NDJSON with --stdin")
        raw_steps = _parse_batch_payload(raw_input)
        plan = _validate_batch_steps(registry, raw_steps, force_yes=yes)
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

    snapshot_info: Optional[Any] = None
    if snapshot and "timeline_versioning" in registry:
        snapshot_info = _invoke_tool(
            registry["timeline_versioning"],
            "archive_current",
            {"reason": "davinci-resolve-cli batch --snapshot"},
            timeout=timeout,
        )

    results: List[Dict[str, Any]] = []
    success_count = 0
    failure_count = 0
    final_exit = EXIT_OK

    for idx, (t_name, a_name, p) in enumerate(plan):
        try:
            res = _invoke_tool(registry[t_name], a_name, p, timeout=timeout)
            step_exit = _classify_exit_code(res)
        except TimeoutError as exc:
            res = {"error": str(exc)}
            step_exit = EXIT_TIMEOUT
        except Exception as exc:
            res = {"error": str(exc)}
            step_exit = EXIT_ERROR

        step_ok = step_exit == EXIT_OK
        if step_ok:
            success_count += 1
        else:
            failure_count += 1
            if final_exit == EXIT_OK:
                final_exit = step_exit
        results.append(
            {
                "index": idx,
                "tool": t_name,
                "action": a_name,
                "status": "ok" if step_ok else "error",
                "exit_code": step_exit,
                "data": res if step_ok else None,
                "error": None if step_ok else res,
            }
        )
        if not step_ok and not continue_on_error:
            break

    batch_payload = {
        "total": len(plan),
        "executed": len(results),
        "success_count": success_count,
        "failure_count": failure_count,
        "snapshot": snapshot_info,
        "results": results,
    }
    return _emit(
        _envelope(
            ok=failure_count == 0,
            tool="batch",
            data=batch_payload if failure_count == 0 else None,
            error=None if failure_count == 0 else batch_payload,
        ),
        json_mode=json_mode,
        exit_code=final_exit,
    )


def _cmd_search(registry: Dict[str, ToolSpec], args: List[str], json_mode: bool) -> int:
    """Search across all CLI tool actions and local Resolve knowledge guides."""
    if not args or args[0] in ("-h", "--help"):
        help_text = "Usage: davinci-resolve-cli search <query> [--limit N] [--json]\n"
        if json_mode:
            return _emit(_envelope(ok=True, tool="search", data={"help": help_text}), json_mode=True, exit_code=EXIT_OK)
        sys.stdout.write(help_text)
        return EXIT_OK

    limit = 20
    terms: List[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--limit" or tok.startswith("--limit="):
            raw_l = tok.split("=", 1)[1] if "=" in tok else _next_val(args, i, "--limit")
            if "=" not in tok:
                i += 1
            limit = max(1, int(raw_l))
        elif tok in ("--json", "--human"):
            pass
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
        "schema_cache": SCHEMA_CACHE_PATH.exists(),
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


_AI_STATUS_METHODS: Dict[str, str] = {
    "reframe": "GetSmartReframeStatus",
    "transcribe": "GetTranscribeAudioStatus",
    "subtitles": "GetCreateSubtitlesFromAudioStatus",
    "scene_cuts": "GetDetectSceneCutsStatus",
    "slate": "GetAnalyzeForSlateStatus",
    "quick_export": "GetRenderWithQuickExportStatus",
}


def _is_job_in_progress(status_val: Any) -> bool:
    """Return True if a Resolve async AI/QuickExport status object reports active progress."""
    if isinstance(status_val, dict):
        if status_val.get("InProgress") is True or status_val.get("isInProgress") is True:
            return True
        state = str(status_val.get("JobStatus") or status_val.get("Status") or "").lower()
        return state in ("inprogress", "in_progress", "running", "queued", "pending")
    if isinstance(status_val, str):
        return status_val.lower() in ("inprogress", "in_progress", "running", "queued", "pending")
    return False


def _cmd_ai_status(args: List[str], json_mode: bool) -> int:
    """Query Resolve 21.2+ asynchronous AI/QuickExport job status methods (version-safe)."""
    if args and args[0] in ("-h", "--help"):
        help_text = (
            "Usage: davinci-resolve-cli ai-status "
            "[--job reframe|transcribe|subtitles|scene_cuts|slate|quick_export|all] "
            "[--watch] [--interval SEC] [--timeout SEC] [--json]\n"
        )
        if json_mode:
            return _emit(_envelope(ok=True, tool="ai-status", data={"help": help_text}), json_mode=True, exit_code=EXIT_OK)
        sys.stdout.write(help_text)
        return EXIT_OK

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
            interval = max(0.1, float(raw_i))
        elif tok == "--timeout" or tok.startswith("--timeout="):
            raw_t = tok.split("=", 1)[1] if "=" in tok else _next_val(args, i, "--timeout")
            if "=" not in tok:
                i += 1
            timeout = max(0.1, float(raw_t))
        elif tok in ("--json", "--human"):
            pass
        else:
            return _emit(_envelope(ok=False, tool="ai-status", error=f"Unknown flag {tok!r}"), json_mode=json_mode, exit_code=EXIT_USAGE)
        i += 1

    if job != "all" and job not in _AI_STATUS_METHODS:
        return _emit(
            _envelope(
                ok=False,
                tool="ai-status",
                error=f"Unknown --job {job!r}. Valid: all, {', '.join(_AI_STATUS_METHODS)}",
            ),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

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

    targets = _AI_STATUS_METHODS if job == "all" else {job: _AI_STATUS_METHODS[job]}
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
    while True:
        statuses: Dict[str, Any] = {}
        any_running = False
        for key, method_name in available.items():
            val = getattr(project_obj, method_name)()
            statuses[key] = val
            if _is_job_in_progress(val):
                any_running = True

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


def _cmd_for_each(registry: Dict[str, ToolSpec], args: List[str], json_mode: bool) -> int:
    """Apply any timeline-item action across items on a track with optional range and snapshot."""
    if not args or args[0] in ("-h", "--help"):
        help_text = (
            "Usage: davinci-resolve-cli for-each <tool> <action> "
            "[--track-type video|audio|subtitle] [--track-index N] [--from-item N] [--to-item N] "
            "[--snapshot] [--continue-on-error] [--dry-run] [--yes] [--timeout SEC] [--flag val ...]\n"
        )
        if json_mode:
            return _emit(_envelope(ok=True, tool="for-each", data={"help": help_text}), json_mode=True, exit_code=EXIT_OK)
        sys.stdout.write(help_text)
        return EXIT_OK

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
            track_index = int(raw_ti)
        elif tok == "--from-item" or tok.startswith("--from-item="):
            raw_fi = tok.split("=", 1)[1] if "=" in tok else _next_val(rest, i, "--from-item")
            if "=" not in tok:
                i += 1
            from_item = max(0, int(raw_fi))
        elif tok == "--to-item" or tok.startswith("--to-item="):
            raw_ti2 = tok.split("=", 1)[1] if "=" in tok else _next_val(rest, i, "--to-item")
            if "=" not in tok:
                i += 1
            to_item = int(raw_ti2)
        elif tok == "--snapshot":
            snapshot = True
        elif tok == "--continue-on-error":
            continue_on_error = True
        else:
            passthrough.append(tok)
        i += 1

    try:
        meta, base_params = _parse_action_flags(passthrough)
    except Exception as exc:
        return _emit(_envelope(ok=False, tool="for-each", error=str(exc)), json_mode=json_mode, exit_code=EXIT_USAGE)

    items_res = _invoke_tool(
        registry["timeline"],
        "get_items_in_track",
        {"track_type": track_type, "track_index": track_index},
        timeout=meta["timeout"],
    )
    items_exit = _classify_exit_code(items_res)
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

    raw_items = items_res.get("items") if isinstance(items_res, dict) else []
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

    plan = _validate_batch_steps(registry, steps, force_yes=meta["yes"])
    snapshot_info: Optional[Any] = None
    if snapshot and "timeline_versioning" in registry:
        snapshot_info = _invoke_tool(
            registry["timeline_versioning"],
            "archive_current",
            {"reason": f"davinci-resolve-cli for-each {a_tool}.{a_action} --snapshot"},
            timeout=meta["timeout"],
        )

    results: List[Dict[str, Any]] = []
    success_count = 0
    failure_count = 0
    final_exit = EXIT_OK
    for idx, (t_name, act_name, p) in enumerate(plan):
        try:
            res = _invoke_tool(registry[t_name], act_name, p, timeout=meta["timeout"])
            step_exit = _classify_exit_code(res)
        except TimeoutError as exc:
            res = {"error": str(exc)}
            step_exit = EXIT_TIMEOUT
        except Exception as exc:
            res = {"error": str(exc)}
            step_exit = EXIT_ERROR
        step_ok = step_exit == EXIT_OK
        if step_ok:
            success_count += 1
        else:
            failure_count += 1
            if final_exit == EXIT_OK:
                final_exit = step_exit
        results.append({
            "item_index": p["item_index"],
            "status": "ok" if step_ok else "error",
            "exit_code": step_exit,
            "data": res if step_ok else None,
            "error": None if step_ok else res,
        })
        if not step_ok and not continue_on_error:
            break

    payload = {
        "target": f"{a_tool}.{a_action}",
        "track_type": track_type,
        "track_index": track_index,
        "matched_count": len(plan),
        "executed": len(results),
        "success_count": success_count,
        "failure_count": failure_count,
        "snapshot": snapshot_info,
        "results": results,
    }
    return _emit(
        _envelope(
            ok=failure_count == 0,
            tool="for-each",
            action=f"{a_tool}.{a_action}",
            data=payload if failure_count == 0 else None,
            error=None if failure_count == 0 else payload,
        ),
        json_mode=json_mode,
        exit_code=final_exit,
    )


_DESTRUCTIVE_API_PREFIXES = ("Delete", "Remove", "Reset", "Quit", "Close", "Stop")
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


def _cmd_api(args: List[str], json_mode: bool) -> int:
    """Version-safe direct bridge to Resolve scripting API methods (including 21.1/21.2.1 additions)."""
    if not args or args[0] in ("-h", "--help"):
        help_text = (
            "Usage:\n"
            "  davinci-resolve-cli api methods <object> [--pattern REGEX] [--json]\n"
            "  davinci-resolve-cli api call <object> <method> [--args JSON_ARRAY] "
            "[--track-type video] [--track-index 1] [--item-index 0] [--dry-run] [--yes] [--json]\n"
            f"Objects: {', '.join(_SUPPORTED_API_OBJECTS)}\n"
        )
        if json_mode:
            return _emit(_envelope(ok=True, tool="api", data={"help": help_text}), json_mode=True, exit_code=EXIT_OK)
        sys.stdout.write(help_text)
        return EXIT_OK

    subcmd = args[0]
    if subcmd not in ("methods", "call"):
        return _emit(
            _envelope(ok=False, tool="api", error=f"Unknown api subcommand {subcmd!r}. Use 'methods' or 'call'."),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    if len(args) < 2 or (subcmd == "call" and len(args) < 3):
        return _emit(
            _envelope(ok=False, tool="api", error="Missing <object> or <method>. Run 'davinci-resolve-cli api --help'."),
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

    method_name = args[2] if subcmd == "call" else None
    tail = args[3:] if subcmd == "call" else args[2:]

    pattern: Optional[str] = None
    call_args: List[Any] = []
    track_type = "video"
    track_index = 1
    item_index = 0
    dry_run = False
    yes = False

    i = 0
    while i < len(tail):
        tok = tail[i]
        if tok == "--pattern" or tok.startswith("--pattern="):
            pattern = tok.split("=", 1)[1] if "=" in tok else _next_val(tail, i, "--pattern")
            if "=" not in tok:
                i += 1
        elif tok == "--args" or tok.startswith("--args="):
            raw_a = tok.split("=", 1)[1] if "=" in tok else _next_val(tail, i, "--args")
            if "=" not in tok:
                i += 1
            decoded = json.loads(raw_a)
            if not isinstance(decoded, list):
                return _emit(_envelope(ok=False, tool="api", error="--args must be a JSON array"), json_mode=json_mode, exit_code=EXIT_USAGE)
            call_args = decoded
        elif tok == "--track-type" or tok.startswith("--track-type="):
            track_type = tok.split("=", 1)[1] if "=" in tok else _next_val(tail, i, "--track-type")
            if "=" not in tok:
                i += 1
        elif tok == "--track-index" or tok.startswith("--track-index="):
            raw_ti = tok.split("=", 1)[1] if "=" in tok else _next_val(tail, i, "--track-index")
            if "=" not in tok:
                i += 1
            track_index = int(raw_ti)
        elif tok == "--item-index" or tok.startswith("--item-index="):
            raw_ii = tok.split("=", 1)[1] if "=" in tok else _next_val(tail, i, "--item-index")
            if "=" not in tok:
                i += 1
            item_index = int(raw_ii)
        elif tok == "--dry-run":
            dry_run = True
        elif tok in ("--yes", "--force", "-y"):
            yes = True
        elif tok in ("--json", "--human"):
            pass
        else:
            return _emit(_envelope(ok=False, tool="api", error=f"Unknown flag {tok!r}"), json_mode=json_mode, exit_code=EXIT_USAGE)
        i += 1

    if subcmd == "call" and method_name and method_name.startswith(_DESTRUCTIVE_API_PREFIXES) and not yes and not dry_run:
        return _emit(
            _envelope(
                ok=False,
                tool="api",
                action=f"{obj_name}.{method_name}",
                error=f"Destructive API call {obj_name}.{method_name} requires --yes (or preview with --dry-run).",
                next_actions=[f"davinci-resolve-cli api call {obj_name} {method_name} --yes --json"],
            ),
            json_mode=json_mode,
            exit_code=EXIT_BLOCKED,
        )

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
                action=f"{obj_name}.{method_name}" if method_name else f"{obj_name}.methods",
                error=err,
                next_actions=["davinci-resolve-cli status --json"] if code == EXIT_NOT_CONNECTED else [],
            ),
            json_mode=json_mode,
            exit_code=code,
        )

    from src.utils.resolve_probe import has_method
    from src.utils.resolve_versions import gate_for

    if subcmd == "methods":
        methods = sorted(
            name for name in dir(target_obj)
            if not name.startswith("_") and has_method(target_obj, name)
        )
        if pattern:
            rx = re.compile(pattern, re.IGNORECASE)
            methods = [m for m in methods if rx.search(m)]
        return _emit(
            _envelope(ok=True, tool="api", action=f"{obj_name}.methods", data={"object": obj_name, "count": len(methods), "methods": methods}),
            json_mode=json_mode,
            exit_code=EXIT_OK,
        )

    assert method_name is not None
    if not has_method(target_obj, method_name):
        gate = gate_for(method_name)
        min_ver = gate.get("introduced_in") if isinstance(gate, dict) else None
        return _emit(
            _envelope(
                ok=False,
                tool="api",
                action=f"{obj_name}.{method_name}",
                error={
                    "code": "UNSUPPORTED_RESOLVE_VERSION",
                    "message": f"Method {obj_name}.{method_name} is unavailable on the connected Resolve build.",
                    "min_version": min_ver,
                },
                next_actions=[f"davinci-resolve-cli api methods {obj_name} --json"],
            ),
            json_mode=json_mode,
            exit_code=EXIT_USAGE,
        )

    if dry_run:
        return _emit(
            _envelope(
                ok=True,
                tool="api",
                action=f"{obj_name}.{method_name}",
                dry_run=True,
                data={"validated": True, "object": obj_name, "method": method_name, "args": call_args},
            ),
            json_mode=json_mode,
            exit_code=EXIT_OK,
        )

    try:
        fn = getattr(target_obj, method_name)
        result = fn(*call_args)
    except Exception as exc:
        return _emit(
            _envelope(ok=False, tool="api", action=f"{obj_name}.{method_name}", error=str(exc)),
            json_mode=json_mode,
            exit_code=EXIT_ERROR,
        )

    return _emit(
        _envelope(ok=True, tool="api", action=f"{obj_name}.{method_name}", data={"result": result}),
        json_mode=json_mode,
        exit_code=EXIT_OK,
    )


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
    fallback_json = _wants_json(tail_args, default_json)
    try:
        meta, params = _parse_action_flags(tail_args)
    except Exception as exc:
        return _emit(
            _envelope(ok=False, tool=tool_name, action=action_name, error=str(exc)),
            json_mode=fallback_json,
            exit_code=EXIT_USAGE,
        )

    json_mode = default_json if meta["json_override"] is None else bool(meta["json_override"])
    if meta["describe"] or meta["help"]:
        describe_payload = action_spec.to_dict(tool_name)
        if tool_spec.conventions:
            describe_payload["conventions"] = list(tool_spec.conventions)
        return _emit(
            _envelope(ok=True, tool=tool_name, action=action_name, data=describe_payload),
            json_mode=json_mode,
            exit_code=EXIT_OK,
        )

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
        all_known = set(action_spec.required) | set(action_spec.optional)
        if "confirm" in all_known:
            params.setdefault("confirm", True)
        if "force" in all_known:
            params.setdefault("force", True)

    if meta["if_not_exists"] and not meta["dry_run"]:
        existing = _check_already_exists(registry, tool_name, action_name, params)
        if existing is not None:
            return _emit(
                _envelope(ok=True, tool=tool_name, action=action_name, data=existing),
                json_mode=json_mode,
                exit_code=EXIT_OK,
            )

    if meta["dry_run"]:
        if "dry_run" in action_spec.optional or "dry_run" in action_spec.required:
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

    try:
        result = _invoke_tool(tool_spec, action_name, params, timeout=meta["timeout"])
    except TimeoutError as exc:
        return _emit(
            _envelope(ok=False, tool=tool_name, action=action_name, dry_run=meta["dry_run"], error=str(exc)),
            json_mode=json_mode,
            exit_code=EXIT_TIMEOUT,
        )
    except Exception as exc:
        return _emit(
            _envelope(ok=False, tool=tool_name, action=action_name, dry_run=meta["dry_run"], error=str(exc)),
            json_mode=json_mode,
            exit_code=EXIT_ERROR,
        )

    exit_code = _classify_exit_code(result)
    ok = exit_code == EXIT_OK
    pagination: Optional[Dict[str, Any]] = None
    out_data = result if ok else None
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
            return _emit(
                _envelope(
                    ok=False,
                    tool=tool_name,
                    action=action_name,
                    dry_run=meta["dry_run"],
                    error=f"--pick error: {exc}",
                ),
                json_mode=json_mode,
                exit_code=EXIT_USAGE,
            )

    return _emit(
        _envelope(
            ok=ok,
            tool=tool_name,
            action=action_name,
            dry_run=meta["dry_run"],
            data=out_data,
            error=None if ok else result,
            next_actions=[] if ok else _suggest_next_actions(tool_name, action_name, exit_code, result),
            pagination=pagination,
        ),
        json_mode=json_mode,
        exit_code=exit_code,
    )


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint."""
    args = list(sys.argv[1:] if argv is None else argv)
    default_json = not sys.stdout.isatty()
    json_mode = _wants_json(args, default_json)

    if not args or args[0] in ("-h", "--help"):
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
        return _cmd_doctor(json_mode)

    if args[0] == "refresh-schema":
        full_reg = build_registry()
        cache_path = write_schema_cache(full_reg)
        return _emit(
            _envelope(ok=True, tool="refresh-schema", data={"written": str(cache_path), "tools": len(full_reg)}),
            json_mode=json_mode,
            exit_code=EXIT_OK,
        )

    use_cache = "--no-cache" not in args
    if args[0] in ("tools", "openapi", "search") or (len(args) >= 2 and args[1] in ("-h", "--help", "actions")) or "--describe" in args:
        registry = build_metadata_registry(use_cache=use_cache)
    else:
        registry = build_registry()

    if args[0] == "tools":
        return _cmd_tools(registry, json_mode)

    if args[0] == "inspect":
        return _cmd_inspect(registry, json_mode)

    if args[0] == "capabilities":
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
    if len(args) < 2 or args[1] in ("-h", "--help", "actions"):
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
