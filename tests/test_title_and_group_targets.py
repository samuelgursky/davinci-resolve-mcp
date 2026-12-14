"""Which group, title field or clip a call acts on is never a near match.

A partial name used to be enough: asking for group "Title" patched "MyTitle",
and a title write went to any property holding a long string.
"""

import os
import tempfile
import unittest
from unittest import mock

import src.server as server
from src.utils import subtitle_append_guard, title_controls
from src.utils.fusion_group_settings import parse_setting_file, splice_inputs_block
from src.utils.timeline_title_text import candidate_title_property_keys


def group(name, source, inner="", head=""):
    return (f'{name} = GroupOperator {{\n{head}Inputs = ordered() {{\n'
            f'Input1 = InstanceInput {{ SourceOp = "T", Source = "{source}", }},\n}},\n'
            f'Tools = ordered() {{ {inner} }},\n}},\n')


def setting(*groups):
    return "{\nTools = ordered() {\n" + "".join(groups) + "},\n}"


class GroupNameTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def _write(self, name, text):
        path = os.path.join(self.folder, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def _source(self, text, name=None):
        return parse_setting_file(self._write("g.setting", text), group_name=name)["published_inputs"][0]["source"]

    def test_the_whole_name_has_to_match(self):
        text = setting(group("MyTitle", "wrong"), group("Title", "right"))
        self.assertEqual(self._source(text, "Title"), "right")

    def test_a_partial_name_is_offered_not_used(self):
        with self.assertRaises(ValueError) as caught:
            self._source(setting(group("MyTitle", "wrong")), "Title")
        self.assertIn("GroupOperator 'Title' not found", str(caught.exception))
        self.assertIn("MyTitle", str(caught.exception))

    def test_a_splice_never_lands_in_the_near_match(self):
        source = self._write("s.setting", setting(group("MyTitle", "keep")))
        template = self._write("t.setting", setting(group("Other", "new")))
        dest = os.path.join(self.folder, "out.setting")
        with self.assertRaises(ValueError):
            splice_inputs_block(source, template, dest, source_group_name="Title")
        self.assertFalse(os.path.exists(dest))

    def test_no_name_with_several_groups_is_a_question(self):
        with self.assertRaises(ValueError) as caught:
            self._source(setting(group("A", "a"), group("B", "b")))
        self.assertIn("group_name", str(caught.exception))
        self.assertIn("A, B", str(caught.exception))

    def test_an_inner_tools_inputs_are_not_the_groups(self):
        head = 'ViewInfo = GroupInfo { },\nUserControls = { X = { Inputs = ordered() { } } },\n'
        self.assertEqual(self._source(setting(group("A", "mine", head=head)), "A"), "mine")

    def test_a_brace_inside_text_does_not_end_the_group(self):
        head = 'Comments = "a } brace",\n'
        text = setting(group("A", "a", head=head), group("B", "b"))
        self.assertEqual(self._source(text, "A"), "a")
        self.assertEqual(self._source(text, "B"), "b")

    def test_control_one_group_with_a_nested_one_needs_no_name(self):
        text = setting(group("Outer", "outer", inner=group("Inner", "inner")))
        self.assertEqual(self._source(text), "outer")
        self.assertEqual(self._source(text, "Inner"), "inner")

    def test_control_a_quoted_name(self):
        self.assertEqual(self._source(setting(group('["My Title"]', "q")), "My Title"), "q")

    def test_the_live_lookup_checks_the_name_it_got_back(self):
        near = mock.Mock()
        near.GetAttrs.return_value = {"TOOLS_RegID": "GroupOperator", "TOOLS_Name": "MyTitle"}
        comp = mock.Mock()
        comp.FindTool.return_value = near
        comp.GetToolList.return_value = {1: near}
        self.assertIsNone(server._find_fusion_group(comp, "Title"))
        self.assertIs(server._find_fusion_group(comp, "MyTitle"), near)


class TitleItem:
    def __init__(self, props, comp=None):
        self.props, self.comp, self.writes = dict(props), comp, []

    def GetProperty(self, key=None):
        return dict(self.props) if not key else self.props.get(key)

    def SetProperty(self, key, value):
        self.writes.append(key)
        self.props[key] = value
        return True

    def GetUniqueId(self):
        return "t1"

    def GetFusionCompCount(self):
        return 1 if self.comp else 0

    def GetFusionCompByIndex(self, _index):
        return self.comp


class Tool:
    def __init__(self, text):
        self.text = text

    def GetAttrs(self):
        return {"TOOLS_RegID": "TextPlus", "TOOLS_Name": "Text1"}

    def GetInput(self, _key):
        return self.text


class TitleFieldTest(unittest.TestCase):
    NEAR = {"Subtitle Style Name": "House", "Comment": "a long note that is certainly not the title"}

    def _call(self, fn, item, **params):
        with mock.patch.object(server, "_timeline_resolve_item_optional", return_value=(item, None)):
            return fn(None, params)

    def test_a_write_does_not_go_to_a_field_that_only_looks_like_the_text(self):
        item = TitleItem(self.NEAR)
        item.SetProperty = mock.Mock(side_effect=lambda key, value: key in self.NEAR)
        out = self._call(server._timeline_set_title_text, item, text="New")
        self.assertFalse(out["success"])
        self.assertFalse({call.args[0] for call in item.SetProperty.call_args_list} & set(self.NEAR))
        self.assertEqual({row["key"] for row in out["text_key_candidates"]}, set(self.NEAR))

    def test_control_the_exact_field_and_a_named_field_are_written(self):
        item = TitleItem({**self.NEAR, "Styled Text": "Old"})
        self.assertTrue(self._call(server._timeline_set_title_text, item, text="New")["success"])
        self.assertEqual(item.writes, ["Styled Text"])
        item = TitleItem(self.NEAR)
        self.assertTrue(self._call(server._timeline_set_title_text, item, text="New", property_key="Comment")["success"])
        self.assertEqual(item.writes, ["Comment"])

    def test_a_read_prefers_the_exact_field_then_the_comp_then_a_guess(self):
        comp = mock.Mock()
        comp.GetToolList.return_value = {1: Tool("The title")}
        out = self._call(server._timeline_get_title_text, TitleItem(self.NEAR, comp))
        self.assertEqual((out["text"], out["source"]), ("The title", "fusion_comp"))
        out = self._call(server._timeline_get_title_text, TitleItem(self.NEAR))
        self.assertEqual(out["source"], "property_guess")
        out = self._call(server._timeline_get_title_text, TitleItem({**self.NEAR, "Text": "Real"}, comp))
        self.assertEqual((out["text"], out["source"]), ("Real", "property"))

    def test_candidates_say_which_are_exact(self):
        rows = {r["key"]: r["exact"] for r in candidate_title_property_keys({**self.NEAR, "styledtext": "x"})}
        self.assertTrue(rows.pop("styledtext"))
        self.assertFalse(any(rows.values()))


class OddTitleReadsTest(unittest.TestCase):
    def _multi(self, order, attrs={"INPS_ID": "TextValue1"}):
        tool = mock.Mock()
        tool.GetAttrs.return_value = {"TOOLS_RegID": "MultiText", "TOOLS_Name": "M"}
        second = mock.Mock()
        second.GetAttrs.return_value = {"INPS_ID": "TextValue2"}
        first = mock.Mock()
        first.GetAttrs.return_value = attrs
        tool.GetInputList.return_value = {1: first, 2: second}
        tool.GetInput.side_effect = lambda key: order if key == "TextOrder" else 1
        return tool

    def test_an_order_table_with_odd_entries_still_gives_the_fields(self):
        order = {1: 2.0, "__flags": 256, 2: float("nan"), 3: float("inf"), 4: 1.0}
        self.assertEqual(title_controls.title_text_keys(self._multi(order)),
                         ["Text2.StyledText", "Text1.StyledText"])

    def test_an_input_without_attributes_is_skipped(self):
        self.assertEqual(title_controls.title_text_keys(self._multi(None, attrs=None)), ["Text2.StyledText"])
        comp = mock.Mock()
        comp.GetToolList.return_value = {1: self._multi(None, attrs=None)}
        title_controls.title_text_targets(comp)


class SubtitleTypeTest(unittest.TestCase):
    def _item(self, kind, path):
        item = mock.Mock()
        item.GetClipProperty.side_effect = lambda key: {"Type": kind, "File Path": path}.get(key)
        return item

    def _refused(self, kind, path, version="21.1.2.10"):
        payload = {"mediaPoolItem": self._item(kind, path)}
        with mock.patch.object(server, "_connected_resolve_version", return_value=version):
            return (subtitle_append_guard.refusal_message(payload, version) is not None,
                    server._subtitle_append_block(payload) is not None)

    def test_an_unreadable_type_is_settled_by_the_file(self):
        self.assertEqual(self._refused(False, "/media/cues.SRT"), (True, True))
        self.assertEqual(self._refused(None, "/media/a.mov"), (False, False))

    def test_nothing_readable_is_refused_where_the_call_can_kill_resolve(self):
        self.assertEqual(self._refused(False, False), (True, True))
        self.assertEqual(self._refused(False, False, version="19.1.3.7"), (False, False))

    def test_control_a_readable_type_costs_one_read(self):
        item = self._item("Video", "/media/a.mov")
        self.assertIsNone(subtitle_append_guard.refusal_message({"mediaPoolItem": item}, "21.1.2.10"))
        item.GetClipProperty.assert_called_once_with("Type")


if __name__ == "__main__":
    unittest.main()
