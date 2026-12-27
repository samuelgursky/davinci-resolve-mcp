"""An operator can keep pictures out of tool results, or limit them to named model providers. Off unless set.

Every tool result goes into the context of whatever model the MCP client talks to, so a frame returned to an agent is a
frame sent to that model's provider. Where that is not allowed, the operator sets one or both of these in the server's
environment. Both are read at call time:

    RESOLVE_MCP_FRAMES=off                  no picture is sent
    RESOLVE_MCP_MODEL_PROVIDER=<provider>   the provider the MCP client sends results to; pictures are sent only when
                                            it is one of ALLOWED_PROVIDERS

With neither set, pictures are sent as before. When one is withheld the rest of the result is sent unchanged, and a
short note says why. A value that is not understood withholds the picture: a typo must not switch the block off.

The server cannot see which provider the client really uses; it goes by what the operator wrote.

What counts as a picture:
  * an MCP image content block (FastMCP's `Image`), and an embedded resource whose MIME type is image/*
  * inside a JSON answer: `data_base64` (a still exported by grab_and_export, except a .drx grade), and a thumbnail
    dict ({image_width|width, format, data}) as GetCurrentClipThumbnailImage answers

The gate runs at the protocol boundary (ErrorFlaggingFastMCP.call_tool), so it covers both servers (the compound
server and the --full granular one) and every tool, including ones added later. In-process callers (the control
panel, tools that chain one action into another) call the tool functions directly and still get their pictures.

ALLOWED_PROVIDERS are the providers whose business API terms say inputs are not used for training by default. A consumer
app from the same company can have other terms, so the operator checks their own plan.
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping, Optional, Tuple

ENV_FRAMES = "RESOLVE_MCP_FRAMES"
ENV_PROVIDER = "RESOLVE_MCP_MODEL_PROVIDER"

ALLOWED_PROVIDERS = frozenset({"anthropic", "openai", "google-vertex", "google"})

WITHHELD = "withheld"


def frames_allowed(env: Optional[Mapping[str, str]] = None) -> Tuple[bool, str]:
    """(allowed, reason). Read at call time, so a change to the environment applies to the next call."""
    values = os.environ if env is None else env
    switch = (values.get(ENV_FRAMES) or "").strip().lower()
    provider = (values.get(ENV_PROVIDER) or "").strip().lower()
    if switch not in ("", "on"):
        if switch == "off":
            return False, f"frames are off ({ENV_FRAMES}=off)"
        return False, f"{ENV_FRAMES}={switch} is not 'on' or 'off', so pictures are held back"
    if provider and provider not in ALLOWED_PROVIDERS:
        return False, f"{ENV_PROVIDER}={provider} is not on the allowed list ({', '.join(sorted(ALLOWED_PROVIDERS))})"
    return True, f"frames on, provider {provider or 'not named'}"


def _note(reason: str, where: str) -> str:
    return (f"Picture {WITHHELD}: {reason}. The {where} was not sent to the model. "
            f"The operator of this server controls this with {ENV_FRAMES} and {ENV_PROVIDER}.")


def _is_thumbnail(d: Mapping[str, Any]) -> bool:
    return isinstance(d.get("data"), (str, bytes)) and "format" in d and ("image_width" in d or "width" in d)


def scrub_payload(value: Any, reason: str) -> Tuple[Any, int]:
    """A copy of a JSON value with picture bytes removed, and how many were removed."""
    if isinstance(value, list):
        out, n = [], 0
        for v in value:
            s, k = scrub_payload(v, reason)
            out.append(s)
            n += k
        return out, n
    if not isinstance(value, dict):
        return value, 0
    out, n = {}, 0
    thumb = _is_thumbnail(value)
    name = value.get("name") if isinstance(value.get("name"), str) else ""
    for k, v in value.items():
        if k == "data_base64" and isinstance(v, str) and not name.lower().endswith(".drx"):
            out[k] = None
            out["data_withheld"] = _note(reason, "still")
            n += 1
        elif k == "data" and thumb:
            out[k] = None
            out["data_withheld"] = _note(reason, "thumbnail")
            n += 1
        else:
            s, c = scrub_payload(v, reason)
            out[k] = s
            n += c
    return out, n


def _scrub_block(block: Any, reason: str) -> Tuple[Any, int]:
    """One content block: an image becomes a text note; a JSON text block loses its picture bytes."""
    from mcp.types import TextContent

    kind = getattr(block, "type", None)
    if kind == "image":
        return TextContent(type="text", text=_note(reason, "frame")), 1
    if kind == "resource":
        res = getattr(block, "resource", None)
        mime = (getattr(res, "mimeType", None) or "").lower()
        if mime.startswith("image/") and getattr(res, "blob", None):
            return TextContent(type="text", text=_note(reason, "frame")), 1
        return block, 0
    if kind == "text":
        text = getattr(block, "text", None)
        if not isinstance(text, str) or ("data_base64" not in text and '"data"' not in text):
            return block, 0
        try:
            parsed = json.loads(text)
        except ValueError:
            return block, 0
        scrubbed, n = scrub_payload(parsed, reason)
        if not n:
            return block, 0
        return TextContent(type="text", text=json.dumps(scrubbed, indent=2)), n
    return block, 0


def gate_tool_result(result: Any, env: Optional[Mapping[str, str]] = None) -> Tuple[Any, int]:
    """(result, pictures withheld). `result` is what FastMCP.call_tool returns: a content list, a
    (content, structured) pair, or a CallToolResult. Unchanged when frames are allowed."""
    allowed, reason = frames_allowed(env)
    if allowed:
        return result, 0
    from mcp.types import CallToolResult

    def scrub_list(content):
        out, n = [], 0
        for b in list(content or []):
            s, k = _scrub_block(b, reason)
            out.append(s)
            n += k
        return out, n

    if isinstance(result, CallToolResult):
        content, n = scrub_list(result.content)
        structured, m = scrub_payload(result.structuredContent, reason) if result.structuredContent is not None else (None, 0)
        if not (n or m):
            return result, 0
        return result.model_copy(update={"content": content, "structuredContent": structured}), n + m
    if isinstance(result, tuple) and len(result) == 2:
        content, structured = result
        c, n = scrub_list(content)
        s, m = scrub_payload(structured, reason)
        return ((c, s), n + m) if (n or m) else (result, 0)
    if isinstance(result, (list, tuple)):
        c, n = scrub_list(result)
        return (c, n) if n else (result, 0)
    return result, 0
