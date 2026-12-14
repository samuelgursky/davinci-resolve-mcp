"""Test package.

Exists so the offline guard is installed under `python -m unittest` too, not
only under pytest. `python -m unittest tests.test_x` imports this module before
any test module — a dotted name imports its parent package first — which is the
only hook `unittest` offers that runs early enough on that path; conftest.py is
a pytest concept and is never loaded there. (The `load_tests` protocol is not an
option here: unittest calls it for sub-packages it descends into, never for the
start directory itself, so a hook defined here would silently never fire.)

`python -m unittest discover -s tests` does NOT reach this module: `discover`
given a path leaves `top_level_dir` at that path and imports every module under
its bare name (`test_clip_colors`, not `tests.test_clip_colors`), so the package
`__init__` never executes. `tests/test_0000_offline_bootstrap.py` covers that
runner by sorting first in discovery order and importing this package itself;
see its docstring.

Without this, the runner named in the release checklist ran with no guard at
all: the suite connected to a running Resolve, and would launch one when none
was running. See `offline_guard` for the measurements.

pytest additionally clears the memoised handle between tests, and there is no
equivalent unittest hook. That asymmetry is deliberate rather than overlooked:
once the guard is installed, `get_resolve` is a stub that never reads
`server.resolve`, so a handle left cached by one test is unreachable. The only
tests that take the real path reach it through `_get_resolve_unpatched`, and
they clear the cache themselves in `setUp` — which is what they should do
regardless, since it makes them independent of run order under either runner.
"""

from __future__ import annotations

import os
import tempfile

# Before ANY import that can reach src.server: importing it attaches the root
# logger's FileHandler, and left alone that handler points at the operator's
# real logs/server.log. The suite's MagicMock "connections" and lifecycle
# warnings were landing there (240 lines in a 128 MB log). Point this process
# at a throwaway file instead; a caller who already set the variable — CI, or
# someone wanting the suite's log — keeps their choice.
if "RESOLVE_MCP_LOG_FILE" not in os.environ:
    os.environ["RESOLVE_MCP_LOG_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="resolve-mcp-test-logs-"), "server.log"
    )

# The Resolve gate's cross-process lock file: a private one, so the suite never
# waits on (or blocks) a real server or control panel running on this machine.
if "RESOLVE_MCP_GATE_LOCK" not in os.environ:
    os.environ["RESOLVE_MCP_GATE_LOCK"] = os.path.join(
        tempfile.mkdtemp(prefix="resolve-mcp-test-gate-"), "gate.lock"
    )

# The run folder (locks, the list of running servers) and the other private state:
# never the operator's own, where real servers of this machine meet.
if "DAVINCI_RESOLVE_MCP_STATE_DIR" not in os.environ:
    os.environ["DAVINCI_RESOLVE_MCP_STATE_DIR"] = tempfile.mkdtemp(prefix="resolve-mcp-test-state-")

# What a render start remembers about the output file: not in the user's home.
if "RESOLVE_MCP_RENDER_STARTS" not in os.environ:
    os.environ["RESOLVE_MCP_RENDER_STARTS"] = os.path.join(
        tempfile.mkdtemp(prefix="resolve-mcp-test-renders-"), "render-starts.json"
    )

# Resolve's own log on this machine: never the developer's, which names real projects.
os.environ["RESOLVE_MCP_RESOLVE_LOG_DIR"] = tempfile.mkdtemp(prefix="resolve-mcp-test-resolve-log-")
# The change journal and the crash reports it is matched with: never the user's own.
for _name in ("RESOLVE_MCP_CHANGE_JOURNAL_DIR", "RESOLVE_MCP_CRASH_REPORTS_DIR"):
    if _name not in os.environ:
        os.environ[_name] = tempfile.mkdtemp(prefix="resolve-mcp-test-journal-")

from . import offline_guard  # noqa: E402 - after the log redirect above

offline_guard.install()

# Windows only: temp-dir cleanup retries files that antivirus still holds open,
# instead of failing whichever test happened to finish next to the scan.
from . import windows_tempdir  # noqa: E402

windows_tempdir.install()

# Stand-ins answer at once: do not wait for a change to show up late.
from src.utils import verified_write as _verified_write  # noqa: E402

_verified_write._SECOND_LOOKS = ()
