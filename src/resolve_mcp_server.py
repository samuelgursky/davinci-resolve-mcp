#!/usr/bin/env python3
"""Retired launcher. The granular tools are served by `src/server.py --full`.

This file used to start the granular server on its own, without the safety layer
that `src/server.py` installs (safe mode, the audit log path, timeline locks).
It now starts nothing, imports nothing beyond the standard library, and exits
non-zero with the command to use instead, so an MCP client still pointed here
fails visibly rather than running unguarded.
"""

import os
import sys


def _message() -> str:
    server = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")
    return (
        "davinci-resolve-mcp: src/resolve_mcp_server.py no longer starts a server.\n"
        "Start the granular tools with: src/server.py --full\n"
        f"  {sys.executable} {server} --full\n"
        "Update your MCP client config to that command, or re-run install.py.\n"
    )


if __name__ == "__main__":
    sys.stderr.write(_message())
    sys.exit(2)
