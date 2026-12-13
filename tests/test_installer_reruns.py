"""Running the installer again keeps what the user changed in the meantime.

Every client's config is a file the user also edits: extra environment
variables, extra arguments, per-tool approvals, a disabled flag. Setup is run
again after every upgrade, so it has to update its own values in that entry and
leave the rest, and it must not write through a link planted beside the config.

Nothing here touches the real home folder: each test points HOME at a
temporary directory and checks that the installer's paths follow it.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import install  # noqa: E402

API = "/Resolve/Scripting"
LIB = "/Resolve/fusionscript.so"
JSON_CLIENTS = [c for c in install.MCP_CLIENTS if c.get("format") != "toml"]
CAN_LINK = os.name != "nt"


def _toml(text):
    loader = install._toml_loader()
    if loader is None:
        raise unittest.SkipTest("no TOML reader on this interpreter")
    return loader.loads(text)


class _TempHome(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Resolved, because macOS temp directories sit behind a link and the
        # installer resolves paths when it checks where a config really is.
        self.tmp = Path(tmp.name).resolve()
        self.home = self.tmp / "home"
        self.project = self.tmp / "project"
        self.home.mkdir()
        self.project.mkdir()
        env = {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "APPDATA": str(self.home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(self.home / "AppData" / "Local"),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("XDG_CONFIG_HOME", "CODEX_HOME", "RESOLVE_SCRIPT_HOST", "RESOLVE_SCRIPT_TIMEOUT",
                     "RESOLVE_SCRIPT_API", "RESOLVE_SCRIPT_LIB"):
            os.environ.pop(name, None)
        before = os.getcwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, before)

    def path_of(self, client):
        path = client["get_path"]()
        if path is None:
            self.skipTest(f"{client['name']} has no config on this platform")
        path = Path(path)
        self.assertTrue(path.is_relative_to(self.tmp), f"{path} is outside the temporary home")
        return path

    def write(self, client, python="/new/python", server="/new/src/server.py", **kwargs):
        return install.write_client_config(client, Path(python), Path(server), API, LIB, **kwargs)


class JsonClientsKeepTheUsersSettings(_TempHome):

    def test_a_second_run_keeps_hand_edits_for_every_client(self):
        for client in JSON_CLIENTS:
            if client["get_path"]() is None:
                continue
            with self.subTest(client=client["id"]):
                path = self.path_of(client)
                ok, message = self.write(client, python="/old/python", server="/old/src/server.py")
                self.assertTrue(ok, message)

                # What a person (or the client itself) adds by hand.
                data = json.loads(path.read_text(encoding="utf-8"))
                data["userSetting"] = {"keep": True}
                entry = data[client["config_key"]]["davinci-resolve"]
                env_key = "environment" if "environment" in entry else "env"
                entry[env_key]["DAVINCI_RESOLVE_MCP_SAFE_MODE"] = "1"
                entry["disabled"] = False
                entry["autoApprove"] = ["timeline"]
                entry["timeout"] = 600
                if client["id"] == "zed":
                    entry["settings"] = {"theirs": 1}
                    entry["command"]["args"].append("--full")
                elif client["id"] == "opencode":
                    entry["enabled"] = False
                    entry["command"].append("--full")
                else:
                    entry["args"].append("--full")
                path.write_text(json.dumps(data), encoding="utf-8")

                for _ in range(2):
                    ok, message = self.write(client)
                    self.assertTrue(ok, message)

                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(data["userSetting"], {"keep": True})
                entry = data[client["config_key"]]["davinci-resolve"]
                self.assertEqual(entry[env_key]["DAVINCI_RESOLVE_MCP_SAFE_MODE"], "1")
                self.assertEqual(entry[env_key]["RESOLVE_SCRIPT_API"], API)
                self.assertIs(entry["disabled"], False)
                self.assertEqual(entry["autoApprove"], ["timeline"])
                self.assertEqual(entry["timeout"], 600)
                # The installer's own values were refreshed around them.
                python, server = str(Path("/new/python")), str(Path("/new/src/server.py"))
                if client["id"] == "zed":
                    self.assertEqual(entry["settings"], {"theirs": 1})
                    self.assertEqual(entry["command"], {"path": python, "args": [server, "--full"]})
                elif client["id"] == "opencode":
                    self.assertIs(entry["enabled"], False)
                    self.assertEqual(entry["command"], [python, server, "--full"])
                else:
                    self.assertEqual(entry["command"], python)
                    self.assertEqual(entry["args"], [server, "--full"])

    def test_a_fresh_install_writes_exactly_the_builders_entry(self):
        for client in JSON_CLIENTS:
            if client["get_path"]() is None:
                continue
            with self.subTest(client=client["id"]):
                ok, message = self.write(client)
                self.assertTrue(ok, message)
                data = json.loads(self.path_of(client).read_text(encoding="utf-8"))
                expected = install.build_entry_for_client(
                    client, Path("/new/python"), Path("/new/src/server.py"), API, LIB)
                self.assertEqual(data, {client["config_key"]: {"davinci-resolve": expected}})

    def test_an_npx_style_entry_becomes_the_installers_command(self):
        # Its arguments belong to npx, not to this server's script.
        client = next(c for c in JSON_CLIENTS if c["id"] == "cursor")
        path = self.path_of(client)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcpServers": {"davinci-resolve": {
            "command": "npx", "args": ["-y", "davinci-resolve-mcp", "server"], "env": {"MINE": "1"}}}}),
            encoding="utf-8")
        self.assertTrue(self.write(client)[0])
        entry = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["davinci-resolve"]
        self.assertEqual(entry["args"], [str(Path("/new/src/server.py"))])
        self.assertEqual(entry["env"]["MINE"], "1")

    def test_extra_pythonpath_entries_survive_and_the_old_modules_path_does_not(self):
        merged = install.merge_server_env(
            {"RESOLVE_SCRIPT_API": "/old/api",
             "PYTHONPATH": os.pathsep.join(["/mine", str(Path("/old/api") / "Modules")])},
            {"RESOLVE_SCRIPT_API": "/new/api", "PYTHONPATH": str(Path("/new/api") / "Modules")})
        self.assertEqual(merged["PYTHONPATH"].split(os.pathsep),
                         [str(Path("/new/api") / "Modules"), "/mine"])

    def test_a_config_of_the_wrong_shape_is_refused_and_untouched(self):
        client = next(c for c in JSON_CLIENTS if c["id"] == "cursor")
        path = self.path_of(client)
        path.parent.mkdir(parents=True)
        for text in ("[1, 2]", '{"mcpServers": ["x"]}', '{"mcpServers": {"davinci-resolve": "x"}}'):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                ok, message = self.write(client)
                self.assertFalse(ok)
                self.assertIn(str(path), message)
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_a_run_that_changes_nothing_keeps_the_previous_backup(self):
        client = next(c for c in JSON_CLIENTS if c["id"] == "cursor")
        path = self.path_of(client)
        path.parent.mkdir(parents=True)
        path.write_text('{"mine": 1}', encoding="utf-8")
        self.write(client)
        self.write(client)
        backup = path.with_suffix(path.suffix + ".backup")
        self.assertEqual(backup.read_text(encoding="utf-8"), '{"mine": 1}')

    def test_the_preview_names_kept_settings_without_printing_their_values(self):
        client = next(c for c in JSON_CLIENTS if c["id"] == "cursor")
        path = self.path_of(client)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcpServers": {"davinci-resolve": {
            "command": "x", "args": [], "env": {"MY_TOKEN": "s3cret"}}}}), encoding="utf-8")
        ok, message = self.write(client, dry_run=True)
        self.assertTrue(ok)
        self.assertIn("MY_TOKEN", message)
        self.assertNotIn("s3cret", message)


class CodexKeepsTheUsersSettings(_TempHome):

    def setUp(self):
        super().setUp()
        self.client = next(c for c in install.MCP_CLIENTS if c["id"] == "codex")
        self.path = self.path_of(self.client)
        self.path.parent.mkdir(parents=True)

    def rewrite(self, text):
        self.path.write_text(text, encoding="utf-8")
        for _ in range(2):
            ok, message = self.write(self.client)
            self.assertTrue(ok, message)
        return self.path.read_text(encoding="utf-8")

    def test_user_environment_survives_in_both_spellings(self):
        inline = ("[mcp_servers.davinci-resolve]\ncommand = \"/old/python\"\n"
                  "args = [\"/old/src/server.py\", \"--full\"]\n"
                  "env = { RESOLVE_SCRIPT_API = \"/old\", \"MY_KEY\" = 'C:\\x, {y}' }\n")
        table = ("[mcp_servers.davinci-resolve]\ncommand = \"/old/python\"\n"
                 "args = [\"/old/src/server.py\", \"--full\"]\n\n"
                 "[mcp_servers.davinci-resolve.env]\n# why this is set\n"
                 "RESOLVE_SCRIPT_API = \"/old\"\nMY_KEY = 'C:\\x, {y}'\n")
        for name, text in (("inline", inline), ("table", table)):
            with self.subTest(spelling=name):
                out = self.rewrite(text)
                entry = _toml(out)["mcp_servers"]["davinci-resolve"]
                self.assertEqual(entry["env"]["MY_KEY"], "C:\\x, {y}")
                self.assertEqual(entry["env"]["RESOLVE_SCRIPT_API"], API)
                self.assertEqual(entry["args"], [str(Path("/new/src/server.py")), "--full"])
                self.assertEqual(entry["command"], str(Path("/new/python")))
                if name == "table":
                    self.assertIn("# why this is set", out)

    def test_tables_with_quoted_names_after_ours_survive(self):
        # Codex records trust per project path; the name is a quoted path.
        out = self.rewrite(
            "[mcp_servers.davinci-resolve]\ncommand = \"/old/python\"\n\n"
            "[mcp_servers.davinci-resolve.env]\nRESOLVE_SCRIPT_API = \"/old\"\n\n"
            "[projects.\"/Users/ed/films]\"]\ntrust_level = \"trusted\"\n\n"
            "[projects.'C:\\work+x']\ntrust_level = \"untrusted\"\ncommand = \"theirs\"\n")
        projects = _toml(out)["projects"]
        self.assertEqual(projects["/Users/ed/films]"]["trust_level"], "trusted")
        self.assertEqual(projects["C:\\work+x"], {"trust_level": "untrusted", "command": "theirs"})

    def test_text_that_only_looks_like_a_table_is_not_one(self):
        out = self.rewrite(
            "notes = \"\"\"\n[mcp_servers.davinci-resolve]\ncommand = \"prose\"\n\"\"\"\n\n"
            "[mcp_servers.davinci-resolve]\ncommand = \"/old/python\"\n")
        parsed = _toml(out)
        self.assertIn('command = "prose"', parsed["notes"])
        self.assertEqual(parsed["mcp_servers"]["davinci-resolve"]["command"], str(Path("/new/python")))

    def test_an_environment_it_cannot_read_is_refused(self):
        text = ("[mcp_servers.davinci-resolve]\ncommand = \"/old/python\"\n"
                "env = { NESTED = { a = 1 } }\n")
        self.path.write_text(text, encoding="utf-8")
        ok, message = self.write(self.client)
        self.assertFalse(ok)
        self.assertIn("manually", message)
        self.assertEqual(self.path.read_text(encoding="utf-8"), text)


@unittest.skipUnless(CAN_LINK, "needs symbolic links")
class ConfigWritesDoNotFollowPlantedLinks(_TempHome):

    def clients(self):
        return [c for c in install.MCP_CLIENTS if c["id"] in ("claude-code", "vscode", "codex")]

    def test_a_link_where_the_backup_goes_is_replaced_not_followed(self):
        for client in self.clients():
            with self.subTest(client=client["id"]):
                victim = self.tmp / f"victim-{client['id']}"
                victim.write_text("precious", encoding="utf-8")
                path = self.path_of(client)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("" if client["id"] == "codex" else '{"theirs": 1}', encoding="utf-8")
                path.with_suffix(path.suffix + ".backup").symlink_to(victim)
                ok, message = self.write(client)
                self.assertTrue(ok, message)
                self.assertEqual(victim.read_text(encoding="utf-8"), "precious")

    def test_a_project_config_that_leads_out_of_the_project_is_refused(self):
        victim = self.home / "settings.json"
        victim.write_text('{"precious": 1}', encoding="utf-8")
        client = next(c for c in install.MCP_CLIENTS if c["id"] == "claude-code")
        self.path_of(client).symlink_to(victim)
        ok, message = self.write(client)
        self.assertFalse(ok)
        self.assertIn("outside", message)
        self.assertEqual(victim.read_text(encoding="utf-8"), '{"precious": 1}')

    def test_a_linked_home_config_is_updated_where_it_points_and_stays_a_link(self):
        # People keep their dotfiles in a repository and link them into place.
        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir()
        real = dotfiles / "cursor.json"
        real.write_text('{"mine": 1}', encoding="utf-8")
        real.chmod(0o600)
        client = next(c for c in install.MCP_CLIENTS if c["id"] == "cursor")
        path = self.path_of(client)
        path.parent.mkdir(parents=True)
        path.symlink_to(real)
        ok, message = self.write(client)
        self.assertTrue(ok, message)
        self.assertTrue(path.is_symlink())
        data = json.loads(real.read_text(encoding="utf-8"))
        self.assertEqual(data["mine"], 1)
        self.assertIn("davinci-resolve", data["mcpServers"])
        self.assertEqual(real.stat().st_mode & 0o777, 0o600)


class ConfigWritesAreAllOrNothing(_TempHome):

    def test_a_write_that_fails_leaves_the_old_config(self):
        for client_id in ("cursor", "codex"):
            with self.subTest(client=client_id):
                client = next(c for c in install.MCP_CLIENTS if c["id"] == client_id)
                path = self.path_of(client)
                path.parent.mkdir(parents=True, exist_ok=True)
                text = '{"mine": 1}' if client_id == "cursor" else "mine = 1\n"
                path.write_text(text, encoding="utf-8")
                with mock.patch.object(install.os, "replace", side_effect=OSError("disk full")):
                    ok, message = self.write(client)
                self.assertFalse(ok)
                self.assertIn("disk full", message)
                self.assertEqual(path.read_text(encoding="utf-8"), text)
                self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])


class EmptyFolderVariablesAreIgnored(_TempHome):

    def test_an_empty_or_relative_folder_variable_means_the_default(self):
        for value in ("", "relative/dir"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {
                    "XDG_CONFIG_HOME": value, "APPDATA": value, "LOCALAPPDATA": value}):
                self.assertEqual(install.xdg_config(), self.home / ".config")
                self.assertEqual(install.appdata(), self.home / "AppData" / "Roaming")
                self.assertEqual(install.localappdata(), self.home / "AppData" / "Local")
        with mock.patch.dict(os.environ, {"CODEX_HOME": ""}):
            self.assertEqual(install.codex_config(), self.home / ".codex" / "config.toml")

    def test_a_real_folder_variable_is_still_used(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmp / "xdg")}):
            self.assertEqual(install.xdg_config(), self.tmp / "xdg")


class _Main(_TempHome):
    """`install.main()` in-process, with everything outside the temp folder faked."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp / "install"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "server.py").write_text("", encoding="utf-8")

    def run_main(self, *argv, runs=None, **patches):
        calls = []

        def fake_run(command, **kwargs):
            calls.append([str(part) for part in command])
            if runs:
                return runs(command, **kwargs)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        defaults = {
            "check_for_updates": mock.Mock(return_value={"status": "up_to_date"}),
            "find_resolve_paths": mock.Mock(return_value=(API, LIB)),
            "check_resolve_running": mock.Mock(return_value=False),
            "verify_resolve_connection": mock.Mock(return_value=(True, "API module loaded (Resolve not running)")),
            "_version_for_python": mock.Mock(return_value=(3, 12, 1)),
            "__file__": str(self.root / "install.py"),
        }
        defaults.update(patches)
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for name, value in defaults.items():
                stack.enter_context(mock.patch.object(install, name, value))
            stack.enter_context(mock.patch.object(install.subprocess, "run", side_effect=fake_run))
            stack.enter_context(mock.patch.object(sys, "argv", ["install.py", *argv]))
            stack.enter_context(contextlib.redirect_stdout(out))
            try:
                code = install.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), calls

    def tree(self, root=None):
        root = root or self.tmp
        return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


class ExitStatusFollowsWhatHappened(_Main):

    def test_a_client_that_could_not_be_configured_fails_the_run(self):
        path = self.path_of(next(c for c in JSON_CLIENTS if c["id"] == "cursor"))
        path.parent.mkdir(parents=True)
        path.write_text("{ not json", encoding="utf-8")
        code, out, _ = self.run_main("--clients", "cursor", "--no-venv")
        self.assertNotEqual(code, 0)
        self.assertNotIn("Setup complete!", out)
        self.assertIn("Setup incomplete", out)
        self.assertIn("Cursor", out)

    def test_an_unknown_client_fails_the_run(self):
        code, out, _ = self.run_main("--clients", "cursor,nosuch", "--no-venv")
        self.assertNotEqual(code, 0)
        self.assertIn("Setup incomplete", out)

    def test_a_missing_server_script_fails_the_run(self):
        (self.root / "src" / "server.py").unlink()
        code, out, _ = self.run_main("--clients", "cursor", "--no-venv")
        self.assertNotEqual(code, 0)
        self.assertNotIn("Setup complete!", out)

    def test_a_client_this_platform_does_not_have_is_not_a_failure(self):
        absent = {"id": "absent", "name": "Absent", "get_path": lambda: None, "config_key": "x", "notes": ""}
        with mock.patch.object(install, "MCP_CLIENTS", [*JSON_CLIENTS[:1], absent]), \
                mock.patch.object(install, "CLIENT_IDS", [JSON_CLIENTS[0]["id"], "absent"]):
            code, out, _ = self.run_main("--clients", "all", "--no-venv")
        self.assertEqual(code, 0, out)
        self.assertIn("Setup complete!", out)


class DryRunChangesNothing(_Main):

    def test_a_dry_run_writes_no_file_and_installs_nothing(self):
        (self.root / "resolve-advanced").mkdir()
        (self.root / "resolve-advanced" / "package.json").write_text(
            '{"dependencies": {"zod": "1"}}', encoding="utf-8")
        before = self.tree()
        code, out, calls = self.run_main(
            "--dry-run", "--clients", "all", "--update-policy", "never", "--clear-update-preferences")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.tree(), before)
        self.assertFalse([c for c in calls if "venv" in c or "install" in c], calls)

    def test_a_dry_run_update_check_is_not_saved(self):
        check = mock.Mock(return_value={"status": "up_to_date"})
        self.run_main("--dry-run", "--clients", "cursor", "--no-venv", check_for_updates=check)
        self.assertIs(check.call_args.kwargs.get("persist"), False)

    def test_a_real_run_still_creates_the_environment(self):
        _, _, calls = self.run_main("--clients", "cursor")
        self.assertTrue([c for c in calls if c[1:3] == ["-m", "venv"]], calls)
        self.assertTrue([c for c in calls if "install" in c], calls)


class ExistingEnvironmentsAreChecked(_Main):

    def setUp(self):
        super().setUp()
        self.venv = self.root / "venv"
        python = install.get_venv_python(self.venv)
        python.parent.mkdir(parents=True)
        python.write_text("", encoding="utf-8")
        (self.venv / "theirs.txt").write_text("keep", encoding="utf-8")

    def sdk(self, version):
        """An environment whose `mcp` package has that version; "" for none."""
        def run(command, **kwargs):
            if "-c" not in command:
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            if not version:
                return types.SimpleNamespace(returncode=1, stdout="", stderr="No module named 'mcp'")
            # A bare import works on every version, which is all setup used to ask.
            answer = "ok" if "print('ok')" in command[-1] else version
            return types.SimpleNamespace(returncode=0, stdout=answer + "\n", stderr="")
        return run

    def installs(self, calls):
        return [c for c in calls if "install" in c]

    def test_an_sdk_outside_the_supported_range_is_replaced(self):
        for version in ("1.2.0", "1.29.9", "2.0.0", ""):
            with self.subTest(version=version):
                _, _, calls = self.run_main("--clients", "cursor", runs=self.sdk(version))
                self.assertTrue(self.installs(calls), "an unusable MCP SDK was accepted")

    def test_a_supported_sdk_is_left_alone(self):
        _, _, calls = self.run_main("--clients", "cursor", runs=self.sdk("1.30.2"))
        self.assertEqual(self.installs(calls), [])

    def test_an_environment_whose_python_does_not_run_is_set_aside_and_rebuilt(self):
        seen = []

        def version(path):
            seen.append(str(path))
            if len(seen) == 1:
                raise RuntimeError("bad interpreter")
            return (3, 12, 1)

        code, out, calls = self.run_main("--clients", "cursor", _version_for_python=version)
        self.assertEqual(code, 0, out)
        self.assertTrue([c for c in calls if c[1:3] == ["-m", "venv"]], out)
        kept = [p for p in self.root.iterdir() if (p / "theirs.txt").exists()]
        self.assertEqual(len(kept), 1, "the old environment was deleted")
        self.assertNotEqual(kept[0].name, "venv")


class ExplicitResolvePathsWin(_TempHome):

    def test_the_environment_is_used_before_the_default_locations(self):
        default, mine = self.tmp / "default", self.tmp / "mine"
        for folder in (default, mine):
            folder.mkdir()
            (folder / "lib").write_text("", encoding="utf-8")
        table = {"api": [str(default)], "lib": [str(default / "lib")]}
        with mock.patch.object(install, "RESOLVE_PATHS", {install.SYSTEM: table, "Linux": table}):
            self.assertEqual(install.find_resolve_paths(), (str(default), str(default / "lib")))
            with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_API": str(mine),
                                              "RESOLVE_SCRIPT_LIB": str(mine / "lib")}):
                self.assertEqual(install.find_resolve_paths(), (str(mine), str(mine / "lib")))
            with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_API": str(self.tmp / "gone"),
                                              "RESOLVE_SCRIPT_LIB": str(self.tmp / "gone")}):
                self.assertEqual(install.find_resolve_paths(), (str(default), str(default / "lib")))


if __name__ == "__main__":
    unittest.main()
