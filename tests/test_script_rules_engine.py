"""The media_rules script does what the requested rules say, in Lua and Python.

The generated scripts run here against fake Resolve objects: each scenario is
executed by both embedded engines, and the recorded setter calls are compared.
"""
import contextlib
import io
import os
import re
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

from src.server import script_plugin
from src.utils import script_templates
from src.utils.source_literals import lua_value
from tests.test_generated_source_escaping import AWKWARD, LUA

SETTERS = ("SetMetadata", "SetClipProperty", "SetClipColor", "AddFlag", "AddMarker", "SetMarkInOut")


class FakeClip:
    def __init__(self, spec):
        self.spec, self.calls = spec, spec["calls"]

    def GetClipProperty(self, key):
        return {"File Path": self.spec["path"], **self.spec.get("props", {})}.get(key, "")

    def GetMetadata(self, key):
        return self.spec.get("metadata", {}).get(key, "")

    def GetUniqueId(self):
        return self.spec["path"]

    def GetMarkInOut(self):
        return {}

    def __getattr__(self, name):
        if name not in SETTERS:
            return None  # a real Resolve object answers an unknown method with None

        def setter(*args):
            self.calls.append([os.path.basename(self.spec["path"]), name, *args])
            return name not in self.spec.get("refuse", ())
        return setter


def run_python(source, world):
    calls = []
    clips = [{**clip, "calls": calls} for clip in world["clips"]]

    def fresh():  # Resolve hands out new wrapper objects on every call
        return [FakeClip(clip) for clip in clips]

    def export(name, path):
        calls.append(["project", "ExportProject", path])
        return world.get("export_ok", True)

    timeline = types.SimpleNamespace(
        GetTrackCount=lambda kind: 1, GetItemListInTrack=lambda kind, n: fresh(),
        GetSelectedClips=(lambda: fresh()[:1]) if world.get("selection", True) else None)
    folder = types.SimpleNamespace(GetClipList=fresh, GetSubFolderList=lambda: [], GetName=lambda: "Master")
    pool = types.SimpleNamespace(
        GetRootFolder=lambda: folder, GetCurrentFolder=lambda: folder, GetSelectedClips=lambda: fresh()[:1],
        AddSubFolder=lambda parent, name: folder, MoveClips=lambda items, target: True)
    project = types.SimpleNamespace(GetName=lambda: world.get("project", "Show"), GetMediaPool=lambda: pool,
                                    GetCurrentTimeline=lambda: timeline)
    manager = types.SimpleNamespace(GetCurrentProject=lambda: project, ExportProject=export)
    resolve = types.SimpleNamespace(GetProjectManager=lambda: manager)
    module = types.ModuleType("DaVinciResolveScript")
    module.scriptapp = lambda name: resolve
    out = io.StringIO()
    with patch.dict("sys.modules", {"DaVinciResolveScript": module}), contextlib.redirect_stdout(out):
        exec(compile(source, "<generated>", "exec"), {"__name__": "generated"})
    return calls, out.getvalue()


LUA_WORLD = r"""
local function show(v) return (tostring(v):gsub("\\", "\\\\"):gsub("\n", "\\n"):gsub("\t", "\\t")) end
local function record(...)
    local parts = {}
    for i = 1, select("#", ...) do parts[i] = show((select(i, ...))) end
    print("CALL\t" .. table.concat(parts, "\t"))
end
local function contains(list, name) for _, v in ipairs(list or {}) do if v == name then return true end end return false end
local function clip(spec)
    local c = {}
    function c:GetClipProperty(key)
        if key == "File Path" then return spec.path end
        return (spec.props or {})[key] or ""
    end
    function c:GetMetadata(key) return (spec.metadata or {})[key] or "" end
    function c:GetUniqueId() return spec.path end
    function c:GetMarkInOut() return {} end
    for _, name in ipairs(SETTERS) do
        c[name] = function(_, ...)
            record(spec.path:match("([^/]+)$"), name, ...)
            return not contains(spec.refuse, name)
        end
    end
    return c
end
local function fresh(limit)
    local out = {}
    for i, spec in ipairs(WORLD.clips) do if not limit or i <= limit then out[i] = clip(spec) end end
    return out
end
local folder = {GetClipList = function() return fresh() end, GetSubFolderList = function() return {} end,
                GetName = function() return "Master" end}
local pool = {GetRootFolder = function() return folder end, GetCurrentFolder = function() return folder end,
              GetSelectedClips = function() return fresh(1) end, AddSubFolder = function() return folder end,
              MoveClips = function() return true end}
local timeline = {GetTrackCount = function() return 1 end, GetItemListInTrack = function() return fresh() end}
if WORLD.selection ~= false then timeline.GetSelectedClips = function() return fresh(1) end end
local project = {GetName = function() return WORLD.project or "Show" end, GetMediaPool = function() return pool end,
                 GetCurrentTimeline = function() return timeline end}
local manager = {GetCurrentProject = function() return project end,
                 ExportProject = function(_, _, path) record("project", "ExportProject", path) return WORLD.export_ok ~= false end}
function Resolve() return {GetProjectManager = function() return manager end} end
"""


def run_lua(source, world):
    script = f"local WORLD = {lua_value(world)}\nlocal SETTERS = {lua_value(list(SETTERS))}\n{LUA_WORLD}\ndo\n{source}\nend\n"
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "t.lua")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(script)
        done = subprocess.run([LUA, path], capture_output=True, text=True, encoding="utf-8",
                              timeout=30, stdin=subprocess.DEVNULL)
    if done.returncode:
        raise AssertionError(done.stderr)
    unescape = {"\\": "\\", "n": "\n", "t": "\t"}
    calls = [[re.sub(r"\\(.)", lambda m: unescape[m[1]], part) for part in line.split("\t")[1:]]
             for line in done.stdout.splitlines() if line.startswith("CALL\t")]
    return calls, done.stdout


ENGINES = {"py": run_python, **({"lua": run_lua} if LUA else {})}


def clip(name, **extra):
    return {"path": f"/media/day1/{name}", **extra}


class EngineTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def run_rules(self, rules, world, **options):
        """[(language, calls, printed)] for each engine; calls hold text, as Lua prints them."""
        results = []
        for language, run in ENGINES.items():
            # Through the tool, so the options are the ones a client sends.
            made = script_plugin("template", {"kind": "media_rules", "name": "Probe",
                                              "options": {"language": language, "rules": rules, **options}})
            self.assertIn("source", made, made)
            calls, printed = run(made["source"], world)
            results.append((language, [[str(part) for part in call] for call in calls], printed))
        return results

    def csv(self, text):
        path = os.path.join(self.dir, "log.csv")
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        return path


def set_scene(value, **rule):
    return {"name": "scene", "target": "media_pool_clips",
            "apply": [{"type": "set_metadata", "field": "Scene", "value": value}], **rule}


class RequestedRulesTests(EngineTestCase):
    def test_only_the_requested_rules_run(self):
        for _, calls, _ in self.run_rules([set_scene("12")], {"clips": [clip("A001_C002.mov")]}):
            self.assertEqual(calls, [["A001_C002.mov", "SetMetadata", "Scene", "12"]])

    def test_awkward_text_reaches_resolve_unchanged(self):
        texts = [t for t in AWKWARD if not re.search(r"\{|\x00|\r", t)]
        rules = [set_scene(text, name=text) for text in texts]
        for _, calls, _ in self.run_rules(rules, {"clips": [clip("a.mov")]}):
            self.assertEqual([call[-1] for call in calls], texts)

    def test_variables_and_lookup_tables(self):
        rules = [set_scene("{cam | lookup(CAMS)} {n | add(2)} {n | pad(4, '0')}",
                           extract=[{"source": "filename", "pattern": "NAME", "into": ["cam", "n"]}])]
        for language, pattern in (("py", r"^([A-Z])(\d+)"), ("lua", "^(%u)(%d+)")):
            if language not in ENGINES:
                continue
            source = script_templates.media_rules("Probe", {
                "language": language, "rules": rules, "variables": {"NAME": pattern, "CAMS": {"B": 'B "wide"'}}})
            calls, _ = ENGINES[language](source, {"clips": [clip("B7.mov")]})
            self.assertEqual(calls, [["B7.mov", "SetMetadata", "Scene", 'B "wide" 9 0007']], language)

    def test_options_that_cannot_be_honoured_are_refused(self):
        ok = [set_scene("1")]
        for options in (
            {"rule": ok}, {"rules": set_scene("1")}, {"rules": ["x"]}, {"rules": [{"apply": []}]},
            {"rules": [set_scene("1", target="selected_timeline_item")]},
            {"rules": [set_scene("1", condition="return true")]},
            {"rules": [set_scene("1", extract=[{"source": "path_segment:2", "pattern": "x"}])]},
            {"rules": [set_scene("1", aply=[])]},
            {"rules": [{"target": "media_pool_clips", "apply": [{"type": "delete_clip"}]}]},
            {"rules": [{"target": "media_pool_clips", "apply": [{"type": "set_metadata", "field": "Scene"}]}]},
            {"rules": ok, "variables": ["x"]}, {"external_data": {"csv": "a.csv"}},
            {"external_data": {"csv": "a.csv", "match_on": {"source": "filename", "column": "F", "strategy": "near"}}},
            {"language": "lua", "rules_py": "RULES = []"}, {"language": "py", "rules_lua": "local RULES = {}"},
            {"rules": ok, "rules_py": "RULES = []"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                script_templates.media_rules("Probe", {"language": "py", **options})

    def test_control_no_rules_still_gives_the_documented_example(self):
        for language in ("lua", "py"):
            self.assertIn("Shoot Date from file path", script_templates.media_rules("Probe", {"language": language}))

    def test_control_source_rules_are_used_as_written(self):
        self.assertIn("RULES = []  # mine", script_templates.media_rules("Probe", {"language": "py", "rules_py": "RULES = []  # mine"}))


class EngineSafetyTests(EngineTestCase):
    def test_a_failed_condition_stops_a_rule_without_extractors(self):
        condition = {"py": "lambda captures, vars: False", "lua": "function() return false end"}
        for language, run in ENGINES.items():
            lua = language == "lua"
            rule = ('{{ {a}target{b} = "media_pool_clips", condition = {c}, apply = {{ {{ type = "set_clip_color", value = "Red" }} }} }}'
                    .format(a="", b="", c=condition["lua"]) if lua else
                    '{"target": "media_pool_clips", "condition": %s, "apply": [{"type": "set_clip_color", "value": "Red"}]}' % condition["py"])
            options = {"rules_lua": f"local RULES = {{ {rule} }}"} if lua else {"rules_py": f"RULES = [{rule}]"}
            calls, _ = run(script_templates.media_rules("Probe", {"language": language, **options}), {"clips": [clip("a.mov")]})
            self.assertEqual(calls, [], language)

    def test_selected_timeline_items_means_the_selection(self):
        world = {"clips": [clip("a.mov"), clip("b.mov")]}
        rule = {"target": "selected_timeline_items", "apply": [{"type": "set_clip_color", "value": "Red"}]}
        for _, calls, _ in self.run_rules([rule], world):
            self.assertEqual(calls, [["a.mov", "SetClipColor", "Red"]])
        for _, calls, printed in self.run_rules([rule], {**world, "selection": False}):
            self.assertEqual(calls, [])
            self.assertIn("cannot read the timeline selection", printed)
        for _, calls, _ in self.run_rules([{**rule, "target": "timeline_items"}], world):
            self.assertEqual(len(calls), 2)

    def test_unmatched_clips_are_the_ones_no_rule_matched(self):
        rules = [set_scene("1", extract=[{"source": "filename", "pattern": "^a", "into": []}]),
                 {"target": "unmatched_clips", "apply": [{"type": "set_clip_color", "value": "Red"}]}]
        for _, calls, _ in self.run_rules(rules, {"clips": [clip("a.mov"), clip("b.mov")]}):
            self.assertEqual(calls, [["a.mov", "SetMetadata", "Scene", "1"], ["b.mov", "SetClipColor", "Red"]])

    def test_a_clip_without_a_spreadsheet_row_is_left_alone(self):
        data = {"csv": self.csv('\ufeffFilename,Scene,Note\r\na.mov,12,"say ""hi"", now"\r\nc.mov,,x\r\n'),
                "match_on": {"source": "filename", "column": "Filename"}}
        rule = {"target": "media_pool_clips", "apply": [
            {"type": "set_metadata", "field": "Scene", "value": "{external_data:Scene}"},
            {"type": "set_metadata", "field": "Comments", "value": "{external_data:Note}"}]}
        world = {"clips": [clip("a.mov"), clip("b.mov"), clip("c.mov")]}
        for _, calls, printed in self.run_rules([rule], world, external_data=data):
            self.assertEqual(calls, [["a.mov", "SetMetadata", "Scene", "12"],
                                     ["a.mov", "SetMetadata", "Comments", 'say "hi", now'],
                                     ["c.mov", "SetMetadata", "Comments", "x"]])
            self.assertIn("3 skipped", printed)

    def test_a_spreadsheet_that_cannot_be_read_stops_the_run(self):
        data = {"csv": os.path.join(self.dir, "missing.csv"), "match_on": {"source": "filename", "column": "Filename"}}
        for _, calls, printed in self.run_rules([set_scene("1")], {"clips": [clip("a.mov")]}, external_data=data):
            self.assertEqual(calls, [])
            self.assertIn("Nothing was changed", printed)

    def test_refused_writes_are_counted_as_failures(self):
        world = {"clips": [clip("a.mov"), clip("b.mov", refuse=["SetMetadata"])]}
        for _, calls, printed in self.run_rules([set_scene("1")], world):
            self.assertEqual(len(calls), 2)
            self.assertIn("Ran 1 action(s), 1 failed, 0 skipped", printed)
            self.assertRegex(printed, "FAILED set_metadata Scene")

    def test_dry_run_writes_nothing(self):
        for _, calls, printed in self.run_rules([set_scene("1")], {"clips": [clip("a.mov")]}, dry_run=True):
            self.assertEqual(calls, [])
            self.assertIn("would have run 1 action(s)", printed)

    def test_keywords_and_marks_use_calls_that_exist(self):
        rule = {"target": "media_pool_clips", "apply": [
            {"type": "add_keyword", "value": "night"}, {"type": "set_in_out", "in_point": 10, "out_point": 20}]}
        world = {"clips": [clip("a.mov", metadata={"Keywords": "ext"}), clip("b.mov", metadata={"Keywords": "day,night"})]}
        for _, calls, printed in self.run_rules([rule], world):
            self.assertEqual(calls, [["a.mov", "SetMetadata", "Keywords", "ext,night"], ["a.mov", "SetMarkInOut", "10", "20"],
                                     ["b.mov", "SetMarkInOut", "10", "20"]])
            self.assertIn("0 failed", printed)


class BackupTests(EngineTestCase):
    def sources(self):
        for language, run in ENGINES.items():
            source = script_templates.media_rules("Probe", {"language": language, "rules": [set_scene("1")]})
            switched = re.sub(r"(BACKUP_BEFORE_RUN\s*=\s*)(false|False)", lambda m: m[1] + {"f": "true", "F": "True"}[m[2][0]], source, count=1)
            self.assertNotEqual(source, switched)
            yield language, run, switched

    def test_backup_goes_to_the_home_folder_under_a_safe_name(self):
        world = {"clips": [clip("a.mov")], "project": "Ep 1/2: ../x"}
        with patch.dict(os.environ, {"HOME": self.dir, "USERPROFILE": self.dir}):
            for language, run, source in self.sources():
                calls, _ = run(source, world)
                with self.subTest(language=language):
                    path = calls[0][2]
                    self.assertEqual(os.path.dirname(path), self.dir)
                    self.assertRegex(os.path.basename(path), r"^Ep 1_2_ .._x_mcp_backup_\d{8}_\d{6}\.drp$")
                    self.assertEqual(calls[1][1], "SetMetadata")

    def test_a_failed_backup_stops_the_run(self):
        with patch.dict(os.environ, {"HOME": self.dir, "USERPROFILE": self.dir}):
            for language, run, source in self.sources():
                calls, printed = run(source, {"clips": [clip("a.mov")], "export_ok": False})
                with self.subTest(language=language):
                    self.assertEqual([call[1] for call in calls], ["ExportProject"])
                    self.assertIn("Nothing was changed", printed)


class EngineVocabularyTests(unittest.TestCase):
    """What the generator accepts is what both engines handle, and only real Resolve calls are made."""

    def test_accepted_words_are_handled_by_both_engines(self):
        for group in (script_templates.TARGETS, script_templates.SOURCES, script_templates.ACTIONS):
            for word in group:
                for language, engine in (("lua", script_templates.LUA_ENGINE), ("py", script_templates.PY_ENGINE)):
                    with self.subTest(word=word, language=language):
                        self.assertIn(word, engine)

    def test_engines_call_only_documented_resolve_methods(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "docs", "reference", "resolve_scripting_api.txt"), encoding="utf-8") as handle:
            documented = set(re.findall(r"\b([A-Z][A-Za-z]+)\(", handle.read()))
        called = set(re.findall(r"\b(?!csv\b)[a-z_]\w*[.:]([A-Z][a-zA-Z]+)\b", script_templates.LUA_ENGINE + script_templates.PY_ENGINE))
        self.assertGreater(len(called), 15)
        self.assertEqual(called - documented, set())


if __name__ == "__main__":
    unittest.main()
