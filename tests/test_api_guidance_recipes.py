"""The advice in the api_truth ledger has to be safe to follow, and to exist.

An agent acts on `recommended` as written. So a recipe that closes, loads,
deletes, resets or replaces something must name the action of this server that
does it behind its checks, and every action any recipe names must be real.
"""

import re
import unittest
from collections import Counter
from pathlib import Path

from src.utils.api_truth import API_TRUTH
from src.utils.tool_action_index import TOOL_ACTIONS

ROOT = Path(__file__).resolve().parents[1]

#: Calls that lose work when made at the wrong moment.
RISKY = re.compile(
    r"\b(?:LoadProject|CloseProject|CreateProject|DeleteProject|SaveProject|DeleteClips|DeleteTimelines|"
    r"DeleteFolders|DeleteSubFolders|DeleteTrack|ResetAllGrades|ApplyGradeFromDRX|CopyGrades|ReplaceClip|"
    r"StopRendering|DeleteKeyFrames)\b|\b[Dd]elete (?:and|the|it|them)\b")


def _spread_names(schema):
    """The action names in a schema object that a tool spreads into its list."""
    for path in sorted((ROOT / "resolve-advanced" / "server").glob("*.mjs")):
        body = re.search(rf"^export const {schema} = {{\n(.*?)^}}", path.read_text(encoding="utf-8"), re.S | re.M)
        if body:
            return re.findall(r"^  (\w+):", body.group(1), re.M)
    raise AssertionError(f"no schema object {schema}")


def _advanced_actions():
    """{tool: actions} of the Node server, read from the list each tool declares."""
    found = {}
    for path in sorted((ROOT / "resolve-advanced" / "server" / "tools").glob("*.mjs")):
        text = path.read_text(encoding="utf-8")
        listed = re.search(r"^  actions: \[(.*?)\]", text, re.S | re.M)
        name = re.search(r"^  name: '(\w+)'", text, re.M)
        if listed and name:
            body = re.sub(r"//[^\n]*", "", listed.group(1))
            found[name.group(1)] = re.findall(r"'(\w+)'", body)
            for schema in re.findall(r"\.\.\.Object\.keys\((\w+)\)", body):
                found[name.group(1)] += _spread_names(schema)
    return found


ACTIONS = {tool: set(actions) for tool, actions in TOOL_ACTIONS.items()}
for _tool, _actions in _advanced_actions().items():
    ACTIONS.setdefault(_tool, set()).update(_actions)

_TOOLS = "|".join(sorted(ACTIONS, key=len, reverse=True))
_NAMED = re.compile(
    rf"(?<![\w./])(?P<tool>{_TOOLS})"
    r"(?:\(action=['\"](?P<call>\w+)|\.(?P<dotted>[a-z]\w*)|\(['\"](?P<short>\w+)['\"]| (?P<spaced>[a-z]\w*))")


def named_actions(text):
    """(tool, action) for each action a text names: tool.action, tool(action=...), tool some_action.

    A single plain word after a tool ("render settings") counts only if it is an action.
    """
    found = []
    for m in _NAMED.finditer(text):
        action = m["call"] or m["dotted"] or m["short"] or m["spaced"]
        if not m["spaced"] or "_" in action or action in ACTIONS[m["tool"]]:
            found.append((m["tool"], action))
    return found


def entry_for(start):
    found = [entry for entry in API_TRUTH if entry["symbol"].startswith(start)]
    assert len(found) == 1, (start, [entry["symbol"] for entry in found])
    return found[0]


class NamedActionsTest(unittest.TestCase):
    def test_the_reader_sees_each_way_an_action_is_named(self):
        text = ("timeline delete_clips, media_pool.move_clips, render(action='stop') and "
                "project_settings('set_setting'); render settings, project_manager save")
        self.assertEqual(named_actions(text), [
            ("timeline", "delete_clips"), ("media_pool", "move_clips"), ("render", "stop"),
            ("project_settings", "set_setting"), ("project_manager", "save")])
        self.assertIn("place_transition", ACTIONS["drp"])

    def test_every_action_a_recipe_names_exists(self):
        wrong, seen = [], 0
        for entry in API_TRUTH:
            for text in [entry["recommended"], *entry.get("mitigation", [])]:
                for tool, action in named_actions(text):
                    seen += 1
                    if action not in ACTIONS[tool]:
                        wrong.append(f"{entry['symbol']}: {tool} {action}")
        self.assertGreater(seen, 60)
        self.assertEqual(wrong, [])

    def test_a_recipe_that_can_lose_work_names_the_guarded_action(self):
        wrong = []
        for entry in API_TRUTH:
            risky = RISKY.search(entry["recommended"])
            if risky and not any(action in ACTIONS[tool] for tool, action in named_actions(entry["recommended"])):
                wrong.append(f"{entry['symbol']}: {risky.group()}")
        self.assertEqual(wrong, [])


class RecipeContentTest(unittest.TestCase):
    """Recipes that were wrong in a way only their content shows."""

    def test_deleting_a_project_checks_the_render_and_the_unsaved_work(self):
        text = entry_for("ProjectManager.DeleteProject")["recommended"]
        self.assertLess(text.index("IsRenderingInProgress"), text.index("CloseProject the target"))
        self.assertLess(text.index("save it"), text.index("CloseProject the target"))

    def test_skipping_a_save_is_never_called_harmless(self):
        for entry in API_TRUTH:
            self.assertNotIn("loses nothing", entry["recommended"], entry["symbol"])
        for symbol in ("ProjectManager.SaveProject", "ProjectManager.CreateProject (discards"):
            text = entry_for(symbol)["recommended"]
            self.assertIn("Untitled Project", text)
            self.assertIn("saved by hand", text)

    def test_a_transition_is_not_told_apart_by_empty_readbacks(self):
        self.assertIn("timeline get_items", entry_for("Transition create")["recommended"])
        self.assertNotIn("treat any item whose GetProperty() is empty", entry_for("Transition create")["recommended"])

    def test_a_folder_is_emptied_before_it_is_deleted(self):
        text = entry_for("Media Pool folder rename")["recommended"]
        self.assertNotIn("Delete and recreate", text)
        self.assertLess(text.index("move_clips"), text.index("delete_folders"))

    def test_gaps_closed_in_21_1_point_at_the_wired_action(self):
        for symbol, action in (
                ("Clip speed / retime", "timeline_item set_speed"),
                ("Fairlight audio levels", "timeline normalize_audio_level"),
                ("Fairlight audio levels", "timeline_item set_fades"),
                ("Transition create", "timeline_item add_transition"),
                ("TimelineItem trim / move", "timeline replace_source_range"),
                ("Insert / Overwrite", "timeline ripple_insert")):
            self.assertIn(action, entry_for(symbol)["recommended"])

    def test_an_fcp7_import_names_the_sequence_inside_the_file(self):
        entry = next(e for e in API_TRUTH if e["symbol"] == "MediaPool.ImportTimelineFromFile")
        self.assertIn("<sequence><name>", entry["recommended"])

    def test_a_drt_is_not_promised_to_keep_clip_markers(self):
        self.assertNotIn("DRT for full fidelity", entry_for("Timeline.Export / Import")["recommended"])

    def test_a_retimed_drt_in_point_is_scaled_once(self):
        entry = entry_for("Timeline.Export EXPORT_DRT (clip,")
        self.assertNotIn("srcOut = In + round", entry["reality"])
        self.assertIn("round((In + Duration)", entry["recommended"])

    def test_resetting_a_grade_comes_after_saving_a_version(self):
        text = entry_for("Graph.ApplyGradeFromDRX (node layout")["recommended"]
        self.assertLess(text.index("add_version"), text.index("reset_all_grades"))


class OneFactOneEntryTest(unittest.TestCase):
    #: Several entries on one call, each about a different behaviour of it. Two that say the
    #: same thing drift apart: merge them instead of adding to this table.
    REVIEWED = {
        "Graph.ApplyGradeFromDRX": 3,
        "MediaPool.AppendToTimeline": 4,
        "MediaPool.ImportTimelineFromFile": 5,
        "MediaPoolItem.SetClipProperty": 3,
        "Project.ExportCurrentFrameAsStill": 2,
        "Project.SetRenderSettings": 2,
        "Project.StartRendering": 2,
        "ProjectManager.CreateProject": 2,
        "Timeline.DeleteClips": 3,
        "Timeline.Export": 2,
        "Timeline.Export EXPORT_DRT": 2,
        "Timeline.GetCurrentClipThumbnailImage": 2,
        "TimelineItem.SetCDL": 2,
        "Tool.AddModifier": 2,
    }

    def test_the_same_call_does_not_get_a_second_entry_unreviewed(self):
        calls = Counter(re.sub(r" ?\(.*", "", entry["symbol"]).strip() for entry in API_TRUTH)
        several = {call: count for call, count in calls.items() if count > 1}
        self.assertEqual(several, self.REVIEWED)


if __name__ == "__main__":
    unittest.main()
