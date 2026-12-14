"""The control panel's server answers for, and acts on, the project the page shows."""
from __future__ import annotations

import http.client
import json
import os
import threading
import unittest
from unittest import mock
from urllib.parse import quote

import src.analysis_dashboard as dash
from src import server
from tests._analysis_folder import analysis_folder


class Project:
    def __init__(self, name, uid):
        self.name, self.uid = name, uid

    def GetName(self):
        return self.name

    def GetUniqueId(self):
        return self.uid

    def GetMediaPool(self):
        return Pool()


class Folder:
    def GetName(self):
        return "Master"

    def GetClipList(self):
        return []

    def GetSubFolderList(self):
        return []


class Pool:
    def GetRootFolder(self):
        return Folder()

    def GetSelectedClips(self):
        return []


class Manager:
    """Projects in folders; `library` maps a folder path to its project names."""

    def __init__(self, current, library=None, folder=""):
        self.current, self.library = current, library or {(): [current.name]}
        self.at = ()
        self.folder_name = folder
        self.loaded = []

    def GetCurrentProject(self):
        return self.current

    def GetCurrentFolder(self):
        return self.at[-1] if self.loaded or self.at else self.folder_name

    def GetCurrentDatabase(self):
        return {"DbName": "Local", "DbType": "Disk"}

    def GetProjectListInCurrentFolder(self):
        return list(self.library.get(self.at, []))

    def GetFolderListInCurrentFolder(self):
        return sorted({p[len(self.at)] for p in self.library if len(p) > len(self.at) and p[:len(self.at)] == self.at})

    def GotoRootFolder(self):
        self.at = ()
        return True

    def GotoParentFolder(self):
        self.at = self.at[:-1]
        return True

    def OpenFolder(self, name):
        if name not in self.GetFolderListInCurrentFolder():
            return False
        self.at = (*self.at, name)
        return True

    def SaveProject(self):
        return True

    def LoadProject(self, name):
        if name not in self.GetProjectListInCurrentFolder():
            return None
        self.loaded.append((self.at, name))
        self.current = Project(name, "/".join((*self.at, name)))
        return self.current


class Resolve:
    def __init__(self, manager):
        self.manager = manager

    def GetProjectManager(self):
        return self.manager


class PanelCase(unittest.TestCase):
    """A panel on a free port, showing project A; Resolve is a fake with `self.manager`."""

    def setUp(self):
        folder = analysis_folder()
        self.base = os.path.realpath(folder.__enter__())
        self.addCleanup(folder.__exit__, None, None, None)
        self.addCleanup(dash._INVENTORY_CACHE.clear)
        self.state = dash.DashboardState("Show A", "id-a", self.base)
        self.manager = Manager(Project("Show A", "id-a"))
        self.patch(mock.patch.object(
            dash, "_connect_resolve_read_only", side_effect=lambda: (Resolve(self.manager), None)))
        self.patch(mock.patch.object(dash, "_resolve_identity", return_value={"available": True}))
        handler = type("H", (dash.Handler,), {"state": self.state, "token": "t", "log_message": lambda *a: None})
        self.httpd = dash.make_panel_server("127.0.0.1", 0, handler)
        thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def ask(self, method, path, body=None, project=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=30)
        self.addCleanup(conn.close)
        headers = {"Authorization": "Bearer t", "Content-Type": "application/json"}
        if project:
            headers["X-Panel-Project"] = quote(project, safe="")
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        answer = conn.getresponse()
        return answer.status, json.loads(answer.read().decode("utf-8"))


class TheShownProject(PanelCase):
    def test_a_request_for_a_project_no_longer_shown_is_refused(self):
        other = os.path.join(self.base, "show-é-b")
        with mock.patch.object(dash, "apply_clip_correction", return_value={"success": True}) as save:
            for method, path, body in (("GET", "/api/clips", None), ("GET", "/api/timeline_versions", None),
                                       ("POST", "/api/clips/a/corrections", {"field_path": "user.rating"}),
                                       ("POST", "/api/index/build", {}), ("POST", "/api/jobs", {})):
                with self.subTest(path=path):
                    status, answer = self.ask(method, path, body, project=other)
                    self.assertEqual((status, answer["code"]), (409, "PROJECT_CHANGED"))
                    self.assertIn("Show A", answer["error"])
        save.assert_not_called()

    def test_the_shown_project_and_callers_that_name_none_still_work(self):
        for project in (self.state.project_root, None):
            with self.subTest(project=project):
                self.assertEqual(self.ask("GET", "/api/clips", project=project)[0], 200)

    def test_choosing_a_project_is_never_refused(self):
        status, answer = self.ask("POST", "/api/context", {"project_name": "Show B", "project_id": "id-b"},
                                  project=os.path.join(self.base, "elsewhere"))
        self.assertEqual((status, answer["active"]["project_name"]), (200, "Show B"))


class TheOpenResolveProject(PanelCase):
    ACTIONS = (
        ("/api/timeline_versions/action", {"action": "rollback", "timeline_name": "Edit", "version": 1}, "timeline_versioning"),
        ("/api/resolve/open_clip", {"action": "open_in_viewer", "clip_id": "c"}, "media_pool_item"),
        ("/api/resolve/create_timeline_from_clips", {"clip_ids": ["c"]}, "media_pool"),
        ("/api/resolve_ai/run", {"op": "analyze_for_slate", "params": {}}, "folder"),
    )

    def test_nothing_is_done_to_another_open_project(self):
        self.manager.current = Project("Show B", "id-b")
        for path, body, tool in self.ACTIONS:
            with self.subTest(path=path), mock.patch.object(server, tool) as called:
                status, answer = self.ask("POST", path, body)
                self.assertFalse(answer["success"])
                self.assertEqual(answer["code"], "OTHER_PROJECT_OPEN")
                self.assertIn("Show A", answer["error"])
                self.assertIn("Show B", answer["error"])
                called.assert_not_called()

    def test_nothing_is_done_when_the_open_project_is_unknown(self):
        self.manager.current = None
        for path, body, tool in self.ACTIONS:
            with self.subTest(path=path), mock.patch.object(server, tool) as called:
                self.assertFalse(self.ask("POST", path, body)[1]["success"])
                called.assert_not_called()

    def test_the_shown_project_is_acted_on(self):
        for path, body, tool in self.ACTIONS:
            with self.subTest(path=path), mock.patch.object(server, tool, return_value={"success": True}) as called:
                self.assertTrue(self.ask("POST", path, body)[1]["success"])
                called.assert_called_once()

    def test_a_renamed_project_is_still_the_same_one(self):
        self.manager.current = Project("Show A final", "id-a")
        with mock.patch.object(server, "media_pool", return_value={"success": True}):
            self.assertTrue(self.ask("POST", "/api/resolve/create_timeline_from_clips", {"clip_ids": ["c"]})[1]["success"])

    def test_the_inventory_never_mixes_two_projects(self):
        self.assertTrue(self.ask("GET", "/api/resolve/media")[1]["resolve_available"])
        self.manager.current = Project("Show B", "id-b")
        for path in ("/api/resolve/media", "/api/resolve/media?reuse=1"):
            with self.subTest(path=path):
                answer = self.ask("GET", path)[1]
                self.assertFalse(answer["resolve_available"])
                self.assertEqual(answer["open_project"]["name"], "Show B")
                self.assertIn("Show A", answer["error"])
        self.manager.current = Project("Show A", "id-a")
        self.assertTrue(self.ask("GET", "/api/resolve/media?reuse=1")[1]["resolve_available"])

    def test_a_list_the_bridge_cut_short_is_not_called_complete(self):
        from src.utils.resolve_bridge_client import BridgeProxy, BridgeTransport

        transport = BridgeTransport({"host": "127.0.0.1", "port": 1, "token": "x"})
        proxy = BridgeProxy(transport, "h", type_name="Resolve")
        counts = []
        real = dash._bridge_lists_cut

        def watched(_resolve):
            if counts:
                transport.note_truncation("GetClipList", {"dropped": 5, "total": 9})
            counts.append(real(proxy))
            return counts[-1]

        self.assertFalse(self.ask("GET", "/api/resolve/media")[1]["truncated"])
        with mock.patch.object(dash, "_bridge_lists_cut", side_effect=watched):
            answer = self.ask("GET", "/api/resolve/media")[1]
        self.assertEqual(counts, [0, 1])
        self.assertTrue(answer["truncated"])
        self.assertIn("clips are missing", " ".join(answer["warnings"]))

    def test_a_panel_opened_before_resolve_takes_up_the_project_once_it_is_open(self):
        waiting = dash.DashboardState("Dashboard Analysis", "dashboard", self.base)
        with mock.patch.object(dash, "_current_resolve_project_context", return_value=None):
            waiting.load_resolve_context()
        self.httpd.RequestHandlerClass.state = waiting
        shown = waiting.project_root
        status, answer = self.ask("GET", "/api/resolve/media", project=shown)
        self.assertEqual((status, answer["code"]), (409, "PROJECT_CHANGED"))
        self.assertEqual(waiting.project_name, "Show A")
        self.assertTrue(self.ask("GET", "/api/resolve/media", project=waiting.project_root)[1]["resolve_available"])


class ChoosingAProject(PanelCase):
    LIBRARY = {(): ["Show A", "Pilot"], ("2026",): ["Show A", "Pilot"], ("2026", "Old"): ["Pilot"]}

    def load(self, folder):
        self.manager = Manager(Project("Show A", "id-a"), self.LIBRARY)
        self.manager.at = ("2026",)
        with mock.patch.object(dash.project_switch, "switch_project", side_effect=self.switch):
            return self.ask("POST", "/api/context", {"load_resolve_project": True, "resolve_project_name": "Pilot",
                                                     **({} if folder is None else {"resolve_project_folder_path": folder})})

    def switch(self, pm, call, action, name=None):
        project = call()
        return mock.Mock(ok=bool(project), project=project, text="no such project")

    def test_the_project_comes_from_the_folder_asked_for(self):
        for folder, came_from in (([], ()), (["2026", "Old"], ("2026", "Old")), (None, ("2026",))):
            with self.subTest(folder=folder):
                status, _ = self.load(folder)
                self.assertEqual(status, 200)
                self.assertEqual(self.manager.loaded, [(came_from, "Pilot")])

    def test_only_the_open_project_is_called_active(self):
        for folder, where in (("2026", ["2026"]), ("Elsewhere", None)):
            with self.subTest(folder=folder):
                self.manager = Manager(Project("Show A", "id-a"), self.LIBRARY, folder=folder)
                found = dash._resolve_all_project_contexts(self.base)
                active = [p["folder_path"] for p in found["projects"] if p["active"]]
                self.assertEqual(active, [where] if where else [])
                self.assertEqual([p["folder_path"] for p in found["projects"] if p["project_id"]], active)
                self.assertEqual(found["active_folder_path"], where)

    def test_a_name_used_once_is_the_active_one(self):
        self.manager = Manager(Project("Solo", "id-s"), {(): ["Pilot"], ("2026",): ["Solo"]}, folder="Pilot")
        found = dash._resolve_all_project_contexts(self.base)
        self.assertEqual([p["project_name"] for p in found["projects"] if p["active"]], ["Solo"])


class AiConsole(PanelCase):
    def test_an_unknown_target_is_refused(self):
        with mock.patch.object(server, "folder") as folder:
            for target in ("clips", "timeline", "Folder"):
                with self.subTest(target=target):
                    self.assertFalse(self.ask("POST", "/api/resolve_ai/run", {"op": "analyze_for_slate", "target": target})[1]["success"])
            folder.assert_not_called()


class Limits(PanelCase):
    def setUp(self):
        super().setUp()
        self.prefs = {"analysis_caps_preset": "standard", "analysis_caps_overrides": {"frames_per_clip": 9},
                      "vision_default": "off"}
        self.patch(mock.patch.object(server, "_read_media_analysis_preferences", side_effect=lambda: dict(self.prefs)))
        self.patch(mock.patch.object(server, "_read_media_analysis_preferences_strict", side_effect=lambda: dict(self.prefs)))
        self.patch(mock.patch.object(server, "_write_media_analysis_preferences", side_effect=self.keep))
        self.patch(mock.patch.object(server, "get_resolve", side_effect=AssertionError("limits need no Resolve")))

    def keep(self, prefs):
        self.prefs = dict(prefs)

    def test_limits_are_read_for_the_shown_project_and_named_clip(self):
        from src.utils import analysis_caps
        analysis_caps.record_usage_all_scopes(project_root=self.state.project_root, clip_id="c1", job_id="j1", vision_tokens=70)
        _, answer = self.ask("GET", "/api/caps?clip_id=c1&job_id=j1")
        self.assertEqual(answer["usage"]["usage"]["clip"]["vision_tokens"], 70)
        self.assertEqual(answer["usage"]["usage"]["job"]["vision_tokens"], 70)
        self.assertEqual(answer["overrides"], {"frames_per_clip": 9})
        self.assertTrue(self.ask("GET", "/api/resolve_ai/governance")[1]["success"])

    def test_one_limit_is_saved_without_touching_the_others(self):
        for change, expected in (({"vision_tokens_per_clip": "5000"}, {"frames_per_clip": 9, "vision_tokens_per_clip": 5000}),
                                 ({"vision_tokens_per_day": "unlimited"}, {"frames_per_clip": 9, "vision_tokens_per_clip": 5000, "vision_tokens_per_day": None}),
                                 ({"frames_per_clip": ""}, {"vision_tokens_per_clip": 5000, "vision_tokens_per_day": None})):
            with self.subTest(change=change):
                self.assertEqual(self.ask("POST", "/api/caps", {"set_overrides": change})[0], 200)
                self.assertEqual(self.prefs["analysis_caps_overrides"], expected)
        self.assertEqual(self.ask("POST", "/api/caps", {"preset": "minimal"})[0], 200)
        self.assertEqual(self.prefs["analysis_caps_preset"], "minimal")
        self.assertEqual(len(self.prefs["analysis_caps_overrides"]), 2)
        self.assertEqual(self.prefs["vision_default"], "off")

    def test_a_limit_that_is_no_limit_is_refused(self):
        for change in ({"frames_per_clip": "lots"}, {"frames_per_clip": -1}, {"frames_per_clip": True}, {"made_up": 3}, {}):
            with self.subTest(change=change):
                status, answer = self.ask("POST", "/api/caps", {"set_overrides": change})
                self.assertEqual(status, 400)
                self.assertIn("Nothing was saved", json.dumps(answer))
                self.assertEqual(self.prefs["analysis_caps_overrides"], {"frames_per_clip": 9})

    def test_replacing_every_limit_at_once_still_works(self):
        import asyncio
        asyncio.run(server.media_analysis("set_caps_preset", {"preset": "standard", "overrides": {"response_chars": 10}}))
        self.assertEqual(self.prefs["analysis_caps_overrides"], {"response_chars": 10})


if __name__ == "__main__":
    unittest.main()
