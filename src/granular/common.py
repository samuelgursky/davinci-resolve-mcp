"""Shared bootstrap and helpers for the granular Resolve MCP server."""

import logging
import os
import platform
import posixpath
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Union

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(CURRENT_DIR)
PROJECT_DIR = os.path.dirname(SRC_DIR)

for path in (SRC_DIR, PROJECT_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from src.utils.mcp_error_flag import ErrorFlaggingFastMCP
from src.utils import subtitle_append_guard
from src.utils import clip_info_tracks

from src.utils.app_control import (
    get_app_state,
    open_preferences,
    open_project_settings,
    quit_resolve_app,
    restart_resolve_app,
)
from src.utils.cdl import check_cdl_payload, normalize_cdl_payload
from src.utils.destructive_hook import granular_destructive_op, journaled_granular_write
from src.utils.enum_settings import Constant, enum_settings
from src.utils.confirm_tokens import (
    ConfirmTokenStore,
    gate_required_from,
    plain_error as plain_confirm_error,
)
from src.utils.cloud_operations import (
    create_cloud_project,
    import_cloud_project,
    restore_cloud_project,
)
from src.utils import output_paths as _output_paths
from src.utils.layout_presets import (
    delete_layout_preset,
    list_layout_presets,
)
from src.utils.object_inspection import inspect_object, print_object_help
from src.utils.platform import get_platform, get_resolve_paths
from src.utils.render_ids import (
    render_codec_id_from_codecs,
    render_format_id_from_formats,
)
from src.utils.resolve_connection import configured_remote_host, connect_resolve, remote_not_answering
from src.utils import resolve_acquire as _resolve_acquire
from src.utils import resolve_gate
from src.utils import resolve_runtime as _resolve_runtime
from src.utils.proc import launch_detached
from src.utils.resolve_probe import api_constant as _api_constant, has_method
from src.utils.resolve_versions import availability, gates_unavailable_on
from src.utils.verified_write import READBACKS, checked_write, verified_write
from src.utils.project_properties import (
    get_all_project_properties,
    get_color_settings,
    get_project_info,
    get_project_metadata,
    get_project_property,
    get_superscale_settings,
    get_timeline_format_settings,
    set_color_science_mode,
    set_color_space,
    set_project_property,
    set_superscale_settings,
    set_timeline_format,
)

paths = get_resolve_paths()
RESOLVE_API_PATH = os.environ.get("RESOLVE_SCRIPT_API") or paths["api_path"]
RESOLVE_LIB_PATH = os.environ.get("RESOLVE_SCRIPT_LIB") or paths["lib_path"]
RESOLVE_MODULES_PATH = (
    os.path.join(RESOLVE_API_PATH, "Modules") if RESOLVE_API_PATH else paths["modules_path"]
)

if RESOLVE_API_PATH:
    os.environ["RESOLVE_SCRIPT_API"] = RESOLVE_API_PATH
if RESOLVE_LIB_PATH:
    os.environ["RESOLVE_SCRIPT_LIB"] = RESOLVE_LIB_PATH
if RESOLVE_MODULES_PATH and RESOLVE_MODULES_PATH not in sys.path:
    sys.path.append(RESOLVE_MODULES_PATH)

if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler()],
    )

VERSION = "11.18.14"
logger = logging.getLogger("davinci-resolve-mcp")
logger.info(f"Starting DaVinci Resolve MCP Server v{VERSION}")
logger.info(f"Detected platform: {get_platform()}")
logger.info(f"Using Resolve API path: {RESOLVE_API_PATH}")
logger.info(f"Using Resolve library path: {RESOLVE_LIB_PATH}")

mcp = ErrorFlaggingFastMCP("DaVinciResolveMCP")
if hasattr(mcp, "_mcp_server"):
    mcp._mcp_server.version = VERSION

READ_ONLY_TOOL = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
WRITE_TOOL = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
IDEMPOTENT_WRITE_TOOL = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
DESTRUCTIVE_TOOL = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)
EXTERNAL_READ_TOOL = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
EXTERNAL_WRITE_TOOL = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)
EXTERNAL_DESTRUCTIVE_TOOL = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)


#: Namespace segments that sit in FRONT of the verb in a granular tool name.
#:
#: The prefix heuristic below reads the leading verb, so a tool called
#: `ti_delete_marker_at_frame` matched none of the verb lists and fell through to
#: the plain write default — 86 tools were mis-hinted this way, 43 destructive ones
#: advertised as ordinary writes (a client gating on `destructiveHint` was told
#: `ti_copy_grades` was safe) and 43 pure readers advertised as writes. Every tool
#: carrying one of these is `<namespace>_<verb>_...`, so one strip exposes the verb.
NAMESPACE_PREFIXES = (
    "ti_",
    "timeline_",
    "graph_",
    "folder_",
)


def _strip_namespace(name: str) -> str:
    """Drop one leading namespace segment so the verb heuristic can see the verb."""
    for prefix in NAMESPACE_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def _verb_probe(tool_name: str) -> str:
    """The stripped name, shaped so a BARE verb still matches its prefix.

    Every verb prefix ends in "_", so `timeline_export` -> `export` would match
    nothing: the tool name is exactly `<namespace>_<verb>` with no suffix. The
    trailing "_" makes `export` match `export_` without loosening anything else.
    """
    return _strip_namespace((tool_name or "").lower()) + "_"


#: Verb prefixes, checked in this order against the name AFTER its namespace is
#: stripped. Module-level so `tests/test_granular_tool_annotations.py` can tell a
#: deliberate write from a name that matched nothing and fell through to the default.
READ_PREFIXES = (
    "get_",
    "list_",
    "inspect_",
    "probe_",
    "validate_",
    "compare_",
    # NOT "detect_": Timeline.DetectSceneCuts adds cuts to the timeline, and the
    # compound server rates detect_scene_cuts destructive. It only ever looked like
    # a read because the `timeline_` namespace hid it from this list.
    "summarize_",
    "review_",
    "is_",
    "has_",
)
DESTRUCTIVE_PREFIXES = (
    "delete_",
    "remove_",
    "clear_",
    "reset_",
    "replace_",
    "unlink_",
    "quit",
    "restart",
    "close_",
    "stop_",
    "overwrite_",
    "lift_",
    "set_",
    "load_",
    "switch_",
)
WRITE_PREFIXES = (
    "add_",
    "append_",
    "apply_",
    "assign_",
    "copy_",
    "create_",
    "duplicate_",
    "export_",
    "import_",
    "insert_",
    "link_",
    "move_",
    "open_",
    "render_",
    "rename_",
    "save_",
    "start_",
    "sync_",
    "transcribe_",
)


def matches_a_verb(tool_name: str) -> bool:
    """Did the name resolve to a verb rule, or fall through to the default?"""
    return _verb_probe(tool_name).startswith(
        READ_PREFIXES + DESTRUCTIVE_PREFIXES + WRITE_PREFIXES)


def _annotations_for_tool_name(tool_name: str) -> ToolAnnotations:
    """Infer conservative MCP client-safety hints for legacy granular tools."""
    name = _verb_probe(tool_name)
    if name.startswith(READ_PREFIXES):
        return READ_ONLY_TOOL
    if name.startswith(DESTRUCTIVE_PREFIXES):
        return DESTRUCTIVE_TOOL
    if name.startswith(WRITE_PREFIXES):
        return WRITE_TOOL
    return WRITE_TOOL


_original_mcp_tool = mcp.tool


def _tool_with_default_annotations(
    name=None,
    title=None,
    description=None,
    annotations=None,
    icons=None,
    meta=None,
    structured_output=None,
):
    """Default unannotated granular tools to explicit MCP safety hints."""

    def decorator(func):
        tool_name = name or getattr(func, "__name__", "")
        hints = annotations or _annotations_for_tool_name(tool_name)
        if not hints.readOnlyHint:
            func = journaled_granular_write(tool_name, func)
        return _original_mcp_tool(
            name=name,
            title=title,
            description=description,
            annotations=hints,
            icons=icons,
            meta=meta,
            structured_output=structured_output,
        )(func)

    return decorator


mcp.tool = _tool_with_default_annotations

resolve = None
dvr_script = None
#: `dvr_script` may be None when Resolve is not installed; every use passes it
#: to `connect_resolve()`, which treats None as "not available" and returns None.
_OPTIONAL_DEPENDENCY_CONTRACT = (
    "DaVinciResolveScript: always routed through connect_resolve(), which is None-tolerant"
)

# Loading the module is not connecting. `scriptapp` is what reaches a running
# Resolve, and it waits for `connect_at_startup()` or the first `get_resolve()`.
# Connecting here made *importing* this module talk to whatever Resolve was
# open, including from the offline test suite, where any `import src.granular.*`
# connected before a single test could stop it.
try:
    import DaVinciResolveScript as dvr_script  # type: ignore
except ImportError as exc:
    logger.error(f"Failed to import DaVinciResolveScript: {exc}")
    logger.error("Check that DaVinci Resolve is installed and running.")
    logger.error(f"RESOLVE_SCRIPT_API: {RESOLVE_API_PATH}")
    logger.error(f"RESOLVE_SCRIPT_LIB: {RESOLVE_LIB_PATH}")
    logger.error(f"RESOLVE_MODULES_PATH: {RESOLVE_MODULES_PATH}")
    logger.error(f"sys.path: {sys.path}")
    dvr_script = None
except Exception as exc:
    logger.error(f"Unexpected error initializing Resolve: {exc}")
    dvr_script = None


def connect_at_startup():
    """Connect to a running Resolve as the granular server starts, and log it.

    This is the connection that used to run at import. The launcher
    (`src/server.py --full`) calls it right after importing the package, so starting the server behaves as before: it
    connects to a Resolve that is already open and never launches one. Launching
    is still left to `get_resolve()` on the first tool call. A missing
    DaVinciResolveScript was already reported above and skips the attempt, as
    the import failure did before.

    A Resolve that another process is using right now is not waited for: the
    server has to start answering its client, and the first tool call connects.
    """
    global resolve
    if dvr_script is None:
        return None
    try:
        with resolve_gate.hold("granular server startup", timeout=0):
            resolve = connect_resolve(dvr_script)
            if resolve:
                logger.info(
                    f"Connected to DaVinci Resolve: {resolve.GetProductName()} {resolve.GetVersionString()}"
                )
            else:
                logger.error("Failed to get Resolve object. Is DaVinci Resolve running?")
    except resolve_gate.ResolveGateBusy as exc:
        logger.info(f"Not connecting at startup: {exc}")
    except Exception as exc:
        logger.error(f"Unexpected error initializing Resolve: {exc}")
        resolve = None
    return resolve


def _normalize_cdl(cdl):
    """Normalize CDL payloads to the string format Resolve's SetCDL expects."""
    return normalize_cdl_payload(cdl)


class ResolveProxy:
    """Late-bound proxy for modules that pass the shared Resolve object around."""

    def _target(self):
        return get_resolve()

    def __bool__(self):
        return self._target() is not None

    def __getattr__(self, name):
        target = self._target()
        if target is None:
            raise AttributeError("DaVinci Resolve is not connected")
        return getattr(target, name)


def _resolve_safe_dir(path):
    """Redirect sandbox/temp paths that Resolve can't access to ~/Documents/resolve-stills.

    Covers macOS (/var/folders, /private/var, /tmp, /private/tmp), Linux (/tmp,
    /var/tmp), and Windows (AppData\\Local\\Temp) sandbox temp directories.
    """
    system_temp = tempfile.gettempdir()
    plain = posixpath.normpath(path)  # "/Users/../tmp/x" and "/private//tmp" are temp folders too
    _is_sandbox = False
    if platform.system() == "Darwin":
        # /tmp is a symlink to /private/tmp on macOS; Resolve's exporters fail
        # silently into both, same as /var/folders (matches src/server.py).
        _is_sandbox = plain.startswith(("/var/", "/private/var/", "/tmp/", "/private/tmp/")) or plain in ("/tmp", "/private/tmp")
    elif platform.system() == "Linux":
        # By segment, not by character prefix (matches src/server.py): a sibling
        # of /tmp whose name merely begins with it — /tmpfiles, /tmp-scratch,
        # /var/tmpdata — cleared `startswith("/tmp")` and was redirected.
        _is_sandbox = plain.startswith(("/tmp/", "/var/tmp/")) or plain in ("/tmp", "/var/tmp")
    elif platform.system() == "Windows":
        try:
            temp = os.path.normcase(os.path.abspath(system_temp))
            _is_sandbox = os.path.commonpath([os.path.normcase(os.path.abspath(path)), temp]) == temp
        except ValueError:
            _is_sandbox = False
    if _is_sandbox:
        return os.path.join(os.path.expanduser("~"), "Documents", "resolve-stills")
    return path

def native_export(value, export, *, field, overwrite=False):
    """(did Resolve write the caller-named file, error dict or None). See utils/output_paths."""
    try:
        return _output_paths.native_export(value, export, field=field, overwrite=overwrite), None
    except _output_paths.OutputPathRefused as exc:
        return False, {"error": str(exc), "code": "OUTPUT_PATH_REFUSED"}


def confined_output(value, *, field, kind="file", overwrite=False):
    """(checked path, error dict or None) for a file or folder the caller named."""
    try:
        return _output_paths.confine_output_path(value, field=field, kind=kind, overwrite=overwrite), None
    except _output_paths.OutputPathRefused as exc:
        return None, {"error": str(exc), "code": "OUTPUT_PATH_REFUSED"}


def confined_file_name(value, *, field):
    """(the name, error dict or None) for a caller-named file name that must not be a path."""
    try:
        return _output_paths.confine_file_prefix(value, field=field), None
    except _output_paths.OutputPathRefused as exc:
        return None, {"error": str(exc), "code": "OUTPUT_PATH_REFUSED"}


def _is_resolve_handle_live(candidate) -> bool:
    """Return True when a cached Resolve handle still answers root API calls."""
    try:
        get_version = getattr(candidate, "GetVersion", None)
        if not callable(get_version):
            return False
        return bool(get_version())
    except Exception as exc:
        logger.warning(f"Cached Resolve handle is stale: {exc}")
        return False


# Re-entrant: `get_resolve` holds it across `_try_connect`, which takes it too.
_resolve_lock = threading.RLock()


def _bridge_requested() -> bool:
    """Has the operator asked for the in-app bridge? Read at call time."""
    try:
        from src.utils import resolve_bridge_client

        return resolve_bridge_client.bridge_enabled()
    except Exception:  # pragma: no cover - the client is optional
        return False


def resolve_is_running() -> Optional[bool]:
    """Is a Resolve application already up? None when it cannot be determined.

    `None` rather than `False` on failure, so an unanswerable question never
    becomes "nothing is running", which is the answer that leads to launching.
    """
    return _resolve_runtime.runtime_mode()["running"]


def _try_connect():
    """Attempt to connect to Resolve once. Returns resolve object or None."""
    global resolve
    with _resolve_lock:
        # Blackmagic's module is absent on a free-edition-only machine, which is
        # the configuration the in-app bridge exists for. `connect_resolve`
        # accepts None and falls back to a running bridge by itself, so a
        # missing module is never a reason to skip it.
        try:
            candidate = connect_resolve(dvr_script)
            if candidate and _is_resolve_handle_live(candidate):
                resolve = candidate
                logger.info(f"Connected: {resolve.GetProductName()} {resolve.GetVersionString()}")
            else:
                resolve = None
            return resolve
        except Exception as e:
            logger.error(f"Connection error: {e}")
            resolve = None
            return None

def _launch_resolve(headless: Optional[bool] = None):
    """Launch DaVinci Resolve and wait for it to become available.

    `headless=None` defers to DAVINCI_RESOLVE_HEADLESS, as on the compound
    server. The install path comes from `resolve_runtime.launch_command`, the
    same lookup the compound server uses, instead of a second hard-coded table.
    """
    if _bridge_requested():
        # Launching cannot produce a bridge: the listener only exists once
        # someone runs Workspace > Scripts > resolve_bridge inside a running
        # Resolve, so starting the application would open a window nobody asked
        # for and still fail to connect.
        logger.error(
            "The in-app bridge is enabled but not answering. Start it from "
            "Workspace > Scripts > resolve_bridge inside the running Resolve; "
            "launching the application cannot start it."
        )
        return False
    remote = configured_remote_host()
    if remote:
        logger.error(" ".join(remote_not_answering(remote)))
        return False
    if headless is None:
        headless = _resolve_runtime.prefers_headless()
    command = _resolve_runtime.launch_command(bool(headless))
    if command is None:
        logger.error("DaVinci Resolve not found on this platform's known install paths")
        return False
    # Fully detached, as on the compound server: the Resolve it starts outlives
    # this process and must not hold its stdio or share its session (#432).
    launch_detached(command)
    logger.info(
        "Launched DaVinci Resolve (%s), waiting for it to respond...",
        "headless" if headless else "with UI",
    )
    for i in range(30):
        time.sleep(2)
        if _try_connect():
            logger.info(f"Resolve responded after {(i+1)*2}s")
            return True
    logger.warning("Resolve did not respond within 60s after launch")
    return False

def get_resolve():
    """Lazy connection to Resolve — connects on first tool call, auto-launches if needed.

    The decision is `resolve_acquire.decide`, shared with the compound server.
    This server's own copy launched Resolve whenever a connection attempt
    failed, including on top of a Resolve that was already open but not
    scriptable: the bug the compound server had fixed and this one had not.
    """
    with _resolve_lock:
        handle, should_launch = _resolve_acquire.decide(sys.modules[__name__])
        if should_launch:
            _launch_resolve()
            return resolve
        return handle

def get_project_manager():
    """Get ProjectManager with lazy connection and null guard."""
    r = get_resolve()
    if not r:
        return None
    pm = r.GetProjectManager()
    return pm

def get_current_project():
    """Get current project with lazy connection and null guards."""
    pm = get_project_manager()
    if not pm:
        return None, None
    proj = pm.GetCurrentProject()
    return pm, proj

def current_project_of(resolve_obj):
    """The open project, or None. Either object on the way can be missing."""
    pm = resolve_obj.GetProjectManager() if resolve_obj is not None else None
    return pm.GetCurrentProject() if pm else None

def iter_all_media_pool_clips(media_pool):
    """Yield every clip in the media pool, walking subfolders lazily.

    Unlike get_all_media_pool_clips(), this does not materialize the whole tree.
    A caller that breaks early (e.g. find-by-name) stops the walk as soon as it
    has a match, avoiding a full traversal. Each folder access is a Resolve
    bridge round-trip, so early exit is a real win on large projects.

    Yields in the same pre-order (parent clips before descendants, siblings in
    listed order) as the eager get_all_media_pool_clips().
    """
    root_folder = media_pool.GetRootFolder()
    if not root_folder:
        return
    stack = [root_folder]
    while stack:
        folder = stack.pop()
        folder_clips = folder.GetClipList()
        if folder_clips:
            for clip in folder_clips:
                yield clip
        sub_folders = folder.GetSubFolderList()
        if sub_folders:
            # Reversed so the LIFO stack pops siblings in their listed order.
            stack.extend(reversed(list(sub_folders)))


def get_all_media_pool_clips(media_pool):
    """Get all clips from media pool recursively including subfolders."""
    return list(iter_all_media_pool_clips(media_pool))

def get_all_media_pool_folders(media_pool):
    """Get all folders from media pool recursively."""
    folders = []
    root_folder = media_pool.GetRootFolder()
    
    def process_folder(folder):
        folders.append(folder)
        
        for sub_folder in (folder.GetSubFolderList() or []):
            process_folder(sub_folder)
    
    if root_folder:
        process_folder(root_folder)
    return folders

def _get_mp():
    resolve = get_resolve()
    if resolve is None:
        return None, None, {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return None, None, {"error": "No project currently open"}
    mp = project.GetMediaPool()
    if not mp:
        return project, None, {"error": "Failed to get MediaPool"}
    return project, mp, None

def _find_clip_by_id(folder, target_id):
    if not folder:
        return None
    for clip in (folder.GetClipList() or []):
        if clip.GetUniqueId() == target_id:
            return clip
    for sub in (folder.GetSubFolderList() or []):
        found = _find_clip_by_id(sub, target_id)
        if found:
            return found
    return None

_SUBTITLE_LANGUAGE_SUFFIXES = {
    "auto": "AUTO",
    "danish": "DANISH",
    "dutch": "DUTCH",
    "english": "ENGLISH",
    "french": "FRENCH",
    "german": "GERMAN",
    "italian": "ITALIAN",
    "japanese": "JAPANESE",
    "korean": "KOREAN",
    "mandarin_simplified": "MANDARIN_SIMPLIFIED",
    "mandarin-simplified": "MANDARIN_SIMPLIFIED",
    "mandarin_traditional": "MANDARIN_TRADITIONAL",
    "mandarin-traditional": "MANDARIN_TRADITIONAL",
    "norwegian": "NORWEGIAN",
    "portuguese": "PORTUGUESE",
    "russian": "RUSSIAN",
    "spanish": "SPANISH",
    "swedish": "SWEDISH",
}

_SUBTITLE_PRESET_SUFFIXES = {
    "default": "SUBTITLE_DEFAULT",
    "subtitle_default": "SUBTITLE_DEFAULT",
    "subtitle-default": "SUBTITLE_DEFAULT",
    "teletext": "TELETEXT",
    "netflix": "NETFLIX",
}

_SUBTITLE_LINE_BREAK_SUFFIXES = {
    "single": "LINE_SINGLE",
    "double": "LINE_DOUBLE",
}


def _build_subtitle_settings(resolve_obj, language=None, preset=None,
                             chars_per_line=None, line_break=None, gap=None):
    """Build the autoCaptionSettings dict for Timeline.CreateSubtitlesFromAudio.

    Maps user-friendly strings to resolve.AUTO_CAPTION_* constants per docs
    lines 720-761. Returns (settings_dict, None) or (None, error_dict).
    """
    settings = {}
    if language is not None:
        suffix = _SUBTITLE_LANGUAGE_SUFFIXES.get(str(language).strip().lower())
        if not suffix:
            valid = sorted(set(_SUBTITLE_LANGUAGE_SUFFIXES.keys()))
            return None, {"error": f"Unknown language '{language}'. Valid: {valid}"}
        settings["SUBTITLE_LANGUAGE"] = Constant(f"AUTO_CAPTION_{suffix}")
    if preset is not None:
        suffix = _SUBTITLE_PRESET_SUFFIXES.get(str(preset).strip().lower())
        if not suffix:
            valid = sorted(set(_SUBTITLE_PRESET_SUFFIXES.keys()))
            return None, {"error": f"Unknown preset '{preset}'. Valid: {valid}"}
        settings["SUBTITLE_CAPTION_PRESET"] = Constant(f"AUTO_CAPTION_{suffix}")
    if chars_per_line is not None:
        if not isinstance(chars_per_line, int) or isinstance(chars_per_line, bool) or not (1 <= chars_per_line <= 60):
            return None, {"error": "chars_per_line must be an integer between 1 and 60"}
        settings["SUBTITLE_CHARS_PER_LINE"] = chars_per_line
    if line_break is not None:
        suffix = _SUBTITLE_LINE_BREAK_SUFFIXES.get(str(line_break).strip().lower())
        if not suffix:
            valid = sorted(set(_SUBTITLE_LINE_BREAK_SUFFIXES.keys()))
            return None, {"error": f"Unknown line_break '{line_break}'. Valid: {valid}"}
        settings["SUBTITLE_LINE_BREAK"] = Constant(f"AUTO_CAPTION_{suffix}")
    if gap is not None:
        if not isinstance(gap, int) or isinstance(gap, bool) or not (0 <= gap <= 10):
            return None, {"error": "gap must be an integer between 0 and 10"}
        settings["SUBTITLE_GAP"] = gap
    return enum_settings(resolve_obj, settings)


def _frame_int(value):
    if value is None:
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _timeline_start_frame(timeline):
    if not timeline:
        return None
    try:
        return _frame_int(timeline.GetStartFrame())
    except Exception:
        return None


def _normalize_record_frame(ci, index, timeline_start_frame=None):
    rf = _frame_int(ci.get("recordFrame", ci.get("record_frame")))
    if rf is None:
        return None, {"error": f"clip_infos[{index}] record_frame/recordFrame must be numeric"}

    mode_raw = ci.get("recordFrameMode", ci.get("record_frame_mode", "relative"))
    mode = str(mode_raw or "relative").strip().lower()
    mode_aliases = {
        "relative": "relative",
        "timeline_relative": "relative",
        "offset": "relative",
        "absolute": "absolute",
        "timeline_absolute": "absolute",
        "auto": "auto",
    }
    mode = mode_aliases.get(mode)
    if not mode:
        return None, {
            "error": f"clip_infos[{index}] record_frame_mode must be 'relative', 'absolute', or 'auto'"
        }

    start = _frame_int(timeline_start_frame)
    if mode == "absolute":
        # recordFrame counts from Resolve's global frame zero; a value below
        # the timeline start renders as ~0 frames while every readback agrees
        # (issue #164). No legitimate placement exists there — refuse.
        if start not in (None, 0) and rf < start:
            return None, {
                "error": (
                    f"clip_infos[{index}] recordFrame {rf} is before the timeline "
                    f"start frame {start}. recordFrame is timeline-absolute, so "
                    "content placed there reads back correctly but renders as ~0 "
                    "frames. Use record_frame_mode='relative' (default) or pass an "
                    f"absolute frame >= {start}."
                )
            }
        return rf, None
    if rf < 0:
        return None, {
            "error": f"clip_infos[{index}] record_frame {rf} is before the start of the timeline."
        }
    if start in (None, 0):
        return rf, None
    if mode == "auto":
        return (start + rf) if rf < start else rf, None
    return start + rf, None


def _resolve_version_string():
    """Connected Resolve version, or None. Called only for a subtitle clipInfo."""
    try:
        resolve = get_resolve()
    except Exception:
        return None
    if resolve is None:
        return None
    getter = getattr(resolve, "GetVersionString", None)
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:
        return None


def _build_append_clip_info_dict(root, ci, index, timeline_start_frame=None, timeline=None):
    """Build one MediaPool.AppendToTimeline clipInfo map (6 keys per docs line 221).

    Required: clip_id (or media_pool_item_id), start_frame, end_frame,
    record_frame, track_index. Optional: media_type (1=video only, 2=audio only).
    With `timeline`, track_index must name an existing track: Resolve puts an
    unknown index on track 1 and reports success (issue #370).
    """
    if not isinstance(ci, dict):
        return None, {"error": f"clip_infos[{index}] must be an object"}
    cid = ci.get("clip_id") or ci.get("media_pool_item_id")
    if not cid:
        return None, {"error": f"clip_infos[{index}] requires clip_id or media_pool_item_id"}
    mp_item = _find_clip_by_id(root, cid)
    if not mp_item:
        return None, {"error": f"clip_infos[{index}]: media pool clip not found: {cid}"}
    sf = ci.get("startFrame", ci.get("start_frame"))
    ef = ci.get("endFrame", ci.get("end_frame"))
    if sf is None or ef is None:
        return None, {"error": f"clip_infos[{index}] requires start_frame/startFrame and end_frame/endFrame"}
    rf = ci.get("recordFrame", ci.get("record_frame"))
    if rf is None:
        return None, {"error": f"clip_infos[{index}] requires record_frame/recordFrame"}
    rf, rf_err = _normalize_record_frame(ci, index, timeline_start_frame)
    if rf_err:
        return None, rf_err
    if (timeline is not None and _frame_int(timeline_start_frame) is None
            and str(ci.get("recordFrameMode", ci.get("record_frame_mode")) or "relative").strip().lower()
            not in ("absolute", "timeline_absolute")):
        return None, {
            "error": f"clip_infos[{index}]: the timeline start frame cannot be read, so a relative "
                     "record_frame has no position. Try again, or pass record_frame_mode='absolute'."
        }
    ti = ci.get("trackIndex", ci.get("track_index"))
    if ti is None:
        return None, {"error": f"clip_infos[{index}] requires track_index/trackIndex"}
    ti, ti_err = clip_info_tracks.coerce_track_index(ti, index)
    if ti_err:
        return None, {"error": ti_err, "code": "INVALID_TRACK_INDEX"}
    mt, mt_err = clip_info_tracks.coerce_media_type(ci.get("mediaType", ci.get("media_type")), index)
    if mt_err:
        return None, {"error": mt_err, "code": "INVALID_MEDIA_TYPE"}
    range_refusal = (None if subtitle_append_guard.is_subtitle_item(mp_item)
                     else clip_info_tracks.track_range_error(timeline, ti, mt, index))
    if range_refusal:
        return None, {"error": range_refusal["message"], "code": range_refusal["code"],
                      "track_counts": range_refusal["state"]["track_counts"]}
    out: Dict[str, Any] = {
        "mediaPoolItem": mp_item,
        "startFrame": sf,
        "endFrame": ef,
        "recordFrame": rf,
        "trackIndex": ti,
    }
    if mt is not None:
        out["mediaType"] = mt
    if subtitle_append_guard.subtitle_state(mp_item) is not False:
        message = subtitle_append_guard.refusal_message(
            out, _resolve_version_string(), index=index,
        )
        if message:
            return None, {
                "error": message,
                "code": "SUBTITLE_APPEND_CRASH",
                "retryable": False,
            }
    return out, None


_AUDIO_SYNC_MODE_SUFFIXES = {
    "waveform": "WAVEFORM",
    "timecode": "TIMECODE",
}

_AUDIO_SYNC_CHANNEL_SPECIAL = {
    "automatic": "CHANNEL_AUTOMATIC",
    "auto": "CHANNEL_AUTOMATIC",
    "mix": "CHANNEL_MIX",
}


def _build_audio_sync_settings(resolve_obj, sync_mode=None, channel_number=None,
                               retain_embedded_audio=None, retain_video_metadata=None):
    """Build the {audioSyncSettings} dict for MediaPool.AutoSyncAudio per docs lines 600-614.

    Returns (settings_dict, None) on success or (None, error_dict) on validation failure.
    """
    settings: Dict[Any, Any] = {}
    if sync_mode is not None:
        suffix = _AUDIO_SYNC_MODE_SUFFIXES.get(str(sync_mode).strip().lower())
        if not suffix:
            valid = sorted(_AUDIO_SYNC_MODE_SUFFIXES.keys())
            return None, {"error": f"Unknown sync_mode '{sync_mode}'. Valid: {valid}"}
        settings["AUDIO_SYNC_MODE"] = Constant(f"AUDIO_SYNC_{suffix}")
    if channel_number is not None:
        if isinstance(channel_number, str):
            special = _AUDIO_SYNC_CHANNEL_SPECIAL.get(channel_number.strip().lower())
            if not special:
                return None, {"error": f"Unknown channel_number '{channel_number}'. Use an int >= 1 or 'automatic'/'mix'."}
            settings["AUDIO_SYNC_CHANNEL_NUMBER"] = Constant(f"AUDIO_SYNC_{special}")
        elif isinstance(channel_number, int) and not isinstance(channel_number, bool) and (
                channel_number >= 1 or channel_number in (-1, -2)):
            settings["AUDIO_SYNC_CHANNEL_NUMBER"] = channel_number
        else:
            return None, {"error": f"channel_number must be int >= 1 or 'automatic'/'mix', got {channel_number!r}"}
    if retain_embedded_audio is not None:
        settings["AUDIO_SYNC_RETAIN_EMBEDDED_AUDIO"] = bool(retain_embedded_audio)
    if retain_video_metadata is not None:
        settings["AUDIO_SYNC_RETAIN_VIDEO_METADATA"] = bool(retain_video_metadata)
    return enum_settings(resolve_obj, settings)


def _build_create_clip_info_dict(root, ci, index, timeline_start_frame=None):
    """Build one MediaPool.CreateTimelineFromClips clipInfo map.

    See docs/reference/resolve_scripting_api.txt line 224: 4 keys — mediaPoolItem,
    startFrame, endFrame, recordFrame.
    """
    if not isinstance(ci, dict):
        return None, {"error": f"clip_infos[{index}] must be an object"}
    cid = ci.get("clip_id") or ci.get("media_pool_item_id")
    if not cid:
        return None, {"error": f"clip_infos[{index}] requires clip_id or media_pool_item_id"}
    mp_item = _find_clip_by_id(root, cid)
    if not mp_item:
        return None, {"error": f"clip_infos[{index}]: media pool clip not found: {cid}"}
    sf = ci.get("startFrame", ci.get("start_frame"))
    ef = ci.get("endFrame", ci.get("end_frame"))
    if sf is None or ef is None:
        return None, {"error": f"clip_infos[{index}] requires start_frame/startFrame and end_frame/endFrame"}
    rf = ci.get("recordFrame", ci.get("record_frame"))
    if rf is None:
        return None, {"error": f"clip_infos[{index}] requires record_frame/recordFrame"}
    rf, rf_err = _normalize_record_frame(ci, index, timeline_start_frame)
    if rf_err:
        return None, rf_err
    return {
        "mediaPoolItem": mp_item,
        "startFrame": sf,
        "endFrame": ef,
        "recordFrame": rf,
    }, None


def _find_clips_by_ids(folder, ids_set):
    found = []
    if not folder:
        return found
    for clip in (folder.GetClipList() or []):
        if clip.GetUniqueId() in ids_set:
            found.append(clip)
    for sub in (folder.GetSubFolderList() or []):
        found.extend(_find_clips_by_ids(sub, ids_set))
    return found

def _navigate_to_folder(mp, folder_path):
    root = mp.GetRootFolder()
    if not root:
        return None
    if not folder_path or folder_path in ("Master", "/", ""):
        return root
    parts = folder_path.strip("/").split("/")
    if parts[0] == "Master":
        parts = parts[1:]
    current = root
    for part in parts:
        found = False
        for sub in (current.GetSubFolderList() or []):
            if sub.GetName() == part:
                current = sub
                found = True
                break
        if not found:
            return None
    return current

def _get_timeline():
    resolve = get_resolve()
    if resolve is None:
        return None, None, {"error": "Not connected to DaVinci Resolve"}
    project = current_project_of(resolve)
    if not project:
        return None, None, {"error": "No project currently open"}
    tl = project.GetCurrentTimeline()
    if not tl:
        return project, None, {"error": "No current timeline"}
    return project, tl, None

def _get_timeline_item(track_type="video", track_index=1, item_index=0):
    _, tl, err = _get_timeline()
    if err:
        return None, err
    items = tl.GetItemListInTrack(track_type, track_index)
    # Reject negatives: `items[-1]` is the LAST clip, so a negative index would
    # act on a clip nobody named (EX5 fixed the compound `_get_item`, not this twin).
    if not items or item_index < 0 or item_index >= len(items):
        return None, {"error": f"No item at index {item_index} on {track_type} track {track_index}"}
    return items[item_index], None

def _has_method(obj, method_name):
    # `hasattr` is a constant True on Resolve objects — see src/utils/resolve_probe.
    return has_method(obj, method_name)

def _requires_method(obj, method_name, min_version):
    if _has_method(obj, method_name):
        return None
    return {"error": f"{method_name} requires DaVinci Resolve {min_version}+"}

def _ai_result(returned):
    """Normalize a Resolve 21 AI-method return into (ok, message).

    The AI methods do not agree on how they report a missing Extras pack, and
    one of the two shapes is a trap. Verified live on Studio 21.0.2.4 with only
    AI Motion Deblur installed:

      - `AnalyzeForSlate`  -> False
      - `AnalyzeForIntellisearch` -> "Required package 'AI Intellisearch -
        Faster' is not installed."
      - `GenerateSpeech`   -> "Required Package, 'AI Speech Generator' is not
        Installed."

    A non-empty string is truthy, so `bool(returned)` reports success for a call
    that definitively did not run, and treating the return as a MediaPoolItem
    raises AttributeError. This is the compound server's `_ai_result`, kept
    identical on purpose: the granular tools called the same AI methods with a
    bare `bool()` and inherited the whole trap.
    """
    if isinstance(returned, str):
        return False, returned.strip() or None
    return bool(returned), None

def _ai_result_payload(returned, method):
    """`{"success": ...}` plus the Resolve-supplied reason when there is one."""
    ok, message = _ai_result(returned)
    payload = {"success": ok}
    if message:
        payload["error"] = message
    return _unread(payload, method)


# ── Writes ───────────────────────────────────────────────────────────────────

def _with_error(result, what):
    """Say in words that Resolve accepted a write and did not do it."""
    if result.get("verified") is False and "error" not in result:
        result["error"] = f"Resolve answered {what} with success, but reading it back shows no change"
        result["code"] = "WRITE_NOT_APPLIED"
    return result

def _write(obj, method, *args, **details):
    """One Resolve write and its readback, plus the tool's own keys. See utils/verified_write."""
    return {**_with_error(verified_write(obj, method, *args), method), **details}

def _unread(answer, method):
    """Add to a success that its result could not be checked, and why (the READBACKS reason)."""
    if answer.get("success"):
        answer.update(verified=None, unverified=READBACKS[method])
    return answer

def _sentence(results, done, failed):
    """The answer of a tool that replies in words, for one write result or several."""
    results = [results] if isinstance(results, dict) else list(results)
    if not all(result["success"] for result in results):
        unchanged = any(result.get("verified") is False for result in results)
        return (f"Error: {failed.rstrip('.')}. Resolve accepted the call, but reading it back shows no change"
                if unchanged else failed)
    reasons = list(dict.fromkeys(result["unverified"] for result in results if result.get("unverified")))
    return f"{done}. It could not be checked: {' '.join(reasons)}" if reasons else done


# ── Confirmation gate ────────────────────────────────────────────────────────
#
# The granular server is a separate process from the compound one, so it holds its
# own token table; a token minted here is not honoured there and vice versa. What
# is shared is the implementation and the on/off policy, from
# src/utils/confirm_tokens.py — the granular tools return plain dicts rather than
# the compound envelope, so the error builder is the plain one.

_MEDIA_ANALYSIS_PREFS_ENV = "DAVINCI_RESOLVE_MCP_MEDIA_ANALYSIS_PREFS"


def _media_analysis_preferences():
    """Read the same preferences file the compound server and setup write."""
    import json

    override = os.environ.get(_MEDIA_ANALYSIS_PREFS_ENV)
    if override:
        path = os.path.realpath(os.path.abspath(os.path.expanduser(override)))
    else:
        path = os.path.join(PROJECT_DIR, "logs", "media-analysis-preferences.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


def _confirm_token_required() -> bool:
    """Honor the setup default destructive.require_confirm_token (default True)."""
    try:
        prefs = _media_analysis_preferences()
    except Exception:
        prefs = {}
    return gate_required_from(prefs)


CONFIRM_TOKENS = ConfirmTokenStore(
    err=plain_confirm_error,
    # Resolved per call so the preference can be changed without a server restart,
    # and so tests can patch the module-level function.
    required=lambda: _confirm_token_required(),
)


__all__ = [name for name in globals() if not name.startswith("__")]
