"""Planners read an editor's corrections.

plan_selects ranked shots from the deep-vision groups in shots.extra_json and
consulted subjective_fields only for a clip-level fallback, so a human
correction to a shot's select_potential (what the panel writes) did not change
the next plan. Planners now read through analysis_store.effective_shot_fields.
"""

from __future__ import annotations

import unittest

from src.utils import analysis_store, edit_engine
from tests.test_edit_engine import EditEngineBase, deep_shot


class PlanSelectsReadsCorrections(EditEngineBase):
    def setUp(self) -> None:
        super().setUp()
        self.clip = self._ingest_deep_clip(
            clip_id="resolve-clip-1", name="A Clip.mp4", path="/media/a.mp4", clip_dir="a-aaaaaaaaaaaa",
            shots=[
                deep_shot(1, 0.0, 5.0, "high", "Opening action."),
                deep_shot(2, 5.0, 10.0, "low", "Dead beat."),
                deep_shot(3, 10.0, 16.0, "high", "Payoff."),
            ],
        )

    def _correct(self, shot_index: int, field_path: str, value) -> None:
        result = analysis_store.record_human_correction(
            self.root, clip_ref=self.clip, entity_type="shot", entity_uuid=shot_index,
            field_path=field_path, value=value, author="editor")
        self.assertTrue(result["success"], result)

    def _selected(self, **kwargs) -> list:
        plan = edit_engine.plan_selects(self.root, **kwargs)
        self.assertTrue(plan["success"], plan)
        return plan["decisions"]

    def test_no_correction_gives_todays_plan(self) -> None:
        decisions = self._selected(min_select_potential="high")
        self.assertEqual([d["shot_index"] for d in decisions], [1, 3])
        self.assertTrue(all("human_corrected" not in d for d in decisions))
        self.assertIn("(deep vision)", decisions[0]["rationale"])

    def test_a_downgrade_drops_the_shot(self) -> None:
        self._correct(3, "editorial.select_potential", "low")
        self.assertEqual([d["shot_index"] for d in self._selected(min_select_potential="high")], [1])

    def test_an_upgrade_adds_the_shot_and_says_why(self) -> None:
        self._correct(2, "editorial.select_potential", "high")
        decisions = self._selected(min_select_potential="high")
        self.assertEqual([d["shot_index"] for d in decisions], [1, 2, 3])
        upgraded = decisions[1]
        self.assertIn("(human correction)", upgraded["rationale"])
        self.assertEqual(upgraded["human_corrected"], ["editorial.select_potential"])

    def test_a_corrected_description_reaches_the_plan(self) -> None:
        self._correct(1, "description", "Opening action, editor's wording.")
        decisions = self._selected(min_select_potential="high")
        self.assertEqual(decisions[0]["description"], "Opening action, editor's wording.")


if __name__ == "__main__":
    unittest.main()
