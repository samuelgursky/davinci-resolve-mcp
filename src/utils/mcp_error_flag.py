"""Set MCP's `isError` on tool results that carry an error envelope (issue #321).

Every action reports a failure as a JSON body, `{"error": {"message", "code",
...}}`, and returns it normally. FastMCP turns any normal return into a
`CallToolResult` with `isError: false`, so a client that follows the spec — a
PostToolUse hook, a retry policy, a test harness — counted every refusal as a
success. The body was right; only the flag was wrong.

The flag is set here, at the protocol boundary, and nowhere else. The tool
functions keep returning plain dicts: tests, the control panel and the
in-process callers that chain one action into another all read those dicts, and
none of them should start receiving `CallToolResult` objects. The JSON body is
sent unchanged, so callers that parse it keep working.

An `error` key counts at the top level, or inside `result` in the `pure` envelope
mode; so does the text of a granular tool that answers in one sentence and starts
it with "Error" or "Failed to". `{"success": false}` is deliberately not
flagged: some actions use it for a truthful negative answer (a check that did
not pass), which is a result, not a failed call.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from mcp.server.fastmcp import FastMCP


logger = logging.getLogger("resolve-mcp.mcp-error-flag")

#: How the granular tools that return a sentence begin a refusal.
_TEXT_REFUSAL = re.compile(r"Error[: ]|Failed to ")
_PURE_ENVELOPE_KEYS = {"status", "operation", "execution_id", "verification"}


def is_error_payload(payload: Any) -> bool:
    """True when a tool's dict result is an error envelope."""
    if not isinstance(payload, dict):
        return False
    if payload.get("error"):
        return True
    # FastMCP wraps non-object return types as {"result": ...}.
    inner = payload.get("result")
    if len(payload) == 1 and isinstance(inner, str):
        return _TEXT_REFUSAL.match(inner) is not None
    return (isinstance(inner, dict) and bool(inner.get("error"))
            and (len(payload) == 1 or _PURE_ENVELOPE_KEYS <= payload.keys()))


def _payload_from_content(content: Any) -> Any:
    """The JSON a single text block carries, or None."""
    if not isinstance(content, (list, tuple)) or len(content) != 1:
        return None
    text = getattr(content[0], "text", None)
    if getattr(content[0], "type", None) != "text" or not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def flag_tool_error(result: Any) -> Any:
    """Return `result`, re-issued as an `isError` CallToolResult if it is an error.

    `result` is what `FastMCP.call_tool` returns: a `(content, structured)`
    pair for tools with an output schema, a content list for the rest, or a
    `CallToolResult` a tool built itself (left alone).
    """
    from mcp.types import CallToolResult

    if isinstance(result, CallToolResult):
        return result
    if isinstance(result, tuple) and len(result) == 2:
        content, structured = result
        if is_error_payload(structured):
            return CallToolResult(content=list(content), structuredContent=structured, isError=True)
        return result
    if is_error_payload(_payload_from_content(result)):
        return CallToolResult(content=list(result), isError=True)
    return result


class ErrorFlaggingFastMCP(FastMCP):
    """FastMCP whose tool results report `isError` from the error envelope.

    `FastMCP.__init__` registers `self.call_tool` with the low-level server, so
    overriding the method here is what the wire actually calls.
    """

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        refused = refuse_unknown_arguments(self, name, arguments)
        if refused is not None:
            return refused
        result = flag_tool_error(await super().call_tool(name, arguments))
        # The operator can keep pictures out of results (src/utils/frame_gate.py). Off unless set.
        from src.utils.frame_gate import gate_tool_result

        gated, withheld = gate_tool_result(result)
        if withheld:
            logger.info("Withheld %d picture(s) from the %s result (blocked by the operator's settings)", withheld, name)
        return gated


def refuse_unknown_arguments(server: Any, name: str, arguments: Any) -> Any:
    """An `isError` result when `arguments` holds keys the tool does not take (#372), else None."""
    from mcp.types import CallToolResult, TextContent

    from src.utils import mcp_arg_guard

    try:
        tool = server._tool_manager.get_tool(name)
    except Exception as exc:
        # Private to the SDK. Without it calls still work, but a misspelled
        # argument is dropped in silence again.
        logger.warning("Unknown arguments are not checked: the tool table is not readable (%s)", exc)
        return None
    unknown = mcp_arg_guard.unknown_arguments(tool, arguments)
    if not unknown:
        return None
    body = mcp_arg_guard.refusal(name, unknown, arguments, mcp_arg_guard.accepted_arguments(tool))
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(body, indent=2))],
        structuredContent=body,
        isError=True,
    )
