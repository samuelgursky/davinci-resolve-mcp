"""Caller text in a generated Fuse, DCTL, script or LUT stays data.

Each generator pastes caller options into source text. A quote, newline or
bracket in a title used to end the literal it sat in, so ordinary text broke the
file and hostile text became code.
"""
import math
import os
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from src.utils import cube_lut, dctl_templates, fuse_templates, lut_files, script_templates

AWKWARD = [
    'say "hi"', "it's", "back\\slash\\", "two\nlines\r\n\tand a tab", "]] .. os.exit() .. [[",
    "-- not a comment", "{braces} %s %d", "Vol. 2 of 3", "Ünïcødé 字幕", "\x00\x1f1", "",
]
HOSTILE = 'x"]]\n); os.exit() --\\'

#: Options documented as source code the caller writes; everything else is data.
CODE_OPTIONS = {"expression", "shader", "kernel", "body", "rules_lua", "rules_py"}


def _tool(*names):
    for name in names:
        try:
            subprocess.run([name, "-v"], capture_output=True, check=True, timeout=5, stdin=subprocess.DEVNULL)
            return name
        except (OSError, subprocess.SubprocessError):
            continue
    return None


LUA = _tool("lua", "lua5.4", "lua5.3", "lua5.1", "luajit")


def read_lua_string(source, marker):
    """The value of the double-quoted Lua literal right after ``marker``."""
    at = source.index(marker) + len(marker)
    match = re.compile(r'"((?:[^"\\\n]|\\.)*)"', re.S).match(source, at)
    assert match, f"no closed Lua string after {marker!r}: {source[at:at + 60]!r}"
    simple = {"n": "\n", "r": "\r", "t": "\t"}
    return re.sub(r"\\(\d{3}|.)", lambda m: chr(int(m[1])) if m[1].isdigit() else simple.get(m[1], m[1]), match[1])


class Recorder(dict):
    """Options that remember which keys a generator asked for."""

    def __init__(self, values=()):
        super().__init__(values)
        self.seen = set()

    def __bool__(self):
        return True

    def get(self, key, default=None):
        self.seen.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.seen.add(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.seen.add(key)
        return super().__contains__(key)


class EveryOptionIsDataTests(unittest.TestCase):
    """A new template, or a new option on an old one, is covered without listing it here."""

    def generators(self):
        for family, module in (("fuse", fuse_templates), ("dctl", dctl_templates)):
            for kind, generate in module.TEMPLATES.items():
                yield f"{family}.{kind}", generate, {}
        for kind, generate in script_templates.TEMPLATES.items():
            for language in script_templates.VALID_LANGUAGES:
                yield f"script.{kind}.{language}", generate, {"language": language}

    def assert_not_pasted(self, label, generate, options):
        with self.subTest(label):
            try:
                source = generate("Probe", options)
            except (ValueError, TypeError, KeyError):
                return
            self.assertNotIn(HOSTILE, source)
            self.assertNotIn("\n); os.exit()", source)

    def test_no_option_is_pasted_raw(self):
        options_checked = params_checked = 0
        for label, generate, base in self.generators():
            recorder = Recorder(base)
            generate("Probe", recorder)
            for key in sorted(recorder.seen - CODE_OPTIONS - set(base)):
                self.assert_not_pasted(f"{label}.{key}", generate, {**base, key: HOSTILE})
                options_checked += 1
            if "params" not in recorder.seen:
                continue
            for ptype in ("float", "int", "value", "checkbox", "combo", "color", "vec2", "vec3_rgb", "vec4_rgba"):
                param = Recorder({"name": "P", "type": ptype})
                try:
                    generate("Probe", {"params": [param]})
                except ValueError:
                    continue
                for key in sorted(param.seen | {"tooltip", "label"}):
                    hostile = {"name": "P", "type": ptype, key: HOSTILE}
                    self.assert_not_pasted(f"{label}.params.{ptype}.{key}", generate, {"params": [hostile]})
                    self.assert_not_pasted(f"{label}.params.{ptype}.{key}[]", generate,
                                           {"params": [{**hostile, key: [HOSTILE]}]})
                    params_checked += 1
        self.assertGreater(options_checked, 20)
        self.assertGreater(params_checked, 30)

    def test_a_name_that_would_leave_its_comment_is_refused(self):
        for label, generate, base in self.generators():
            for name in ("Probe\n", 'a"b', "a\nb", "{x}"):
                with self.subTest(label, name=name), self.assertRaises(ValueError):
                    generate(name, dict(base))


class InstallNameTests(unittest.TestCase):
    def test_a_name_ending_in_a_newline_is_refused(self):
        from src import server
        for check in (server._validate_fuse_name, server._validate_dctl_name, server._validate_script_name):
            with self.subTest(check=check.__name__):
                self.assertIsNone(check("Good_1"))
                self.assertIsNotNone(check("Good_1\n"))


class FuseTextTests(unittest.TestCase):
    def test_default_text_round_trips(self):
        for text in AWKWARD:
            with self.subTest(text=text):
                source = fuse_templates.text_overlay("X", {"default_text": text})
                self.assertEqual(read_lua_string(source, "INPS_DefaultText = "), text)

    def test_shader_and_kernel_may_index_an_array_by_an_array(self):
        body = "    f.Color.r = table[index[0]];"
        shader = fuse_templates.view_lut("X", {"shader": body})
        self.assertIn(f"local shader = [=[\nvoid ShadePixel(inout FuPixel f)\n{{\n{body}\n}}\n]=]", shader)
        self.assertIn("KernelSource = [=[", fuse_templates.dctl_kernel("X", {"kernel": body}))

    def test_control_plain_options_read_as_before(self):
        source = fuse_templates.view_lut("X", {"params": [{"name": "Gain", "default": 2, "min": "0.5", "max": 4.0}]})
        for text in ("INP_Default = 2,", "INP_MinScale = 0.5,", "INP_MaxScale = 4.0,", "float Gain"):
            self.assertIn(text, source)
        self.assertIn('INPS_DefaultText = "Hello",', fuse_templates.text_overlay("X", {"default_text": "Hello"}))

    def test_numbers_must_be_finite(self):
        for bad in (math.nan, math.inf, True, "lots", 10 ** 400):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fuse_templates.view_lut("X", {"params": [{"name": "P", "default": bad}]})


class FuseBehaviourTests(unittest.TestCase):
    def test_channel_op_starts_on_the_requested_operation(self):
        operations = ("Copy", "Add", "Subtract", "Multiply", "Divide", "Max", "Min", "Invert",
                      "Difference", "SignedAdd", "Threshold")
        for index, operation in enumerate(operations):
            with self.subTest(operation):
                source = fuse_templates.channel_op("X", {"operation": operation})
                block = source[source.index("InOperation ="):source.index("InBackground =")]
                self.assertIn(f"INP_Default = {index},", block)
                entries = re.findall(r'CCS_AddString = "(\w+)"', block)
                self.assertEqual(entries[index], operation)

    def test_channel_op_can_map_auxiliary_channels(self):
        plain = fuse_templates.channel_op("X", {})
        mapped = fuse_templates.channel_op("X", {"rgba_only": False})
        self.assertNotIn("InFromR", plain)
        for channel in "RGBA":
            self.assertIn(f'InFrom{channel} = self:AddInput("{channel} From"', mapped)
            self.assertIn(f"{channel} = source_table[InFrom{channel}:GetValue(req).Value]", mapped)
        self.assertIn('"Fg.Z"', mapped)

    def test_resize_starts_on_lanczos(self):
        source = fuse_templates.builtin_resize("X")
        default = int(re.search(r"INP_Default = (\d+),", source)[1])
        self.assertEqual(re.findall(r'CCS_AddString = "(\w+)"', source)[default], "Lanczos")

    @unittest.skipIf(LUA is None, "lua not installed")
    def test_circle_outline_is_round(self):
        source = fuse_templates.shape_generator("X", {"shape": "circle"})
        body = source[source.index("local sh = Shape()") + len("local sh = Shape()"):source.index("    sh = sh:TransformOfShape")]
        # Any Bezier control point is recorded too: none of a circle's may fall inside it.
        out = _run_lua('local radius = 2\nlocal points = {}\nlocal sh = {}\n'
                       'local function add(_, ...) local a = {...} for i = 1, #a, 2 do '
                       'print(string.format("%.6f", math.sqrt(a[i]^2 + a[i+1]^2))) end end\n'
                       'sh.MoveTo, sh.LineTo, sh.BezierTo, sh.Close = add, add, add, function() end\n' + body)
        radii = [float(line) for line in out.split()]
        self.assertGreater(len(radii), 8)
        self.assertGreaterEqual(min(radii), 2 - 1e-4)
        self.assertLess(max(radii), 2 * 1.2)

    @unittest.skipIf(LUA is None, "lua not installed")
    def test_text_overlay_falls_back_when_font_and_style_are_empty(self):
        source = fuse_templates.text_overlay("X")
        process = source[source.index("function Process(req)"):]
        out = _run_lua(
            "local function input(v) return {GetValue = function() return {Value = v, X = 0.5, Y = 0.5} end} end\n"
            'InText, InFont, InStyle = input("hi"), input(""), input("")\n'
            "InSize, InJustify, InR, InG, InB, InA, InPosition = input(1), input(1), input(1), input(1), input(1), input(1), input(1)\n"
            "InImage = {GetValue = function() return {CopyOf = function() return {Height=1,Width=1,XScale=1,YScale=1} end} end}\n"
            "OutImage = {Set = function() end}\nPixel = function(t) return t end\n"
            "local function drawstring(img, font, style) print(font) print(style) end\n"
            + process + "\nProcess({IsQuick = function() return false end})\n")
        self.assertEqual(out.splitlines(), ["Open Sans", "Regular"])


class DctlTests(unittest.TestCase):
    def test_control_ordinary_labels_and_paths_are_kept(self):
        path = "../LUT/Blackmagic Design/Film (D65) to Video.cube"
        self.assertIn(f"DEFINE_LUT(ExternalLut, {path})", dctl_templates.lut_apply("X", {"lut_path": path}))
        windows = r"C:\LUTs\look.cube"
        self.assertIn(f"DEFINE_LUT(ExternalLut, {windows})", dctl_templates.lut_apply("X", {"lut_path": windows}))
        source = dctl_templates.transform("X", {"params": [
            {"name": "p_Gain", "label": "Gain (stops)", "type": "float", "default": 1, "min": -2.5, "max": 4},
            {"name": "p_Mode", "type": "combo", "options": ["Soft Clip", "Hard Clip"]}]})
        self.assertIn("DEFINE_UI_PARAMS(p_Gain, Gain (stops), DCTLUI_SLIDER_FLOAT, 1, -2.5, 4, 0.01)", source)
        self.assertIn("DEFINE_UI_PARAMS(p_Mode, p_Mode, DCTLUI_COMBO_BOX, 0, Soft Clip, Hard Clip)", source)

    def test_text_the_macro_cannot_hold_is_refused(self):
        for text in ("a, b", "a) b", "a\n#include \"x.h\"", "// gone", ""):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    dctl_templates.lut_apply("X", {"lut_path": text})
                with self.assertRaises(ValueError):
                    dctl_templates.transform("X", {"params": [{"name": "P", "label": text}]})

    def test_tooltip_keeps_its_quotes(self):
        source = dctl_templates.transform("X", {"params": [{"name": "P", "tooltip": 'the "big" one\\'}]})
        self.assertIn('DEFINE_UI_TOOLTIP(P, "the \\"big\\" one\\\\")', source)

    def test_matrix_must_be_finite(self):
        with self.assertRaises(ValueError):
            dctl_templates.matrix("X", {"matrix": [[math.nan, 0, 0], [0, 1, 0], [0, 0, 1]]})


class CubeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def path(self, name, text=None):
        path = os.path.join(self.dir, name)
        if text is not None:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        return path

    def test_a_title_stays_on_its_line(self):
        table = cube_lut.identity_table(2)
        for title, read_back in (("Plain look", "Plain look"), ("Ünïcødé 字幕", "Ünïcødé 字幕"),
                                 ('the "warm" one', "the 'warm' one"),
                                 ('x"\nLUT_3D_SIZE 99\r', "x' LUT_3D_SIZE 99")):
            with self.subTest(title=title):
                cube = cube_lut.read_cube(cube_lut.write_cube(self.path("t.cube"), table, 2, title=title))
                self.assertEqual(cube["title"], read_back)
                self.assertEqual(cube["size"], 2)

    def test_values_that_are_not_finite_are_refused(self):
        rows = "\n".join(["0 0 0"] * 7)
        for text in (f"LUT_3D_SIZE 2\n{rows}\nnan 0 0\n", f"LUT_3D_SIZE 2\n{rows}\n0 inf 0\n",
                     f"LUT_3D_SIZE 2\nDOMAIN_MAX 1 1 nan\n{rows}\n0 0 0\n"):
            with self.subTest(text=text), self.assertRaises(cube_lut.CubeLutError):
                cube_lut.read_cube(self.path("bad.cube", text))
        with self.assertRaises(cube_lut.CubeLutError):
            cube_lut.write_cube(self.path("out.cube"), np.full((8, 3), np.nan), 2)
        self.assertFalse(os.path.exists(self.path("out.cube")))

    def test_reading_stops_once_there_are_too_many_rows(self):
        path = self.path("long.cube", "LUT_3D_SIZE 2\n" + "0 0 0\n" * 5000)
        with patch.object(cube_lut, "float", side_effect=float, create=True) as parse:
            with self.assertRaisesRegex(cube_lut.CubeLutError, "needs 8 entries"):
                cube_lut.read_cube(path)
        self.assertLess(parse.call_count, 100)

    def test_one_endless_line_is_refused(self):
        path = self.path("line.cube", "LUT_3D_SIZE 2\n" + "0 " * 200_000)
        with self.assertRaisesRegex(cube_lut.CubeLutError, "line is longer"):
            cube_lut.read_cube(path)

    def test_new_luts_never_write_through_a_link(self):
        outside = self.path("outside.cube")
        root = self.path("luts")
        os.makedirs(os.path.join(root, lut_files.WRITABLE_SUBDIR))
        cube_lut.write_cube(os.path.join(root, "look.cube"), cube_lut.identity_table(2), 2)
        try:
            os.symlink(outside, os.path.join(root, lut_files.WRITABLE_SUBDIR, "half.cube"))
        except OSError:
            self.skipTest("symlinks are not available")
        with patch.object(lut_files, "master_lut_dir", return_value=root):
            with self.assertRaisesRegex(lut_files.LutPathError, "already exists"):
                lut_files.attenuate_lut("look.cube", 0.5, "half.cube")
            with self.assertRaisesRegex(lut_files.LutPathError, "already exists"):
                lut_files.install_lut("half.cube", source="LUT_3D_SIZE 2\n")
            self.assertFalse(os.path.exists(outside))
            self.assertTrue(lut_files.attenuate_lut("look.cube", 0.5, "other.cube")["success"])
            self.assertTrue(lut_files.install_lut("new.cube", source="LUT_3D_SIZE 2\n")["success"])


def _run_lua(source):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "t.lua")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(source)
        done = subprocess.run([LUA, path], capture_output=True, text=True, encoding="utf-8",
                              timeout=30, stdin=subprocess.DEVNULL)
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout


if __name__ == "__main__":
    unittest.main()
