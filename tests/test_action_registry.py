"""Action tables: one entry per action, and everything else derived from it.

Three layers are tested here. The table itself (`src/utils/action_registry`),
the rules that keep a table readable by the guards that never import the server,
and the two tools converted so far, which have to behave exactly as they did.
"""

import ast
import asyncio
import re
import unittest
from pathlib import Path
from unittest import mock

from src.utils.action_registry import Action, ActionTable, tables_in_source

SERVER = Path(__file__).resolve().parents[1] / "src" / "server.py"


def _unknown(action, valid):
    return {"error": f"unknown {action}", "valid": list(valid)}


class ActionTableTest(unittest.TestCase):

    def _table(self):
        calls = []
        table = ActionTable("demo", (
            Action("list", lambda p, ctx: calls.append(("list", ctx)) or {"items": []}, returns="{items}"),
            Action("rename", lambda p, ctx: calls.append(("rename", p["name"])) or {"success": True},
                   params=("name",), optional=("index",), returns="{success}", note="0-based index"),
        ))
        return table, calls

    def test_names_keep_their_order(self):
        table, _ = self._table()
        self.assertEqual(table.names, ["list", "rename"])
        self.assertEqual(len(table), 2)
        self.assertIn("rename", table)
        self.assertNotIn("delete", table)

    def test_the_description_lists_each_action_with_its_parameters(self):
        table, _ = self._table()
        self.assertEqual(
            table.describe("Demo tool.", footer="Indexes are 0-based."),
            "Demo tool.\n\nActions:\n  list() -> {items}\n"
            "  rename(name, index?) -> {success}  — 0-based index\n\nIndexes are 0-based.")
        self.assertEqual(table.describe("Demo tool."),
                         "Demo tool.\n\nActions:\n  list() -> {items}\n"
                         "  rename(name, index?) -> {success}  — 0-based index")

    def test_run_calls_the_handler_with_the_params_and_the_context(self):
        table, calls = self._table()
        self.assertEqual(table.run("list", {}, "ctx", unknown=_unknown), {"items": []})
        self.assertEqual(table.run("rename", {"name": "x"}, "ctx", unknown=_unknown), {"success": True})
        self.assertEqual(calls, [("list", "ctx"), ("rename", "x")])

    def test_an_unknown_action_is_answered_with_the_valid_names(self):
        table, calls = self._table()
        self.assertEqual(table.run("remove", {}, "ctx", unknown=_unknown),
                         {"error": "unknown remove", "valid": ["list", "rename"]})
        self.assertEqual(calls, [])

    def test_a_missing_required_parameter_stops_before_the_handler_runs(self):
        # The handler does its work first and only then reads the parameter, as
        # a careless one would. Only the table's own check can keep it from
        # running, so this fails if that check is removed.
        done = []

        def careless(p):
            done.append("side effect")
            return p["name"]

        table = ActionTable("demo", (Action("rename", careless, params=("name",)),))
        with self.assertRaises(KeyError) as raised:
            table.run("rename", {"index": 1}, unknown=_unknown)
        self.assertEqual(raised.exception.args, ("name",))
        self.assertEqual(done, [], "the handler ran without a parameter it requires")
        self.assertEqual(table.run("rename", {"name": "x"}, unknown=_unknown), "x")
        self.assertEqual(done, ["side effect"])

    def test_an_action_that_is_not_a_name_is_simply_unknown(self):
        table, calls = self._table()
        for odd in (None, 7, ["list"], {"a": 1}):
            with self.subTest(action=odd):
                self.assertEqual(table.run(odd, {}, "ctx", unknown=_unknown)["valid"], ["list", "rename"])
        self.assertEqual(calls, [])

    def test_a_table_refuses_to_be_ambiguous(self):
        handler = lambda p: None  # noqa: E731
        with self.assertRaises(ValueError):
            ActionTable("demo", (Action("a", handler), Action("a", handler)))
        with self.assertRaises(ValueError):
            ActionTable("demo", (Action("a", handler, params=("x",), optional=("x",)),))
        with self.assertRaises(ValueError):
            ActionTable("demo", ())


class TablesInSourceTest(unittest.TestCase):
    """What the guards rely on: a table's actions can be read without importing it."""

    def _read(self, source):
        return tables_in_source(ast.parse(source))

    def test_a_literal_table_is_read_in_full(self):
        found = self._read(
            'T = ActionTable("demo", (\n'
            '    Action("list", _list, returns="{x}"),\n'
            '    Action("rename", _rename, params=("name",)),\n'
            '))\n')
        self.assertEqual(found["demo"]["actions"], ["list", "rename"])
        self.assertEqual(found["demo"]["handlers"], {"list": "_list", "rename": "_rename"})
        self.assertEqual(found["demo"]["variable"], "T")

    def test_a_table_the_guards_could_not_read_is_an_error_not_a_gap(self):
        unreadable = (
            'T = ActionTable(NAME, (Action("a", _a),))\n',                     # tool name not a literal
            'T = ActionTable("demo", ACTIONS)\n',                              # actions built elsewhere
            'T = ActionTable("demo", tuple(Action(n, h) for n, h in X))\n',    # built in a loop
            'T = ActionTable("demo", (Action(NAME, _a),))\n',                  # action name not a literal
            'T = ActionTable("demo", (Action("a", lambda p: 1),))\n',          # handler not a named function
            'T = ActionTable("demo", (Action("a", _a),))\nU = ActionTable("demo", (Action("b", _b),))\n',
        )
        for source in unreadable:
            with self.subTest(source=source.splitlines()[0]):
                with self.assertRaises(ValueError):
                    self._read(source)

    def test_code_that_is_not_a_table_is_ignored(self):
        self.assertEqual(self._read('x = other("demo", ())\ny = 1\n'), {})


def _reads_of_params(function: ast.FunctionDef):
    """(required, optional): keys read as p["k"] and as p.get("k"...) in a function body."""
    required, optional = set(), set()
    for node in ast.walk(function):
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "p"
                and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)):
            required.add(node.slice.value)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "p"
                and node.args and isinstance(node.args[0], ast.Constant)):
            optional.add(node.args[0].value)
    return required, optional


class ServerTablesTest(unittest.TestCase):
    """The tables in src/server.py, held to the rules the module states."""

    @classmethod
    def setUpClass(cls):
        cls.source = SERVER.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.tables = tables_in_source(cls.tree)
        cls.functions = {node.name: node for node in cls.tree.body
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def test_the_pilot_tools_are_tables(self):
        self.assertEqual(sorted(self.tables), ["gallery", "project_manager_folders"])

    def test_what_is_read_from_source_is_what_runs(self):
        import src.server as server

        for tool, info in self.tables.items():
            with self.subTest(tool=tool):
                table = getattr(server, info["variable"])
                self.assertEqual(table.tool, tool)
                self.assertEqual(table.names, info["actions"])
                for action in table:
                    self.assertEqual(action.handler.__name__, info["handlers"][action.name])

    def test_each_table_drives_its_tool(self):
        # The tool function must send its description, its dispatch and its
        # unknown-action answer through the table, or the table is decoration.
        for tool, info in self.tables.items():
            with self.subTest(tool=tool):
                function = self.functions.get(tool)
                self.assertIsNotNone(function, f"no function named {tool} for its table")
                decorators = [ast.unparse(d) for d in function.decorator_list]
                self.assertTrue(any(d.startswith("mcp.tool(") and f"description={info['variable']}.describe(" in d
                                    for d in decorators),
                                "the tool's description is not built from its table")
                body = ast.unparse(function)
                self.assertRegex(body, rf"{info['variable']}\.run\(action, .*unknown=_unknown\)")
                self.assertNotIn("action ==", body, "a hand-written branch beside the table")

    def test_each_handler_reads_exactly_the_parameters_its_entry_declares(self):
        # One level of helpers is followed: a handler may hand `p` to a shared
        # function (gallery's album lookup), and what that reads counts as its own.
        import src.server as server

        for tool, info in self.tables.items():
            table = getattr(server, info["variable"])
            for action in table:
                with self.subTest(action=f"{tool}.{action.name}"):
                    function = self.functions[action.handler.__name__]
                    required, optional = _reads_of_params(function)
                    for node in ast.walk(function):
                        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                                and node.func.id in self.functions
                                and any(isinstance(arg, ast.Name) and arg.id == "p" for arg in node.args)):
                            more_required, more_optional = _reads_of_params(self.functions[node.func.id])
                            required |= more_required
                            optional |= more_optional
                    self.assertEqual(required, set(action.params),
                                     "parameters read as p[...] and parameters declared required differ")
                    self.assertEqual(optional - required, set(action.optional),
                                     "parameters read with p.get(...) and parameters declared optional differ")


class _Folder:
    def __init__(self, name):
        self._name = name

    def GetName(self):
        return self._name

    def GetUniqueId(self):
        return f"id-{self._name}"


class _ProjectManager:
    def __init__(self):
        self.calls = []
        self.folders = ["Commercials", "Features"]

    def GetCurrentProject(self):
        project = mock.Mock()
        project.GetName.return_value, project.GetUniqueId.return_value = "Show", "id-show"
        return project

    def GetFolderListInCurrentFolder(self):
        return list(self.folders)

    def GetCurrentFolder(self):
        return "Features"

    def CreateFolder(self, name):
        self.calls.append(("create", name))
        self.folders.append(name)
        return True

    def DeleteFolder(self, name):
        self.calls.append(("delete", name))
        return False

    def OpenFolder(self, name):
        self.calls.append(("open", name))
        return True

    def GotoRootFolder(self):
        return True

    def GotoParentFolder(self):
        return True


class _Gallery:
    def __init__(self):
        self.albums = ["a0", "a1"]
        self.renamed = []
        self.current = None

    def GetGalleryStillAlbums(self):
        return list(self.albums)

    def GetGalleryPowerGradeAlbums(self):
        return ["p0"]

    def GetAlbumName(self, album):
        return dict(self.renamed).get(album, f"name-{album}")

    def SetAlbumName(self, album, name):
        self.renamed.append((album, name))
        return True

    def GetCurrentStillAlbum(self):
        return self.current

    def SetCurrentStillAlbum(self, album):
        self.current = album
        return True

    def CreateGalleryStillAlbum(self):
        return "new"

    def CreateGalleryPowerGradeAlbum(self):
        return None


def _payload(result):
    """The tool's own fields, without the envelope the call wrapper adds.

    `security`, `operation_id` and `_versioning` are the write gate's
    annotations: gallery and project-folder writes carry them since both tools
    took `@_destructive_op` (v5.14.24)."""
    envelope = {"_operation", "security", "operation_id", "_versioning"}
    return {key: value for key, value in result.items() if key not in envelope}


class ConvertedToolsBehaveAsBeforeTest(unittest.TestCase):
    """Each assertion is what the if-chain version returned for the same call."""

    def _folders(self, action, params=None):
        import src.server as server

        pm = _ProjectManager()
        resolve = mock.Mock()
        resolve.GetProjectManager.return_value = pm
        with mock.patch.object(server, "get_resolve", return_value=resolve):
            return _payload(server.project_manager_folders(action, params)), pm

    def _gallery(self, action, params=None, gallery=None):
        import src.server as server

        gallery = gallery or _Gallery()
        project = mock.Mock()
        project.GetGallery.return_value = gallery
        with mock.patch.object(server, "_check", return_value=(mock.Mock(), project, None)):
            return _payload(server.gallery(action, params)), gallery

    def test_project_folders(self):
        self.assertEqual(self._folders("list")[0], {"folders": [{"name": "Commercials"}, {"name": "Features"}]})
        self.assertEqual(self._folders("get_current")[0], {"folder": {"name": "Features"}})
        result, pm = self._folders("create", {"name": "Spots"})
        self.assertEqual((result, pm.calls), ({"success": True, "verified": True}, [("create", "Spots")]))
        result, pm = self._folders("delete", {"name": "Spots"})
        self.assertEqual((result, pm.calls), ({"success": False}, [("delete", "Spots")]))
        result, pm = self._folders("open", {"name": "Features"})
        self.assertEqual((result, pm.calls), ({"success": True}, [("open", "Features")]))
        self.assertEqual(self._folders("goto_root")[0], {"success": True})
        self.assertEqual(self._folders("goto_parent")[0], {"success": True})

    def test_a_missing_name_is_the_same_missing_parameter_reply(self):
        result, pm = self._folders("create", {})
        self.assertIn("error", result)
        self.assertIn("name", str(result["error"]))
        self.assertEqual(pm.calls, [], "the folder call was made without a name")

    def test_an_unknown_action_lists_the_valid_ones(self):
        result, _ = self._folders("remove")
        message = str(result["error"])
        self.assertIn("Unknown action 'remove'", message)
        for name in ("list", "get_current", "create", "delete", "open", "goto_root", "goto_parent"):
            self.assertIn(name, message)

    def test_gallery(self):
        self.assertEqual(self._gallery("get_album_name")[0], {"name": "name-a0"})
        self.assertEqual(self._gallery("get_album_name", {"album_index": 1})[0], {"name": "name-a1"})
        result, gallery = self._gallery("set_album_name", {"name": "Looks", "album_index": 1})
        self.assertEqual((result, gallery.renamed), ({"success": True, "verified": True}, [("a1", "Looks")]))
        self.assertEqual(self._gallery("get_current_album")[0], {"available": False})
        self.assertEqual(self._gallery("get_still_albums")[0],
                         {"albums": [{"name": "name-a0", "index": 0}, {"name": "name-a1", "index": 1}]})
        self.assertEqual(self._gallery("get_power_grade_albums")[0], {"albums": [{"name": "name-p0", "index": 0}]})
        self.assertEqual(self._gallery("create_still_album")[0], {"success": True})
        self.assertIn("Failed to create power grade album",
                      str(self._gallery("create_power_grade_album")[0]["error"]))

    def test_a_gallery_unknown_action_lists_the_valid_ones(self):
        message = str(self._gallery("delete_album")[0]["error"])
        self.assertIn("Unknown action 'delete_album'", message)
        self.assertIn("get_power_grade_albums", message)

    def test_a_missing_name_is_reported_before_a_bad_index(self):
        # The one reply that changed: with no name AND an index out of range,
        # the if-chain reached the index check first and said "out of range".
        # A table checks required parameters before the handler runs, so the
        # caller is told about the missing name, which they have to fix anyway.
        result, gallery = self._gallery("set_album_name", {"album_index": 9})
        self.assertIn("name", str(result["error"]))
        self.assertNotIn("out of range", str(result["error"]))
        self.assertEqual(gallery.renamed, [])
        result, gallery = self._gallery("set_album_name", {})
        self.assertIn("name", str(result["error"]))

    def test_gallery_indexes_are_still_checked(self):
        for params in ({"album_index": 5}, {"album_index": -1}, {"album_index": True}):
            with self.subTest(params=params):
                self.assertIn("Album index out of range", str(self._gallery("get_album_name", params)[0]["error"]))
                result, gallery = self._gallery("set_album_name", {"name": "x", **params})
                self.assertIn("Album index out of range", str(result["error"]))
                self.assertEqual(gallery.renamed, [])

    def test_set_current_album_still_defaults_to_the_first_album(self):
        # The old description gave album_index as required; the code has always
        # defaulted it to 0. The table now says optional, and this is why.
        result, gallery = self._gallery("set_current_album")
        self.assertEqual((result, gallery.current), ({"success": True, "verified": True}, "a0"))
        result, gallery = self._gallery("set_current_album", {"album_index": 1})
        self.assertEqual(gallery.current, "a1")

    def test_the_descriptions_a_client_is_sent(self):
        import src.server as server

        tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
        self.assertEqual(
            tools["project_manager_folders"].description,
            "Navigate and manage project folders in the Project Manager.\n\nActions:\n"
            "  list() -> {folders}\n  get_current() -> {folder}\n  create(name) -> {success}\n"
            "  delete(name) -> {success}\n  open(name) -> {success}\n  goto_root() -> {success}\n"
            "  goto_parent() -> {success}")
        self.assertEqual(
            tools["gallery"].description,
            "Gallery album management.\n\nActions:\n"
            "  get_album_name(album_index?) -> {name}\n  set_album_name(name, album_index?) -> {success}\n"
            "  get_current_album() -> {available}\n  set_current_album(album_index?) -> {success}\n"
            "  get_still_albums() -> {albums}\n  get_power_grade_albums() -> {albums}\n"
            "  create_still_album() -> {success}\n  create_power_grade_album() -> {success}\n\n"
            "album_index is 0-based into the still albums list.")
        self.assertFalse(re.search(r"Dispatches to _", tools["gallery"].description),
                         "the function's own docstring leaked into the description")


if __name__ == "__main__":
    unittest.main()
