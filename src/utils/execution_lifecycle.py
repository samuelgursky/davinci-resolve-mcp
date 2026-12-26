"""Universal MCP Tool Execution Lifecycle and Hook Pipeline.

Provides a pluggable, server-wide lifecycle middleware for all compound MCP tools.
Every tool invocation (synchronous or asynchronous) passes through three distinct
lifecycle phases:

  1. Pre-flight (run_before):
     - Risk classification and blast radius calculation (low -> critical)
     - Resolve state inspection (pre-flight timeline duration, track count, project)
     - Safe dry-run simulation interception for non-native dry-run actions
  2. Execution / Error tracking (run_on_error):
     - Catches exceptions, records duration, informs error observers
  3. Post-flight (run_after):
     - Readback verification and contradiction evaluation
     - State drift detection (unintended timeline duration/structure shifts)
     - Correlated execution trace aggregation
"""

from __future__ import annotations

import enum
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from src.utils import operation_log, operation_result
from src.utils.bool_params import coerce_bool

logger = logging.getLogger("resolve-mcp.execution-lifecycle")


#: Actions whose plan-only flag is `preview`, defaulting to True: the call
#: mutates only when `preview` is explicitly false. Shared with
#: destructive_hook, which uses it to skip archiving a preview call.
PREVIEW_DEFAULT_TRUE_ACTIONS: frozenset = frozenset({
    ("timeline", "film_stems_return"),
})

#: Actions that only plan or read unless this flag is explicitly true.
#: `propose_grade` validates a grade recommendation and returns it as a plan;
#: with `execute=true` it applies it through the bulk-match, CDL or DRX path.
#: The probes read, and with their flag write to the open project.
WRITE_FLAG_DEFAULT_FALSE_ACTIONS: Dict[Tuple[str, str], str] = {
    ("timeline_item_color", "propose_grade"): "execute",
    ("timeline", "subtitle_generation_probe"): "allow_generate",
    ("project_manager", "probe_project_settings"): "try_write",
    ("project_manager", "project_boundary_report"): "try_write",  # passes its params to the probe
}

#: Actions that stop at the server's confirm-token gate, as far as the name
#: alone decides it; `asks_for_confirmation` adds the ones that depend on the
#: params. The server's own gate table plus the plugin installs, which are not
#: in it; tests/test_status_follows_readback.py holds the two together.
CONFIRM_GATED_ACTIONS: frozenset = frozenset({
    ("timeline", "delete_track"),
    ("timeline", "apply_cuts"),
    ("timeline", "ripple_insert"),
    ("timeline", "replace_source_range"),
    ("media_pool", "delete_clips"),
    ("media_pool", "delete_folders"),
    ("media_pool", "delete_timelines"),
    ("media_pool", "rebuild_multicam"),
    ("edit_engine", "execute_selects"),
    ("edit_engine", "execute_tighten"),
    ("edit_engine", "execute_silence_ripple"),
    ("edit_engine", "execute_swap"),
    ("graph", "apply_grade_from_drx"),
    ("graph", "reset_all_grades"),
    ("timeline_item_color", "apply_trace_plan"),
    ("folder", "remove_motion_blur"),
    ("media_pool_item", "remove_motion_blur"),
    ("project_settings", "generate_speech"),
    ("timeline_versioning", "prune"),
    ("media_pool", "relink"),
    ("media_pool", "unlink"),
    ("media_pool", "safe_relink"),
    ("media_pool", "safe_unlink"),
    ("media_pool", "link_full_resolution_checked"),
    ("media_pool_item", "replace_clip"),
    ("media_pool_item", "replace_clip_preserve_sub_clip"),
    ("media_pool_item", "link_full_resolution_media"),
    ("media_pool_item_markers", "replace_clip_preserve_sub_clip"),
    ("media_pool_item_markers", "link_full_resolution_media"),
    ("timeline_item_color", "bulk_match_to_hero"),
    ("timeline_item_color", "safe_copy_grade"),
    ("timeline_item_color", "safe_apply_drx"),
    ("timeline_item_color", "propose_grade"),
    ("timeline_item_color", "copy_grades"),
    ("timeline_item", "update_sidecar"),
    ("fuse_plugin", "install"),
    ("dctl", "install"),
    ("script_plugin", "install"),
    ("script_plugin", "safe_install_extension"),
})


def _uploads(params: Dict[str, Any]) -> bool:
    """A quick export that sends the render to an internet service."""
    export = params.get("params")
    return isinstance(export, dict) and coerce_bool(export.get("EnableUpload"))


#: Actions that never call Resolve. They take no turn at the Resolve gate, and the
#: hooks that read Resolve's state before and after a call leave them alone, so
#: they answer at once whatever Resolve is doing. This is the only list: the
#: dispatch and the hooks both read it. Every entry is run against a counting
#: stand-in by tests/test_connection_free_actions.py.
CONNECTION_FREE_ACTIONS: frozenset = frozenset({
    *(("knowledge", action) for action in ("topics", "get", "search", "capabilities", "schema")),
    *(("setup", action) for action in ("schema", "capabilities", "options", "get_defaults", "get", "status")),
    *(("resolve_control", action) for action in (
        # The control panel is a separate process that takes the gate itself; a
        # launch that held it while waiting for the panel to answer could stall
        # the panel's own Resolve reads.
        "open_control_panel", "close_control_panel", "control_panel_status",
        "connected_clients", "observe", "ui_state",
        # Resolve answers nothing while a dialog is open, so this must not wait for it.
        "close_dialog",
        "job_status", "list_jobs",
        "search_api", "describe_api", "api_surface", "api_truth", "check_version_support",
        "verification_stats", "report_issue",
        "get_execution_trace", "get_execution", "list_recent_executions", "begin_execution",
        "end_execution", "export_execution_report", "clear_executions", "list_lifecycle_hooks",
        "mcp_update_status", "set_mcp_update_policy", "ignore_mcp_update", "snooze_mcp_update",
        "clear_mcp_update_preferences",
    )),
    *(("media_analysis", action) for action in (
        "capabilities", "install_guidance", "grade_loop_capabilities", "mix_plan_capabilities",
    )),
    *(("fuse_plugin", action) for action in ("path", "list", "list_templates", "read", "validate", "template")),
    *(("dctl", action) for action in ("path", "list", "list_templates", "read", "validate", "template")),
    *(("script_plugin", action) for action in (
        "path", "categories", "list", "list_templates", "read", "validate", "template",
    )),
    *(("lut", action) for action in ("path", "list", "read", "capabilities")),
    *(("timeline", action) for action in ("action_help", "list_locks", "offline_fallback_capabilities")),
    ("timeline_item_color", "action_help"),
    ("graph", "action_help"),
})


def is_connection_free(tool_name: str, action: Any) -> bool:
    """True when this call needs no Resolve: no gate, no state reads around it."""
    return isinstance(action, str) and (tool_name, action) in CONNECTION_FREE_ACTIONS


def is_preview_only(tool_name: str, action: str, params: Optional[Dict[str, Any]]) -> bool:
    """True iff this action writes only when a flag says so (`preview=false`,
    or one of WRITE_FLAG_DEFAULT_FALSE_ACTIONS) and the flag does not."""
    flag = WRITE_FLAG_DEFAULT_FALSE_ACTIONS.get((tool_name, action))
    if flag is not None:
        value = params.get(flag) if isinstance(params, dict) else None
        return not coerce_bool(value, False)
    if (tool_name, action) not in PREVIEW_DEFAULT_TRUE_ACTIONS:
        return False
    value = params.get("preview") if isinstance(params, dict) else None
    return coerce_bool(value, True)


class RiskLevel(str, enum.Enum):
    """Categorized risk level for tool operations."""
    LOW = "low"            # Read-only queries, info probes, and known-reversible edits
    MEDIUM = "medium"      # Reversible edits, markers, non-destructive properties
    HIGH = "high"          # Deletions, ripples, timeline restructuring, batch edits
    CRITICAL = "critical"  # Project deletion, database resets, permanent loss


class BlastRadius(str, enum.Enum):
    """Scope of impact when an operation executes."""
    ITEM = "item"          # Single clip, single marker, node
    TRACK = "track"        # Single track or stem
    TIMELINE = "timeline"  # Entire active timeline
    PROJECT = "project"    # Entire Resolve project or Media Pool
    SYSTEM = "system"      # System preferences, filesystem, host process


@dataclass
class RiskAssessment:
    """Calculated risk evaluation for a tool action."""
    level: RiskLevel = RiskLevel.LOW
    destructive: bool = False
    blast_radius: BlastRadius = BlastRadius.ITEM
    confirmation_required: bool = False
    #: None = not determined. The classifier reads action names; it does not
    #: know whether timeline_versioning would archive a predecessor, and False
    #: would assert "no rollback" as a finding it never made.
    snapshot_available: Optional[bool] = None
    #: False when no rule matched, i.e. the fields below are name-based
    #: defaults rather than an assessment of this specific operation.
    recognised: bool = True
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level.value,
            "destructive": self.destructive,
            "blast_radius": self.blast_radius.value,
            "confirmation_required": self.confirmation_required,
            "snapshot_available": self.snapshot_available,
            "recognised": self.recognised,
            "reasons": list(self.reasons),
        }


@dataclass
class ToolCallContext:
    """Contextual metadata describing an in-flight tool invocation."""
    tool_name: str
    action: str
    params: Dict[str, Any] = field(default_factory=dict)
    execution_id: Optional[str] = None
    risk: RiskAssessment = field(default_factory=RiskAssessment)
    pre_state: Optional[Dict[str, Any]] = None
    post_state: Optional[Dict[str, Any]] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class HookDecision:
    """Decision returned by a pre-flight hook."""
    proceed: bool = True
    short_circuit_result: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None


class LifecycleHook:
    """Base class for all MCP tool lifecycle hooks."""
    name: str = "base_hook"
    enabled: bool = True

    def before_tool_call(self, ctx: ToolCallContext) -> Optional[HookDecision]:
        """Runs before tool invocation. Can short-circuit or modify context."""
        return None

    def after_tool_call(
        self, ctx: ToolCallContext, result: Any, duration_ms: int
    ) -> Optional[Dict[str, Any]]:
        """Runs after successful tool execution. Can enrich result or emit telemetry."""
        return None

    def on_error(
        self, ctx: ToolCallContext, exc: Exception, duration_ms: int
    ) -> None:
        """Runs when tool execution raises an unhandled exception."""
        pass


# ─── Built-in Hook Implementations ──────────────────────────────────────────


class RiskClassificationHook(LifecycleHook):
    """Evaluates tool + action + params to classify danger level and blast radius."""
    name = "risk_classification"

    _CRITICAL_ACTIONS: Set[Tuple[str, str]] = {
        # Raw project delete. This rule used to name `delete_project`, which
        # no tool dispatches, so it matched nothing and deleting a project
        # passed every gate.
        ("project_manager", "delete"),
        ("media_pool", "delete_timelines"),
        ("media_pool", "delete_clips"),
    }

    _HIGH_RISK_ACTIONS: Set[Tuple[str, str]] = {
        # Plugin-folder installs: code that Resolve or Fusion later loads and
        # runs (a Fuse at the next start, a page script when clicked). Safe mode
        # blocks them and each one needs a confirm token.
        ("dctl", "install"),
        ("fuse_plugin", "install"),
        ("script_plugin", "install"),
        ("script_plugin", "safe_install_extension"),
        # Plugin-folder deletes. A bare `remove` misses the `remove_` prefix
        # rule below, so these were unrecognised and every gate read them as
        # reads. `safe_remove_extension` unlinks directly rather than through
        # the per-tool `remove`, so it needs its own entry.
        ("dctl", "remove"),
        ("fuse_plugin", "remove"),
        ("script_plugin", "remove"),
        ("script_plugin", "safe_remove_extension"),
        # LUT deletes. Confined to the MCP/ subfolder, but permanent, and the
        # file may be applied on a node in some open project.
        ("lut", "remove"),
        # Guarded delete: disposable `_mcp_` projects only, and the open one
        # only with close_current=True — but still permanent.
        ("project_manager", "safe_project_delete"),
        ("timeline", "delete_clips"),
        ("edit_engine", "execute_selects"),
        ("media_pool", "delete_folders"),
        ("timeline", "delete_track"),
        ("timeline", "lift_range"),
        ("timeline", "overwrite_range"),
        ("timeline", "apply_cuts"),
        ("graph", "reset_all_grades"),
        # Plan execution: each rebuilds the timeline from the plan's lifts and
        # keep_ranges. Same shape as execute_selects and ripple_trim above.
        ("edit_engine", "execute_tighten"),
        ("edit_engine", "execute_swap"),
        ("edit_engine", "execute_silence_ripple"),
        # Restructuring. move_clips passes delete_sources=True, so the originals
        # are removed; ripple_insert shifts everything downstream of the insert;
        # compound/fusion clips replace the selected items with a container and
        # rewire what the timeline points at.
        ("timeline", "move_clips"),
        ("timeline", "ripple_insert"),
        # A slip deletes the original item and re-appends it with a new source
        # range; grade and sizing are carried, retime and Inspector keyframes
        # are not. Same rebuild shape as move_clips.
        ("timeline", "replace_source_range"),
        ("timeline", "create_compound_clip"),
        ("timeline", "create_fusion_clip"),
        # ImportIntoTimeline lays an external edit over the timeline;
        # ConvertTimelineToStereo rewrites the audio track layout and has no
        # inverse; DetectSceneCuts cuts every clip it decides to cut.
        ("timeline", "import_into_timeline"),
        ("timeline", "convert_to_stereo"),
        ("timeline_ai", "detect_scene_cuts"),
        # Grades that are replaced wholesale. apply_grade_from_drx documents
        # itself as replacing the entire node graph with no append mode;
        # CopyGrades overwrites each target's grade.
        ("graph", "apply_grade_from_drx"),
        ("timeline_item_color", "copy_grades"),
        # apply_trace_plan runs ApplyGradeFromDRX over every clip a color_trace
        # plan resolved — one confirm_token, N replaced graphs.
        ("timeline_item_color", "apply_trace_plan"),
        # Takes. delete removes one; finalize collapses the item to the selected
        # take and discards the rest.
        ("timeline_item_takes", "delete"),
        ("timeline_item_takes", "finalize"),
        # The only action here that writes OUTSIDE the project: UpdateSidecar
        # rewrites the .braw sidecar or R3D .RMD file next to the camera
        # original. No Resolve undo reaches it, and it changes how that media
        # is interpreted by every other application that reads it.
        ("timeline_item", "update_sidecar"),
        # Version-chain retention: exports each old archive copy to a .drt and
        # deletes it from the Archive bin. Rollback can re-import the .drt, but
        # the bin copy every recovery path looks for first is gone, and a
        # failed export is the only copy. Confirm-token gated.
        ("timeline_versioning", "prune"),
        # DeleteFolder removes the Project Manager folder and every project in it.
        ("project_manager_folders", "delete"),
        # Media identity: which file a pool clip points at. Every timeline use
        # of the clip changes with it, and Resolve keeps no record of the old
        # path. Each is confirm-token gated and logs the old and new path to
        # media_pool_changes. The safe_/_checked variants add a dry-run preview,
        # not a different effect, so they rate the same.
        ("media_pool", "relink"),
        ("media_pool", "unlink"),
        ("media_pool", "safe_relink"),
        ("media_pool", "safe_unlink"),
        ("media_pool", "link_full_resolution_checked"),
        ("media_pool_item", "replace_clip"),
        ("media_pool_item", "replace_clip_preserve_sub_clip"),
        ("media_pool_item", "link_full_resolution_media"),
        ("media_pool_item_markers", "replace_clip_preserve_sub_clip"),
        ("media_pool_item_markers", "link_full_resolution_media"),
        # Grade writers that replace grades wholesale, like copy_grades and
        # apply_grade_from_drx above. The safe_ variants and bulk_match_to_hero
        # keep their own dry run and confirm token; apply_look_to_items copies a
        # grade (or sets a CDL) across every item it names. propose_grade only
        # plans unless execute=true (WRITE_FLAG_DEFAULT_FALSE_ACTIONS), and then
        # routes through the DRX path.
        ("timeline", "apply_look_to_items"),
        ("timeline_item_color", "bulk_match_to_hero"),
        ("timeline_item_color", "safe_apply_drx"),
        ("timeline_item_color", "safe_copy_grade"),
        ("timeline_item_color", "propose_grade"),
        # Deletes every marker/annotation in the scope it is given.
        ("timeline_markers", "clear_annotations_by_scope"),
        # CloseProject closes WITHOUT saving: unsaved work in the open project
        # is lost. Quit ends Resolve the same way.
        ("project_manager", "close"),
        ("resolve_control", "quit"),
    }

    #: Mutating, but bounded and trivially reversible — a marker, a clip colour,
    #: a toggle, or a newly created empty container. Nothing that already exists
    #: is altered or removed, and the inverse is a single action.
    #:
    #: Without this table the name heuristic files them under MEDIUM and flags
    #: them unrecognised, i.e. it warns that the risk is unestablished for the
    #: actions whose risk is the best established of any we dispatch.
    _LOW_RISK_ACTIONS: Set[Tuple[str, str]] = {
        # media_analysis: analysis runs, commits, indexes and job control that write local
        # analysis data only; add_sync_event_markers adds clip markers (markers are LOW).
        ("media_analysis", "measure_loudness"),
        ("media_analysis", "mix_plan"),
        ("media_analysis", "grade_loop"),
        ("media_analysis", "build_index"),
        ("media_analysis", "rebuild_index"),
        ("media_analysis", "build_embeddings"),
        ("media_analysis", "backfill_words"),
        ("media_analysis", "db_ingest"),
        ("media_analysis", "strata_run"),
        ("media_analysis", "deepen"),
        ("media_analysis", "vision_pending_sweep"),
        ("media_analysis", "commit_shot_vision"),
        ("media_analysis", "commit_entities"),
        ("media_analysis", "commit_shot_relationships"),
        ("media_analysis", "commit_story_beats"),
        ("media_analysis", "commit_bin_summary"),
        ("media_analysis", "set_panel_state"),
        ("media_analysis", "start_batch_job"),
        ("media_analysis", "run_batch_job_slice"),
        ("media_analysis", "cancel_batch_job"),
        ("media_analysis", "resume_batch_job"),
        ("media_analysis", "resolve_output_root"),
        ("media_analysis", "detect_entities"),
        ("media_analysis", "detect_shot_relationships"),
        ("media_analysis", "add_sync_event_markers"),
        # Attaching a modifier to one Fusion input: one undo step, and
        # disconnect(tool, input) removes it. (#250)
        ("fusion_comp", "add_modifier"),
        ("dctl", "encrypt_native"),  # Creates a new file; never replaces existing content.
        ("timeline_markers", "add"),
        ("timeline_markers", "update_custom_data"),
        ("timeline_item_markers", "add"),
        ("timeline_item_markers", "add_flag"),
        ("timeline_item_markers", "clear_flags"),
        ("timeline_item_markers", "set_clip_color"),
        ("timeline_item_markers", "clear_clip_color"),
        ("timeline_item_markers", "update_custom_data"),
        # Marks and flags: metadata on a clip, no frames touched.
        ("timeline", "set_mark_in_out"),
        ("timeline", "clear_mark_in_out"),
        ("media_pool", "set_clip_marks"),
        ("media_pool", "clear_clip_marks"),
        # Track-level toggles and labels. SetTrackEnable/SetTrackLock/SetTrackName
        # change no content; add_track creates an empty container.
        ("timeline", "add_track"),
        ("timeline", "set_track_enable"),
        ("timeline", "set_track_lock"),
        ("timeline", "set_track_name"),
        ("timeline", "set_clips_linked"),
        ("timeline", "set_title_text"),
        # DuplicateTimeline writes a new timeline; the original is untouched.
        ("timeline", "duplicate"),
        # CreateEmptyTimeline / CreateStereoClip only add. `create_timeline`'s
        # if_exists policy is version/reuse/fail — it has no overwrite path, so
        # it cannot replace an existing timeline.
        ("media_pool", "create_timeline"),
        ("media_pool", "create_timeline_from_clips"),
        ("media_pool", "create_stereo_clip"),
        # Adds one bounded item; the source and existing pool contents remain intact.
        ("media_pool", "import_bounded_media"),
        # Per-item display properties: set them back and the item is as it was.
        ("timeline_item", "set_clip_enabled"),
        ("timeline_item", "set_name"),
        ("timeline_item", "set_crop"),
        ("timeline_item", "set_transform"),
        # Nudges one property for a frame comparison and sets it back in a
        # finally; the result says whether the restore read back.
        ("timeline_item", "probe_keyframe_override"),
        ("timeline_item", "set_composite"),
        ("timeline_item", "set_audio"),
        # Cache toggles and node *labels* — not grades.
        ("timeline_item_color", "set_color_cache"),
        ("timeline_item_color", "set_fusion_cache"),
        ("timeline_item_color", "reset_all_node_colors"),
        ("timeline_item_color", "rename_version"),
        ("timeline_item_fusion", "add_comp"),
        ("timeline_item_fusion", "rename_comp"),
        ("timeline_item_takes", "add"),
        ("timeline_item_takes", "select"),
        ("graph", "set_node_enabled"),
        # Version chain: both only ADD a timeline. archive_current duplicates the
        # current timeline into the Archive bin; rollback duplicates an archived
        # version back out under a new name (archiving the current state first)
        # and leaves every existing timeline as it was.
        ("timeline_versioning", "archive_current"),
        ("timeline_versioning", "rollback"),
        # Names and empty containers: a renamed color group, a new or renamed
        # gallery album, a new Project Manager folder. One inverse each.
        ("color_group", "set_name"),
        ("gallery", "create_still_album"),
        ("gallery", "create_power_grade_album"),
        ("gallery", "set_album_name"),
        ("gallery", "set_current_album"),
        ("project_manager_folders", "create"),
        # Adds to the pool from Media Storage; nothing existing is altered.
        ("media_storage", "import_to_pool"),
        ("media_storage", "add_clip_mattes"),
        ("media_storage", "add_timeline_mattes"),
        # UI layout presets: Resolve's window layout, not project content.
        ("layout_presets", "save"),
        ("layout_presets", "load"),
        ("layout_presets", "import_preset"),
        # Cloud projects created or restored as NEW projects; nothing replaced.
        ("project_manager_cloud", "create"),
        ("project_manager_cloud", "import_project"),
        ("project_manager_cloud", "restore"),
        # Fusion graph additions and layout: a new tool, mask, keyframe or
        # connection, a copied tool, node positions. One inverse each (delete,
        # disconnect, undo).
        ("fusion_comp", "add_tool"),
        ("fusion_comp", "safe_add_tool"),
        ("fusion_comp", "add_fusion_mask"),
        ("fusion_comp", "add_keyframe"),
        ("fusion_comp", "connect"),
        ("fusion_comp", "safe_connect_tools"),
        ("fusion_comp", "disconnect"),
        ("fusion_comp", "copy_tool"),
        ("fusion_comp", "set_position"),
        ("fusion_comp", "auto_arrange"),
        # Keyframes added, interpolation changed, caches toggled.
        ("timeline_item", "add_keyframe"),
        ("timeline_item", "set_keyframe_interpolation"),
        ("timeline_item_fusion", "set_cache"),
        ("graph", "set_node_cache"),
        # Writes a LUT file from the item's grade; the grade is untouched.
        ("timeline_item_color", "safe_export_lut"),
        # New timelines (renames, imports, a variant built from ranges); the
        # existing ones are untouched.
        ("timeline", "set_name"),
        ("timeline", "create_variant_from_ranges"),
        ("timeline", "import_from_drp"),
        ("timeline", "import_timeline_checked"),
        # Adds to the pool: media, folders, image sequences, timelines, bins.
        ("media_pool", "add_subfolder"),
        ("media_pool", "create_smart_bin"),
        ("media_pool", "import_media"),
        ("media_pool", "import_folder"),
        ("media_pool", "import_timeline"),
        ("media_pool", "safe_import_media"),
        ("media_pool", "safe_import_folder"),
        ("media_pool", "safe_import_sequence"),
        # Clip labels, colours, marks, markers and flags: one inverse each.
        ("media_pool_item", "set_name"),
        ("media_pool_item", "set_clip_color"),
        ("media_pool_item", "clear_clip_color"),
        ("media_pool_item", "set_mark_in_out"),
        ("media_pool_item", "clear_mark_in_out"),
        ("media_pool_item_markers", "set_name"),
        ("media_pool_item_markers", "add"),
        ("media_pool_item_markers", "add_flag"),
        ("media_pool_item_markers", "clear_flags"),
        ("media_pool_item_markers", "update_custom_data"),
        ("gallery_stills", "import_stills"),
        ("gallery_stills", "set_label"),
        # New or imported projects, presets and jobs; nothing replaced, nothing
        # opened. Export writes a .drp and changes no project.
        ("project_manager", "import_project"),
        ("project_manager", "safe_project_import"),
        ("project_manager", "restore"),
        ("project_manager", "safe_project_restore"),
        ("project_manager", "safe_project_export"),
        ("project_manager", "save"),
        ("project_settings", "set_name"),
        ("project_settings", "add_color_group"),
        ("render", "add_job"),
        ("render", "save_preset"),
        ("render_presets", "import_render"),
        ("render_presets", "import_burnin"),
        ("resolve_control", "import_user_preferences_preset"),
        ("resolve_control", "save_user_preferences_preset"),
        # Additive analysis written onto clips (transcripts, classification,
        # IntelliSearch and slate data), frames written to files, a growing-file
        # watch, stills grabbed into the gallery, annotations copied, an
        # interchange file or a spliced .setting written, a render stopped,
        # an update reminder silenced.
        ("folder", "transcribe_audio"),
        ("folder", "perform_audio_classification"),
        ("folder", "analyze_for_intellisearch"),
        ("folder", "analyze_for_slate"),
        ("media_pool_item", "transcribe_audio"),
        ("media_pool_item", "perform_audio_classification"),
        ("media_pool_item", "analyze_for_intellisearch"),
        ("media_pool_item", "analyze_for_slate"),
        ("media_pool_item", "extract_frames"),
        ("media_pool_item", "monitor_growing_file"),
        ("media_pool_item_markers", "monitor_growing_file"),
        ("gallery_stills", "grab_and_export"),
        ("timeline_ai", "grab_still"),
        ("timeline_ai", "grab_all_stills"),
        ("media_pool", "copy_clip_annotations"),
        ("timeline_markers", "copy_annotations"),
        ("timeline", "author_offline"),
        # Exports the timeline, imports it as a new one and deletes that copy.
        ("timeline", "probe_interchange_roundtrip"),
        ("fusion_comp", "group_settings_splice_inputs"),
        ("render", "stop"),
        ("resolve_control", "ignore_mcp_update"),
        ("resolve_control", "snooze_mcp_update"),
    }

    #: A real assessment landing between LOW and HIGH: existing content or
    #: settings are altered, recovery is possible but is not one trivial
    #: inverse. This table exists so that MEDIUM can mean something — before it,
    #: MEDIUM was overwhelmingly the `else` fallthrough, which made an assessed
    #: MEDIUM and an unrated action indistinguishable by level alone.
    _MEDIUM_RISK_ACTIONS: Set[Tuple[str, str]] = {
        # Writes only with its flag (WRITE_FLAG_DEFAULT_FALSE_ACTIONS): a new
        # subtitle track; every probed project setting written and put back.
        ("timeline", "subtitle_generation_probe"),
        ("project_manager", "probe_project_settings"),
        ("project_manager", "project_boundary_report"),
        # media_analysis: settings, human field edits, and actions that can write clip
        # metadata into Resolve. cleanup_artifacts is HIGH when frames_only=false (below).
        ("media_analysis", "update_shot_field"),
        ("media_analysis", "update_clip_field"),
        ("media_analysis", "revert_field"),
        ("media_analysis", "set_ai_governance"),
        ("media_analysis", "set_caps_preset"),
        ("media_analysis", "publish_clip_metadata"),
        ("media_analysis", "commit_vision"),
        ("media_analysis", "plan"),
        ("media_analysis", "analyze_file"),
        ("media_analysis", "analyze_clip"),
        ("media_analysis", "analyze_bin"),
        ("media_analysis", "analyze_project"),
        ("media_analysis", "analyze_sequence"),
        ("media_analysis", "analyze_timeline"),
        ("media_analysis", "cleanup_artifacts"),
        # LUT installs write into the folder Resolve loads LUTs from, like the
        # plugin installs above. `install` can replace with overwrite=true;
        # `attenuate` refuses an existing destination but writes the same tree.
        ("lut", "install"),
        ("lut", "attenuate"),
        # Project archive. Writes only a new path (an existing file or folder
        # at the target was never touched in any measured case), but the two
        # media flags crash Resolve 21.1.0.14 and lose unsaved work; the
        # wrappers refuse those unless acknowledge_trap. See archive_guard.py.
        ("project_manager", "archive"),
        ("project_manager", "safe_project_archive"),
        # Declarative project reconcile: creates the project, bins, timelines
        # and markers the spec names, and changes project/timeline settings to
        # match. Additive and idempotent (it never deletes), but it does alter
        # existing settings. Spec hooks never run from an MCP call
        # (GHSA-x2fm-g3cm-6x5w); a request for them is refused up front.
        ("project_manager", "apply_spec"),
        # Script execution priority. App-wide, no getter on any build, and
        # before 21.1 it cannot be lowered again within the session; on 21.1
        # SetHighPriority(False) restores normal (reported, issue #207).
        # MEDIUM: a real write to state nothing can read back, but no content
        # is touched, so safe mode should not block it.
        ("resolve_control", "set_high_priority"),
        # Takes back one step of Resolve's undo list, only the caller's own (checked by the
        # Edit > History steps before and after). Redo puts it back; content changes.
        ("resolve_control", "undo_last_edit"),
        # Cancels a dialog: what was typed in it is lost, the project is not touched.
        ("resolve_control", "close_dialog"),
        # 21.0 AI deblur renders NEW media and never touches the source (it is
        # confirm-token gated for that reason). The `remove_` prefix rule rated
        # it HIGH on its name alone, which would make safe mode block a create.
        ("folder", "remove_motion_blur"),
        ("media_pool_item", "remove_motion_blur"),
        # Additive edits that place content into an existing timeline. Nothing
        # is deleted (`overwrite_range`, which does delete, is HIGH), but the
        # timeline is no longer what it was.
        ("timeline", "copy_clips"),
        ("timeline", "duplicate_clips"),
        ("timeline", "copy_range"),
        ("timeline", "duplicate_range"),
        ("timeline", "insert_generator"),
        ("timeline", "insert_title"),
        ("timeline", "insert_fusion_generator"),
        ("timeline", "insert_fusion_title"),
        ("timeline", "insert_fusion_composition"),
        ("timeline", "insert_ofx_generator"),
        ("media_pool", "append_to_timeline"),
        # Applied (preview=false): imports the stems into the pool and appends
        # each onto a NEW audio track. Existing tracks are refused rather than
        # touched, but the pool and the track list change and a partial failure
        # is left in place for review. The preview call is classified read-only
        # before this table is consulted (PREVIEW_DEFAULT_TRUE_ACTIONS).
        ("timeline", "film_stems_return"),
        # Timeline-wide settings. No content lost, but a wrong start timecode
        # silently invalidates every conform and reference built against it.
        ("timeline", "set_setting"),
        ("timeline", "set_start_timecode"),
        ("timeline", "set_voice_isolation_state"),
        ("timeline_item", "set_voice_isolation_state"),
        # `set_property` takes an arbitrary key/value, so its blast radius is
        # whatever the caller passed; `set_retime` changes duration and sync.
        ("timeline_item", "set_property"),
        ("timeline_item", "set_retime"),
        # Native 21.1 setters (#208): `set_speed` changes duration and, with
        # RippleTimeline true, moves every clip after it; `set_fades` rewrites
        # how the clip's edges render. Existing content altered, not deleted.
        ("media_pool", "create_multicam_clip"),
        ("media_pool", "create_multicam_clips"),
        ("media_pool", "rebuild_multicam"),
        ("timeline", "auto_align_clips"),
        ("timeline_item", "flatten_multicam"),
        ("timeline", "set_output_blanking"),
        ("timeline_item", "set_output_blanking"),
        ("timeline_item", "set_use_timeline_for_output_blanking"),

        ("timeline", "normalize_audio_level"),
        ("timeline_item", "add_transition"),
        ("timeline_item", "set_speed"),
        ("timeline_item", "set_fades"),
        # Pool reorganisation: clips and bins move, nothing is destroyed, but
        # paths other work depends on change underneath it.
        ("media_pool", "move_clips"),
        ("media_pool", "move_folders"),
        ("media_pool", "auto_sync_audio"),
        ("media_pool", "setup_multicam_timeline"),
        # A slip or tail trim through an edited copy: the original timeline is kept, a new one
        # is imported and made current.
        ("timeline", "edit_as_copy"),
        # New timelines with the offline clips cut in again; the originals are kept.
        ("timeline", "rebuild_offline"),
        # Analysis passes that write their results back onto the timeline.
        ("timeline_ai", "create_subtitles"),
        ("timeline_ai", "set_subtitle_preset"),
        ("timeline_ai", "write_captions_live"),
        ("timeline_ai", "analyze_dolby_vision"),
        # Grade state that is replaced rather than removed. AddVersion also
        # switches the active version, so a later graph write lands on the new
        # one — the reason a "pre-change" backup version can end up holding the
        # post-change grade.
        ("timeline_item_color", "add_version"),
        ("timeline_item_color", "load_version"),
        ("timeline_item_color", "set_cdl"),
        ("timeline_item_color", "assign_color_group"),
        ("timeline_item_color", "stabilize"),
        ("timeline_item_color", "smart_reframe"),
        ("timeline_item_color", "create_magic_mask"),
        ("timeline_item_color", "regenerate_magic_mask"),
        # Importing or switching the active comp changes what renders.
        ("timeline_item_fusion", "import_comp"),
        ("timeline_item_fusion", "load_comp"),
        # Overwrites a saved layout preset, or deletes one. Window layout only,
        # but neither has an inverse.
        ("layout_presets", "update"),
        ("layout_presets", "delete"),
        # Switching the open project or database closes the current project.
        # An unsaved Untitled Project is lost on the switch.
        ("project_manager_cloud", "load"),
        ("project_manager_database", "set_current"),
        # MCP server preferences, the safe-mode and confirm-token switches among
        # them. Every change is recorded and can be set back, but a changed
        # gate changes what every later call is allowed to do.
        ("setup", "set"),
        ("setup", "set_defaults"),
        ("setup", "configure"),
        ("setup", "clear"),
        ("setup", "clear_defaults"),
        ("setup", "reset"),
        # Proxy attachment. The original media is untouched and the proxy can be
        # unlinked or relinked, but renders and playback read the proxy when
        # proxies are in use. Logged to media_pool_changes with the old path.
        ("media_pool_item", "link_proxy"),
        ("media_pool_item", "unlink_proxy"),
        ("media_pool", "link_proxy_checked"),
        # Bulk item writes: properties, clip enable/colour or title text across
        # every item named. Each is set back by hand, but there are many.
        ("timeline", "bulk_set_item_properties"),
        ("timeline", "bulk_set_title_text"),
        # Grade state changed in place, like set_cdl and load_version.
        ("timeline_item_color", "safe_set_cdl"),
        ("timeline_item_color", "grade_version_restore"),
        # Keyframe values and an item's burn-in preset.
        ("timeline_item", "modify_keyframe"),
        ("timeline_item", "load_burnin_preset"),
        # Fusion writes that change an existing tool: input values, expressions,
        # attributes, the comp's frame range, a loaded .setting.
        ("fusion_comp", "set_input"),
        ("fusion_comp", "safe_set_inputs"),
        ("fusion_comp", "bulk_set_inputs"),
        ("fusion_comp", "bulk_set_expressions"),
        ("fusion_comp", "set_text_plus"),
        ("fusion_comp", "set_attrs"),
        ("fusion_comp", "set_frame_range"),
        ("fusion_comp", "group_settings_load"),
        # Switching the open project or database closes the current one; an
        # unsaved Untitled Project is lost. CreateProject opens the new
        # project, so creating one is a switch too.
        ("project_manager", "load"),
        ("project_manager", "create"),
        ("project_manager", "safe_project_create"),
        ("project_manager", "safe_set_current_database"),
        # Project, render and preference settings changed in place.
        ("project_manager", "safe_set_project_settings"),
        ("project_settings", "set_setting"),
        ("project_settings", "set_preset"),
        ("project_settings", "apply_fairlight_preset"),
        ("project_settings", "load_burnin_preset"),
        ("render", "set_settings"),
        ("render", "safe_set_render_settings"),
        ("render", "set_format_and_codec"),
        ("render", "set_mode"),
        ("render", "load_preset"),
        ("resolve_control", "load_user_preferences_preset"),
        ("resolve_control", "set_mcp_update_policy"),
        ("resolve_control", "clear_mcp_update_preferences"),
        # Renders a file from the timeline: writes output, edits nothing.
        ("render", "safe_quick_export"),
        # Inserts audio into the current timeline at the playhead. Archived
        # like a timeline write (TIMELINE_EDITS_FROM_OTHER_TOOLS).
        ("project_settings", "insert_audio"),
        # Analysis results and records cleared; re-runnable, not restorable.
        ("project_settings", "reset_intellisearch_analysis"),
        ("media_pool_item", "clear_transcription"),
        ("media_pool_item", "clear_audio_classification"),
        ("folder", "clear_transcription"),
        ("folder", "clear_audio_classification"),
        ("resolve_control", "clear_executions"),
        # Clip metadata and properties: arbitrary keys (reel, timecode, input
        # LUT among them), so the blast radius is whatever the caller set.
        ("media_pool_item", "set_metadata"),
        ("media_pool_item", "set_third_party_metadata"),
        ("media_pool_item", "set_clip_property"),
        # Timeline audio and markers changed in place; pool clips synced.
        ("timeline", "safe_set_audio_properties"),
        ("timeline", "safe_auto_sync_audio"),
        ("timeline_markers", "move_annotations"),
        # Writes the name pattern missed. Clip metadata copied, normalised or
        # reorganised into bins; marker custom data synced.
        ("media_pool", "copy_metadata"),
        ("media_pool", "normalize_metadata"),
        ("media_pool", "apply_clip_data"),
        ("media_pool", "organize_clips"),
        ("timeline_markers", "sync_marker_custom_data"),
        # Saves the open project and switches to a scratch project and back.
        ("media_pool", "capture_media_template"),
        # 21.0 AI speech: renders NEW media (confirm-token gated).
        ("project_settings", "generate_speech"),
        # Render queue and output: jobs added with new render settings, renders
        # started (output files written, existing ones replaced).
        ("render", "start"),
        ("render", "quick_export"),
        ("render", "prepare_render_job"),
        ("render", "prepare_delivery_job"),
        ("render", "render_job_lifecycle_probe"),
        ("edit_engine", "generate_captions"),
        ("fusion_comp", "render"),
    }

    _INSTALLING_PROBES: Set[Tuple[str, str]] = {
        ("script_plugin", "probe_fuse_lifecycle"),
        ("script_plugin", "probe_dctl_lifecycle"),
        ("script_plugin", "probe_script_lifecycle"),
    }

    #: Raw graph LUT writes. Their level follows the graph they target (see
    #: `_graph_scope`): MEDIUM on one item, HIGH on the timeline graph (the
    #: tool's DEFAULT) or a color-group graph, where one call restyles every
    #: clip on the timeline or in the group. Adapted from PR #192.
    _GRAPH_LUT_ACTIONS: Set[Tuple[str, str]] = {
        ("graph", "set_lut"),
        ("graph", "apply_arri_cdl_lut"),
    }

    @staticmethod
    def _graph_scope(params: Dict[str, Any]) -> Tuple["BlastRadius", str]:
        """Blast radius of a `graph` tool call, from its `source` param.

        The graph tool resolves `source` as "timeline" (default) ->
        Timeline.GetNodeGraph(), "item" -> TimelineItem.GetNodeGraph(), and
        "color_group_pre"/"color_group_post" -> the group's pre/post clip
        graph. Every graph mutation — LUT, DRX apply, reset, node toggle —
        lands on whichever graph that names, so the scope is a property of
        the call, not of the action, and a rating that says "item" for a
        reset of a color-group graph is wrong by the size of the group.
        """
        source = str(params.get("source") or "timeline")
        if source == "item":
            return BlastRadius.ITEM, "one timeline item's graph"
        if source in {"color_group_pre", "color_group_post"}:
            return (
                BlastRadius.PROJECT,
                f"a color group's {source} graph (every clip in the group)",
            )
        return BlastRadius.TIMELINE, "the timeline node graph (every clip on the timeline)"

    _READ_ONLY_PREFIXES = ("get_", "list_", "query_", "probe_", "inspect_", "export_", "check_")
    #: Reads whose action name carries no read verb. Without an entry here a
    #: pure read falls to the name-based MEDIUM default and every call reports
    #: "risk unestablished" — noise on the one call an agent makes before
    #: planning (project_manager.snapshot, #251).
    _READ_ONLY_PAIRS = frozenset({
        ("media_pool_item", "multicam_inspect"),
        # media_analysis: capability probes, status, queries, reports and plans.
        ("media_analysis", "capabilities"),
        ("media_analysis", "grade_loop_capabilities"),
        ("media_analysis", "mix_plan_capabilities"),
        ("media_analysis", "image_qc_capabilities"),
        ("media_analysis", "recheck_capabilities"),
        ("media_analysis", "install_guidance"),
        ("media_analysis", "batch_job_status"),
        ("media_analysis", "index_status"),
        ("media_analysis", "db_status"),
        ("media_analysis", "strata_status"),
        ("media_analysis", "summarize"),
        ("media_analysis", "session_start_context"),
        ("media_analysis", "find_similar"),
        ("media_analysis", "strata_query"),
        ("media_analysis", "take_diff"),
        ("media_analysis", "cut_candidates"),
        ("media_analysis", "coverage_report"),
        ("media_analysis", "timeline_strata"),
        ("media_analysis", "prepare_bin_briefing"),
        ("media_analysis", "plan_story_beats"),
        ("media_analysis", "assess_grade"),
        ("media_analysis", "review_timeline_markers"),
        ("media_analysis", "detect_sync_events"),
        ("dctl", "validate_native"),
        ("project_manager", "snapshot"),
        # Builds a setup sheet (shot list) from the timeline's items.
        ("edit_engine", "setup_sheet"),
        # Reads whose names carry no read verb: plans, audits, capability and
        # boundary reports, lists, searches, probes that change nothing, file
        # exports of what is already there, frame captures and contact sheets.
        # Every dispatched action now has a rating, so safe mode can refuse the
        # ones that do not (`destructive_hook._inner`).
        # color_group
        ("color_group", "list"),
        # dctl
        ("dctl", "list"),
        ("dctl", "path"),
        ("dctl", "template"),
        ("dctl", "validate"),
        # edit_engine
        ("edit_engine", "conform_lint"),
        ("edit_engine", "first_impression"),
        ("edit_engine", "journal"),
        ("edit_engine", "plan_beat_cuts"),
        ("edit_engine", "plan_broll"),
        ("edit_engine", "plan_dead_space_markers"),
        ("edit_engine", "plan_prebalance"),
        ("edit_engine", "plan_reference_match"),
        ("edit_engine", "plan_report"),
        ("edit_engine", "plan_selects"),
        ("edit_engine", "plan_silence_ripple"),
        ("edit_engine", "plan_string_out"),
        ("edit_engine", "plan_swap"),
        ("edit_engine", "plan_tighten"),
        ("edit_engine", "plan_transcript_tighten"),
        ("edit_engine", "plan_turnover"),
        ("edit_engine", "propose_structure"),
        ("edit_engine", "rank_takes"),
        ("edit_engine", "rule_of_six_audit"),
        ("edit_engine", "search_spoken_content"),
        ("edit_engine", "sound_density_audit"),
        ("edit_engine", "split_edit_audit"),
        # folder
        ("folder", "export"),
        ("folder", "is_stale"),
        # fuse_plugin
        ("fuse_plugin", "list"),
        ("fuse_plugin", "path"),
        ("fuse_plugin", "template"),
        ("fuse_plugin", "validate"),
        # fusion_comp
        ("fusion_comp", "find_tool"),
        ("fusion_comp", "fusion_boundary_report"),
        ("fusion_comp", "fusion_graph_capabilities"),
        ("fusion_comp", "group_settings_export"),
        # graph
        ("graph", "action_help"),
        # knowledge
        ("knowledge", "capabilities"),
        ("knowledge", "get"),
        ("knowledge", "schema"),
        ("knowledge", "search"),
        ("knowledge", "topics"),
        # layout_presets
        ("layout_presets", "list"),
        ("layout_presets", "export"),
        # lut
        ("lut", "capabilities"),
        ("lut", "list"),
        ("lut", "path"),
        # media_pool
        ("media_pool", "ingest_capabilities"),
        ("media_pool", "media_pool_boundary_report"),
        ("media_pool", "metadata_field_inventory"),
        # project_manager
        ("project_manager", "database_capabilities"),
        ("project_manager", "diff_to_spec"),
        ("project_manager", "lint"),
        ("project_manager", "list"),
        ("project_manager", "plan_spec"),
        ("project_manager", "preset_lifecycle_probe"),
        ("project_manager", "project_capabilities"),
        ("project_manager", "project_settings_snapshot"),
        # project_manager_database
        ("project_manager_database", "list"),
        # project_manager_folders
        ("project_manager_folders", "list"),
        # project_settings
        ("project_settings", "project_summary"),
        # render
        ("render", "check_progress"),
        ("render", "find_magic_masks"),
        ("render", "is_rendering"),
        ("render", "quick_export_capabilities"),
        ("render", "quick_export_presets"),
        ("render", "render_capabilities"),
        ("render", "resolve_delivery_target"),
        ("render", "validate_render_settings"),
        ("render", "verify_output"),
        # resolve_control
        ("resolve_control", "api_surface"),
        ("resolve_control", "api_truth"),
        ("resolve_control", "connected_clients"),
        ("resolve_control", "control_panel_status"),
        ("resolve_control", "describe_api"),
        ("resolve_control", "is_studio"),
        ("resolve_control", "job_status"),
        ("resolve_control", "mcp_update_status"),
        ("resolve_control", "observe"),
        ("resolve_control", "report_issue"),
        ("resolve_control", "runtime_mode"),
        ("resolve_control", "search_api"),
        ("resolve_control", "transport_status"),
        ("resolve_control", "ui_state"),
        ("resolve_control", "verification_stats"),
        # script_plugin
        ("script_plugin", "categories"),
        ("script_plugin", "extension_boundary_report"),
        ("script_plugin", "extension_capabilities"),
        ("script_plugin", "list"),
        ("script_plugin", "path"),
        ("script_plugin", "refresh_or_restart_required"),
        ("script_plugin", "template"),
        ("script_plugin", "validate"),
        # setup
        ("setup", "capabilities"),
        ("setup", "get"),
        ("setup", "options"),
        ("setup", "schema"),
        # timeline
        ("timeline", "action_help"),
        ("timeline", "audio_capabilities"),
        ("timeline", "audio_mapping_report"),
        ("timeline", "audio_mix_capability_report"),
        ("timeline", "build_relink_plan"),
        ("timeline", "clip_where"),
        ("timeline", "compare_timelines"),
        ("timeline", "conform_boundary_report"),
        ("timeline", "conform_capabilities"),
        ("timeline", "detect_gaps_overlaps"),
        ("timeline", "detect_missing_media"),
        ("timeline", "edit_kernel_capabilities"),
        ("timeline", "export"),
        ("timeline", "extract_source_frame_ranges"),
        ("timeline", "fairlight_boundary_report"),
        ("timeline", "film_preflight"),
        ("timeline", "film_snapshot"),
        ("timeline", "list"),
        ("timeline", "list_locks"),
        # Per-client locks: process-local state, no Resolve or project write.
        ("timeline", "lock"),
        ("timeline", "unlock"),
        ("timeline", "marker_thumbnail_review"),
        ("timeline", "offline_fallback_capabilities"),
        ("timeline", "propose_cuts"),
        ("timeline", "source_range_report"),
        ("timeline", "story_spine_report"),
        ("timeline", "thumbnail_contact_sheet"),
        ("timeline", "title_property_scan"),
        ("timeline", "transcription_capabilities"),
        ("timeline", "voice_isolation_capabilities"),
        # timeline_frame
        ("timeline_frame", "capabilities"),
        ("timeline_frame", "capture"),
        # timeline_item_color
        ("timeline_item_color", "action_help"),
        ("timeline_item_color", "color_group_capabilities"),
        ("timeline_item_color", "gallery_capabilities"),
        ("timeline_item_color", "grade_boundary_report"),
        ("timeline_item_color", "grade_capabilities"),
        ("timeline_item_color", "grade_evidence_base"),
        ("timeline_item_color", "grade_version_snapshot"),
        # timeline_markers
        ("timeline_markers", "annotation_boundary_report"),
        ("timeline_markers", "annotation_capabilities"),
        ("timeline_markers", "compare_cue_sheets"),
        ("timeline_markers", "normalize_marker_payload"),
        # timeline_versioning
        ("timeline_versioning", "diff_timelines"),
        ("timeline_versioning", "diff_versions"),
        ("timeline_versioning", "media_pool_changes"),
        ("timeline_versioning", "registry"),
    })
    #: Navigation: what is current, selected or shown changes, and no content
    #: does. Rated LOW and not destructive, so they need no gate and archive
    #: nothing; safe mode never blocks them. Without this they fell to the
    #: name heuristic ("set_"/"restore_") and read as unestablished writes.
    _NAVIGATION_ACTIONS = frozenset({
        ("timeline", "set_current"),
        ("timeline_markers", "set_current_timecode"),
        ("media_pool", "set_current_folder"),
        ("media_pool", "set_selected"),
        ("project_manager_folders", "open"),
        ("project_manager_folders", "goto_parent"),
        ("project_manager_folders", "goto_root"),
        ("resolve_control", "open_page"),
        ("resolve_control", "set_keyframe_mode"),
        # A UI snapshot: page, current timeline and playhead, saved and put back.
        ("resolve_control", "save_state"),
        ("resolve_control", "restore_state"),
        # UI and session state: the viewer, Finder reveal, playback transport,
        # the control panel, Resolve launch, undo brackets, LUT list refresh,
        # the MCP's own execution journal and analysis-run bookkeeping.
        ("media_pool", "refresh"),
        ("media_pool_item", "open_in_viewer"),
        ("media_storage", "reveal"),
        ("fusion_comp", "start_undo"),
        ("fusion_comp", "end_undo"),
        ("project_settings", "refresh_luts"),
        ("resolve_control", "transport_press"),
        ("resolve_control", "open_control_panel"),
        ("resolve_control", "close_control_panel"),
        ("resolve_control", "launch"),
        ("resolve_control", "begin_execution"),
        ("resolve_control", "end_execution"),
        ("resolve_control", "disable_background_tasks_for_current_session"),
        ("timeline_versioning", "begin_run"),
        ("timeline_versioning", "end_run"),
    })

    @classmethod
    def asks_for_confirmation(cls, tool_name: str, action: str, params: Dict[str, Any]) -> bool:
        """True when the server asks for a confirm token before this call.

        Not the same question as the risk: `timeline.move_clips` is HIGH and
        runs at once. Two gates are not knowable from the call alone and are
        not claimed here: `apply_clip_data` and `set_clip_property` ask when
        the clip is already used on a timeline.
        """
        pair = (tool_name, action)
        return (
            pair in CONFIRM_GATED_ACTIONS
            or (pair == ("timeline", "delete_clips") and coerce_bool(params.get("ripple")))
            or (pair == ("resolve_control", "quit") and coerce_bool(params.get("discard_untitled")))
            or (pair in cls._INSTALLING_PROBES and coerce_bool(params.get("install")))
            or (pair == ("render", "quick_export") and _uploads(params))
        )

    @classmethod
    def classify(cls, tool_name: str, action: str, params: Dict[str, Any]) -> RiskAssessment:
        reasons: List[str] = []
        destructive = False
        level = RiskLevel.LOW
        radius = BlastRadius.ITEM
        conf_required = cls.asks_for_confirmation(tool_name, action, params)
        recognised = True

        pair = (tool_name, action)

        if is_preview_only(tool_name, action, params):
            # Preview reads the package and the timeline and returns a plan
            # with a fingerprint; nothing is written until preview=false.
            return RiskAssessment(
                level=RiskLevel.LOW,
                destructive=False,
                blast_radius=BlastRadius.ITEM,
                confirmation_required=False,
                snapshot_available=None,
                reasons=[f"Preview of '{action}': read-only plan, nothing is written"],
                recognised=True,
            )

        if pair in cls._CRITICAL_ACTIONS:
            level = RiskLevel.CRITICAL
            destructive = True
            radius = BlastRadius.PROJECT if "project" in tool_name else BlastRadius.TIMELINE
            reasons.append(f"Action '{action}' is permanently destructive across {radius.value}")
        elif pair in cls._HIGH_RISK_ACTIONS or (
            # The name-prefix rule is a fallback for UNLISTED actions: an
            # explicit lower rating wins. It used to fire first and so could
            # not be overridden — `remove_motion_blur` creates media, yet read
            # HIGH on its name.
            pair not in cls._LOW_RISK_ACTIONS
            and pair not in cls._MEDIUM_RISK_ACTIONS
            and pair not in cls._GRAPH_LUT_ACTIONS
            and (action.startswith("delete_") or action.startswith("remove_"))
        ) or (
            # A lifecycle probe with install=true installs a plugin, like the
            # install actions above; without it the probe only reads.
            pair in cls._INSTALLING_PROBES
            and coerce_bool(params.get("install"))
        ) or (
            # EnableUpload sends the render to an internet service.
            pair == ("render", "quick_export")
            and _uploads(params)
        ) or (
            # frames_only=false deletes the whole analysis root, brain DB included,
            # and with it every human correction. Frames alone are regenerable.
            pair == ("media_analysis", "cleanup_artifacts")
            and not coerce_bool(params.get("frames_only", params.get("framesOnly")), True)
        ):
            level = RiskLevel.HIGH
            destructive = True
            if coerce_bool(params.get("ripple")):
                radius = BlastRadius.TIMELINE
                reasons.append("Ripple mode alters downstream timeline synchronization")
            elif tool_name == "graph":
                radius, scope = cls._graph_scope(params)
                reasons.append(f"Graph target: {scope}")
            else:
                radius = BlastRadius.ITEM
            reasons.append(f"Destructive timeline edit: {action}")
        elif pair in cls._GRAPH_LUT_ACTIONS:
            destructive = True
            radius, scope = cls._graph_scope(params)
            if radius is BlastRadius.ITEM:
                level = RiskLevel.MEDIUM
                reasons.append(f"Raw graph LUT write '{action}' is scoped to {scope}")
            else:
                level = RiskLevel.HIGH
                reasons.append(f"Raw graph LUT write '{action}' targets {scope}")
        elif pair in cls._LOW_RISK_ACTIONS:
            level = RiskLevel.LOW
            destructive = True
            if tool_name == "graph":
                radius, scope = cls._graph_scope(params)
                reasons.append(f"Graph target: {scope}")
            else:
                radius = BlastRadius.ITEM
            reasons.append(f"Bounded reversible edit: {action}")
        elif pair in cls._MEDIUM_RISK_ACTIONS:
            level = RiskLevel.MEDIUM
            destructive = True
            # Scope follows the tool: the timeline and pool tools act on the
            # timeline or the pool as a whole, the per-item tools on one item.
            radius = (
                BlastRadius.TIMELINE
                if tool_name in {"timeline", "timeline_ai", "edit_engine", "media_pool"}
                else BlastRadius.ITEM
            )
            reasons.append(f"Recoverable edit to existing state: {action}")
        elif pair in cls._NAVIGATION_ACTIONS:
            level = RiskLevel.LOW
            destructive = False
            radius = BlastRadius.ITEM
            reasons.append(f"Navigation: '{action}' changes what is current or shown, not content")
        elif any(action.startswith(p) for p in cls._READ_ONLY_PREFIXES) or action in {"read", "status", "info"} or pair in cls._READ_ONLY_PAIRS:
            level = RiskLevel.LOW
            destructive = False
            radius = BlastRadius.ITEM
        else:
            # Everything the rules do not recognise. This is a heuristic over
            # action NAMES, so "unrecognised" covers both a real action nobody
            # listed and an action that does not exist — and it must not come
            # back as a confident "medium, not destructive". The guard exists
            # for hallucinated calls; answering one with reassurance is the
            # failure it was built to prevent.
            level = RiskLevel.MEDIUM
            destructive = action.startswith("reset_") or action.startswith("clear_")
            radius = BlastRadius.ITEM
            recognised = False
            reasons.append(
                f"'{tool_name}.{action}' matches no risk rule. This assessment is a "
                "name-based default, not a finding — treat the risk as unestablished "
                "and check the tool's own documented behaviour before proceeding."
            )

        return RiskAssessment(
            level=level,
            destructive=destructive,
            blast_radius=radius,
            confirmation_required=conf_required,
            snapshot_available=None,
            reasons=reasons,
            recognised=recognised,
        )

    def before_tool_call(self, ctx: ToolCallContext) -> Optional[HookDecision]:
        ctx.risk = self.classify(ctx.tool_name, ctx.action, ctx.params)
        return None


class ResolveStateInspectionHook(LifecycleHook):
    """Captures pre-flight Resolve project and timeline state non-blockingly."""
    name = "resolve_state_inspection"

    def __init__(self, state_provider: Optional[Callable[[], Optional[Dict[str, Any]]]] = None):
        self._state_provider = state_provider

    def before_tool_call(self, ctx: ToolCallContext) -> Optional[HookDecision]:
        if self._state_provider is None or is_connection_free(ctx.tool_name, ctx.action):
            return None
        try:
            state = self._state_provider()
            if state:
                ctx.pre_state = state
                ctx.risk.snapshot_available = True
        except Exception as exc:
            logger.debug(f"Pre-flight state inspection skipped: {exc}")
        return None


def _a_row_was_read_back(value: Any) -> bool:
    """Whether a row inside an answer says `verified: true` where the answer as a whole does not."""
    if isinstance(value, dict):
        return value.get("verified") is True or any(
            _a_row_was_read_back(inner) for key, inner in value.items() if key != "_operation")
    return isinstance(value, (list, tuple)) and any(map(_a_row_was_read_back, value))


class ReadbackVerificationHook(LifecycleHook):
    """Evaluates readback verification data attached to operation results."""
    name = "readback_verification"

    def after_tool_call(
        self, ctx: ToolCallContext, result: Any, duration_ms: int
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(result, dict):
            return None

        # Every shape the operation envelope reads counts here too, or the two
        # blocks of one response would disagree about the same readback.
        verif = operation_result.extract_verification(result)
        if verif["status"] != "unverified" or isinstance(result.get("verification"), dict):
            contradiction = verif["contradiction"]
            verified = verif["status"] == "passed"
            if contradiction:
                logger.warning(
                    f"Readback contradiction detected on {ctx.tool_name}.{ctx.action}: {verif}"
                )
            return {
                "readback_checked": True,
                "verified": verified,
                "contradiction": contradiction,
            }

        # Track unverified destructive operations
        if ctx.risk.destructive:
            out: Dict[str, Any] = {"readback_checked": False, "status": "unverified"}
            if operation_result.normalize_status(result) == "failed":
                return out  # the answer says what went wrong
            done = f"Destructive operation {ctx.tool_name}.{ctx.action} completed"
            if _a_row_was_read_back(result):
                out["notice"] = f"{done}; only part of it was read back, as each row's `verified` says"
            elif isinstance(result.get("unverified"), str):
                out["notice"] = f"{done} and could not be checked: {result['unverified']}"
            else:
                out["notice"] = f"{done} without readback verification"
            return out
        return None


class DriftDetectionHook(LifecycleHook):
    """Detects unexpected timeline duration or track structure drift."""
    name = "drift_detection"

    #: (tool, action) pairs that can lengthen or shorten the current timeline
    #: by doing what they were asked to do.
    _DURATION_ALTERING_ACTIONS: Set[Tuple[str, str]] = {
        *(("timeline", action) for action in (
            "delete_clips", "move_clips", "copy_clips", "duplicate_clips",
            "ripple_insert", "apply_cuts", "replace_source_range", "edit_as_copy",
            "copy_range", "duplicate_range", "overwrite_range", "lift_range",
            "insert_generator", "insert_fusion_generator", "insert_fusion_composition",
            "insert_ofx_generator", "insert_title", "insert_fusion_title",
            "delete_track", "import_into_timeline", "film_stems_return",
            "auto_align_clips", "subtitle_generation_probe",
        )),
        # Deleting a pool clip takes its items off the timeline.
        *(("media_pool", action) for action in ("append_to_timeline", "delete_clips", "delete_folders")),
        *(("edit_engine", action) for action in (
            "execute_swap", "execute_selects", "execute_tighten", "execute_silence_ripple",
        )),
        *(("timeline_item", action) for action in ("set_speed", "set_retime", "flatten_multicam")),
        *(("timeline_item_takes", action) for action in ("select", "finalize")),
        *(("project_settings", action) for action in ("insert_audio", "generate_speech")),
        *(("timeline_ai", action) for action in (
            "create_subtitles", "set_subtitle_preset", "write_captions_live",
        )),
    }

    #: Identity keys that make a duration comparable. If either of these moved,
    #: the two durations describe different timelines and their difference is
    #: not drift.
    _IDENTITY_KEYS = ("project_name", "timeline_name")

    def __init__(self, state_provider: Optional[Callable[[], Optional[Dict[str, Any]]]] = None):
        self._state_provider = state_provider

    @classmethod
    def _baseline_identity_changed(
        cls, pre_state: Dict[str, Any], post_state: Dict[str, Any]
    ) -> Optional[str]:
        """Name the identity key that moved, or None if the baseline still holds.

        A duration delta only means drift when both numbers describe the same
        timeline. Actions that *replace* the current timeline rather than modify
        it -- `project_manager.load` most obviously -- leave a pre-state
        measuring one project's timeline and a post-state measuring another's.
        Comparing them reports a large unexpected drift for a call during which
        nothing was edited at all.

        That is the failure this layer exists to prevent, occurring inside the
        layer itself: the README is explicit that a confident wrong answer is
        worse than no answer, and an agent reading the envelope is told an edit
        corrupted a timeline when no edit happened.

        Identity is checked rather than the action being allow-listed, because
        the set of actions that can swap the current timeline is open-ended
        (`load`, `create`, `set_current`, anything that closes a project) while
        the question -- does the baseline still refer to the thing we measured?
        -- is the same for all of them.
        """
        for key in cls._IDENTITY_KEYS:
            before, after = pre_state.get(key), post_state.get(key)
            if before is not None and after is not None and before != after:
                return key
        return None

    def after_tool_call(
        self, ctx: ToolCallContext, result: Any, duration_ms: int
    ) -> Optional[Dict[str, Any]]:
        if not ctx.pre_state or self._state_provider is None:
            return None

        try:
            post_state = self._state_provider()
            if not post_state:
                return None
            ctx.post_state = post_state

            moved = self._baseline_identity_changed(ctx.pre_state, post_state)
            if moved:
                # Say so explicitly rather than returning None. "No drift
                # record" is indistinguishable from "not checked"; this reports
                # that the check ran and the baseline stopped applying.
                return {
                    "drift_detected": False,
                    "baseline_reset": True,
                    "reset_on": moved,
                    "notice": (
                        f"Drift not evaluated: {moved} changed from "
                        f"{ctx.pre_state.get(moved)!r} to {post_state.get(moved)!r} "
                        f"during '{ctx.action}', so the pre-state duration is no "
                        "longer a baseline for the post-state duration."
                    ),
                }

            pre_dur = ctx.pre_state.get("duration_frames")
            post_dur = post_state.get("duration_frames")

            # Check if duration changed on a non-duration-altering action
            if (
                pre_dur is not None
                and post_dur is not None
                and pre_dur != post_dur
                and ((ctx.tool_name, ctx.action) not in self._DURATION_ALTERING_ACTIONS
                     or is_preview_only(ctx.tool_name, ctx.action, ctx.params))
            ):
                warning = (
                    f"Timeline duration drifted unexpectedly from {pre_dur} to {post_dur} frames "
                    f"during non-duration altering action '{ctx.action}'"
                )
                logger.warning(warning)
                return {
                    "drift_detected": True,
                    "drift_warnings": [warning],
                    "duration_delta_frames": post_dur - pre_dur,
                }
        except Exception as exc:
            logger.debug(f"Drift detection evaluation skipped: {exc}")
        return None


class ProvenanceTraceHook(LifecycleHook):
    """Correlates tool lifecycle events into the active execution trace."""
    name = "provenance_trace"

    def after_tool_call(
        self, ctx: ToolCallContext, result: Any, duration_ms: int
    ) -> Optional[Dict[str, Any]]:
        return {
            "execution_id": ctx.execution_id,
            "duration_ms": duration_ms,
            "risk_level": ctx.risk.level.value,
        }


class OperationLogHook(LifecycleHook):
    """Writes a compact append-only record for each mutating operation."""
    name = "operation_log"

    def after_tool_call(
        self, ctx: ToolCallContext, result: Any, duration_ms: int
    ) -> Optional[Dict[str, Any]]:
        if not ctx.risk.destructive:
            return None
        record = operation_log.build_record(
            tool_name=ctx.tool_name,
            action=ctx.action,
            params=ctx.params,
            result=result,
            risk=ctx.risk.to_dict(),
        )
        return {
            "logged": operation_log.write_record(record),
            "operation_id": record["operation_id"],
            "path": operation_log.operation_log_path(),
        }

    def on_error(
        self, ctx: ToolCallContext, exc: Exception, duration_ms: int
    ) -> None:
        if not ctx.risk.destructive:
            return
        record = operation_log.build_exception_record(
            tool_name=ctx.tool_name,
            action=ctx.action,
            params=ctx.params,
            exc=exc,
            risk=ctx.risk.to_dict(),
            duration_ms=duration_ms,
        )
        operation_log.write_record(record)


# ─── Pipeline Coordinator ───────────────────────────────────────────────────


class LifecyclePipeline:
    """Thread-safe coordinator running registered lifecycle hooks."""

    def __init__(self):
        self._hooks: List[LifecycleHook] = []
        self._lock = threading.RLock()
        self._register_default_hooks()

    def _register_default_hooks(self):
        """The hooks that ship enabled. All of them OBSERVE; none short-circuit.

        `HookDecision(proceed=False)` exists so a deliberately registered hook
        can gate a call, and `register_hook` is public for that. Nothing
        shipping uses it, on purpose: a hook that replaces a tool's result is
        answering on behalf of code that never ran.

        The original of this pipeline shipped a dry-run interceptor that did
        exactly that — any `dry_run: true` call outside a four-entry allowlist
        was short-circuited with a synthesised `success: true`. Against 273
        `dry_run` references in `src/server.py` it hijacked actions with real
        dry-run paths (`setup.set_defaults`, `resolve_control.clear_executions`),
        and it answered `success: true` for an invalid enum value and for adding
        a marker with no timeline in existence. `dry_run` is the one thing an
        editor reaches for before a destructive edit; a version of it that
        always succeeds is worse than none, because it is trusted.
        `test_no_default_hook_short_circuits` keeps it that way.
        """
        self._hooks.append(RiskClassificationHook())
        self._hooks.append(ResolveStateInspectionHook())
        self._hooks.append(ReadbackVerificationHook())
        self._hooks.append(DriftDetectionHook())
        self._hooks.append(ProvenanceTraceHook())
        self._hooks.append(OperationLogHook())

    def register_hook(self, hook: LifecycleHook) -> None:
        with self._lock:
            # Replace existing hook with same name if present
            self._hooks = [h for h in self._hooks if h.name != hook.name]
            self._hooks.append(hook)

    def set_state_provider(self, provider: Callable[[], Optional[Dict[str, Any]]]) -> None:
        """Configures state provider callable on inspection and drift hooks."""
        with self._lock:
            for hook in self._hooks:
                if isinstance(hook, (ResolveStateInspectionHook, DriftDetectionHook)):
                    hook._state_provider = provider

    def run_before(self, ctx: ToolCallContext) -> HookDecision:
        with self._lock:
            hooks = list(self._hooks)

        for hook in hooks:
            if not hook.enabled:
                continue
            try:
                decision = hook.before_tool_call(ctx)
                if decision and not decision.proceed:
                    return decision
            except Exception as exc:
                logger.error(f"Error in hook '{hook.name}.before_tool_call': {exc}", exc_info=True)
        return HookDecision(proceed=True)

    def run_after(self, ctx: ToolCallContext, result: Any, duration_ms: int) -> Any:
        with self._lock:
            hooks = list(self._hooks)

        contributions: Dict[str, Any] = {}
        for hook in hooks:
            if not hook.enabled:
                continue
            try:
                contrib = hook.after_tool_call(ctx, result, duration_ms)
                if contrib and isinstance(contrib, dict):
                    contributions[hook.name] = contrib
            except Exception as exc:
                logger.error(f"Error in hook '{hook.name}.after_tool_call': {exc}", exc_info=True)

        # Attach telemetry into operation envelope or result if it's a dict
        if isinstance(result, dict) and contributions:
            if "_operation" in result and isinstance(result["_operation"], dict):
                result["_operation"].setdefault("lifecycle", {}).update(contributions)
        return result

    def run_on_error(self, ctx: ToolCallContext, exc: Exception, duration_ms: int) -> None:
        with self._lock:
            hooks = list(self._hooks)

        for hook in hooks:
            if not hook.enabled:
                continue
            try:
                hook.on_error(ctx, exc, duration_ms)
            except Exception as hook_exc:
                logger.error(f"Error in hook '{hook.name}.on_error': {hook_exc}", exc_info=True)

    def list_hooks(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                {
                    "name": h.name,
                    "enabled": h.enabled,
                    "class": h.__class__.__name__,
                }
                for h in self._hooks
            ]

    def inspect_operation(
        self, tool_name: str, action: str, params: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Inspects pre-flight risk, blast radius, and state before execution."""
        p = params or {}
        assessment = RiskClassificationHook.classify(tool_name, action, p)
        pre_state = None
        for hook in self._hooks:
            if isinstance(hook, ResolveStateInspectionHook) and hook._state_provider:
                try:
                    pre_state = hook._state_provider()
                except Exception:
                    pass
                break

        return {
            "success": True,
            "tool": tool_name,
            "action": action,
            "risk": assessment.to_dict(),
            "destructive": assessment.destructive,
            "blast_radius": assessment.blast_radius.value,
            "confirmation_required": assessment.confirmation_required,
            # One value, from one place. This previously reported
            # `assessment.snapshot_available or (pre_state is not None)` at the
            # top level while `risk.snapshot_available` stayed False — the same
            # response answering "can I roll this back?" both ways. Reading a
            # project name is not a restorable snapshot, and the classifier
            # never sets the flag, so the honest answer is "not determined".
            "snapshot_available": assessment.snapshot_available,
            "reasons": assessment.reasons,
            "recognised": assessment.recognised,
            "pre_state": pre_state,
            # Whether pre_state reflects a live Resolve at all, so a caller can
            # tell "no project open" from "never asked".
            "pre_state_available": pre_state is not None,
        }


# Global singleton pipeline
_GLOBAL_PIPELINE = LifecyclePipeline()


def get_lifecycle_pipeline() -> LifecyclePipeline:
    return _GLOBAL_PIPELINE


def inspect_operation(
    tool_name: str, action: str, params: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    return _GLOBAL_PIPELINE.inspect_operation(tool_name, action, params)


def list_lifecycle_hooks() -> List[Dict[str, Any]]:
    return _GLOBAL_PIPELINE.list_hooks()


def classify_operation_risk(
    tool_name: str, action: str, params: Optional[Dict[str, Any]] = None
) -> RiskAssessment:
    return RiskClassificationHook.classify(tool_name, action, params or {})
