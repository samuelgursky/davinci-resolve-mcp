"""Every write the risk classifier rates is enforced, and the unrated backlog only shrinks.

Twice in two days a whole class of writes turned out to pass every safety gate.
v3.0.0: plugin-folder install/remove were in neither write table. v3.0.1:
thirteen deletes the classifier ALREADY rated HIGH, and the CRITICAL project
delete, sat on tools with no `@_destructive_op`; and nine risk rules named
actions no tool dispatches — among them the CRITICAL rule for deleting a
project. Safe mode is enforced only by the decorator, and only for registered
actions, so a rating nobody enforces is a promise nobody keeps.

This file makes the three failure modes structural:

  1. an action rated destructive must be enforced — its tool decorated, the
     action registered;
  2. every risk rule must name an action that some tool actually dispatches;
  3. write-style actions that are neither rated nor registered are frozen as a
     backlog that can only shrink: a new one fails the suite, and one that gets
     rated must be taken off the list.

Actions are discovered from literal `action == "x"` / `action in {...}`
comparisons in each @mcp.tool function, the same shape the action-list drift
guard trusts. "Write-style" is a name heuristic — a ratchet, not a proof.

Both servers are covered, by different means, because they are built differently.

The COMPOUND server (`src/server.py`) dispatches `(tool, action)` pairs through
`@_destructive_op`, so a rating can be checked against a real enforcement hook —
that is the first three tests.

The GRANULAR server (`src/granular/`) has one function per tool and no `action`
argument, so `@_destructive_op` — which wraps `(action, params)` — cannot apply.
For four releases it had no enforcement hook at all, which is how `ti_copy_grades`
reached `TimelineItem.CopyGrades`, an API that replaces a node graph with no
recovery version, behind no guard of any kind (v4.3.0). Since v4.5.0 every
destructive-hinted granular tool carries `@granular_destructive_op()`: safe-mode
refusal plus an audit row, and NO archive — a granular write stays unrecoverable.

Two tiers, kept separate on purpose, because enforcement and confirmation are
different things (the compound server registers 148 destructive actions and has
24 confirm-token sites):

  * ENFORCEMENT — every destructive-hinted tool must carry the hook, placed INSIDE
    `@mcp.tool` so the schema FastMCP reads is the wrapper's. The backlog of
    unhooked tools is frozen at empty; a new destructive tool without the hook
    fails the suite.
  * CONFIRMATION — a tool that calls a symbol the ledger marks `destroys_prior_work`
    must ALSO ask twice: `acknowledge_trap` plus a confirm token bound to the
    resolved targets, and it takes HIGH from the ledger rather than from its verb.
    The enforcement hook does not satisfy this test, and must not.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from src.granular.common import _annotations_for_tool_name
from src.utils import destructive_hook
from src.utils.action_registry import tables_in_source, tool_bodies_in_source
from src.utils.api_truth import API_TRUTH
from src.utils.execution_lifecycle import RiskClassificationHook, RiskLevel, classify_operation_risk

SERVER = Path(__file__).resolve().parents[1] / "src" / "server.py"
GRANULAR = Path(__file__).resolve().parents[1] / "src" / "granular"
RISK_TABLES = ("_CRITICAL_ACTIONS", "_HIGH_RISK_ACTIONS", "_MEDIUM_RISK_ACTIONS",
               "_LOW_RISK_ACTIONS", "_GRAPH_LUT_ACTIONS")
WRITE_STYLE = re.compile(
    r"^(set|delete|remove|create|add|import|install|move|apply|update|write|replace|rename|clear|reset|insert|append|link|relink|save|load|restore|archive|duplicate|ripple|lift|overwrite|bulk|prune|rollback|unlink|expand|patch|safe_(?!.*(probe|report)))"
)

#: Write-style actions with no risk rating and no registry entry (v3.0.1; the
#: name pattern widened to prune/rollback/unlink/expand/patch in v5.14.24).
#: This list may only shrink. Rating or registering one of these makes the
#: stale-entry test fail until it is removed here; adding a new unrated
#: write-style action fails the other test until it is rated or listed.
UNRATED_WRITE_BACKLOG: frozenset = frozenset({
})

#: Tools with no write gate at all (no `@_destructive_op`), so the rating and
#: registration checks below do not apply to them yet. media_analysis is async,
#: and the ratchet read only sync tools until v5.14.32, so it was never checked;
#: it is gated (on its `_media_analysis_sync` body) since v5.14.33. The pin test
#: below fails once a listed tool is decorated, until it is taken out of here.
UNGATED_TOOLS: frozenset = frozenset()


def _tools():
    """{tool: (decorated, dispatched_actions)} for every @mcp.tool in server.py."""
    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    tables = tables_in_source(tree)
    out = {}
    # Async tools too, read through their `_<tool>_sync` body: only FunctionDef
    # was inspected before, so media_analysis was never under the ratchet.
    for name, bodies in tool_bodies_in_source(tree).items():
        fn = bodies[0]
        decorators = [ast.unparse(d) for body in bodies for d in body.decorator_list]
        actions = set()
        for node in (n for body in bodies for n in ast.walk(body)):
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "action":
                for comp in node.comparators:
                    if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                        actions.add(comp.value)
                    elif isinstance(comp, (ast.Set, ast.List, ast.Tuple)):
                        actions |= {e.value for e in comp.elts
                                    if isinstance(e, ast.Constant) and isinstance(e.value, str)}
        # A table-driven tool has no comparisons to read: its actions are the
        # literal names in its ActionTable. Without this the ratchet goes blind
        # for exactly the tools that were converted, and a rated write on one of
        # them would read as "a rule that matches nothing".
        actions |= set(tables.get(name, {}).get("actions", ()))
        out[name] = (any("_destructive_op" in d for d in decorators), actions)
    return out


class WriteEnforcementRatchetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.all_tools = _tools()
        cls.tools = {name: entry for name, entry in cls.all_tools.items() if name not in UNGATED_TOOLS}
        cls.registry = destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL

    def test_ungated_tools_are_still_ungated(self) -> None:
        """An exemption expires when its tool is gated: take it out of UNGATED_TOOLS."""
        for name in UNGATED_TOOLS:
            self.assertIn(name, self.all_tools, f"{name} is no longer a tool")
            decorated, actions = self.all_tools[name]
            self.assertFalse(decorated, f"{name} is gated now: remove it from UNGATED_TOOLS")
            self.assertTrue(actions, f"the ratchet reads no actions for {name}")

    def test_every_rated_write_is_enforced(self) -> None:
        """Raw registry membership, not is_destructive(): an action whose default
        call is plan-only (ripple_insert) reads non-destructive for an empty
        payload yet is correctly registered."""
        unenforced = []
        for tool, (decorated, actions) in sorted(self.tools.items()):
            for action in sorted(actions):
                risk = classify_operation_risk(tool, action, {})
                if risk.recognised and risk.destructive and not (
                    decorated and action in self.registry.get(tool, ())
                ):
                    why = "tool has no @_destructive_op" if not decorated else "action not registered"
                    unenforced.append(f"{risk.level.value} {tool}.{action} ({why})")
        self.assertEqual(unenforced, [], "rated destructive, but no gate enforces the rating")

    def test_every_risk_rule_names_a_real_action(self) -> None:
        """A rule for an action that no tool dispatches protects nothing. The
        CRITICAL rule for project deletion named `delete_project` for this
        reason while the real action, `delete`, went ungated."""
        dead = [f"{table}: {tool}.{action}"
                for table in RISK_TABLES
                for tool, action in sorted(getattr(RiskClassificationHook, table))
                if action not in self.tools.get(tool, (False, set()))[1]]
        self.assertEqual(dead, [], "risk rules that match nothing")

    def _unrated(self) -> set:
        return {f"{tool}.{action}"
                for tool, (_, actions) in self.tools.items() for action in actions
                if WRITE_STYLE.match(action)
                and not classify_operation_risk(tool, action, {}).recognised
                and action not in self.registry.get(tool, ())}

    def test_no_new_unrated_write_action(self) -> None:
        new = sorted(self._unrated() - UNRATED_WRITE_BACKLOG)
        self.assertEqual(new, [], "rate or register these write-style actions")

    def test_every_dispatched_action_has_a_rating(self) -> None:
        """Safe mode fails closed on an unrated action (v5.14.29), so an action
        that ships without a rating would be refused whenever safe mode is on.
        Rate it here instead: a write in a risk table (and registered), a read
        in `_READ_ONLY_PAIRS` or a read verb prefix, navigation in
        `_NAVIGATION_ACTIONS`."""
        unrated = sorted(f"{tool}.{action}"
                         for tool, (_, actions) in self.tools.items() for action in actions
                         if not classify_operation_risk(tool, action, {}).recognised)
        self.assertEqual(unrated, [], "dispatched actions with no risk rating")

    def test_the_backlog_has_no_stale_entries(self) -> None:
        """The ratchet: once an entry is rated or registered it comes off the
        list, so the list can only get shorter."""
        stale = sorted(UNRATED_WRITE_BACKLOG - self._unrated())
        self.assertEqual(stale, [], "these are rated or registered now — remove them from the backlog")



# ── Granular server ──────────────────────────────────────────────────────────

#: Method names the ledger says destroy work that cannot be recovered. Derived from
#: API_TRUTH rather than written out, so flagging a new entry extends this guard
#: without anyone remembering to come back here.
TRAP_METHODS = frozenset(
    entry["symbol"].rsplit(".", 1)[-1]
    for entry in API_TRUTH
    if entry.get("destroys_prior_work")
)

#: Granular tools hinted destructive with no enforcement hook in front of them.
#: Emptied in v4.5.0 — it held 131 entries at v4.4.1. It stays declared so that the
#: two ratchet tests keep their shape: a new destructive-hinted tool that skips the
#: hook fails `test_no_new_ungated_destructive_granular_tool`, and anything added
#: here must come with a written reason and comes off again the moment it is hooked.
UNGATED_GRANULAR_DESTRUCTIVE: frozenset = frozenset()


def _granular_tools():
    """{tool: (annotation_or_None, called_methods, gated)} for every granular tool."""
    out = {}
    for path in sorted(GRANULAR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in tree.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            decorators = [d for d in fn.decorator_list
                          if isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "tool"]
            if not decorators:
                continue
            explicit = None
            for d in decorators:
                for kw in d.keywords:
                    if kw.arg == "annotations":
                        explicit = ast.unparse(kw.value)
            called = {n.func.attr for n in ast.walk(fn)
                      if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                      and n.func.attr and n.func.attr[0].isupper()}
            # Gated means the two halves are really there, checked as calls and
            # parameters rather than as substrings: an earlier version of this guard
            # looked for the text "CONFIRM_TOKENS", and deleting the redemption while
            # leaving the issuance behind still read as gated. Issuing a token nobody
            # checks is exactly the failure worth catching.
            confirm_calls = {n.func.attr for n in ast.walk(fn)
                             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                             and isinstance(n.func.value, ast.Name)
                             and n.func.value.id == "CONFIRM_TOKENS"}
            params = {a.arg for a in fn.args.args} | {a.arg for a in fn.args.kwonlyargs}
            gated = ({"issue", "consume"} <= confirm_calls
                     and "acknowledge_trap" in params
                     and "confirm_token" in params)
            # The enforcement hook, as a decorator CALL by name — a bare reference
            # `@granular_destructive_op` (no parentheses) would wrap the tool in the
            # decorator factory and register a tool that does nothing.
            hook_positions = [i for i, d in enumerate(fn.decorator_list)
                              if isinstance(d, ast.Call)
                              and isinstance(d.func, ast.Name)
                              and d.func.id == "granular_destructive_op"]
            tool_positions = [i for i, d in enumerate(fn.decorator_list)
                              if isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "tool"]
            enforced = bool(hook_positions)
            # Decorators apply bottom-up: a lower index is the OUTER wrapper. The hook
            # must sit below @mcp.tool so FastMCP registers the wrapper (and its
            # `allow_risky_operation` parameter), not the bare function.
            hook_inside = enforced and all(h > t for h in hook_positions for t in tool_positions)
            out[fn.name] = (explicit, called, gated, enforced, hook_inside)
    return out


def _live_tool(name: str):
    """The registered function object for a granular tool, hook and all."""
    import importlib
    for path in sorted(GRANULAR.glob("*.py")):
        if path.stem.startswith("__"):
            continue
        module = importlib.import_module(f"src.granular.{path.stem}")
        fn = getattr(module, name, None)
        # Star imports carry every name everywhere; only the defining module counts.
        if callable(fn) and getattr(fn, "__module__", None) == module.__name__:
            return fn
    raise AssertionError(f"no granular module defines {name}")


def _is_destructive(tool: str, explicit) -> bool:
    # EXTERNAL_DESTRUCTIVE_TOOL is destructive too: reading only the in-project
    # hint left remove_lut_file and link_proxy_media outside enforcement.
    if explicit is not None:
        return explicit in ("DESTRUCTIVE_TOOL", "EXTERNAL_DESTRUCTIVE_TOOL")
    return _annotations_for_tool_name(tool).destructiveHint


class GranularWriteEnforcementTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tools = _granular_tools()

    def test_every_trap_symbol_call_is_gated(self) -> None:
        """The one enforcement claim on this surface, and the one that matters.

        `TimelineItem.CopyGrades` replaces a grade with no version to restore, and
        the granular twin called it with no acknowledgement and no confirmation.
        A tool reaching a `destroys_prior_work` symbol must ask twice: the trap
        acknowledgement, then a confirm token bound to the resolved targets.
        """
        self.assertTrue(TRAP_METHODS, "no destroys_prior_work entries — guard is vacuous")
        ungated = [f"{tool} calls {sorted(called & TRAP_METHODS)}"
                   for tool, (_explicit, called, gated, _enforced, _inside) in sorted(self.tools.items())
                   if (called & TRAP_METHODS) and not gated]
        self.assertEqual(ungated, [], "granular tools reaching an unrecoverable API "
                                      "with no acknowledge_trap + confirm_token gate")

    def test_trap_symbol_tools_are_hinted_destructive(self) -> None:
        """A gate the caller only meets after calling is half a gate.

        A client that refuses destructive tools should never reach the confirmation
        at all, so the hint has to agree with the gate.
        """
        mismatched = [tool for tool, (explicit, called, _gated, _enforced, _inside) in sorted(self.tools.items())
                      if (called & TRAP_METHODS) and not _is_destructive(tool, explicit)]
        self.assertEqual(mismatched, [], "reaches an unrecoverable API but is not "
                                         "hinted destructive")

    def test_trap_symbol_tools_take_high_from_the_ledger(self) -> None:
        """The one hand-rating refinement, made mechanical.

        `ti_copy_grades` rates MEDIUM by verb (`copy` is in no table). The ledger
        says the API it reaches destroys prior work, so the hook rates it HIGH from
        the ledger — and safe mode refuses it. A trap tool must also carry the hook
        at all: a confirm token asks the caller, the hook asks the policy.
        """
        for tool, (_explicit, called, _gated, enforced, _inside) in sorted(self.tools.items()):
            if not (called & TRAP_METHODS):
                continue
            with self.subTest(tool=tool):
                self.assertTrue(enforced, f"{tool} reaches a trap symbol but has no hook")
                live = _live_tool(tool)
                _action, level = live.__granular_destructive__
                self.assertEqual(level, RiskLevel.HIGH.value)
                self.assertEqual(destructive_hook.granular_risk_level(tool, live.__wrapped__),
                                 RiskLevel.HIGH.value)
                self.assertIn(level, destructive_hook.SAFE_MODE_BLOCKED_RISK_LEVELS)

    def test_enforcement_hook_sits_inside_mcp_tool(self) -> None:
        """`@mcp.tool()` outermost, `@granular_destructive_op()` inner.

        The other way round FastMCP registers the bare function: no refusal, no
        audit row, no override parameter — and every static count still reads as
        hooked. Order is the whole difference between enforced and decorated.
        """
        wrong = sorted(tool for tool, (_e, _c, _g, enforced, inside) in self.tools.items()
                       if enforced and not inside)
        self.assertEqual(wrong, [], "hook placed outside @mcp.tool — it wraps nothing "
                                    "FastMCP registers")

    def test_every_hooked_tool_rates_a_level_safe_mode_can_read(self) -> None:
        """The casing bug, pinned. The first draft rated verbs "HIGH" while the gate
        holds `RiskLevel.HIGH.value == "high"`; nothing matched and safe mode was
        cosmetic on every hooked tool."""
        valid = {level.value for level in RiskLevel}
        bad = []
        for tool, (_e, _c, _g, enforced, _i) in sorted(self.tools.items()):
            if not enforced:
                continue
            _action, level = _live_tool(tool).__granular_destructive__
            if level not in valid:
                bad.append(f"{tool}={level!r}")
        self.assertEqual(bad, [], "risk levels that are not RiskLevel values")
        self.assertTrue(set(destructive_hook.GRANULAR_RISK_BY_VERB.values()) <= valid)

    def _ungated_destructive(self) -> set:
        return {tool for tool, (explicit, _called, _gated, enforced, _inside) in self.tools.items()
                if _is_destructive(tool, explicit) and not enforced}

    def test_no_new_ungated_destructive_granular_tool(self) -> None:
        new = sorted(self._ungated_destructive() - UNGATED_GRANULAR_DESTRUCTIVE)
        self.assertEqual(new, [], "destructive granular tool with no enforcement hook — "
                                  "add @granular_destructive_op() inside @mcp.tool(), or "
                                  "add it to the backlog with a reason")

    @staticmethod
    def _twin_is_medium(tool: str) -> bool:
        ratings = destructive_hook._established_compound_ratings()
        return ratings.get(destructive_hook._granular_action_name(tool)) == RiskLevel.MEDIUM.value

    def test_a_plain_write_or_a_reader_carries_no_hook(self) -> None:
        """The hook is not free: it adds a parameter and an audit row. It belongs on
        what is hinted destructive and on the twins of medium-risk compound actions."""
        extra = sorted(tool for tool, (explicit, _c, _g, enforced, _i) in self.tools.items()
                       if enforced and not _is_destructive(tool, explicit) and not self._twin_is_medium(tool))
        self.assertEqual(extra, [], "hooked, but neither hinted destructive nor rated medium")

    def test_granular_twin_of_a_medium_risk_action_is_hooked(self) -> None:
        """The compound call is audited and stops at another client's timeline lock."""
        missing = sorted(tool for tool, (_e, _c, _g, enforced, _i) in self.tools.items()
                         if not enforced and self._twin_is_medium(tool))
        self.assertEqual(missing, [])

    def test_granular_twin_of_a_safe_mode_blocked_action_is_hooked(self) -> None:
        """Safe mode must not be escapable by calling the granular twin.

        `graph_apply_grade_from_drx` replaced a node graph with safe mode on while
        the compound `graph.apply_grade_from_drx`, rated HIGH, was refused. The twin
        is found by name the way the hook rates it: namespace stripped, then the
        compound tables' most severe rating for that action.
        """
        ratings = destructive_hook._established_compound_ratings()
        escaping = sorted(
            tool for tool, (_e, _c, _g, enforced, _i) in self.tools.items()
            if not enforced
            and ratings.get(destructive_hook._granular_action_name(tool))
            in destructive_hook.SAFE_MODE_BLOCKED_RISK_LEVELS)
        self.assertEqual(escaping, [], "granular tools whose compound twin safe mode "
                                       "blocks, with no hook of their own")

    def test_the_granular_backlog_has_no_stale_entries(self) -> None:
        """The ratchet: hooking a tool takes it off the list, so the list only shrinks."""
        stale = sorted(UNGATED_GRANULAR_DESTRUCTIVE - self._ungated_destructive())
        self.assertEqual(stale, [], "these are gated now — remove them from the backlog")



if __name__ == "__main__":
    unittest.main()
