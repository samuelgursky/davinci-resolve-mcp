"""The operation contract: safest route, run once, checked independently, undone when wrong."""
import unittest

from src.utils.operation_spec import OperationSpec, Route, run_operation, state_hash


class Clips:
    """A tiny stand-in timeline: a list of clip names that routes change."""

    def __init__(self):
        self.items = ["a", "b"]
        self.calls = []


def _state(ctx):
    return list(ctx.items)


def _append_c(ctx):
    ctx.calls.append("append")
    ctx.items.append("c")
    return True


def _has_c(ctx, before, after, reported):
    return after == before + ["c"]


def _undo_c(ctx, before):
    ctx.calls.append("undo")
    ctx.items[:] = before
    return True


def spec(**over):
    base = dict(name="append c", routes=[Route("api", _append_c)], state=_state, check=_has_c, undo=_undo_c)
    base.update(over)
    return OperationSpec(**base)


class TestOperationSpec(unittest.TestCase):
    def test_a_change_the_check_agrees_with_is_done(self):
        ctx = Clips()
        out = run_operation(spec(), ctx)
        self.assertEqual(out["status"], "done")
        self.assertEqual(out["route"], "api")
        self.assertTrue(out["changed"])
        self.assertNotEqual(out["state_hash_before"], out["state_hash_after"])

    def test_a_check_that_disagrees_gives_contradicted_and_the_original_back(self):
        def wrong(ctx):  # says True, appends the wrong clip
            ctx.items.append("z")
            return True

        ctx = Clips()
        out = run_operation(spec(routes=[Route("api", wrong)]), ctx)
        self.assertEqual(out["status"], "contradicted")
        self.assertEqual(out["undo"], "ran")
        self.assertTrue(out["original_intact"])
        self.assertEqual(ctx.items, ["a", "b"])

    def test_contradicted_without_undo_says_the_original_is_not_known_intact(self):
        ctx = Clips()
        out = run_operation(spec(routes=[Route("api", lambda c: c.items.append("z"))], undo=None), ctx)
        self.assertEqual(out["status"], "contradicted")
        self.assertEqual(out["undo"], "none")
        self.assertFalse(out["original_intact"])

    def test_an_undo_that_says_yes_but_leaves_a_change_is_not_intact(self):
        ctx = Clips()
        out = run_operation(spec(routes=[Route("api", lambda c: c.items.append("z"))],
                                 undo=lambda c, before: True), ctx)
        self.assertEqual(out["status"], "contradicted")
        self.assertFalse(out["original_intact"])

    def test_a_contradiction_that_changed_nothing_is_not_undone(self):
        ctx = Clips()
        out = run_operation(spec(routes=[Route("api", lambda c: True)]), ctx)
        self.assertEqual(out["status"], "contradicted")
        self.assertFalse(out["changed"])
        self.assertTrue(out["original_intact"])
        self.assertNotIn("undo", ctx.calls)

    def test_a_check_that_cannot_tell_is_unverified_not_done(self):
        out = run_operation(spec(check=lambda *a: None), Clips())
        self.assertEqual(out["status"], "unverified")

    def test_a_check_that_raises_is_unverified(self):
        def boom(*a):
            raise RuntimeError("no read")

        out = run_operation(spec(check=boom), Clips())
        self.assertEqual(out["status"], "unverified")
        self.assertIn("no read", out["check_error"])

    def test_the_safest_available_route_is_chosen(self):
        ctx = Clips()
        menu = Route("menu", lambda c: c.calls.append("menu"), rank=1)
        api = Route("api", _append_c, available=lambda c: "the API cannot do this on 19.1", rank=0)
        copy = Route("edited_copy", lambda c: c.calls.append("copy"), rank=2)
        out = run_operation(spec(routes=[copy, menu, api]), ctx)
        self.assertEqual(out["route"], "menu")
        self.assertEqual(ctx.calls, ["menu"])
        self.assertEqual(out["routes_passed_over"], [{"route": "api", "reason": "the API cannot do this on 19.1"}])

    def test_a_started_route_that_fails_is_never_retried_through_another(self):
        ctx = Clips()

        def half(c):
            c.items.append("c-half")
            raise RuntimeError("cut off")

        out = run_operation(spec(routes=[Route("api", half), Route("menu", _append_c, rank=1)]), ctx)
        self.assertEqual(out["status"], "failed")
        self.assertNotIn("append", ctx.calls)
        self.assertIn("cut off", out["error"])
        self.assertTrue(out["changed"])
        self.assertTrue(out["original_intact"])  # undone, and read again
        self.assertEqual(ctx.items, ["a", "b"])

    def test_a_failure_that_changed_nothing_is_intact_without_undo(self):
        ctx = Clips()

        def refuse(c):
            raise RuntimeError("busy")

        out = run_operation(spec(routes=[Route("api", refuse)]), ctx)
        self.assertEqual(out["status"], "failed")
        self.assertTrue(out["original_intact"])
        self.assertNotIn("undo", ctx.calls)

    def test_a_failed_precondition_runs_nothing(self):
        ctx = Clips()
        out = run_operation(spec(preconditions=[lambda c: "Resolve is rendering."]), ctx)
        self.assertEqual(out["status"], "refused")
        self.assertEqual(out["reason"], "Resolve is rendering.")
        self.assertEqual(ctx.calls, [])

    def test_a_precondition_that_raises_refuses(self):
        def boom(c):
            raise RuntimeError("no answer")

        ctx = Clips()
        out = run_operation(spec(preconditions=[boom]), ctx)
        self.assertEqual(out["status"], "refused")
        self.assertEqual(ctx.calls, [])

    def test_no_available_route_refuses_and_names_each(self):
        ctx = Clips()
        out = run_operation(spec(routes=[Route("api", _append_c, available=lambda c: "needs 20.2")]), ctx)
        self.assertEqual(out["status"], "refused")
        self.assertEqual(out["routes_passed_over"][0]["reason"], "needs 20.2")
        self.assertEqual(ctx.calls, [])

    def test_an_unreadable_state_refuses_before_any_route(self):
        def unreadable(c):
            raise RuntimeError("timeline gone")

        ctx = Clips()
        out = run_operation(spec(state=unreadable), ctx)
        self.assertEqual(out["status"], "refused")
        self.assertEqual(ctx.calls, [])

    def test_the_state_hash_ignores_key_order(self):
        self.assertEqual(state_hash({"a": 1, "b": [1, 2]}), state_hash({"b": [1, 2], "a": 1}))
        self.assertNotEqual(state_hash({"a": 1}), state_hash({"a": 2}))


if __name__ == "__main__":
    unittest.main()
