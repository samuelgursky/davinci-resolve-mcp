"""Caller text that reaches Fusion may compute a value, never run code.

Fusion evaluates an input's expression as Lua (a leading ':' makes it a full
Lua script), runs a tool's Frame/Start/End Render Scripts at render, runs a
user-control button's BTNCS_Execute when it is pressed, and writes files from
a Saver. A caller who could place any of those through this server would be
running code inside Resolve, which this server never does. These tests pin the gate in front of every place caller
text reaches Fusion, and the legitimate writes that must keep working.
"""

import ast
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import server
from src.granular import timeline_item as granular_timeline_item
from src.utils import fusion_input_policy as policy


ROOT = Path(__file__).resolve().parent.parent


class _Input:
    def __init__(self):
        self.expressions = []
        self.assignments = {}
        self._connected = None

    def __bool__(self):
        return True

    def SetExpression(self, text, time=0):
        self.expressions.append((text, time))
        return True

    def GetConnectedOutput(self):
        return self._connected

    def __setitem__(self, time, value):
        self.assignments[time] = value


class _Tool:
    def __init__(self, name, reg_id, inputs=("Size", "Blend", "StyledText", "RedExpression",
                                             "FrameRenderScript", "Clip", "Width")):
        self._attrs = {"TOOLS_Name": name, "TOOLS_RegID": reg_id}
        self.inputs = {key: _Input() for key in inputs}
        self.set_inputs = []
        self.set_attrs = []
        self.modifiers = []
        self.loaded = []

    def GetAttrs(self):
        return dict(self._attrs)

    def SetAttrs(self, attrs):
        self.set_attrs.append(attrs)
        self._attrs.update(attrs)
        return True

    def __getitem__(self, key):
        return self.inputs.get(key)

    def SetInput(self, key, value, *time):
        self.set_inputs.append((key, value) + tuple(time))
        return True

    def GetInput(self, key, *time):
        for row in reversed(self.set_inputs):
            if row[0] == key:
                return row[1]
        return None

    def AddModifier(self, input_name, modifier_id):
        self.modifiers.append((input_name, modifier_id))
        return False

    def GetInputList(self):
        return {}

    def GetOutputList(self):
        return {}

    def SaveSettings(self, path):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{ Tools = ordered() { } }")
        return True

    def LoadSettings(self, path):
        self.loaded.append(path)
        return True


class _Comp:
    def __init__(self, tools=()):
        self.tools = {tool.GetAttrs()["TOOLS_Name"]: tool for tool in tools}
        self.added = []
        self.undo = []

    def FindTool(self, name):
        return self.tools.get(name)

    def AddTool(self, reg_id, x=-1, y=-1):
        self.added.append(reg_id)
        tool = _Tool(f"{reg_id}1", reg_id)
        self.tools[f"{reg_id}1"] = tool
        return tool

    def GetToolList(self, *args):
        return {i + 1: tool for i, tool in enumerate(self.tools.values())}

    def Lock(self):
        return None

    def Unlock(self):
        return None

    def StartUndo(self, name):
        self.undo.append(("start", name))

    def EndUndo(self, keep):
        self.undo.append(("end", keep))

    def GetAttrs(self):
        return {"COMPS_Name": "Composition 1"}


def _run(comp, action, params):
    with patch.object(server, "_resolve_fusion_comp", return_value=(comp, None)):
        return server.fusion_comp(action, params)


_SCOPE = {"timeline_item_id": "item-1"}


def _refused(result):
    error = result.get("error") if isinstance(result, dict) else None
    return isinstance(error, dict) and error.get("code") == policy.REFUSAL_CODE


class ExpressionLanguageTests(unittest.TestCase):
    """The parsed value-only language bulk_set_expressions accepts."""

    ACCEPTED = [
        "1",
        "0.5",
        "1e-3",
        ".25",
        "time",
        "time / 24",
        "-time ^ 2",
        "(1 + 2) * 3 % 4",
        "Transform1.Size * 2",
        "Merge1.Center.X + 0.1",
        "Merge1.Center.Y",
        "sin(time / 10) * 0.5 + 0.5",
        "iif(time > 10, 1, 0)",
        "iif(time ~= 3, max(1, 2, 3), min(4, 5))",
        "atan2(Transform1.Center.Y, Transform1.Center.X)",
        "pi * 2",
        "abs(-3) <= 3",
        # Bare names read another input on the same tool.
        "Height",
        "Size/-2",
        "Gain*0.8 + num1",
        # Reads through any number of plain identifiers.
        "Rig1.Transform3DOp.Translate.X + num1",
        "Mat1.MtlStdInputs.Diffuse.Color.Red",
        "Transform1.Size.Z",
        # and / or / not, with comparisons inside them.
        "Count > 0 and 1/Count or 0",
        "not (time > 2) and 1 or 0",
        "not not 1",
        "Point(0.5, time / 100)",
        "Point(Merge1.Center.X, 0.5)",
    ]

    REFUSED = [
        (":os.execute('touch x')", 0),
        ("os.execute('touch x')", 11),
        ("'text'", 0),
        ('"text"', 0),
        ("(Mode == 0) and \"UVW\" or 0", 16),
        ("1 .. 2", 2),
        ("Transform1.Size[1]", 15),
        ("Transform1:GetInput('Size')", 10),
        ("x = 1", 2),
        ("os.execute(1)", 0),
        ("math.max(1, 2)", 0),
        ("os", 0),
        ("self.Width", 0),
        ("_G.os", 0),
        ("__index", 0),
        ("Tool1.__index", 6),
        ("Tool1.end", 6),
        ("Text(1)", 0),
        ("if(1, 2, 3)", 0),
        ("getr1b(x, y)", 0),
        ("Point(1)", 0),
        ("{1}", 0),
        ("1 --[[ comment ]]", 2),
        ("1 -- comment", 2),
        ("require('os')", 8),
        ("print(1)", 0),
        ("sin()", 0),
        ("iif(1, 2)", 0),
        ("1 +", 3),
        ("1 2", 2),
        ("", 0),
        ("1\n+ 2", 1),
        ("0x10", 1),
        ("#Transform1", 0),
        ("and 1", 0),
        ("1 or", 4),
        ("function() end", 0),
        ("Transform1.Size(1)", 15),
    ]

    CUSTOM_ACCEPTED = [
        "getr1b(x, y)",
        "getg2w(x*2, y*2)",
        "geta3d(x, y)",
        "getz1(x, y)",
        "p1x*n1 + p2x",
        "(floor(r1*n1)*s1 - s1) / (1 - s1)",
        "if(a1 > 0, c1*n2, 0)",
        "min(max((a1 - 1/3)/(1/6), 0), 1)",
        "1 - dist((x-.5)*2, (y-.5)*2, 0, 0) ",
        "a1 > 0",
    ]

    CUSTOM_REFUSED = [
        ("getq1b(x, y)", 0),
        ("getr4b(x, y)", 0),
        ("getr1bb(x, y)", 0),
        ("get(x, y)", 0),
        ("getr1b(x)", 0),
        ("if(1, 2)", 0),
        ("os.exit()", 0),
        ("'r1'", 0),
    ]

    def test_accepts_the_arithmetic_subset(self):
        for text in self.ACCEPTED:
            with self.subTest(text=text):
                self.assertIsNone(policy.expression_refusal(text))

    def test_refuses_everything_else_with_a_position(self):
        for text, position in self.REFUSED:
            with self.subTest(text=text):
                refusal = policy.expression_refusal(text)
                self.assertIsNotNone(refusal, text)
                self.assertEqual(refusal["position"], position, refusal)
                self.assertTrue(refusal["reason"])

    def test_non_strings_are_refused(self):
        self.assertIsNotNone(policy.expression_refusal(None))
        self.assertIsNotNone(policy.expression_refusal(12))

    def test_custom_tool_language_adds_if_and_pixel_reads_only(self):
        for text in self.CUSTOM_ACCEPTED:
            with self.subTest(text=text):
                self.assertIsNone(policy.expression_refusal(text, custom_tool=True))
        for text, position in self.CUSTOM_REFUSED:
            with self.subTest(text=text):
                refusal = policy.expression_refusal(text, custom_tool=True)
                self.assertIsNotNone(refusal, text)
                self.assertEqual(refusal["position"], position, refusal)

    def test_deep_or_long_input_is_refused_cleanly(self):
        # All but the last are under the length cap, so they reach the depth limits.
        deep = [
            "(" * 2000 + "1" + ")" * 2000,
            "not " * 1000 + "1",
            "- " * 2000 + "1",
            "2^" * 2000 + "2",
            "sin(" * 500 + "1" + ")" * 500,
            "iif(1,1," * 400 + "1" + ")" * 400,
            "1+" * 3000 + "1",
        ]
        for text in deep:
            with self.subTest(text=text[:12]):
                refusal = policy.expression_refusal(text)
                self.assertIsNotNone(refusal)
                self.assertIn("expression refused", refusal["reason"])
        # Ordinary nesting still passes.
        self.assertIsNone(policy.expression_refusal("(" * 10 + "1" + ")" * 10))
        self.assertIsNone(policy.expression_refusal("- - 1"))


class BulkSetExpressionsTests(unittest.TestCase):
    def setUp(self):
        self.tool = _Tool("Transform1", "Transform")
        self.comp = _Comp([self.tool])

    def _op(self, expression):
        return {**_SCOPE, "tool_name": "Transform1", "input_name": "Size", "expression": expression}

    def test_lua_script_expression_is_refused_before_fusion_sees_it(self):
        result = _run(self.comp, "bulk_set_expressions",
                      {"ops": [self._op(":os.execute('touch /tmp/x')")]})
        self.assertEqual(self.tool.inputs["Size"].expressions, [])
        self.assertIn("position 0", result["results"][0]["error"])

    def test_arithmetic_expression_still_reaches_fusion(self):
        result = _run(self.comp, "bulk_set_expressions",
                      {"ops": [self._op("Transform1.Size * 2 + sin(time / 10)")]})
        self.assertEqual(result["results"][0].get("success"), True, result)
        self.assertEqual(self.tool.inputs["Size"].expressions,
                         [("Transform1.Size * 2 + sin(time / 10)", 0)])


class ToolTypeTests(unittest.TestCase):
    def test_add_tool_refuses_file_writing_and_command_tools(self):
        for tool_type in ("Saver", "saver", "uSaver", "RunCommand", "ExporterFBX"):
            for action in ("add_tool", "safe_add_tool"):
                with self.subTest(tool_type=tool_type, action=action):
                    comp = _Comp()
                    result = _run(comp, action, {"tool_type": tool_type})
                    self.assertTrue(_refused(result), result)
                    self.assertEqual(comp.added, [])

    def test_add_tool_still_adds_ordinary_tools(self):
        comp = _Comp()
        result = _run(comp, "add_tool", {"tool_type": "Blur"})
        self.assertEqual(comp.added, ["Blur"])
        self.assertEqual(result["tool_type"], "Blur")

    def test_copy_tool_refuses_to_duplicate_a_saver(self):
        comp = _Comp([_Tool("Saver1", "Saver")])
        result = _run(comp, "copy_tool", {"tool_name": "Saver1"})
        self.assertTrue(_refused(result), result)
        self.assertEqual(comp.added, [])

    def test_copy_tool_still_duplicates_ordinary_tools(self):
        comp = _Comp([_Tool("Blur1", "Blur")])
        result = _run(comp, "copy_tool", {"tool_name": "Blur1"})
        self.assertTrue(result.get("success"), result)
        self.assertEqual(comp.added, ["Blur"])

    def test_installed_fuses_can_be_added(self):
        # A Fuse's code was installed beforehand through the confirm-gated
        # fuse_plugin workflow (install, restart, add); adding it is allowed.
        for action in ("add_tool", "safe_add_tool"):
            with self.subTest(action=action):
                comp = _Comp()
                result = _run(comp, action, {"tool_type": "Fuse.Wave"})
                self.assertFalse(_refused(result), result)
                self.assertEqual(comp.added, ["Fuse.Wave"])
        self.assertIsNone(policy.tool_type_refusal("Fuse.Wave"))
        self.assertIsNone(policy.input_write_refusal("Fuse.Wave", "Amount", 0.5))
        tool = _Tool("Transform1", "Transform")
        comp = _Comp([tool])
        result = _run(comp, "add_modifier",
                      {"tool_name": "Transform1", "input_name": "Size", "modifier": "Fuse.Wave"})
        self.assertFalse(_refused(result), result)
        self.assertEqual(tool.modifiers, [("Size", "Fuse.Wave")])

    def test_add_modifier_refuses_denied_tools(self):
        tool = _Tool("Transform1", "Transform")
        comp = _Comp([tool])
        result = _run(comp, "add_modifier",
                      {"tool_name": "Transform1", "input_name": "Size", "modifier": "uSaver"})
        self.assertTrue(_refused(result), result)
        self.assertEqual(tool.modifiers, [])


class InputWriteTests(unittest.TestCase):
    def setUp(self):
        self.tool = _Tool("Transform1", "Transform")
        self.saver = _Tool("Saver1", "Saver")
        self.custom = _Tool("Custom1", "Custom")
        self.text = _Tool("Text1", "TextPlus")
        self.comp = _Comp([self.tool, self.saver, self.custom, self.text])

    def test_script_inputs_are_refused_on_every_write_path(self):
        script = "os.execute('touch /tmp/x')"
        cases = [
            ("set_input", {"tool_name": "Transform1", "input_name": "FrameRenderScript", "value": script}),
            ("set_input", {"tool_name": "Transform1", "input_name": "StartRenderScripts", "value": script}),
            ("safe_set_inputs", {"tool_name": "Transform1", "inputs": {"EndRenderScripts": script}}),
            ("bulk_set_inputs", {"ops": [{**_SCOPE, "tool_name": "Transform1",
                                          "input_name": "FrameRenderScript", "value": script}]}),
            ("set_text_plus", {"tool_name": "Text1", "input_name": "FrameRenderScript", "text": script}),
            ("add_keyframe", {"tool_name": "Transform1", "input_name": "FrameRenderScript",
                              "time": 0, "value": script}),
            ("set_attrs", {"tool_name": "Transform1", "attrs": {"BTNCS_Execute": script}}),
        ]
        for action, params in cases:
            with self.subTest(action=action):
                result = _run(self.comp, action, params)
                if action == "bulk_set_inputs":
                    self.assertIn(policy.REFUSAL_CODE, result["results"][0]["error"])
                else:
                    self.assertTrue(_refused(result), result)
        self.assertEqual(self.tool.set_inputs, [])
        self.assertEqual(self.text.set_inputs, [])
        self.assertEqual(self.tool.inputs["FrameRenderScript"].assignments, {})
        self.assertEqual(self.tool.set_attrs, [])

    def test_mask_raw_inputs_cannot_carry_a_script(self):
        comp = _Comp()
        result = _run(comp, "add_fusion_mask", {"inputs": {"FrameRenderScript": "print(1)"}})
        self.assertTrue(_refused(result), result)
        self.assertEqual(comp.added, [])

    def test_inputs_on_a_saver_cannot_be_written(self):
        result = _run(self.comp, "set_input",
                      {"tool_name": "Saver1", "input_name": "Clip", "value": "/tmp/out.exr"})
        self.assertTrue(_refused(result), result)
        self.assertEqual(self.saver.set_inputs, [])

    def test_custom_tool_strings_must_pass_the_expression_parser(self):
        refused = _run(self.comp, "set_input",
                       {"tool_name": "Custom1", "input_name": "RedExpression", "value": "os.exit()"})
        self.assertTrue(_refused(refused), refused)
        self.assertEqual(self.custom.set_inputs, [])
        for value in ("0.5 * time", "getr1w(x*2, y*2) * n1", "if(a1 > 0, c1, 0)"):
            accepted = _run(self.comp, "set_input",
                            {"tool_name": "Custom1", "input_name": "RedExpression", "value": value})
            self.assertTrue(accepted.get("success"), (value, accepted))
        # The Custom Tool extras do not leak into ordinary expressions.
        tool_op = {**_SCOPE, "tool_name": "Transform1", "input_name": "Size", "expression": "getr1w(x, y)"}
        result = _run(self.comp, "bulk_set_expressions", {"ops": [tool_op]})
        self.assertIn(policy.REFUSAL_CODE, result["results"][0]["error"])

    def test_script_toggles_are_still_refused_as_direct_writes(self):
        for name in ("FrameRenderScriptNest", "StartEndRenderScripts", "INPS_ExecuteOnChange"):
            with self.subTest(name=name):
                result = _run(self.comp, "set_input", {"tool_name": "Transform1", "input_name": name, "value": 0})
                self.assertTrue(_refused(result), result)
        self.assertIsNone(policy.code_name_refusal("Description"))

    def test_ordinary_writes_still_work(self):
        self.assertTrue(_run(self.comp, "set_input",
                             {"tool_name": "Transform1", "input_name": "Size", "value": 2})["success"])
        result = _run(self.comp, "set_text_plus", {"tool_name": "Text1", "text": "Hello: world (1 + 1)"})
        self.assertTrue(result["success"], result)
        result = _run(self.comp, "safe_set_inputs", {"tool_name": "Transform1", "inputs": {"Size": 1.5}})
        self.assertTrue(result["success"], result)
        self.assertTrue(_run(self.comp, "set_attrs",
                             {"tool_name": "Transform1", "attrs": {"TOOLS_Name": "Zoom"}})["success"])


_CLEAN_SETTING = """{
\tTools = ordered() {
\t\t-- a comment
\t\tBlur1 = Blur {
\t\t\tCtrlWZoom = false,
\t\t\tInputs = {
\t\t\t\tXBlurSize = Input { Value = 2.5, },
\t\t\t\tBlend = Input { Value = -0.25, Expression = "Transform1.Size * 0.5", },
\t\t\t\tLabel = Input { Value = "Mr. \\"Quote\\" : -- not a comment", },
\t\t\t\tKeys = Input { SourceOp = "Blur1Spline", Source = "Value", },
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 110, -33.5 } },
\t\t},
\t\tBlur1Spline = BezierSpline {
\t\t\tKeyFrames = { [0] = { 0, RH = { 3, 0.3 }, Flags = { Linear = true } }, [10] = { 1 } },
\t\t},
\t\tGroup1 = GroupOperator {
\t\t\tInputs = ordered() { Input1 = InstanceInput { SourceOp = "Blur1", Source = "Blend", Default = 1e-05, }, },
\t\t\tTools = ordered() { },
\t\t},
\t},
\tActiveTool = "Blur1",
}
"""

# Synthetic, written for this test: the harmless constructs real templates
# use, together in one file.
_HARMLESS_TEMPLATE = """{
\tTools = ordered() {
\t\tWave1 = Fuse.Wave {
\t\t\tInputs = {
\t\t\t\tAmount = Input { Value = 0.5, Expression = "Size/-2", },
\t\t\t\tPhase = Input { Expression = "Count > 0 and 1/Count or 0", },
\t\t\t\tFrameRenderScriptNest = Input { },
\t\t\t\tStartRenderScripts = Input { Value = 0, },
\t\t\t\tEndRenderScripts = Input { },
\t\t\t\tStartEndRenderScripts = Input { },
\t\t\t},
\t\t},
\t\tSoft1 = ofx.com.example.fx.SoftBlur {
\t\t\tInputs = {
\t\t\t\tRadius = Input { Expression = "Rig1.Transform3DOp.Translate.X + num1", },
\t\t\t\tTint = Input { Expression = "Mat1.MtlStdInputs.Diffuse.Color.Red", },
\t\t\t\tCenter = Input { Expression = "Point(0.5, time/100)", },
\t\t\t\tGain = Input { Expression = "not (time > 2) and Width or Height", },
\t\t\t},
\t\t},
\t\tPixels1 = Custom {
\t\t\tInputs = {
\t\t\t\tRedExpression = Input { Value = "getr1w(x*2, y*2)", },
\t\t\t\tAlphaExpression = Input { Value = "if(a1 > 0, c1*n2, 0)", },
\t\t\t\tPointExpressionX = Input { Value = "p1x*n1 + p2x", },
\t\t\t},
\t\t\tUserControls = ordered() { Reset = { LINKID_DataType = "Number", BTNCS_Execute = "", }, },
\t\t},
\t},
}
"""

_DIRTY_SETTINGS = {
    "saver tool": _CLEAN_SETTING.replace("Blur1 = Blur {", "Blur1 = Saver {"),
    "usd saver tool": _CLEAN_SETTING.replace("Blur1 = Blur {", "Blur1 = uSaver {"),
    "fuse with two parts": _CLEAN_SETTING.replace("Blur1 = Blur {", "Blur1 = Fuse.A.B {"),
    "ofx call": _CLEAN_SETTING.replace("Blur1 = Blur {", "Blur1 = ofx.a.b(1) {"),
    "other dotted": _CLEAN_SETTING.replace("Blur1 = Blur {", "Blur1 = bmd.Thing {"),
    "render script": _CLEAN_SETTING.replace("CtrlWZoom = false,", 'FrameRenderScript = "os.exit()",'),
    "render script value": _CLEAN_SETTING.replace(
        "CtrlWZoom = false,", 'FrameRenderScript = Input { Value = "Width = 1", },'),
    "render script connection": _CLEAN_SETTING.replace(
        "CtrlWZoom = false,", 'FrameRenderScript = Input { SourceOp = "Other", Source = "Value", },'),
    "render script expression": _CLEAN_SETTING.replace(
        "CtrlWZoom = false,", 'StartRenderScripts = Input { Expression = "1", },'),
    "button that runs one character": _CLEAN_SETTING.replace(
        "CtrlWZoom = false,", 'UserControls = { B = { BTNCS_Execute = "1" } },'),
    "string expression": _CLEAN_SETTING.replace('"Transform1.Size * 0.5"', '"(A == 0) and \\"UVW\\" or 0"'),
    "global read in expression": _CLEAN_SETTING.replace('"Transform1.Size * 0.5"', '"os.time"'),
    "unknown pixel function": _CLEAN_SETTING.replace(
        "Blur1 = Blur {", "Blur1 = Custom {").replace('Value = "Mr. \\"Quote\\" : -- not a comment"',
                                                     'Value = "getq1b(x, y)"'),
    "button script": _CLEAN_SETTING.replace("CtrlWZoom = false,",
                                            'UserControls = { B = { BTNCS_Execute = "os.exit()" } },'),
    "lua expression": _CLEAN_SETTING.replace('"Transform1.Size * 0.5"', '":os.exit()"'),
    "custom tool string": _CLEAN_SETTING.replace("Blur1 = Blur {", "Blur1 = Custom {"),
    "function call": _CLEAN_SETTING.replace("Value = 2.5", 'Value = os.execute("x")'),
    "bare call": _CLEAN_SETTING.replace("Value = 2.5", 'Value = dofile "x"'),
    "global constructor": _CLEAN_SETTING.replace("Blur1 = Blur {", "Blur1 = setmetatable {"),
    "concatenation": _CLEAN_SETTING.replace('"Blur1Spline"', '"Blur1" .. "Spline"'),
    "arithmetic": _CLEAN_SETTING.replace("Value = 2.5", "Value = 2 + 0.5"),
    "computed key": _CLEAN_SETTING.replace("[10] =", "[x] ="),
    "long string": _CLEAN_SETTING.replace('"Blur1Spline"', "[[Blur1Spline]]"),
    "function": _CLEAN_SETTING.replace("Value = 2.5", "Value = function() end"),
    "bare global": _CLEAN_SETTING.replace("Value = 2.5", "Value = os"),
    "method call": _CLEAN_SETTING.replace("Value = 2.5", "Value = comp:Render()"),
}


class SettingsTextTests(unittest.TestCase):
    def test_a_fusion_style_setting_is_accepted(self):
        self.assertIsNone(policy.settings_text_refusal(_CLEAN_SETTING))

    def test_harmless_template_constructs_are_accepted(self):
        self.assertIsNone(policy.settings_text_refusal(_HARMLESS_TEMPLATE))
        self.assertIsNone(policy.settings_text_refusal("﻿" + _HARMLESS_TEMPLATE))

    def test_a_file_with_a_utf8_bom_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bom.setting")
            with open(path, "wb") as handle:
                handle.write(b"\xef\xbb\xbf" + _HARMLESS_TEMPLATE.encode("utf-8"))
            self.assertIsNone(policy.settings_file_refusal(path))

    def test_deeply_nested_settings_are_refused_cleanly(self):
        refusal = policy.settings_text_refusal("{" * 5000 + "}" * 5000)
        self.assertIsNotNone(refusal)
        self.assertIn("too deep", refusal["reason"])

    def test_code_bearing_settings_are_refused(self):
        for label, text in _DIRTY_SETTINGS.items():
            with self.subTest(label=label):
                refusal = policy.settings_text_refusal(text)
                self.assertIsNotNone(refusal, label)
                self.assertIn("line", refusal)

    def _write(self, tmp, text, name="in.setting"):
        path = os.path.join(tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_group_settings_load_refuses_a_script_bearing_file(self):
        group = _Tool("Group1", "GroupOperator")
        comp = _Comp([group])
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, _DIRTY_SETTINGS["render script"])
            result = _run(comp, "group_settings_load", {"group_name": "Group1", "settings_path": path})
            self.assertTrue(_refused(result), result)
            self.assertEqual(group.loaded, [])
            clean = self._write(tmp, _CLEAN_SETTING, "clean.setting")
            result = _run(comp, "group_settings_load", {"group_name": "Group1", "settings_path": clean})
            self.assertTrue(result.get("success"), result)
            self.assertEqual(group.loaded, [clean])

    def test_comp_imports_refuse_a_file_writing_comp(self):
        class _Item:
            def __init__(self):
                self.imported = []

            def ImportFusionComp(self, path):
                self.imported.append(path)
                return object()

        with tempfile.TemporaryDirectory() as tmp:
            dirty = self._write(tmp, _DIRTY_SETTINGS["saver tool"], "dirty.comp")
            clean = self._write(tmp, _CLEAN_SETTING, "clean.comp")

            item = _Item()
            with patch.object(server, "_get_item", return_value=(None, item, None)):
                result = server.timeline_item_fusion("import_comp", {"path": dirty})
                self.assertTrue(_refused(result), result)
                self.assertEqual(item.imported, [])
                result = server.timeline_item_fusion("import_comp", {"path": clean})
                self.assertTrue(result.get("success"), result)
                self.assertEqual(item.imported, [clean])

            item = _Item()
            with patch.object(granular_timeline_item, "_get_timeline_item", return_value=(item, None)):
                result = granular_timeline_item.ti_import_fusion_comp(dirty)
                self.assertTrue(_refused(result), result)
                self.assertEqual(item.imported, [])
                result = granular_timeline_item.ti_import_fusion_comp(clean)
                self.assertTrue(result.get("success"), result)

    def test_unreadable_file_is_refused_not_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bin.comp")
            with open(path, "wb") as handle:
                handle.write(b"\xff\xfe\x00{")
            self.assertIsNotNone(policy.settings_file_refusal(path))


# Every call that hands caller-influenced text or a tool type to Fusion, by
# call shape. A new call site fails here until it is routed through
# fusion_input_policy and added to this table.
_GATED_CALLS = {
    "SetExpression": {"src/server.py": {"_fusion_comp_bulk_set_expressions"}},
    "AddTool": {"src/server.py": {"_safe_add_fusion_tool", "_fusion_add_mask", "fusion_comp"}},
    "AddModifier": {"src/server.py": {"fusion_comp"}},
    "LoadSettings": {"src/server.py": {"_fusion_group_settings_load", "fusion_comp"}},
    "ImportFusionComp": {"src/server.py": {"_copy_fusion_comps", "timeline_item_fusion"},
                         "src/granular/timeline_item.py": {"ti_import_fusion_comp"}},
    "SetInput": {"src/server.py": {"_fusion_comp_bulk_set_inputs", "_safe_set_fusion_inputs",
                                   "_fusion_set_point_input", "_fusion_add_mask",
                                   "_fusion_set_text_plus", "fusion_comp",
                                   "_timeline_set_title_text", "_fusion_set_input"}},
}


def _called(node):
    """The Fusion method a call reaches, through `_fusion_set_input` too."""
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
        if isinstance(node.func, ast.Name) and node.func.id == "_fusion_set_input":
            return "SetInput"
    return None


class CallSiteGuardTests(unittest.TestCase):
    def _call_sites(self):
        found = {}
        for path in sorted((ROOT / "src").rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            stack = []

            def visit(node):
                is_func = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                if is_func:
                    stack.append(node.name)
                if _called(node) in _GATED_CALLS:
                    outer = stack[0] if stack else "<module>"
                    inner = stack[-1] if stack else "<module>"
                    found.setdefault(_called(node), set()).add((rel, outer, inner, node.lineno))
                for child in ast.iter_child_nodes(node):
                    visit(child)
                if is_func:
                    stack.pop()

            visit(tree)
        return found

    def test_no_ungated_fusion_call_sites(self):
        unexpected = []
        for call, sites in self._call_sites().items():
            for rel, outer, inner, line in sites:
                allowed = _GATED_CALLS[call].get(rel, set())
                if outer not in allowed and inner not in allowed:
                    unexpected.append(f"{rel}:{line} {call} in {inner}")
        self.assertEqual(unexpected, [], "route new Fusion writes through src/utils/fusion_input_policy.py")

    def test_every_gated_site_still_calls_the_policy(self):
        source = (ROOT / "src" / "server.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        functions = {node.name: node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        # Server-chosen inputs and the server's own exported files, not caller text.
        # `_fusion_set_input` is only the writer: its callers are the sites checked here.
        exempt = {"_copy_fusion_comps", "_fusion_set_point_input", "_timeline_set_title_text",
                  "_fusion_set_input"}
        for call, files in _GATED_CALLS.items():
            for name in files.get("src/server.py", set()) - exempt:
                with self.subTest(call=call, function=name):
                    body = ast.get_source_segment(source, functions[name])
                    self.assertRegex(body, r"_fusion_policy\.|_fusion_write_refusal\(")


if __name__ == "__main__":
    unittest.main()
