"""One shape for a change to Resolve that can be done more than one way.

Some changes can be reached by several routes: the scripting API, a menu press, an edited
copy of the timeline imported back, or the closed project database. Each route has its own
risks, and the API's own answer is often wrong (see ``readback``). An ``OperationSpec``
says, for one change:

- what must be true before it starts (``preconditions``),
- the routes that can do it, safest first (``routes``),
- how to read the state the change touches (``state``), so a before and after hash can be
  compared,
- an independent check of the result that does not trust the route's own answer
  (``check``),
- and how to undo it (``undo``).

``run_operation`` picks the safest route that is available, runs it once, and checks it.
Rules it keeps:

- A route that has started is never followed by another route. A write that failed half
  way may have changed something, and a second route on top of it doubles the damage.
- A check that disagrees with the route makes the result ``contradicted``. The change is
  undone when it can be, and the state is read again to say whether the original is intact.
- A check that cannot tell makes the result ``unverified``, never ``done``.

Nothing here talks to Resolve. Routes, checks and state readers are supplied by the caller.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger("davinci-resolve-mcp.operation_spec")

#: Route kinds, safest first. A route may use any name; these are the ones the plan knows.
ROUTE_KINDS = ("api", "menu", "edited_copy", "closed_database")

Reason = Optional[str]


@dataclass(frozen=True)
class Route:
    """One way to make the change.

    ``available(ctx)`` returns None when the route can run now, else the reason it cannot.
    ``run(ctx)`` makes the change and returns whatever the route reports.
    Lower ``rank`` is safer; ties keep the order given.
    """

    name: str
    run: Callable[[Any], Any]
    available: Callable[[Any], Reason] = lambda ctx: None
    rank: int = 0


@dataclass(frozen=True)
class OperationSpec:
    """One change and everything needed to make it safely.

    ``check(ctx, before, after, reported)`` returns True when the change is there, False when
    it is not (or something else changed), and None when it cannot tell.
    ``undo(ctx, before)`` puts the state back; its answer is not trusted, the state is read again.
    """

    name: str
    routes: Sequence[Route]
    state: Callable[[Any], Any]
    check: Callable[[Any, Any, Any, Any], Optional[bool]]
    preconditions: Sequence[Callable[[Any], Reason]] = field(default_factory=tuple)
    undo: Optional[Callable[[Any, Any], Any]] = None


def state_hash(state: Any) -> str:
    """A stable hash of a state snapshot: same content, same hash, whatever the key order."""
    text = json.dumps(state, sort_keys=True, default=repr, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _call(fn: Callable[..., Any], *args: Any) -> tuple:
    try:
        return True, fn(*args)
    except Exception as exc:  # a route, check or reader that raises is an answer, not a crash
        return False, f"{type(exc).__name__}: {exc}"


def choose_route(spec: OperationSpec, ctx: Any) -> tuple:
    """(route or None, [{route, reason}] for every route passed over)."""
    passed: List[Dict[str, str]] = []
    ordered = sorted(enumerate(spec.routes), key=lambda pair: (pair[1].rank, pair[0]))
    for _, route in ordered:
        ok, reason = _call(route.available, ctx)
        if not ok:
            passed.append({"route": route.name, "reason": f"availability check failed: {reason}"})
            continue
        if reason is None:
            return route, passed
        passed.append({"route": route.name, "reason": str(reason)})
    return None, passed


def _read_state(spec: OperationSpec, ctx: Any) -> tuple:
    ok, value = _call(spec.state, ctx)
    if not ok:
        return None, None, value
    return value, state_hash(value), None


def _restore(spec: OperationSpec, ctx: Any, before: Any, before_hash: Optional[str]) -> Dict[str, Any]:
    """Undo, then read the state again. ``original_intact`` is only ever from that read."""
    if spec.undo is None:
        return {"undo": "none", "original_intact": False}
    ok, answer = _call(spec.undo, ctx, before)
    _, now_hash, error = _read_state(spec, ctx)
    out: Dict[str, Any] = {
        "undo": "ran" if ok else "failed",
        "original_intact": bool(before_hash and now_hash == before_hash),
        "state_hash_after_undo": now_hash,
    }
    if not ok:
        out["undo_error"] = answer
    if error:
        out["state_error_after_undo"] = error
    return out


def run_operation(spec: OperationSpec, ctx: Any = None) -> Dict[str, Any]:
    """Run one change through its safest available route, once, and check it.

    ``status`` is one of: ``refused`` (nothing ran), ``done`` (the check agrees),
    ``unverified`` (it ran, the check cannot tell), ``contradicted`` (it ran, the check
    disagrees) or ``failed`` (the route raised).
    """
    out: Dict[str, Any] = {"operation": spec.name}

    for pre in spec.preconditions:
        ok, reason = _call(pre, ctx)
        if not ok:
            reason = f"precondition check failed: {reason}"
        if reason is not None:
            out.update(status="refused", reason=str(reason), route=None)
            return out

    route, passed = choose_route(spec, ctx)
    out["routes_passed_over"] = passed
    if route is None:
        out.update(status="refused", route=None,
                   reason="No route can make this change now." if spec.routes else "This change has no route.")
        return out
    out["route"] = route.name

    before, before_hash, error = _read_state(spec, ctx)
    if error:
        out.update(status="refused", reason=f"The state before the change could not be read: {error}")
        return out
    out["state_hash_before"] = before_hash

    ran, reported = _call(route.run, ctx)  # once; another route never follows a started one
    after, after_hash, after_error = _read_state(spec, ctx)
    out["state_hash_after"] = after_hash
    out["changed"] = None if after_error else after_hash != before_hash
    if after_error:
        out["state_error_after"] = after_error

    if not ran:
        out.update(status="failed", error=reported)
        if out["changed"] is False:
            out["original_intact"] = True
        else:
            out.update(_restore(spec, ctx, before, before_hash))
        return out

    out["reported"] = reported
    if after_error:
        verdict: Optional[bool] = None
    else:
        ok, verdict = _call(spec.check, ctx, before, after, reported)
        if not ok:
            out["check_error"] = verdict
            verdict = None

    if verdict is True:
        out["status"] = "done"
    elif verdict is False:
        out["status"] = "contradicted"
        logger.warning("%s via %s: the check disagrees with the route", spec.name, route.name)
        if out["changed"] is False:
            out["original_intact"] = True  # nothing moved: undoing would change what was not changed
        else:
            out.update(_restore(spec, ctx, before, before_hash))
    else:
        out["status"] = "unverified"
    return out
