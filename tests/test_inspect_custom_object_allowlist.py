"""inspect_custom_object may only walk documented, side-effect-free getters.

The tool takes a caller-written dotted path such as
``resolve.GetProjectManager().GetCurrentProject()``. Each step must be a getter
named in ``INSPECTABLE_GETTERS`` for the class reached so far; anything else —
a mutating method, a private attribute, a plain attribute read — is refused
before Resolve is touched.
"""
import re
import unittest
from pathlib import Path

import src.granular.resolve_control as rc
from src.utils import object_inspection as oi

API_DOC = Path(__file__).resolve().parents[1] / "docs" / "reference" / "resolve_scripting_api.txt"


class _Transport:
    _token = "bridge-secret-do-not-leak"


class _Project:
    def __init__(self, log):
        self._log = log

    def GetName(self):
        self._log.append("Project.GetName")
        return "Demo"

    def DeleteAllRenderJobs(self):
        self._log.append("Project.DeleteAllRenderJobs")
        return True


class _ProjectManager:
    def __init__(self, log):
        self._log = log

    def GetCurrentProject(self):
        self._log.append("ProjectManager.GetCurrentProject")
        return _Project(self._log)


class _Resolve:
    def __init__(self):
        self.log = []
        self._transport = _Transport()

    def GetProjectManager(self):
        self.log.append("Resolve.GetProjectManager")
        return _ProjectManager(self.log)

    def Quit(self):
        self.log.append("Resolve.Quit")
        return True

    def GetVersionString(self):
        self.log.append("Resolve.GetVersionString")
        return "19.1.3.7"


class InspectCustomObjectAllowlistTest(unittest.TestCase):
    def setUp(self):
        self.resolve = _Resolve()
        self._orig = rc.get_resolve
        rc.get_resolve = lambda: self.resolve

    def tearDown(self):
        rc.get_resolve = self._orig

    def _assert_refused(self, path):
        out = rc.inspect_custom_object(path)
        self.assertIn("error", out, out)
        return out

    def test_quit_is_refused_and_never_called(self):
        out = self._assert_refused("resolve.Quit()")
        self.assertNotIn("Resolve.Quit", self.resolve.log)
        # The refusal names what is allowed instead.
        self.assertIn("GetProjectManager()", out["error"])
        self.assertIn("GetProjectManager", out["allowed"])

    def test_delete_all_render_jobs_is_refused_and_never_called(self):
        self._assert_refused("resolve.GetProjectManager().GetCurrentProject().DeleteAllRenderJobs()")
        self.assertNotIn("Project.DeleteAllRenderJobs", self.resolve.log)

    def test_bridge_token_is_not_reachable(self):
        out = self._assert_refused("resolve._transport._token")
        self.assertNotIn("bridge-secret-do-not-leak", repr(out))

    def test_private_method_call_is_refused(self):
        self._assert_refused("resolve._transport()")

    def test_plain_attribute_walk_is_refused(self):
        out = self._assert_refused("resolve.GetProjectManager")
        self.assertEqual(self.resolve.log, [])
        self.assertIn("()", out["error"])

    def test_getter_with_arguments_is_refused(self):
        self._assert_refused("resolve.GetProjectManager().GetCurrentProject().GetTimelineByIndex(1)")

    def test_walk_past_a_plain_value_is_refused(self):
        self._assert_refused("resolve.GetVersionString().GetName()")

    def test_get_name_works(self):
        out = rc.inspect_custom_object("resolve.GetProjectManager().GetCurrentProject().GetName()")
        self.assertNotIn("error", out, out)
        self.assertEqual(out["str"], "Demo")
        self.assertEqual(
            self.resolve.log,
            ["Resolve.GetProjectManager", "ProjectManager.GetCurrentProject", "Project.GetName"],
        )

    def test_path_without_resolve_prefix_still_works(self):
        out = rc.inspect_custom_object("GetProjectManager().GetCurrentProject()")
        self.assertNotIn("error", out, out)

    def test_bare_resolve_inspects_the_root(self):
        out = rc.inspect_custom_object("resolve")
        self.assertNotIn("error", out, out)
        self.assertEqual(self.resolve.log, [])


def _documented_methods():
    """{class: {method: signature}} from the bundled API reference, deprecated part excluded."""
    text = API_DOC.read_text(encoding="utf-8")
    text = text.split("Deprecated Resolve API Functions", 1)[0]
    classes = {}
    current = None
    for line in text.splitlines():
        heading = re.fullmatch(r"([A-Z][A-Za-z]+)", line)
        if heading:
            current = classes.setdefault(heading.group(1), {})
            continue
        method = re.match(r"^ +([A-Za-z]+)\(([^)]*)\)\s+-->", line)
        if method and current is not None:
            current[method.group(1)] = method.group(2)
    return classes


# Getters that do work or change state when called, so they never belong on
# the list even though they read like getters.
_NOT_GETTERS = {"GetCurrentClipThumbnailImage", "GetFusion", "GetUIManager"}


class AllowlistMatchesApiReferenceTest(unittest.TestCase):
    def test_every_allowed_getter_is_documented_on_its_class_and_takes_no_required_argument(self):
        documented = _documented_methods()
        for cls, getters in oi.INSPECTABLE_GETTERS.items():
            self.assertIn(cls, documented, f"{cls} is not a class in the API reference")
            for name, result_cls in getters.items():
                self.assertIn(name, documented[cls], f"{cls}.{name} is not documented")
                params = [p.strip() for p in documented[cls][name].split(",") if p.strip()]
                for param in params:
                    self.assertIn("=", param, f"{cls}.{name} needs an argument: {param}")
                self.assertNotIn(name, _NOT_GETTERS)
                self.assertFalse(name.startswith("_"))
                if result_cls is not None:
                    self.assertIn(result_cls, oi.INSPECTABLE_GETTERS,
                                  f"{cls}.{name} leads to {result_cls}, which has no getter list")

    def test_no_mutating_verbs_on_the_list(self):
        for cls, getters in oi.INSPECTABLE_GETTERS.items():
            for name in getters:
                self.assertRegex(name, r"^(Get|Is)[A-Z]", f"{cls}.{name} is not a getter name")


class NoOtherCallerNamedMethodWalkTest(unittest.TestCase):
    """A tool that calls a method named by its caller must go through the allowlist."""

    def test_only_the_shared_walker_splits_a_dotted_path_into_calls(self):
        root = Path(__file__).resolve().parents[1] / "src"
        offenders = []
        pattern = re.compile(r"getattr\(\s*\w+\s*,\s*(method_name|part|object_path|attr_path)\b")
        for path in root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "object_path" in text and pattern.search(text):
                if path.name != "object_inspection.py":
                    offenders.append(str(path.relative_to(root)))
        self.assertEqual(offenders, [], "walk caller paths with object_inspection.walk_getter_path")


if __name__ == "__main__":
    unittest.main()
