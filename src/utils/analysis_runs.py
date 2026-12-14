"""Run-scoping for the destructive-op hook (C6 hardening).

A *run* groups a sequence of destructive operations under a single ID so that:

1. **Archives collapse correctly.** Without run scoping, every destructive call
   without an explicit `analysis_run_id` archives separately. A single brain
   operation that touches five clips creates five archives. With run scoping,
   the brain calls `begin_run` once, every subsequent destructive call within
   that run reuses the same ID, and only the first one archives — the rest log
   brain_edits under the same archived predecessor.
2. **Cumulative metrics are computable.** `end_run` aggregates every brain_edit
   for the run, captures a final timeline snapshot, and writes the rollup to
   `analysis_runs.summary_json`. That's the row the dashboard reads to answer
   "did this run improve the cut?"
3. **Provenance is tracked.** Each run records its `initiator` (e.g.
   "control_panel", "brain.chat", "agent.batch", "user.explicit"). The
   `brain_edits.initiator` column is populated from the active run.

Process-level state: one current run per *project* per process, keyed by the
project root's real path. On a networked server each MCP client has its own, or
one client's edits would count as covered by the archive another client took.
A single process-wide run let a run opened in one project absorb the edits made
after switching to another, stamping them with a run id that exists only in the
first project's database. The MCP server and the dashboard are separate
processes, each with their own current runs; that's intentional — a
dashboard-initiated archive shouldn't get bundled into the brain's in-flight
run. Calls that pass no project root read the run of the project touched most
recently (the single-project behaviour).

Threading: run state is guarded by a lock, but a run is logically
single-threaded. If two requests overlap with different `begin_run` calls,
the second one's begin replaces the first — the first run remains in the DB
but no longer accumulates edits. We could enforce stack-style nesting later if
overlap becomes a real concern.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from src.utils import actor_identity, client_session, timeline_brain_db

logger = logging.getLogger("resolve-mcp.analysis-runs")

_LOCK = threading.Lock()
# {project key: {"id", "initiator", "label"}} -- the open run of each project.
_RUNS: Dict[str, Dict[str, Optional[str]]] = {}
# B3 — Auto-run idle tracking, per project. Bumped on every destructive call within a run.
_LAST_DESTRUCTIVE_AT: Dict[str, float] = {}
# The project each client most recently gave a run or a destructive call, for root-less reads.
_LAST_KEY: Dict[str, str] = {}


class _Checkpoint(NamedTuple):
    """How far back a run's archives still cover its next edit."""
    after_row: int  # version rows up to this one do not count
    used_at: float


# {(project key, run id): _Checkpoint}
_CHECKPOINTS: Dict[Tuple[str, str], _Checkpoint] = {}


def _client() -> str:
    """The MCP client of this request on a networked server; "" in a one-client process."""
    return (client_session.current_client_id() or "") if actor_identity.is_networked() else ""


def _key(project_root: Optional[str]) -> Optional[str]:
    """The state key for a project root (realpath'd, so two spellings agree)."""
    client = _client()
    if project_root:
        root = os.path.realpath(project_root)
        return f"{root}\n{client}" if client else root
    return _LAST_KEY.get(client)


def _active(key: Optional[str]) -> Dict[str, Optional[str]]:
    """The run record for a key. Caller holds _LOCK."""
    return _RUNS.get(key, {}) if key else {}


def _set_active(key: Optional[str], run_id: Optional[str], initiator: Optional[str] = None,
                label: Optional[str] = None) -> None:
    """Caller holds _LOCK."""
    if not key:
        return
    if run_id is None:
        _RUNS.pop(key, None)
    else:
        _RUNS[key] = {"id": run_id, "initiator": initiator, "label": label}
        _LAST_KEY[_client()] = key


_DEFAULT_AUTO_RUN_IDLE_TIMEOUT_S = 90.0


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _new_run_id() -> str:
    return f"run_{uuid.uuid4().hex[:12]}"


# ── Public API ───────────────────────────────────────────────────────────────


def begin_run(
    *,
    project_root: str,
    label: Optional[str] = None,
    initiator: Optional[str] = None,
    analysis_run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Open a new run. Stamps `analysis_run_id` (or generates one) as the
    process-level current run so the hook reads it automatically."""
    run_id = analysis_run_id or _new_run_id()
    started_at = _now_iso()
    with timeline_brain_db.transaction(project_root) as txn:
        txn.execute(
            """
            INSERT INTO analysis_runs(id, label, initiator, started_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                label = COALESCE(excluded.label, analysis_runs.label),
                initiator = COALESCE(excluded.initiator, analysis_runs.initiator),
                ended_at = NULL
            """,
            (run_id, label, initiator, started_at),
        )
        last_row = _last_version_row(txn)
    key = _key(project_root)
    with _LOCK:
        # If an earlier run is still active in this project, log a warning — the
        # user probably forgot to end_run.
        previous = _active(key).get("id")
        if previous and previous != run_id:
            logger.warning(
                "begin_run replacing previously-active run %s with %s (no end_run was called)",
                previous, run_id,
            )
        if key and previous != run_id:
            # A run id that was used before covers none of the edits still to come.
            _CHECKPOINTS[(key, run_id)] = _Checkpoint(last_row, time.time())
        # The clock still holds the last edit of whatever came before, which
        # would close this run at its first edit.
        _LAST_DESTRUCTIVE_AT.pop(key, None)
        _set_active(key, run_id, initiator, label)
    return {
        "success": True,
        "analysis_run_id": run_id,
        "label": label,
        "initiator": initiator,
        "started_at": started_at,
    }


def end_run(
    *,
    project_root: str,
    analysis_run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Close a run. Aggregates brain_edits + version count into `summary_json`."""
    target_run_id: Optional[str] = analysis_run_id
    key = _key(project_root)
    with _LOCK:
        if target_run_id is None:
            target_run_id = _active(key).get("id")
    if not target_run_id:
        return {"success": False, "error": "no active run; pass analysis_run_id to end a specific run"}

    conn = timeline_brain_db.connect(project_root)
    if conn.execute("SELECT 1 FROM analysis_runs WHERE id = ?", (target_run_id,)).fetchone() is None:
        _forget_active(project_root, target_run_id)
        return {"success": False, "analysis_run_id": target_run_id,
                "error": f"no run '{target_run_id}' was opened in this project"}
    edits = conn.execute(
        """
        SELECT edit_type, target_metric, before_value, after_value
        FROM brain_edits WHERE analysis_run_id = ?
        """,
        (target_run_id,),
    ).fetchall()
    version_rows = conn.execute(
        """
        SELECT COUNT(*) AS c, MIN(version) AS min_v, MAX(version) AS max_v
        FROM timeline_versions WHERE analysis_run_id = ?
        """,
        (target_run_id,),
    ).fetchone()

    summary = _summarise_run(list(edits), version_rows)
    ended_at = _now_iso()
    with timeline_brain_db.transaction(project_root) as txn:
        txn.execute(
            "UPDATE analysis_runs SET ended_at = ?, summary_json = ? WHERE id = ?",
            (ended_at, json.dumps(summary), target_run_id),
        )
        last_row = _last_version_row(txn)
    # Only now: a close that failed must leave the run open to be closed again.
    _forget_active(project_root, target_run_id)
    with _LOCK:
        if key:
            _CHECKPOINTS[(key, target_run_id)] = _Checkpoint(last_row, time.time())

    return {
        "success": True,
        "analysis_run_id": target_run_id,
        "ended_at": ended_at,
        "summary": summary,
    }


def _forget_active(project_root: str, run_id: str) -> None:
    """Drop a closed run, also where another client of this project still has it open."""
    root = os.path.realpath(project_root)
    with _LOCK:
        for key in [k for k, run in _RUNS.items() if run.get("id") == run_id]:
            if key.split("\n")[0] == root:
                del _RUNS[key]


def _last_version_row(conn: Any) -> int:
    return int(conn.execute("SELECT MAX(id) AS last FROM timeline_versions").fetchone()["last"] or 0)


def archives_count_after(
    project_root: str, analysis_run_id: str, *, idle_timeout_seconds: Optional[float] = None,
) -> int:
    """The last version row that no longer covers this run's next edit; 0 when none is too old.

    A caller may pass the same run id for as long as it likes, and may reopen a
    finished run. An archive taken in an earlier stretch of that run holds the
    timeline as it was then, so each stretch takes its own: one starts when the
    run is opened, and again when it has been idle for the auto-run timeout.
    """
    timeout = float(idle_timeout_seconds if idle_timeout_seconds is not None else _DEFAULT_AUTO_RUN_IDLE_TIMEOUT_S)
    key, now = _key(project_root), time.time()
    with _LOCK:
        for stale in [k for k, seen in _CHECKPOINTS.items() if now - seen.used_at > timeout]:
            del _CHECKPOINTS[stale]
        seen = _CHECKPOINTS.get((key, analysis_run_id)) if key else None
    if seen is None:
        # Not seen lately by this process. Another may have archived for it moments ago.
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - timeout))
        row = timeline_brain_db.connect(project_root).execute(
            "SELECT MAX(id) AS last FROM timeline_versions WHERE analysis_run_id = ? AND created_at < ?",
            (analysis_run_id, since)).fetchone()
        seen = _Checkpoint(int(row["last"] or 0), now)
    with _LOCK:
        if key:
            _CHECKPOINTS[(key, analysis_run_id)] = _Checkpoint(seen.after_row, now)
    return seen.after_row


def current_run_id(project_root: Optional[str] = None) -> Optional[str]:
    """The open run of `project_root` (default: the project touched most recently).
    None if no run is open there."""
    with _LOCK:
        return _active(_key(project_root)).get("id")


# ── B3 — Auto-run lifecycle ──────────────────────────────────────────────────


def ensure_auto_run_for_destructive(
    *,
    project_root: str,
    idle_timeout_seconds: Optional[float] = None,
) -> str:
    """Return the analysis_run_id to use for a destructive op.

    Behavior:
    - If a run is already active and within the idle timeout: reuse it, bump idle timer.
    - If a run is active but idle timer expired: end_run it, open a fresh auto-run.
    - If no run is active: open a fresh auto-run with initiator="auto".

    The caller (destructive_hook) plumbs the returned run_id through the
    rest of its bookkeeping just as it would an explicit begin_run id.
    """
    timeout = float(idle_timeout_seconds if idle_timeout_seconds is not None else _DEFAULT_AUTO_RUN_IDLE_TIMEOUT_S)
    now = time.time()
    key = _key(project_root)
    with _LOCK:
        active = _active(key).get("id")
        last = _LAST_DESTRUCTIVE_AT.get(key, 0.0) if key else 0.0
        if active and last and (now - last) > timeout:
            # idle timeout — auto-close before opening fresh
            stale_id = active
            _set_active(key, None)
        else:
            stale_id = None

    if stale_id:
        try:
            end_run(project_root=project_root, analysis_run_id=stale_id)
        except Exception as exc:  # never block the destructive call on close failure
            logger.warning("auto end_run for %s failed: %s", stale_id, exc)

    with _LOCK:
        open_id = _active(key).get("id")
        if open_id:
            _LAST_DESTRUCTIVE_AT[key] = now
            _LAST_KEY[_client()] = key
            return str(open_id)

    # Open a fresh auto-run.
    result = begin_run(project_root=project_root, label=f"auto-{_now_iso()}", initiator="auto")
    with _LOCK:
        if key:
            _LAST_DESTRUCTIVE_AT[key] = now
    return str(result["analysis_run_id"])


def bump_idle_timer(project_root: Optional[str] = None) -> None:
    """Called by destructive_hook on every wrap entry within an active run."""
    with _LOCK:
        key = _key(project_root)
        if key:
            _LAST_DESTRUCTIVE_AT[key] = time.time()


def current_run_initiator(project_root: Optional[str] = None) -> Optional[str]:
    with _LOCK:
        return _active(_key(project_root)).get("initiator")


def get_run(project_root: str, analysis_run_id: str) -> Optional[Dict[str, Any]]:
    conn = timeline_brain_db.connect(project_root)
    row = conn.execute(
        "SELECT id, label, initiator, started_at, ended_at, summary_json FROM analysis_runs WHERE id = ?",
        (analysis_run_id,),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    raw = out.pop("summary_json")
    out["summary"] = json.loads(raw) if raw else None
    return out


def list_runs(project_root: str, *, limit: int = 50) -> List[Dict[str, Any]]:
    # SQLite treats a negative LIMIT as "no limit"; clamp (EX8).
    try:
        limit = max(1, min(1000, int(limit)))
    except (TypeError, ValueError):
        limit = 50
    conn = timeline_brain_db.connect(project_root)
    rows = conn.execute(
        """
        SELECT id, label, initiator, started_at, ended_at, summary_json
        FROM analysis_runs
        ORDER BY started_at DESC
        LIMIT ?
        """,
        (int(limit),),
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        raw = d.pop("summary_json")
        d["summary"] = json.loads(raw) if raw else None
        out.append(d)
    return out


# ── Test hooks ───────────────────────────────────────────────────────────────


def _reset_for_test() -> None:
    """Tests only: clear every project's current run."""
    with _LOCK:
        _RUNS.clear()
        _LAST_DESTRUCTIVE_AT.clear()
        _LAST_KEY.clear()
        _CHECKPOINTS.clear()


# ── Helpers ──────────────────────────────────────────────────────────────────


def _summarise_run(edits: List[Any], version_row: Any) -> Dict[str, Any]:
    """Aggregate brain_edits into a per-metric rollup."""
    per_metric: Dict[str, Dict[str, Any]] = {}
    for edit in edits:
        metric = edit["target_metric"] if isinstance(edit, dict) or hasattr(edit, "__getitem__") else None
        try:
            metric = edit["target_metric"]
            before = edit["before_value"]
            after = edit["after_value"]
        except (KeyError, IndexError, TypeError):
            continue
        if not metric:
            continue
        bucket = per_metric.setdefault(metric, {"edit_count": 0, "first_before": None, "last_after": None, "total_delta": 0.0})
        bucket["edit_count"] += 1
        if before is not None and bucket["first_before"] is None:
            bucket["first_before"] = float(before)
        if after is not None:
            bucket["last_after"] = float(after)
        if before is not None and after is not None:
            try:
                bucket["total_delta"] = round(bucket["total_delta"] + (float(after) - float(before)), 6)
            except (TypeError, ValueError):
                pass

    return {
        "edit_count": len(edits),
        "version_count": int(version_row["c"]) if version_row and version_row["c"] is not None else 0,
        "first_version": (int(version_row["min_v"]) if version_row and version_row["min_v"] is not None else None),
        "last_version": (int(version_row["max_v"]) if version_row and version_row["max_v"] is not None else None),
        "per_metric": per_metric,
    }
