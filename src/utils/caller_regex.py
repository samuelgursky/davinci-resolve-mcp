"""Match a regular expression a caller supplied, with a deadline.

Some patterns take years on a short text (``^(a+)+$``), and Python cannot interrupt a match: the
thread keeps the interpreter lock until it ends. Judging a pattern by its syntax refuses useful
ones and still misses bad ones, so anything beyond plain words is matched in a child process that
ends itself. The child runs only the fixed program below; the pattern and texts are data on stdin.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import List, Sequence, Tuple

from .proc import safe_run

#: The longest real pattern seen is under 200 characters.
MAX_PATTERN_CHARS = 2000
#: For all the texts of one call. A search over every transcript of a feature takes milliseconds.
MATCH_SECONDS = 1.5
#: Matches one call returns. More than this is a pattern that matches nearly everything.
MAX_MATCHES = 200_000
#: Only guards against a child that cannot start; the matching deadline is the child's own.
_START_SECONDS = 60

# Letters, spaces, "." and "|" cannot backtrack, so they need no child.
_PLAIN = re.compile(r"[\w\s.|'\",:;!&@%/<>=~`-]*\Z")

# faulthandler's watchdog ends the process from C, without needing the interpreter lock.
_CHILD = """
import faulthandler, json, re, sys
job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
faulthandler.dump_traceback_later(job["seconds"], exit=True)
try:
    found = re.compile(job["pattern"], re.IGNORECASE)
except (re.error, OverflowError, RecursionError) as exc:
    answer = {"error": str(exc)}
else:
    rows, count = [], 0
    for text in job["texts"]:
        row = []
        for m in found.finditer(text):
            count += 1
            if count > job["most"]:
                break
            row.append([m.start(), m.end()])
            if job["first_only"]:
                break
        rows.append(row)
    answer = {"rows": rows, "too_many": count > job["most"]}
faulthandler.cancel_dump_traceback_later()
sys.stdout.write(json.dumps(answer))
"""


class CallerRegexError(ValueError):
    """The pattern is invalid, too long, or took too long to match."""


def find_spans(pattern: str, texts: Sequence[str], *, first_only: bool = False) -> List[List[Tuple[int, int]]]:
    """Case-insensitive matches of ``pattern`` in each text, as (start, end) pairs.

    Raises CallerRegexError. Pass all the texts at once: each call may start a process.
    """
    if not isinstance(pattern, str):
        raise CallerRegexError("pattern must be a string")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise CallerRegexError(f"pattern is {len(pattern)} characters long; the limit is {MAX_PATTERN_CHARS}")
    texts = list(texts)
    if first_only and _PLAIN.match(pattern):
        plain = re.compile(pattern, re.IGNORECASE)
        return [[m.span()] if m else [] for m in map(plain.search, texts)]
    job = {
        "pattern": pattern, "texts": texts, "first_only": first_only,
        "seconds": MATCH_SECONDS, "most": MAX_MATCHES,
    }
    try:
        done = safe_run(
            [sys.executable, "-I", "-c", _CHILD],
            input=json.dumps(job).encode("utf-8"), capture_output=True, timeout=_START_SECONDS, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CallerRegexError(f"the pattern could not be matched: {exc}") from exc
    if done.returncode != 0:
        if b"Timeout" in done.stderr:
            raise CallerRegexError(
                f"pattern {pattern[:80]!r} took longer than {MATCH_SECONDS} seconds to match. "
                "Avoid repeats inside repeats such as (a+)+, and several .* in one pattern."
            )
        raise CallerRegexError(f"the pattern could not be matched: {done.stderr.decode('utf-8', 'replace')[-200:]}")
    answer = json.loads(done.stdout.decode("utf-8"))
    if "error" in answer:
        raise CallerRegexError(f"pattern is not a valid regular expression: {answer['error']}")
    if answer["too_many"]:
        raise CallerRegexError(f"pattern matches more than {MAX_MATCHES} times; make it more specific")
    return [[(start, end) for start, end in row] for row in answer["rows"]]
