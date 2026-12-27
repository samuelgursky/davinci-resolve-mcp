"""An operator can keep pictures out of tool results; nothing changes unless they do (src/utils/frame_gate.py).

Two channels:
  * the real FastMCP dispatch (`ErrorFlaggingFastMCP.call_tool`, what the low-level server is wired to), for every
    shape a picture leaves in: an Image block, a still's data_base64, a thumbnail dict, an image resource
  * raw JSON-RPC over stdio to a child process running an ErrorFlaggingFastMCP server: what a client really receives

Null controls: with neither setting, or with an allowed provider, the picture arrives intact; a .drx grade's
data_base64 and results with no picture are never touched.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import textwrap
import unittest
from typing import Any, Dict

from mcp.server.fastmcp import Image
from mcp.types import CallToolResult, EmbeddedResource, BlobResourceContents

from src.utils import frame_gate
from src.utils.mcp_error_flag import ErrorFlaggingFastMCP

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000")  # a PNG header is enough

OFF = {frame_gate.ENV_FRAMES: "off"}
ON = {frame_gate.ENV_FRAMES: "on", frame_gate.ENV_PROVIDER: "anthropic"}


def _server() -> ErrorFlaggingFastMCP:
    app = ErrorFlaggingFastMCP("frame-gate-test")

    @app.tool()
    def frame() -> Image:
        return Image(data=PNG, format="png")

    @app.tool(structured_output=False)
    def frame_and_info() -> Any:
        return [Image(data=PNG, format="png"), {"capture": {"path": "/tmp/frame.png", "frame": 86400}}]

    @app.tool()
    def stills() -> Dict[str, Any]:
        return {"files": [
            {"name": "A_1.1.1.png", "path": "/x/A_1.1.1.png", "data_base64": base64.b64encode(PNG).decode()},
            {"name": "A_1.1.1.drx", "path": "/x/A_1.1.1.drx", "data_base64": "PGdyYWRlLz4="},
        ]}

    @app.tool()
    def thumbnail() -> Dict[str, Any]:
        return {"success": True, "has_data": True, "image_width": 1, "image_height": 1, "format": "RGB 8 bit",
                "data": base64.b64encode(b"\x00\x00\x00").decode()}

    @app.tool(structured_output=False)
    def resource() -> Any:
        return [EmbeddedResource(type="resource", resource=BlobResourceContents(uri="file:///x.png", mimeType="image/png", blob=base64.b64encode(PNG).decode()))]

    @app.tool()
    def plain() -> Dict[str, Any]:
        return {"success": True, "data": "not a picture", "format": "text"}

    return app


def _blocks(result):
    if isinstance(result, CallToolResult):
        return list(result.content), result.structuredContent
    if isinstance(result, tuple):
        return list(result[0]), result[1]
    return list(result), None


class FrameGateDecisionTest(unittest.TestCase):
    def allowed(self, frames=None, provider=None):
        env = {frame_gate.ENV_FRAMES: frames, frame_gate.ENV_PROVIDER: provider}
        return frame_gate.frames_allowed({k: v for k, v in env.items() if v is not None})[0]

    def test_with_nothing_set_pictures_are_sent(self):
        self.assertTrue(self.allowed())
        self.assertTrue(self.allowed("", ""))
        self.assertTrue(self.allowed(" ", " "))
        self.assertTrue(self.allowed("on"))

    def test_off_wins_over_an_allowed_provider(self):
        for value in ("off", " OFF "):
            self.assertFalse(self.allowed(value))
            self.assertFalse(self.allowed(value, "anthropic"))

    def test_a_value_that_is_not_understood_withholds(self):
        for value in ("0", "false", "no", "of", "ON?"):
            self.assertFalse(self.allowed(value), value)
            self.assertFalse(self.allowed(value, "anthropic"), value)

    def test_a_named_provider_must_be_on_the_list(self):
        for frames in (None, "on"):
            for bad in ("xai", "openrouter", "somebody", "anthropic,xai"):
                self.assertFalse(self.allowed(frames, bad), bad)
            for good in ("anthropic", "openai", "google-vertex", "google", " Anthropic "):
                self.assertTrue(self.allowed(frames, good), good)


class FrameGateDispatchTest(unittest.TestCase):
    def setUp(self):
        self.app = _server()
        self._saved = {k: os.environ.get(k) for k in (frame_gate.ENV_FRAMES, frame_gate.ENV_PROVIDER)}
        for k in self._saved:
            os.environ.pop(k, None)
        os.environ.update(OFF)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def call(self, name):
        return asyncio.run(self.app.call_tool(name, {}))

    def test_off_no_image_block_leaves(self):
        for name in ("frame", "frame_and_info", "resource"):
            blocks, _ = _blocks(self.call(name))
            self.assertEqual([b for b in blocks if getattr(b, "type", None) in ("image", "resource")], [], name)
            self.assertTrue(any("withheld" in getattr(b, "text", "") for b in blocks), name)

    def test_off_the_rest_of_the_result_is_kept(self):
        blocks, _ = _blocks(self.call("frame_and_info"))
        self.assertTrue(any('"/tmp/frame.png"' in getattr(b, "text", "") for b in blocks))

    def test_off_still_bytes_are_withheld_but_a_drx_is_kept(self):
        blocks, structured = _blocks(self.call("stills"))
        files = structured["result"]["files"] if "result" in structured else structured["files"]
        png, drx = files
        self.assertIsNone(png["data_base64"])
        self.assertIn("withheld", png["data_withheld"])
        self.assertEqual(png["path"], "/x/A_1.1.1.png")
        self.assertEqual(drx["data_base64"], "PGdyYWRlLz4=")  # null control: a grade is not a picture
        self.assertNotIn(base64.b64encode(PNG).decode(), json.dumps([getattr(b, "text", "") for b in blocks]))

    def test_off_thumbnail_bytes_are_withheld(self):
        blocks, structured = _blocks(self.call("thumbnail"))
        body = structured.get("result", structured)
        self.assertIsNone(body["data"])
        self.assertEqual(body["image_width"], 1)
        self.assertNotIn(base64.b64encode(b"\x00\x00\x00").decode(), json.dumps([getattr(b, "text", "") for b in blocks]))

    def test_null_control_a_result_with_no_picture_is_untouched(self):
        result = self.call("plain")
        self.assertNotIsInstance(result, CallToolResult)
        self.assertEqual(result[1].get("result", result[1])["data"], "not a picture")

    def test_null_control_with_nothing_set_the_answers_are_unchanged(self):
        del os.environ[frame_gate.ENV_FRAMES]
        self.assert_pictures_arrive()

    def test_null_control_with_an_allowed_provider_the_picture_arrives(self):
        os.environ.update(ON)
        self.assert_pictures_arrive()

    def assert_pictures_arrive(self):
        blocks, _ = _blocks(self.call("frame"))
        images = [b for b in blocks if getattr(b, "type", None) == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(base64.b64decode(images[0].data), PNG)
        _, structured = _blocks(self.call("stills"))
        files = structured.get("result", structured)["files"]
        self.assertEqual(base64.b64decode(files[0]["data_base64"]), PNG)

    def test_a_provider_that_is_not_allowed_is_withheld(self):
        os.environ.update({frame_gate.ENV_FRAMES: "on", frame_gate.ENV_PROVIDER: "xai"})
        blocks, _ = _blocks(self.call("frame"))
        self.assertEqual([b for b in blocks if getattr(b, "type", None) == "image"], [])


CHILD = textwrap.dedent("""
    import sys
    sys.path.insert(0, {repo!r})
    from mcp.server.fastmcp import Image
    from src.utils.mcp_error_flag import ErrorFlaggingFastMCP
    app = ErrorFlaggingFastMCP("frame-gate-stdio")
    @app.tool()
    def frame() -> Image:
        return Image(data=bytes.fromhex({png!r}), format="png")
    app.run("stdio")
""")


def _stdio_call(env_extra: Dict[str, str]):
    """Raw JSON-RPC over stdio: initialize, initialized, tools/call frame. Returns the call's result."""
    env = {k: v for k, v in os.environ.items() if k not in (frame_gate.ENV_FRAMES, frame_gate.ENV_PROVIDER)}
    env.update(env_extra)
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "frame", "arguments": {}}},
    ]
    proc = subprocess.Popen([sys.executable, "-c", CHILD.format(repo=REPO, png=PNG.hex())], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True)
    try:
        for m in msgs:
            proc.stdin.write(json.dumps(m) + "\n")
            proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if not line:
                raise AssertionError("the stdio server closed before answering")
            msg = json.loads(line)
            if msg.get("id") == 2:
                return msg["result"]
    finally:
        proc.kill()
        proc.wait(timeout=10)


class FrameGateStdioTest(unittest.TestCase):
    def test_wire_off_zero_image_blocks(self):
        result = _stdio_call(OFF)
        self.assertEqual([c for c in result["content"] if c["type"] == "image"], [])
        self.assertIn("withheld", result["content"][0]["text"])

    def test_wire_null_control_one_image_block_with_nothing_set_or_an_allowed_provider(self):
        for env in ({}, ON):
            result = _stdio_call(env)
            images = [c for c in result["content"] if c["type"] == "image"]
            self.assertEqual(len(images), 1, env)
            self.assertEqual(base64.b64decode(images[0]["data"]), PNG)


if __name__ == "__main__":
    unittest.main()
