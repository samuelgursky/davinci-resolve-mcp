"""Where MCP tool calls may write a caller-named file or directory.

The Python counterpart of `resolve-advanced/server/output-root.mjs`
(GHSA-8vh3-54gx-85jp). A caller-supplied output path is resolved here before
anything is written, so a prompt-injected agent cannot replace a shell profile,
a project file or a source clip just by naming it as an output.

Rules:
  - The destination must resolve inside an output root. The roots are the
    directories listed in DAVINCI_RESOLVE_MCP_OUTPUT_DIR (separated by the platform
    path delimiter). When it is unset they are the system temp directory, /tmp
    on POSIX, and an `outputs` folder in the analysis root
    (DAVINCI_RESOLVE_MCP_ANALYSIS_ROOT, default
    ~/Documents/davinci-resolve-mcp-analysis/outputs) — not the analysis root
    itself, which holds registries and analysis state a tool output must never
    replace. Both sides are compared after realpath, so a symlinked parent
    cannot lead out of a root.
  - An existing symlink at the destination is refused.
  - An existing file is refused unless the caller passes overwrite=true, and a
    file with more than one hard link is never replaced (the other link may
    live outside the root).
  - On POSIX, every existing directory between the root and the destination
    must belong to the current user: a directory another local user planted
    in a shared /tmp could be re-pointed after the check.

`write_atomically` is the write half: the caller's tool writes into a private
temporary file beside the destination, which is then moved into place with
os.replace. A symlink planted at the destination after the check is replaced,
not followed.

This is the MCP trust boundary. Library functions still take any path,
because code that imports them can already write files.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from typing import Any, Iterator, List, Optional

OUTPUT_ROOT_ENV = "DAVINCI_RESOLVE_MCP_OUTPUT_DIR"


class OutputPathRefused(ValueError):
    """A caller-supplied output path that falls outside the rules above."""


def _realpath_or_none(path: str) -> Optional[str]:
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        return None


#: Folder inside the analysis root that tool outputs may be written to.
OUTPUTS_DIRNAME = "outputs"


def _default_roots() -> List[str]:
    from src.utils import media_analysis

    outputs = os.path.join(str(media_analysis.default_analysis_root()), OUTPUTS_DIRNAME)
    try:
        os.makedirs(outputs, exist_ok=True)
    except OSError:
        pass  # an unwritable analysis root just drops out of the list
    roots = [tempfile.gettempdir(), outputs]
    if os.name == "posix":
        roots.append("/tmp")
    return roots


def output_roots(env: Optional[dict] = None) -> List[str]:
    """The output roots in force, realpath-resolved. Roots that do not exist are skipped."""
    env = os.environ if env is None else env
    raw = [r.strip() for r in str(env.get(OUTPUT_ROOT_ENV, "")).split(os.pathsep) if r.strip()]
    listed = raw or _default_roots()
    roots: List[str] = []
    for root in listed:
        root = os.path.expanduser(root)
        if not os.path.isabs(root):
            continue
        real = _realpath_or_none(root)
        if real and real not in roots:
            roots.append(real)
    return roots


def _inside(root: str, path: str) -> bool:
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:  # different drives on Windows
        return False


def _refuse(field: str, value: Any, why: str) -> OutputPathRefused:
    roots = output_roots()
    where = os.pathsep.join(roots) if roots else "(none: no configured root exists)"
    return OutputPathRefused(
        f"{field} {str(value)!r} refused: {why}. Tool output is confined to {where}; "
        f"set {OUTPUT_ROOT_ENV} to allow other directories."
    )


def confine_output_path(
    value: Any,
    *,
    field: str = "output_path",
    kind: str = "file",
    overwrite: bool = False,
) -> str:
    """Resolve a caller-supplied output location, or raise OutputPathRefused.

    `kind` is "file" (default) or "dir". Returns the caller's path made absolute
    and normalised; the checks run on its realpath.
    """
    if not isinstance(value, str) or not value.strip():
        raise _refuse(field, value, "it must be a non-empty path")
    if "\0" in value:
        raise _refuse(field, value, "it contains a NUL byte")
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        raise _refuse(field, value, "it must be an absolute path")
    roots = output_roots()
    if not roots:
        raise _refuse(field, value, "no output root exists")

    wanted = os.path.normpath(expanded)
    # Walk up to the deepest component that exists, realpath it, and re-attach
    # the part that does not exist yet.
    existing, tail = wanted, []
    while not os.path.lexists(existing):
        parent = os.path.dirname(existing)
        if parent == existing:
            break
        tail.insert(0, os.path.basename(existing))
        existing = parent
    if os.path.islink(wanted):
        raise _refuse(field, value, "it is a symbolic link")
    real_base = _realpath_or_none(existing)
    if not real_base:
        raise _refuse(field, value, "its parent directory cannot be resolved")
    resolved = os.path.join(real_base, *tail) if tail else real_base
    root = next((r for r in roots if _inside(r, resolved)), None)
    if root is None:
        raise _refuse(field, value, "it is outside the output root")
    if kind == "file" and resolved == root:
        raise _refuse(field, value, "it names the output root itself, not a file")
    try:
        return _check_existing(field, value, wanted, root, real_base, kind, overwrite)
    except OSError as exc:  # a component vanished or cannot be read mid-check
        raise _refuse(field, value, f"it could not be checked ({exc.strerror or exc})")


def _check_existing(field: str, value: Any, wanted: str, root: str, real_base: str,
                    kind: str, overwrite: bool) -> str:
    if os.path.lexists(wanted):
        is_dir = os.path.isdir(wanted)
        if kind == "dir" and not is_dir:
            raise _refuse(field, value, "it exists and is not a directory")
        if kind == "file":
            if is_dir:
                raise _refuse(field, value, "it is a directory")
            if not overwrite:
                raise _refuse(field, value, "the file already exists (pass overwrite=true to replace it)")
            if os.stat(wanted).st_nlink > 1:
                raise _refuse(field, value, "it has more than one hard link")
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is not None:
        path = real_base
        while _inside(root, path) and path != root:
            if os.stat(path).st_uid != uid:
                raise _refuse(field, value, f"{path} belongs to another user")
            path = os.path.dirname(path)
    return wanted


@contextlib.contextmanager
def write_atomically(destination: str, *, suffix: str = "") -> Iterator[str]:
    """Yield a private temp path beside `destination`; move it into place on success.

    The temp file is created with O_EXCL in the destination's directory (the
    directory is created first if needed), so the move is a same-filesystem
    rename. os.replace swaps out whatever sits at `destination`, a symlink
    included, rather than writing through it. On an exception the temp file is
    removed and `destination` is untouched.
    """
    directory = os.path.dirname(destination) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".resolve-mcp-", suffix=suffix or os.path.splitext(destination)[1],
                                     dir=directory)
    os.close(fd)
    try:
        yield temp_path
        os.replace(temp_path, destination)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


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
    "OUTPUT_ROOT_ENV",
    "OutputPathRefused",
    "confine_optional_output_path",
    "confine_output_path",
    "fresh_output_dir",
    "output_roots",
    "write_atomically",
]
