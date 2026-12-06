#!/usr/bin/env python3
"""Measure what the two MCP servers put in front of a model, and what an action costs to add.

Every client is sent `tools/list` when it connects, and most hand all of it to
the model on every turn. For this server that payload is the main fixed cost of
being connected, and until this script nobody had measured it: the design
argument for compound tools (a few tools with many actions each) rests on it
being small, and the argument for richer schemas rests on it not growing much.

    python scripts/measure_tool_surface.py            # table on stdout
    python scripts/measure_tool_surface.py --json     # the same numbers as JSON

What it reports, per server and per tool:

    bytes         the tool's entry in tools/list, serialized as compact JSON
    description   bytes of that which are the description
    schema        bytes of that which are the input schema
    actions       how many action names the schema advertises (its enum), if any

and for the compound server, per tool, how many places inside the tool's own
function name each action (dispatch, the unknown-action list, the docstring):
the least one new action takes to add. Registries elsewhere in the file add to
that for some actions and are not counted.

Token counts are not reported. They depend on the model's tokenizer; bytes / 4
is the usual rough guide for English and JSON, and is shown as such.

Nothing here talks to Resolve. The compound server is imported and asked for
its tool list in-process; the advanced server is started over stdio and asked
the same way a client would.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _advertised_actions(schema: Dict[str, Any]) -> Optional[int]:
    """How many action names the schema lists for `action`, or None when it lists none."""
    prop = (schema.get("properties") or {}).get("action") or {}
    if isinstance(prop.get("enum"), list):
        return len(prop["enum"])
    for branch in prop.get("anyOf") or []:
        if isinstance(branch.get("enum"), list):
            return len(branch["enum"])
    return None


def _row(name: str, description: str, schema: Dict[str, Any], whole: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "tool": name,
        "bytes": _size(whole),
        "description": len((description or "").encode("utf-8")),
        "schema": _size(schema),
        "actions": _advertised_actions(schema),
    }


def compound_tools() -> List[Dict[str, Any]]:
    import src.server as server

    rows = []
    for tool in asyncio.run(server.mcp.list_tools()):
        whole = tool.model_dump(mode="json", exclude_none=True, by_alias=True)
        rows.append(_row(tool.name, tool.description or "", tool.inputSchema or {}, whole))
    return rows


def find_node() -> Optional[str]:
    from scripts import packed_install_smoke

    return packed_install_smoke.find_node()


def advanced_tools() -> Dict[str, Any]:
    """{"tools": [...]} when measured, otherwise {"skipped": why} or {"failed": why}.

    Not installed and broken are different answers: one is expected on a machine
    without Node or the advanced server's dependencies, the other is a fault.
    """
    node = find_node()
    if node is None:
        return {"skipped": "needs Node >= 20.9"}
    if not (REPO / "resolve-advanced" / "node_modules").is_dir():
        return {"skipped": "resolve-advanced/node_modules is not installed"}
    handshake = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "measure-tool-surface", "version": "1"}}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
    ]) + "\n"
    try:
        proc = subprocess.run(
            [node, str(REPO / "bin" / "davinci-resolve-advanced-mcp.mjs")], input=handshake,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, check=False, cwd=str(REPO))
    except subprocess.TimeoutExpired:
        return {"failed": "the advanced server did not answer within 2 minutes"}
    for line in proc.stdout.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("id") == 2:
            tools = (message.get("result") or {}).get("tools") or []
            return {"tools": [_row(t["name"], t.get("description", ""), t.get("inputSchema", {}), t) for t in tools]}
    detail = (proc.stderr or "").strip().splitlines()
    return {"failed": f"no tools/list answer (exit {proc.returncode}): {detail[-1] if detail else 'no output'}"}


def _action_names(node: ast.AST) -> set:
    """Action names a tool function compares `action` against, by == or by membership."""
    names = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Compare) and isinstance(sub.left, ast.Name) and sub.left.id == "action":
            for comp in sub.comparators:
                if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                    names.add(comp.value)
                elif isinstance(comp, (ast.Set, ast.List, ast.Tuple)):
                    names.update(e.value for e in comp.elts
                                 if isinstance(e, ast.Constant) and isinstance(e.value, str))
    return names


def action_edit_sites() -> Dict[str, Dict[str, Any]]:
    """Per compound tool: its actions and how many places in the tool's own function name each.

    Counted inside the tool function only: the dispatch comparison, the
    unknown-action list, and the docstring. That is a floor, not the whole cost.
    An action that is destructive, token-gated or mapped to an API symbol is
    also named in a registry elsewhere in the file, and those are not counted
    here, because a file-wide count cannot tell one tool's `list` from another's.
    """
    from src.utils.action_registry import tables_in_source

    source = (REPO / "src" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    tables = tables_in_source(tree)
    out: Dict[str, Dict[str, Any]] = {}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any("mcp.tool" in ast.unparse(d) for d in node.decorator_list):
            continue
        if node.name in tables:
            # A table-driven tool: each action is named once, in its table entry.
            names = tables[node.name]["actions"]
            out[node.name] = {"actions": len(names), "median_sites": 1, "max_sites": 1, "table": True}
            continue
        actions = _action_names(node)
        if not actions:
            continue
        body = ast.get_source_segment(source, node) or ""
        doc = ast.get_docstring(node) or ""
        sites = []
        for action in sorted(actions):
            quoted = len(re.findall(r"""["']%s["']""" % re.escape(action), body))
            in_doc = 1 if re.search(r"\b%s\b" % re.escape(action), doc) else 0
            sites.append(quoted + in_doc)
        out[node.name] = {
            "actions": len(actions),
            "median_sites": sorted(sites)[len(sites) // 2],
            "max_sites": max(sites),
        }
    return out


def _table(title: str, rows: List[Dict[str, Any]]) -> str:
    lines = [title, f"{'tool':<28}{'bytes':>9}{'description':>13}{'schema':>9}{'actions':>9}"]
    for row in sorted(rows, key=lambda r: -r["bytes"]):
        actions = "-" if row["actions"] is None else str(row["actions"])
        lines.append(f"{row['tool']:<28}{row['bytes']:>9,}{row['description']:>13,}{row['schema']:>9,}{actions:>9}")
    total = sum(r["bytes"] for r in rows)
    lines.append(f"{'TOTAL (' + str(len(rows)) + ' tools)':<28}{total:>9,}"
                 f"{sum(r['description'] for r in rows):>13,}{sum(r['schema'] for r in rows):>9,}")
    lines.append(f"about {total // 4:,} tokens at 4 bytes per token (a rough guide, not a tokenizer)")
    return "\n".join(lines)


def measure() -> Dict[str, Any]:
    return {"compound": compound_tools(), "advanced": advanced_tools(), "edit_sites": action_edit_sites()}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print the numbers as JSON")
    args = parser.parse_args(argv)
    result = measure()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(_table("Compound server (src/server.py)", result["compound"]))
    print()
    advanced = result["advanced"]
    failed = False
    if "tools" in advanced:
        print(_table("Advanced server (resolve-advanced)", advanced["tools"]))
    elif "skipped" in advanced:
        print(f"Advanced server: not measured ({advanced['skipped']})")
    else:
        failed = True
        print(f"Advanced server: FAILED ({advanced['failed']})", file=sys.stderr)
    print()
    sites = result["edit_sites"]
    print("Places inside each tool's own function that name an action (the least an action costs to add)")
    print(f"{'tool':<28}{'actions':>9}{'median':>8}{'max':>6}")
    for name, row in sorted(sites.items(), key=lambda kv: -kv[1]["actions"]):
        print(f"{name:<28}{row['actions']:>9}{row['median_sites']:>8}{row['max_sites']:>6}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
