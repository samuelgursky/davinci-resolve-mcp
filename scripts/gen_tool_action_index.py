#!/usr/bin/env python3
"""Generate src/utils/tool_action_index.py: each compound tool's valid actions, as data.

The server advertises a tool's actions in the tool's schema. To do that it needs
the list at registration, and for most tools the list exists only as a literal
inside the tool function (the one handed to `_unknown`). Parsing a 37,000-line
module at every server start to recover it would cost most of a second, so the
lists are extracted once, here, and written to a small module the server imports.

    python scripts/gen_tool_action_index.py          # rewrite the index
    python scripts/gen_tool_action_index.py --check  # fail if it is out of date

`tests/test_tool_action_index.py` runs the check, so adding, removing or renaming
an action without regenerating fails the suite.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path
from typing import Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from src.utils.action_registry import advertised_actions_in_source  # noqa: E402

SERVER = REPO / "src" / "server.py"
INDEX = REPO / "src" / "utils" / "tool_action_index.py"

HEADER = '''"""Each compound tool's valid actions. GENERATED: do not edit.

Written by scripts/gen_tool_action_index.py from src/server.py: a tool's action
table where it has one, otherwise the list it passes to `_unknown`. The server
reads this to advertise each tool's actions in its schema. Regenerate after
adding, removing or renaming an action; tests/test_tool_action_index.py fails
when this file is out of date.
"""

from typing import Dict, List

TOOL_ACTIONS: Dict[str, List[str]] = {
'''


def current_actions() -> Dict[str, List[str]]:
    return advertised_actions_in_source(ast.parse(SERVER.read_text(encoding="utf-8")))


def render(actions: Dict[str, List[str]]) -> str:
    lines = [HEADER]
    for tool in sorted(actions):
        lines.append(f"    {tool!r}: [\n")
        row = "       "
        for name in actions[tool]:
            piece = f' "{name}",'
            if len(row) + len(piece) > 100:
                lines.append(row + "\n")
                row = "       "
            row += piece
        lines.append(row + "\n")
        lines.append("    ],\n")
    lines.append("}\n")
    return "".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="fail if the index is out of date; write nothing")
    args = parser.parse_args(argv)
    wanted = render(current_actions())
    existing = INDEX.read_text(encoding="utf-8") if INDEX.is_file() else ""
    if args.check:
        if existing != wanted:
            print("STALE: src/utils/tool_action_index.py does not match src/server.py. "
                  "Run: python scripts/gen_tool_action_index.py", file=sys.stderr)
            return 1
        print("OK: src/utils/tool_action_index.py is up to date.")
        return 0
    if existing == wanted:
        print("src/utils/tool_action_index.py is already up to date.")
        return 0
    with open(INDEX, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(wanted)
    print(f"wrote {INDEX.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
