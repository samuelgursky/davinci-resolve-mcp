"""The one path that carries out a tighten or silence-ripple plan.

Both plans are the same thing once made: keep ranges to assemble into a new
timeline. They differ in wording only, so the steps live here once: load, check
the plan still fits its timeline, confirm, build, read back, record.

`host` is the server module. Its functions are looked up on every call because
the tool, its confirm gate and its tests all replace them there.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

VARIANTS = {
    "tighten": {
        "action": "execute_tighten",
        "suffix": "tightened",
        "warning": ("Assembles a tightened VARIANT timeline from the plan's keep "
                    "ranges; the original timeline is not modified."),
    },
    "silence_ripple": {
        "action": "execute_silence_ripple",
        "suffix": "silence ripple",
        "warning": ("Assembles a silence-ripple VARIANT timeline from waveform "
                    "keep ranges; the original timeline is not modified."),
    },
}


def load_plan(host: Any, project_root: str, p: Dict[str, Any], kind: str):
    """(plan, None) or (None, error)."""
    plan = host._edit_engine_mod.load_plan(project_root, str(p.get("plan_id") or p.get("planId") or ""))
    if not plan or plan.get("_corrupt"):
        return None, host._err("plan not found (or failed its fingerprint check) — re-plan")
    if plan.get("kind") != kind:
        return None, host._err(f"plan {plan.get('plan_id')} is a {plan.get('kind')} plan")
    return plan, None


def plan_timeline(host: Any, proj: Any, plan: Dict[str, Any], p: Dict[str, Any]):
    """(timeline, None) when the plan still fits its timeline, else (None, error).

    The id wins over the name: a rename is not a change, and another timeline
    that now has the name is not the one that was planned.
    """
    uid = plan.get("timeline_uid")
    tl = host._find_timeline_by_id(proj, uid)[0] if uid else None
    if tl is None:
        tl, ambiguous = host._named_timeline(
            proj, plan.get("timeline_name"),
            remediation="Make the plan again with timeline_id; timeline(action='list') returns each id.")
        if ambiguous:
            return None, ambiguous
    if tl is None:
        return None, host._err(f"Timeline '{plan.get('timeline_name')}' not found")
    stale = host._edit_inventory_mod.check_binding(
        plan, tl, allow_stale=host._coerce_bool(p.get("allow_stale", p.get("allowStale")), False))
    if stale:
        return None, host._err(stale["message"], code=stale["code"], category="precondition",
                               retryable=False, remediation=stale["remediation"], state=stale["state"])
    return tl, None


def run_variant(host: Any, proj: Any, project_root: str, p: Dict[str, Any], kind: str) -> Dict[str, Any]:
    spec = VARIANTS[kind]
    plan, err = load_plan(host, project_root, p, kind)
    if err:
        return err
    lifts = plan.get("lifts") or []
    keep_ranges = plan.get("keep_ranges") or []
    if not keep_ranges:
        return host._err("plan has no keep_ranges — re-plan with this version")
    audio_ranges = sum(1 for r in keep_ranges if str(r.get("track_type", "video")).lower() == "audio")
    video_ranges = len(keep_ranges) - audio_ranges
    settings = plan.get("settings") or {}
    source_tl, err = plan_timeline(host, proj, plan, p)
    if err:
        return err
    name = source_tl.GetName() or plan.get("timeline_name")
    protected = {key: plan[key] for key in ("blocked_lifts", "omitted", "left_out", "speed_unknown",
                                            "short_frames") if plan.get(key)}
    token_action = f"edit_engine.{spec['action']}"
    # plan_timeline has just checked the items against the plan; this holds the token to both.
    bound = host._frozen_targets([host._confirm_targets.timeline(source_tl)], plan=plan.get("plan_id"),
                                 state=plan.get("timeline_state_hash"))
    if not host._token_supplied(p) and host._confirm_token_required():
        preview = {
            "operation": token_action,
            "warning": spec["warning"],
            "timeline_name": name,
            "lift_count": len(lifts),
            "keep_range_count": len(keep_ranges),
            "video_keep_range_count": video_ranges,
            "audio_keep_range_count": audio_ranges,
            "estimated_removed_seconds": sum(l.get("duration_seconds") or 0 for l in lifts),
            **protected,
        }
        if kind == "silence_ripple":
            preview["settings"] = settings
        else:
            preview["audio_note"] = (
                f"Variant carries audio ({audio_ranges} audio ranges)."
                if audio_ranges
                else "WARNING: variant is VIDEO-ONLY (silent) — plan has no audio ranges."
            )
        return host._issue_confirm_token(action=token_action, params=p, preview=preview, timeline=source_tl,
                                         bound_state=bound)
    blocked = host._consume_confirm_token(action=token_action, params=p, timeline=source_tl, bound_state=bound)
    if blocked:
        return blocked

    before = host._edit_engine_capture(source_tl)
    variant_name = f"{name} — {spec['suffix']} {time.strftime('%H%M%S')}"
    variant = host._timeline_create_variant_from_ranges(proj, source_tl, {
        "ranges": keep_ranges,
        "name": variant_name,
        "record_offset_fps": plan.get("timeline_fps"),
    })
    if not variant.get("success"):
        return {"success": False, "error": f"variant assembly failed: {variant.get('error')}", "variant": variant}
    new_tl, _index = host._find_timeline_by_id(proj, variant.get("id"))
    after = host._edit_engine_capture(new_tl) if new_tl else {}
    # Cross-name structural diff (source vs variant): trustworthy readback
    # without archived version rows — variants are new-name timelines.
    structural_diff: Optional[Dict[str, Any]] = None
    if new_tl is not None:
        try:
            structural_diff = host._timeline_versioning.compare_usage_snapshots(
                host._timeline_versioning.capture_timeline_clip_usage(source_tl),
                host._timeline_versioning.capture_timeline_clip_usage(new_tl),
            )
        except Exception as diff_exc:
            structural_diff = {"error": f"{type(diff_exc).__name__}: {diff_exc}"}
    missing = variant.get("missing_ranges")
    accounting = host._variant_audio_accounting(variant, planned_video=video_ranges, planned_audio=audio_ranges)
    short = host._variant_is_short(accounting)
    with_settings = {"settings": settings} if kind == "silence_ripple" else {}
    try:
        host._brain_edits.log_brain_edit(
            project_root=project_root,
            analysis_run_id=host._analysis_runs.current_run_id(project_root) or "edit-engine",
            edit_type=f"edit_engine.{kind}_result",
            tool_name="edit_engine",
            action_name=spec["action"],
            timeline_before=name,
            timeline_after=variant.get("name") or variant_name,
            target_metric=host._brain_edits.METRIC_DURATION_SECONDS,
            metric_direction="decrease",
            before_value=before.get("duration_seconds"),
            after_value=after.get("duration_seconds"),
            rationale=plan.get("summary"),
            params={"plan_id": plan.get("plan_id"), **with_settings},
            result_summary={"keep_ranges": len(keep_ranges), "lifts": len(lifts),
                            **({"missing_ranges": len(missing)} if missing else {})},
        )
    except Exception as exc:
        host.logger.warning("the %s edit was not logged: %s", kind, exc)
    # The full per-item structural diff is persisted in the plan record so it
    # stays retrievable (edit_engine get_plan) without bloating every response
    # (issue #84).
    include_details = host._media_analysis_bool(p.get("include_details", p.get("includeDetails")), False)
    host._edit_engine_mod.mark_plan_executed(project_root, plan["plan_id"], {
        "variant_timeline": variant.get("name") or variant_name,
        "complete": not missing and not short,
        "keep_ranges": len(keep_ranges),
        "lifts": len(lifts),
        "before": before,
        "after": after,
        "structural_diff": structural_diff,
        **({"missing_ranges": missing} if missing else {}),
        **with_settings,
    })
    result = {
        "success": True,
        "original_timeline": name,
        "variant_timeline": variant.get("name") or variant_name,
        "lifts_applied": len(lifts),
        "keep_ranges": len(keep_ranges),
        **with_settings,
        **protected,
        "lift_rationales": [
            {"lift": [l["timeline_start_frame"], l["timeline_end_frame"]], "rationale": l.get("rationale")}
            for l in lifts
        ],
        "readback": {
            "before": before,
            "after": after,
            "removed_seconds": (
                round(before["duration_seconds"] - after["duration_seconds"], 2)
                if before.get("duration_seconds") is not None and after.get("duration_seconds") is not None
                else None
            ),
            "structural_diff": (
                structural_diff if include_details
                else host._compact_structural_diff(structural_diff)
            ),
            # variant_* count PLACED items, re-read from the variant;
            # variant["audio"] counts requested ranges.
            "audio_accounting": accounting,
        },
        "plan_id": plan.get("plan_id"),
    }
    if missing:
        result.update(
            success=False,
            error=(f"{len(missing)} of {len(keep_ranges)} planned ranges are not where they should be on "
                   f"'{result['variant_timeline']}'. The original timeline was not changed; do not use the "
                   "new one as it is."),
            missing_ranges=missing[:50],
        )
    elif missing is None:
        result["readback"]["ranges_verified"] = "unknown: the new timeline could not be read back"
    else:
        result["readback"]["ranges_verified"] = True
    if short and not missing:
        result.update(success=False,
                      error="The variant has fewer items than planned: " + accounting["note"])
    return result
