"""Where MCP tool calls may write a caller-named file or directory.

The Python counterpart of `resolve-advanced/server/output-root.mjs`
(GHSA-8vh3-54gx-85jp). A caller-supplied output path is resolved here before
anything is written, so a prompt-injected agent cannot replace a shell profile,
a project file or a source clip just by naming it as an output.

Rules:
  - The destination must resolve inside an output root. The operator lists the
    roots in DAVINCI_RESOLVE_MCP_OUTPUT_DIR (separated by the platform path
    delimiter). That list REPLACES the standard folders; the word `default` in
    it stands for them, so `default:/Volumes/Renders` adds one folder. The
    standard folders are the user's Documents, Movies, Videos, Desktop and
    Downloads, the system temp directory, /tmp on POSIX, and `outputs` in the
    analysis root. Both sides are compared as real folders, so neither a linked
    parent nor another spelling of a name leads out of a root.
  - Inside a root, hidden (dot) names, PowerShell profile folders and the
    per-user application folders are refused unless the operator listed that
    very folder. The analysis folder takes new exports, but a file that is
    already there, or that is named like analysis state, is not an output.
  - An existing symlink at the destination is refused.
  - An existing file is refused unless the caller passes overwrite=true, and a
    file with more than one hard link is never replaced (the other link may
    live outside the root).
  - A file the same call reads is never its output (`inputs`).
  - On POSIX, every existing directory between the root and the destination
    must belong to the current user: a directory another local user planted
    in a shared /tmp could be re-pointed after the check.

The returned path has no link in it below the root, so nothing checked here can
be re-pointed between the check and the write.

`write_atomically` and `export_through` are the write half. The first is for
files this server writes, the second for files Resolve writes. Both produce a
private new file beside the destination and then move it into place. A symlink
planted at the destination after the check is replaced, not followed.

This is the MCP trust boundary. Library functions still take any path,
because code that imports them can already write files.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
from typing import Any, Callable, Iterable, Iterator, List, NamedTuple, Optional, Tuple

OUTPUT_ROOT_ENV = "DAVINCI_RESOLVE_MCP_OUTPUT_DIR"

#: In OUTPUT_ROOT_ENV, stands for the standard folders.
DEFAULT_ROOTS_WORD = "default"

#: The user's own folders that exports normally go to. Never the home folder itself.
STANDARD_FOLDERS = ("Documents", "Movies", "Videos", "Desktop", "Downloads")


#: Scratch folders besides the one TMPDIR names.
SHARED_TEMP_FOLDERS = ("/tmp",) if os.name == "posix" else ()


class OutputPathRefused(ValueError):
    """A caller-supplied output path that falls outside the rules above."""


class _Root(NamedTuple):
    listed: str  # as the operator or the platform spells it
    real: str


def _realpath_or_none(path: str) -> Optional[str]:
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        return None


#: Folder inside the analysis root that tool outputs may be written to.
OUTPUTS_DIRNAME = "outputs"

#: Its presence marks a folder as an analysis root, wherever it is.
_ANALYSIS_MARKER = "analysis_registry.json"

#: What analysis state is stored as. An output must not add one beside the real ones.
_ANALYSIS_STATE_SUFFIXES = (".json", ".jsonl", ".sqlite", ".db", ".md", ".txt", ".log", ".tmp")


def _analysis_root() -> str:
    from src.utils import media_analysis

    return str(media_analysis.default_analysis_root())


def _default_roots() -> List[str]:
    outputs = os.path.join(_analysis_root(), OUTPUTS_DIRNAME)
    try:
        os.makedirs(outputs, exist_ok=True)
    except OSError:
        pass  # an unwritable analysis root just drops out of the list
    roots = [tempfile.gettempdir(), outputs]
    roots.extend(SHARED_TEMP_FOLDERS)
    roots.extend(os.path.join("~", name) for name in STANDARD_FOLDERS)
    if os.name == "nt" and os.environ.get("OneDrive"):
        # Windows can keep the user's Documents and Desktop in OneDrive.
        roots.extend(os.path.join(os.environ["OneDrive"], name) for name in ("Documents", "Desktop"))
    return roots


def _roots(env: Optional[dict] = None) -> List[_Root]:
    env = os.environ if env is None else env
    raw = [r.strip() for r in str(env.get(OUTPUT_ROOT_ENV, "")).split(os.pathsep) if r.strip()]
    listed: List[str] = []
    for entry in raw or [DEFAULT_ROOTS_WORD]:
        listed.extend(_default_roots() if entry.lower() == DEFAULT_ROOTS_WORD else [entry])
    roots: List[_Root] = []
    for root in listed:
        root = os.path.expanduser(root)
        if not os.path.isabs(root):
            continue
        real = _realpath_or_none(root)
        if real and all(real != known.real for known in roots):
            roots.append(_Root(os.path.normpath(root), real))
    return roots


def output_roots(env: Optional[dict] = None) -> List[str]:
    """The output roots in force, realpath-resolved. Roots that do not exist are skipped."""
    return [root.real for root in _roots(env)]


def _inside(root: str, path: str) -> bool:
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:  # different drives on Windows
        return False


def same_file(left: Any, right: Any) -> bool:
    """Do two paths name one existing file, however each is spelled or linked?"""
    try:
        return os.path.samefile(left, right)
    except (OSError, ValueError, TypeError):
        return False


def _ancestor(folder: str, path: str) -> Optional[str]:
    """`path` or the parent of it that is `folder`, as `path` spells it; else None.

    Compares the folders themselves: `/Media/Shoot` and `/media/shoot` are one
    folder on most Macs, and so are two Unicode spellings of one name.
    """
    current = path
    while True:
        if current == folder or same_file(current, folder):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def is_inside(folder: str, path: str) -> bool:
    """Is `path` the folder `folder`, or below it? Neither has to exist."""
    if _inside(folder, path):
        return True
    return _ancestor(os.path.realpath(folder), os.path.realpath(path)) is not None


def _refuse(field: str, value: Any, why: str, *, approve: Optional[str] = None) -> OutputPathRefused:
    roots = output_roots()
    where = os.pathsep.join(roots) if roots else "(none: no configured root exists)"
    text = (f"{field} {str(value)!r} refused: {why}. Nothing was written. "
            f"Tool output is confined to {where}.")
    if approve and _may_suggest(approve):
        text += (
            f" To allow {approve!r} (it must exist), the person who runs this server sets {OUTPUT_ROOT_ENV} in its "
            f"environment and restarts it; no tool call can. The value replaces the folders listed here: "
            f"{DEFAULT_ROOTS_WORD + os.pathsep + approve!r} keeps the standard folders and adds this one, "
            f"{approve!r} alone allows nothing else."
        )
    return OutputPathRefused(text)


def _may_suggest(folder: str) -> bool:
    """Is this a folder an operator could sensibly approve? Never home, a parent of it, or settings."""
    home = os.path.realpath(os.path.expanduser("~"))
    if is_inside(folder, home) or folder == os.path.dirname(folder):
        return False
    synced = [os.path.join(home, "Library", name) for name in ("CloudStorage", "Mobile Documents")]
    return (any(is_inside(drive, folder) for drive in synced)
            or _protected(os.path.abspath(os.sep) if os.name == "posix" else os.path.splitdrive(folder)[0] + os.sep,
                          folder, kind="dir") is None)


def _windows_text_problem(value: str, listed_roots: Iterable[str]) -> Optional[str]:
    """Why a Windows spelling is refused before the file system is asked about it."""
    text = value.replace("/", "\\")
    if text.startswith("\\\\"):
        # Only looking at \\machine\share contacts that machine.
        folded = text.lower()
        for root in listed_roots:
            root = root.replace("/", "\\").rstrip("\\").lower()
            if root.startswith("\\\\") and (folded == root or folded.startswith(root + "\\")):
                break
        else:
            return "it is a network or device path outside the output root"
    rest = text[2:] if re.match(r"[A-Za-z]:", text) else text
    if ":" in rest:
        return "it contains a colon after the drive letter"
    for part in rest.split("\\"):
        if part not in ("", ".", "..") and part != part.rstrip(" ."):
            return "a name in it ends with a dot or a space, which Windows drops"
    return None


def _protected(root: str, path: str, *, kind: str) -> Optional[str]:
    """Why a place inside `root` still takes no tool output, or None."""
    parts = [part for part in os.path.relpath(path, root).split(os.sep) if part != os.curdir]
    hidden = next((part for part in parts if part.startswith(".")), None)
    if hidden:
        return f"{hidden!r} is a hidden name"
    if any(part.lower() in ("powershell", "windowspowershell") for part in parts):
        return "it is in a PowerShell profile folder, whose scripts run by themselves"
    home = os.path.realpath(os.path.expanduser("~"))
    for name in ("Library", "AppData", "Applications"):
        folder = os.path.join(home, name)
        if is_inside(folder, path) and not is_inside(folder, root):
            return f"it is in {folder}, which holds application settings"
    return _analysis_state_problem(root, path, parts, kind=kind)


def _analysis_state_problem(root: str, path: str, parts: List[str], *, kind: str) -> Optional[str]:
    if kind != "file" or not parts:
        return None
    analysis = os.path.realpath(os.path.expanduser(_analysis_root()))
    folder = root
    for index, part in enumerate(parts[:-1]):
        folder = os.path.join(folder, part)
        if not (folder == analysis or same_file(folder, analysis)
                or os.path.lexists(os.path.join(folder, _ANALYSIS_MARKER))):
            continue
        if parts[index + 1].lower() == OUTPUTS_DIRNAME:
            return None
        if os.path.lexists(path):
            return "it is a file of the analysis folder, which outputs never replace"
        extension = os.path.splitext(path)[1].lower()
        if extension.startswith(_ANALYSIS_STATE_SUFFIXES):
            return (f"a {extension} file in the analysis folder is analysis state; "
                    f"use its {OUTPUTS_DIRNAME!r} folder")
        return None
    return None


def confine_output_path(
    value: Any,
    *,
    field: str = "output_path",
    kind: str = "file",
    overwrite: bool = False,
    inputs: Iterable[Any] = (),
) -> str:
    """Resolve a caller-supplied output location, or raise OutputPathRefused.

    `kind` is "file" (default) or "dir". `inputs` are files the same operation
    reads. Returns the path to write: absolute, with every link resolved except
    those in the root's own spelling.
    """
    if not isinstance(value, str) or not value.strip():
        raise _refuse(field, value, "it must be a non-empty path")
    if "\0" in value:
        raise _refuse(field, value, "it contains a NUL byte")
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        raise _refuse(field, value, "it must be an absolute path")
    roots = _roots()
    if not roots:
        raise _refuse(field, value, "no output root exists")
    if os.name == "nt":
        problem = _windows_text_problem(expanded, [text for root in roots for text in root])
        if problem:
            raise _refuse(field, value, problem)

    wanted = os.path.normpath(expanded)
    try:
        # Walk up to the deepest component that exists, realpath it, and re-attach
        # the part that does not exist yet.
        existing, tail = wanted, []
        while not os.path.lexists(existing):
            parent = os.path.dirname(existing)
            if parent == existing:
                break
            tail.insert(0, os.path.basename(existing))
            existing = parent
        # An approved folder may itself be a link: Movies kept on another drive, say.
        if os.path.islink(wanted) and not (kind == "dir" and any(wanted == root.listed for root in roots)):
            raise _refuse(field, value, "it is a symbolic link")
        real_base = _realpath_or_none(existing)
        if not real_base:
            raise _refuse(field, value, "its parent directory cannot be resolved")
        resolved = os.path.join(real_base, *tail) if tail else real_base
        root, below = _root_of(roots, resolved)
        if root is None:
            raise _refuse(field, value, "it is outside the output root",
                          approve=resolved if kind == "dir" else os.path.dirname(resolved))
        if kind == "file" and below == os.curdir:
            raise _refuse(field, value, "it names the output root itself, not a file")
        problem = _protected(root.real, os.path.normpath(os.path.join(root.real, below)), kind=kind)
        if problem:
            raise _refuse(field, value, problem)
        _check_existing(field, value, resolved, root.real, real_base, kind, overwrite)
        if any(source and same_file(source, resolved) for source in inputs):
            raise _refuse(field, value, "this operation reads that file, so it cannot also write it")
    except OSError as exc:  # a component vanished or cannot be read mid-check
        raise _refuse(field, value, f"it could not be checked ({exc.strerror or exc})")
    # Echo the caller's spelling of the root (/var/... on a Mac), never of what is below it.
    top = root.listed if _inside(root.listed, wanted) else root.real
    return os.path.normpath(os.path.join(top, below))


def _root_of(roots: List[_Root], resolved: str) -> Tuple[Optional[_Root], str]:
    """The innermost root that holds `resolved`, and the rest of the path below it."""
    found: Tuple[Optional[_Root], str] = (None, "")
    for root in roots:
        top = _ancestor(root.real, resolved)
        if top is None:
            continue
        below = os.path.relpath(resolved, top)
        if found[0] is None or len(root.real) > len(found[0].real):
            found = (root, below)
    return found


def _check_existing(field: str, value: Any, resolved: str, root: str, real_base: str,
                    kind: str, overwrite: bool) -> None:
    if os.path.lexists(resolved):
        is_dir = os.path.isdir(resolved)
        if kind == "dir" and not is_dir:
            raise _refuse(field, value, "it exists and is not a directory")
        if kind == "file":
            if is_dir:
                raise _refuse(field, value, "it is a directory")
            if not overwrite:
                raise _refuse(field, value, "the file already exists (pass overwrite=true to replace it)")
            if os.stat(resolved).st_nlink > 1:
                raise _refuse(field, value, "it has more than one hard link")
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is not None:
        path = real_base
        while not same_file(path, root) and path != os.path.dirname(path) and is_inside(root, path):
            if os.stat(path).st_uid != uid:
                raise _refuse(field, value, f"{path} belongs to another user")
            path = os.path.dirname(path)


def _move_into_place(source: str, destination: str, *, overwrite: bool) -> None:
    """Rename `source` over `destination`; without `overwrite`, only when nothing is there."""
    reserved = False
    if not overwrite:
        # Looked at first because Windows' O_EXCL creates the file a dangling link points at.
        if os.path.lexists(destination):
            raise FileExistsError(errno.EEXIST, "the output already exists", destination)
        if not os.path.isdir(source):
            # O_EXCL claims the name, a link included. A hard link would do it in
            # one step, but exFAT and many network drives have none.
            os.close(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            reserved = True
    from src.utils.private_state import _replace  # retries while Windows still holds the old file

    try:
        _replace(source, destination)
    except BaseException:
        if reserved:
            with contextlib.suppress(OSError):
                os.unlink(destination)
        raise


@contextlib.contextmanager
def write_atomically(destination: str, *, suffix: str = "", overwrite: bool = True) -> Iterator[str]:
    """Yield a private temp path beside `destination`; move it into place on success.

    The temp file has a random name and is created with O_EXCL in the
    destination's directory (the directory is created first if needed), so the
    move is a same-filesystem rename. The rename swaps out whatever sits at
    `destination`, a symlink included, rather than writing through it. With
    `overwrite=False` a destination that appeared meanwhile raises
    FileExistsError. On an exception the temp file is removed and `destination`
    is untouched.
    """
    directory = os.path.dirname(destination) or "."
    os.makedirs(directory, exist_ok=True)
    temp_path = os.path.join(
        directory, f".resolve-mcp-{secrets.token_hex(8)}{suffix or os.path.splitext(destination)[1]}")
    # Not mkstemp: its 0600 would follow the file to the destination, where a
    # colleague on a shared drive could then not open the export.
    with open(temp_path, "xb"):
        pass
    try:
        with contextlib.suppress(OSError):
            before = os.lstat(destination)
            if stat.S_ISREG(before.st_mode):
                os.chmod(temp_path, stat.S_IMODE(before.st_mode))
        yield temp_path
        _move_into_place(temp_path, destination, overwrite=overwrite)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise


def write_text_atomically(destination: str, text: str) -> None:
    """Replace one of the server's own files with `text` (UTF-8)."""
    with write_atomically(destination) as staging:
        with open(staging, "w", encoding="utf-8") as handle:
            handle.write(text)


def write_json_atomically(destination: str, payload: Any, **options: Any) -> None:
    """Replace one of the server's own files with `payload` as JSON; `options` go to json.dumps."""
    write_text_atomically(destination, json.dumps(payload, **options))


#: Prefix of the private folder `export_through` gives Resolve. Not a dot name:
#: Resolve's exporters are particular about where they write.
EXPORT_STAGING_PREFIX = "resolve-mcp-export-"

#: How long a file Resolve says it wrote may take to appear.
EXPORT_APPEAR_SECONDS = 2.0


def _staged_entries(staging: str) -> List[str]:
    """What Resolve left in `staging`, once it is there and has stopped growing."""
    deadline = time.monotonic() + EXPORT_APPEAR_SECONDS
    previous = None
    while True:
        names = sorted(os.listdir(staging))
        sizes = [(name, os.lstat(os.path.join(staging, name)).st_size) for name in names]
        if (names and sizes == previous) or time.monotonic() >= deadline:
            return names
        previous = sizes
        time.sleep(0.05)


def export_through(destination: str, export: Callable[[str], Any], *, overwrite: bool = False) -> bool:
    """Let Resolve write `destination`, a path `confine_output_path` returned.

    `export(path)` is called with the same file name in a new private folder
    beside the destination, so Resolve opens nothing that was there before, and
    an existing file stays whole until the new one is complete. Returns whether
    Resolve reported success and a file arrived.
    """
    directory = os.path.dirname(destination)
    os.makedirs(directory, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=EXPORT_STAGING_PREFIX, dir=directory)
    try:
        if not export(os.path.join(staging, os.path.basename(destination))):
            return False
        names = _staged_entries(staging)
        # Resolve may add an extension or a companion file; check them all first.
        targets = [os.path.join(directory, name) for name in names]
        for target in targets:
            taken = os.path.lexists(target)
            if taken and (not overwrite or os.path.isdir(target)):
                raise _refuse("path", target, "it already exists (pass overwrite=true to replace a file)")
        for name, target in zip(names, targets):
            _move_into_place(os.path.join(staging, name), target, overwrite=overwrite)
        return bool(names)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def native_export(value: Any, export: Callable[[str], Any], *, field: str = "path",
                  overwrite: bool = False, inputs: Iterable[Any] = ()) -> bool:
    """Confine a caller-named file and let Resolve write it, or raise OutputPathRefused."""
    destination = confine_output_path(value, field=field, overwrite=overwrite, inputs=inputs)
    return export_through(destination, export, overwrite=overwrite)


def export_into_folder(folder: str, export: Callable[[str], Any]) -> List[str]:
    """Let Resolve write files it names itself into a confined `folder`; the paths written.

    `export(path)` gets a new private folder inside it. A file named like one
    already there is kept beside it as `name_1.ext`; nothing is replaced.
    """
    os.makedirs(folder, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=EXPORT_STAGING_PREFIX, dir=folder)
    written: List[str] = []
    try:
        if export(staging):
            for name in _staged_entries(staging):
                written.append(_move_beside(os.path.join(staging, name), os.path.join(folder, name)))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return written


def _move_beside(source: str, destination: str) -> str:
    stem, extension = os.path.splitext(destination)
    for number in range(1000):
        target = f"{stem}_{number}{extension}" if number else destination
        try:
            _move_into_place(source, target, overwrite=False)
            return target
        except FileExistsError:
            continue
    raise FileExistsError(errno.EEXIST, "too many files of this name", destination)


def server_output_dir() -> str:
    """The analysis root's `outputs` folder, for a file whose place this server picks itself."""
    folder = os.path.join(_analysis_root(), OUTPUTS_DIRNAME)
    os.makedirs(folder, exist_ok=True)
    return folder


def confine_file_prefix(value: Any, *, field: str = "prefix") -> str:
    """A caller-named start of a file name: a name, never a path."""
    text = str(value)
    if "\0" in text or re.search(r"[\\/]", text) or text.startswith("."):
        raise OutputPathRefused(f"{field} {text!r} refused: it must be a plain file name, not a path.")
    if os.name == "nt" and ":" in text:
        raise OutputPathRefused(f"{field} {text!r} refused: it contains a colon.")
    return text


def fresh_output_dir(parent: str, *, prefix: str) -> str:
    """A new, empty directory inside `parent` that nothing else has written to."""
    os.makedirs(parent, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=parent)


def confine_optional_output_path(value: Any, **kwargs: Any) -> Optional[str]:
    """confine_output_path for an optional argument: None or "" passes through."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return confine_output_path(value, **kwargs)


__all__ = [
    "DEFAULT_ROOTS_WORD",
    "OUTPUT_ROOT_ENV",
    "OutputPathRefused",
    "confine_file_prefix",
    "confine_optional_output_path",
    "confine_output_path",
    "export_into_folder",
    "export_through",
    "fresh_output_dir",
    "is_inside",
    "native_export",
    "output_roots",
    "same_file",
    "server_output_dir",
    "write_atomically",
    "write_json_atomically",
    "write_text_atomically",
]
