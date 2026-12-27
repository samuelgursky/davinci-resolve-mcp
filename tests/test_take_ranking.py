"""Tests for take ranking.

The dangerous version of this feature ranks takes and calls the top one "best".
Two viewers of the first public tutorial asked for take selection and one
immediately answered himself: "I'd trust it even less to choose the right take."
He is right — fluency is measurable, performance is not, and the take that plays
is regularly the one that stumbles.

So most of what is pinned below is the honesty, not the arithmetic.
"""

from __future__ import annotations

import ast
import itertools
import pathlib
import unittest

from src.utils import take_ranking as tr


def words(*spec):
    return [
        {"word": w, "start_seconds": float(s), "end_seconds": float(e)}
        for w, s, e in spec
    ]


CLEAN = words(
    ("We", 0, .3), ("went", .3, .7), ("to", .7, .9), ("the", .9, 1.1),
    ("harbour", 1.1, 1.8), ("at", 1.8, 2.0), ("dawn.", 2.0, 2.6),
    ("It", 2.6, 2.9), ("was", 2.9, 3.2), ("quiet.", 3.2, 4.0),
)
MESSY = words(
    ("We", 0, .3), ("uh", .4, .7), ("we", .8, 1.0), ("went", 1.0, 1.4),
    ("um", 1.5, 1.9), ("to", 2.0, 2.2), ("the", 2.2, 2.4),
    ("harbour", 2.4, 3.0), ("at", 3.0, 3.2), ("dawn.", 3.2, 4.0),
)
STUB = words(("We", 0, .3), ("went", .3, .7))
SCRIPT = "We went to the harbour at dawn. It was quiet."


class HonestyTests(unittest.TestCase):
    """The parts that stop this being a misleading tool."""

    def test_it_never_claims_a_best_take(self) -> None:
        out = tr.rank_takes([{"label": "A", "words": CLEAN}])
        self.assertEqual(out["ranked_by"], "fluency")
        self.assertIn("most_fluent", out)
        self.assertNotIn("best_take", out)

    def test_the_caveat_is_attached_to_every_ranking(self) -> None:
        out = tr.rank_takes([{"label": "A", "words": CLEAN}])
        self.assertIn("not quality", out["caveat"].lower())
        self.assertIn("performance", out["caveat"].lower())

    def test_the_note_says_fluent_is_not_best(self) -> None:
        out = tr.rank_takes([{"label": "A", "words": CLEAN}])
        self.assertIn("NOT the same as the best", out["note"])

    def test_components_are_published_alongside_the_score(self) -> None:
        """A weighting nobody can read is not reviewable."""
        take = tr.score_take(MESSY, label="A")
        for field in ("filler_count", "false_start_count", "fillers_per_minute",
                      "longest_fluent_run_seconds", "evidence"):
            self.assertIn(field, take)


class ScoringTests(unittest.TestCase):
    def test_a_clean_read_outranks_a_disfluent_one(self) -> None:
        out = tr.rank_takes(
            [{"label": "messy", "words": MESSY}, {"label": "clean", "words": CLEAN}]
        )
        self.assertEqual(out["takes"][0]["label"], "clean")
        self.assertEqual(out["most_fluent"], "clean")

    def test_a_take_too_short_to_measure_is_flagged_not_dropped(self) -> None:
        """Dropping it hides it; scoring it pretends 0.7s means something."""
        out = tr.rank_takes(
            [{"label": "stub", "words": STUB}, {"label": "clean", "words": CLEAN}]
        )
        stub = next(t for t in out["takes"] if t["label"] == "stub")
        self.assertFalse(stub["reliable"])
        self.assertIn("too short", stub["caveat"])
        self.assertEqual(stub["rank"], 2, "unmeasurable sorts last, but is still listed")
        self.assertIn("stub", out["unreliable_takes"])

    def test_unmeasurable_take_stays_last_even_when_a_measured_take_scores_zero(self) -> None:
        tokens = "um we we uh keep keep trying trying uh go go here here".split()
        read = words(*((token, i * 0.3, i * 0.3 + 0.2) for i, token in enumerate(tokens)))
        out = tr.rank_takes(
            [{"label": "stub", "words": STUB}, {"label": "read", "words": read}],
            script="Please stay seated.",
        )
        self.assertEqual([take["fluency_score"] for take in out["takes"]], [0.0, 0.0])
        self.assertEqual([take["label"] for take in out["takes"]], ["read", "stub"])
        self.assertEqual(out["most_fluent"], "read")

    def test_no_take_is_named_most_fluent_when_all_are_too_short(self) -> None:
        out = tr.rank_takes([{"label": "stub", "words": STUB}])
        self.assertIsNone(out["most_fluent"])
        self.assertEqual(out["unreliable_takes"], ["stub"])
        self.assertNotIn("Ranked", out["note"])
        self.assertNotIn("top entry is the most fluent", out["note"])

    def test_script_coverage_is_measured_when_a_script_is_given(self) -> None:
        take = tr.score_take(CLEAN, label="A", script=SCRIPT)
        self.assertEqual(take["script_coverage"]["ratio"], 1.0)

    def test_a_dried_take_shows_low_coverage_and_what_is_missing(self) -> None:
        take = tr.score_take(STUB, label="A", script=SCRIPT)
        self.assertLess(take["script_coverage"]["ratio"], 0.5)
        self.assertIn("harbour", take["script_coverage"]["missing_sample"])

    def test_coverage_is_order_insensitive(self) -> None:
        """Penalising paraphrase would rank a stumbling literal read higher."""
        shuffled = words(
            ("quiet.", 0, .4), ("was", .4, .8), ("It", .8, 1.2), ("dawn.", 1.2, 1.8),
            ("at", 1.8, 2.0), ("harbour", 2.0, 2.6), ("the", 2.6, 2.8),
            ("to", 2.8, 3.0), ("went", 3.0, 3.4), ("We", 3.4, 3.8),
        )
        self.assertEqual(
            tr.score_take(shuffled, label="A", script=SCRIPT)["script_coverage"]["ratio"], 1.0
        )

    def test_no_script_means_no_coverage_claim(self) -> None:
        self.assertIsNone(tr.score_take(CLEAN, label="A")["script_coverage"])

    def test_longest_clean_run_shrinks_when_disfluencies_interrupt(self) -> None:
        self.assertGreater(
            tr.score_take(CLEAN, label="c")["longest_fluent_run_seconds"],
            tr.score_take(MESSY, label="m")["longest_fluent_run_seconds"],
        )


class EdgeCaseTests(unittest.TestCase):
    def test_no_takes_is_an_error(self) -> None:
        self.assertFalse(tr.rank_takes([])["success"])

    def test_an_empty_take_does_not_crash(self) -> None:
        out = tr.rank_takes([{"label": "silent", "words": []}])
        self.assertTrue(out["success"])
        self.assertFalse(out["takes"][0]["reliable"])

    def test_ranks_are_contiguous_from_one(self) -> None:
        out = tr.rank_takes([
            {"label": "a", "words": CLEAN},
            {"label": "b", "words": MESSY},
            {"label": "c", "words": STUB},
        ])
        self.assertEqual([t["rank"] for t in out["takes"]], [1, 2, 3])

    def test_singular_wording_when_one_take_is_unmeasurable(self) -> None:
        out = tr.rank_takes(
            [{"label": "stub", "words": STUB}, {"label": "clean", "words": CLEAN}]
        )
        self.assertIn("1 take was", out["note"])


class SwallowedRetakeWarningTests(unittest.TestCase):
    """The warning names the take it was measured on, wherever that take ranks."""

    SWALLOWED = words(
        ("We", 0, .3), ("uh", .4, .7), ("went", .8, 1.2), ("um", 1.3, 1.6), ("home", 1.7, 5.0)
    )

    def test_the_warning_stays_with_its_take_in_every_input_order(self) -> None:
        takes = {"swallowed": self.SWALLOWED, "clean": CLEAN, "messy": MESSY}
        for order in itertools.permutations(takes):
            with self.subTest(order=order):
                out = tr.rank_takes([{"label": label, "words": takes[label]} for label in order])
                self.assertEqual(list(out["possible_swallowed_retakes"]), ["swallowed"])
                flagged = [t["label"] for t in out["takes"] if "possible_swallowed_retakes" in t]
                self.assertEqual(flagged, ["swallowed"])

    def test_takes_sharing_a_label_keep_separate_warnings(self) -> None:
        longer = self.SWALLOWED + words(("again", 5.0, 9.0))
        out = tr.rank_takes([
            {"id": "u1", "label": "A001.mov", "words": self.SWALLOWED},
            {"id": "u2", "label": "A001.mov", "words": CLEAN},
            {"id": "u3", "label": "A001.mov", "words": longer},
        ])
        self.assertEqual(
            {key: report["count"] for key, report in out["possible_swallowed_retakes"].items()},
            {"u1": 1, "u3": 2},
        )
        unnamed = tr.rank_takes([{"label": "A", "words": self.SWALLOWED}, {"label": "A", "words": longer}])
        self.assertEqual(len(unnamed["possible_swallowed_retakes"]), 2)

    def test_clean_takes_carry_no_warning(self) -> None:
        out = tr.rank_takes([{"label": "clean", "words": CLEAN}, {"label": "messy", "words": MESSY}])
        self.assertEqual(out["possible_swallowed_retakes"], {})


class SortedThenZippedGuard(unittest.TestCase):
    """Sorting a list and then zipping it with one left in input order pairs strangers."""

    @staticmethod
    def _offenders(source: str) -> list:
        found = []
        for function in ast.walk(ast.parse(source)):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            reordered, assigned = {}, {}
            for node in ast.walk(function):
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    for target in getattr(node, "targets", None) or [node.target]:
                        if isinstance(target, ast.Name):
                            assigned[target.id] = max(node.lineno, assigned.get(target.id, 0))
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("sort", "reverse")
                    and isinstance(node.func.value, ast.Name)
                ):
                    reordered[node.func.value.id] = node.lineno
                elif (
                    isinstance(node, ast.Assign)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "sorted"
                ):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            reordered[target.id] = node.lineno
            for node in ast.walk(function):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "zip"):
                    continue
                names = [
                    {n.id for n in ast.walk(arg) if isinstance(n, ast.Name)} for arg in node.args
                ]
                for position, arg in enumerate(node.args):
                    sorted_at = reordered.get(arg.id) if isinstance(arg, ast.Name) else None
                    if sorted_at is None or sorted_at > node.lineno:
                        continue
                    # A partner built after the sort was built from the sorted order.
                    if any(
                        arg.id not in other
                        and not any(sorted_at < assigned.get(name, 0) <= node.lineno for name in other)
                        for i, other in enumerate(names)
                        if i != position
                    ):
                        found.append(node.lineno)
                        break
        return found

    def test_no_sorted_list_is_paired_by_position_with_another(self) -> None:
        root = pathlib.Path(__file__).resolve().parents[1] / "src"
        offenders = {
            str(path.relative_to(root)): lines
            for path in sorted(root.rglob("*.py"))
            if (lines := self._offenders(path.read_text(encoding="utf-8")))
        }
        self.assertEqual(offenders, {})

    def test_the_guard_sees_the_pattern_and_spares_neighbour_pairs(self) -> None:
        bad = "def f(a, b):\n    a.sort()\n    return list(zip(a, b))\n"
        also_bad = "def f(x, b):\n    a = sorted(x)\n    return list(zip(b, a))\n"
        fine = "def f(x):\n    a = sorted(x)\n    return list(zip(a, a[1:]))\n"
        self.assertTrue(self._offenders(bad))
        self.assertTrue(self._offenders(also_bad))
        self.assertEqual(self._offenders(fine), [])
        derived = "def f(a, g):\n    a.sort()\n    b = [g(x) for x in a]\n    return list(zip(a, b))\n"
        self.assertEqual(self._offenders(derived), [])


if __name__ == "__main__":
    unittest.main()
