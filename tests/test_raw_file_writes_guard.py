"""Every file write in src/ goes through one helper, or is listed here with its reason.

`src/utils/output_paths.py` decides where a caller may write and how a file is
replaced. A plain `open(path, "w")`, `shutil.copy`, `os.replace` or a Resolve
export elsewhere skips all of that, so each one is named below. The Node twin is
the guard at the end of `resolve-advanced/test/output-root.test.mjs`.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"

#: What the helpers hand out to be written: a new private file or folder of this process.
HANDED_OUT = {"staging", "staged"}

_WRITERS = {"write_text", "write_bytes", "copy2", "copyfile", "copytree", "move",
            "SaveSettings", "EncryptDCTL", "ArchiveProject"}
_MODULES_WITH_OPEN = {"io", "codecs", "os", "gzip", "zipfile", "_zipfile"}

#: Modules a person runs by hand against a throwaway project; no tool reaches them.
_BY_HAND = ("_live_probe.py", "probe_catalogue.py", "disposable_project.py")

_TEMP = "its own new temporary file or folder"

#: (module, outer function, call): why this write needs no helper.
ALLOWED = {
    ("cli.py", "_cmd_openapi", "write_text"):
        "the person's own command line; _may_write_export refuses to replace anything but an earlier export",
    ("granular/project.py", "archive_project", "ArchiveProject"):
        "a confined path; an archive can be hundreds of GB, so Resolve writes it in place",
    ("server.py", "project_manager", "ArchiveProject"): "the same",
    ("server.py", "_safe_project_archive", "ArchiveProject"): "the same",
    ("granular/timeline.py", "timeline_export", "Export"):
        "a confined path; an AAF may name the media beside it by path, so it is written in place",
    ("server.py", "_timeline_export_to", "Export"): "the same",
    ("server.py", "_copy_fusion_comps", "ExportFusionComp"): _TEMP,
    ("server.py", "_rewrite_fcp7_sequence_name", "fdopen"): _TEMP,
    ("server.py", "_extract_seqcontainer_from_drp", "ZipFile"): _TEMP,
    ("server.py", "_read_native_media_template", "ExportProject"): _TEMP,
    ("server.py", "_smart_bins", "ExportProject"): _TEMP,
    ("server.py", "render_presets", "ExportRenderPreset"):
        "called by _native_preset_export, which hands it a private staging folder",
    ("server.py", "render_presets", "ExportBurnInPreset"): "the same",
    ("server.py", "fusion_comp", "SaveSettings"): _TEMP,
    ("server.py", "_playhead_frame_full", "ExportStills"):
        "a temp folder _resolve_safe_dir picks, under a name with the time in it",
    ("server.py", "_playhead_frame_export", "ExportCurrentFrameAsStill"): _TEMP,
    ("server.py", "gallery_stills", "move"):
        "from its own staging folder into a confined folder, under a name _unused_path found free",
    ("utils/brain_edits.py", "update_brain_edits_registry", "replace"):
        "sets an unreadable registry aside under a new name",
    ("utils/execution_trace.py", "_rotate_if_oversized", "replace"): "rotates the server's own log",
    ("utils/log_paths.py", "append_line", "fdopen"): "appends, opened with O_NOFOLLOW and checked to be a plain file",
    ("utils/media_analysis.py", "create_session_root", "open"): "mode x inside a folder it just made",
    ("utils/media_analysis.py", "build_analysis_index", "replace"):
        "SQLite builds the index in a mkstemp file, which this moves into place",
    ("utils/output_paths.py", "write_atomically", "open"): "mode x: the staging file this helper hands out",
    ("utils/panel_transcripts.py", "set_aside", "rename"):
        "sets replaced edits aside under a name it found free, in the same folder",
    ("utils/timeline_versioning.py", "_import_drt", "copyfile"): _TEMP,
    ("utils/private_state.py", "_replace", "replace"): "the rename every helper uses",
    ("utils/private_state.py", "write_private_file", "fdopen"): "the private-file helper itself",
    ("utils/private_state.py", "open_private_log", "fdopen"): "private_state.open_private",
    ("utils/resolve211_encryption.py", "encrypt_dctl", "EncryptDCTL"): _TEMP,
    ("utils/resolve211_encryption.py", "encrypt_dctl", "fdopen"): "O_EXCL on a confined path",
    ("utils/resolve_bridge.py", "_compact", "fdopen"):
        "the bridge's own record of request ids; runs inside Resolve, where the helpers cannot be imported; O_EXCL",
    ("utils/resolve_bridge.py", "_compact", "replace"): "the same: moves that new file into place",
    ("utils/resolve_lua_mailbox.py", "_write_mailbox_file", "fdopen"):
        "a request into the Lua bridge's private mailbox (mkstemp, O_EXCL, in a folder only this user can "
        "open); not write_private_file, which runs icacls per file and writes CRLF into signed bytes",
    ("utils/resolve_lua_mailbox.py", "_write_mailbox_file", "replace"): "the same: moves that new file into place",
    ("utils/drt_clip_edit.py", "edit_clips", "ZipFile"): "in memory (a BytesIO), read back before anything is written",
    ("utils/drt_clip_edit.py", "edit_clips", "open"): "mode x: a new file in the staging folder its caller made",
    ("utils/timeline_copy_edit.py", "edit_as_copy", "Export"): _TEMP,
    ("utils/subtitle_live.py", "_capture_installed_preset", "Export"): _TEMP,
    ("utils/subtitle_live.py", "_revise", "Export"): _TEMP,
    ("utils/subtitle_live.py", "_read_track", "Export"): _TEMP,
}


def _mode(call: ast.Call) -> str:
    position = 1
    if isinstance(call.func, ast.Attribute):
        owner = call.func.value
        if not (isinstance(owner, ast.Name) and owner.id in _MODULES_WITH_OPEN):
            position = 0  # Path.open(mode)
    values = [k.value for k in call.keywords if k.arg == "mode"] + call.args[position:position + 1]
    return next((v.value for v in values if isinstance(v, ast.Constant) and isinstance(v.value, str)), "")


def _write_name(call: ast.Call):
    """The name this call writes a file by, or None."""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    owner = func.value.id if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) else ""
    if name in ("open", "fdopen", "ZipFile"):
        writes = bool(set(_mode(call)) & set("wax+"))
    elif name in ("replace", "rename"):
        writes = owner == "os"
    elif name == "copy":
        writes = owner == "shutil"
    elif name == "save":  # PIL's Image.save(path)
        writes = bool(call.args)
    else:
        writes = name in _WRITERS or name.startswith("Export")
    if not writes or any(isinstance(a, ast.Name) and a.id in HANDED_OUT for a in call.args):
        return None
    return name


def raw_writes(source: str):
    """[(outer function, call name, line)] for each raw write in `source`."""
    found = []

    def visit(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not function:
            function = node.name
        if isinstance(node, ast.Call):
            name = _write_name(node)
            if name:
                found.append((function, name, node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source), "")
    return found


class RawWritesTest(unittest.TestCase):
    def test_every_raw_write_has_a_written_reason(self):
        used, offenders = set(), []
        for path in sorted(SRC.rglob("*.py")):
            if path.name.endswith(_BY_HAND):
                continue
            module = path.relative_to(SRC).as_posix()
            for function, name, line in raw_writes(path.read_text(encoding="utf-8")):
                key = (module, function, name)
                used.add(key)
                if key not in ALLOWED:
                    offenders.append(f"src/{module}:{line} {function}() calls {name}")
        self.assertEqual(offenders, [], "write through src/utils/output_paths.py")
        self.assertEqual(sorted(set(ALLOWED) - used), [], "no longer needed here")

    def test_the_scan_sees_each_kind_of_write(self):
        for bad in ('open(p, "w", encoding="utf-8")', 'open(p, mode="ab")', 'p.open("w")', 'os.fdopen(fd, "w")',
                    'zipfile.ZipFile(p, "w")', 'p.write_text("x", encoding="utf-8")', "shutil.copy(a, b)", "os.replace(a, b)",
                    "clip.ExportLUT(kind, p)", "tl.Export(p, kind)", "image.save(p)", "tool.SaveSettings(p)"):
            with self.subTest(bad):
                self.assertEqual(len(raw_writes(bad)), 1)
        for fine in ('open(p, encoding="utf-8")', 'open(staging, "w", encoding="utf-8")', "tl.Export(staged, kind)",
                     "zipfile.ZipFile(p)", 'text.replace("a", "b")', "project.save()"):
            with self.subTest(fine):
                self.assertEqual(raw_writes(fine), [])


if __name__ == "__main__":
    unittest.main()
