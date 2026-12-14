"""Cut intermediate representation (Cut-IR) and the mechanical (Pass-1) detector.

The Cut-IR is the typed contract between a timestamped transcript and concrete,
governed timeline operations. Producers emit Cuts; an executor (a later phase)
consumes them as governed, versioned edits; a review UI shows them. This module
provides the schema plus the deterministic Pass-1 detector — filler words, long
pauses, and repeated lines — with no LLM. The semantic Pass-2 and the timeline
executor are separate, later phases of the Cut-IR program.

A Cut:
    {
      "kind": "filler" | "long_pause" | "stammer" | "false_start" | "semantic",
      "span": {"start": <frame>, "end": <frame>},
      "action": "lift" | "ripple_delete" | "keep" | "reorder" | "swap",
      "confidence": 0.0..1.0,
      "rationale": str,
      "evidence": {...},
    }
"""
from typing import Any, Dict, List, Optional

# Common English fillers (single tokens and short phrases).
FILLER_WORDS = {
    "um", "uh", "er", "ah", "eh", "hmm", "mm", "uhh", "umm",
    "like", "so", "well", "right", "okay", "ok",
}
FILLER_PHRASES = {"you know", "i mean", "sort of", "kind of", "you see"}


def make_cut(
    kind: str,
    start: Optional[int],
    end: Optional[int],
    action: str,
    confidence: float,
    rationale: str,
    evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "kind": kind,
        "span": {"start": start, "end": end},
        "action": action,
        "confidence": round(float(confidence), 2),
        "rationale": rationale,
        "evidence": evidence or {},
    }


def _norm(text: str) -> str:
    return (text or "").strip().lower().strip(".,!?;:")


def _is_filler_only(text: str) -> bool:
    low = _norm(text)
    if not low:
        return False
    if low in FILLER_PHRASES:
        return True
    tokens = [t.strip(".,!?;:") for t in low.split()]
    tokens = [t for t in tokens if t]
    return bool(tokens) and all(t in FILLER_WORDS for t in tokens)


def detect_cuts_pass1(
    cues: List[Dict[str, Any]],
    *,
    long_pause_frames: int = 48,
) -> List[Dict[str, Any]]:
    """Mechanical Pass-1 detection over timestamped cues.

    cues: list of {"text", "start", "end"} in frames, in any order and from any
    number of subtitle tracks. Returns a list of Cuts. A span another cue is
    speaking through is never proposed, and neither is a gap that a cue with no
    times may sit in.
    """
    cuts: List[Dict[str, Any]] = []
    timed = [(i, c) for i, c in enumerate(cues) if c.get("start") is not None and c.get("end") is not None]
    in_time = sorted(timed, key=lambda row: (row[1]["start"], row[1]["end"], row[0]))

    def _spoken_over(index: int) -> bool:
        cue = cues[index]
        if cue.get("start") is None or cue.get("end") is None:
            return False
        for other_index, other in in_time:
            if other["start"] >= cue["end"]:
                break
            if (other_index != index and other["end"] > cue["start"]
                    and not _is_filler_only(other.get("text") or "")):
                return True
        return False

    def _may_hold_untimed_cue(gap_start: int, gap_end: int) -> bool:
        for index, cue in enumerate(cues):
            if cue.get("start") is not None and cue.get("end") is not None:
                continue
            before = [c["end"] for i, c in timed if i < index]
            after = [c["start"] for i, c in timed if i > index]
            if (not before or before[-1] < gap_end) and (not after or after[0] > gap_start):
                return True
        return False

    order = [i for i, _ in in_time]
    order += [i for i in range(len(cues)) if i not in set(order)]
    prev_text = None
    spoken_until = None
    for index in order:
        cue = cues[index]
        text = (cue.get("text") or "").strip()
        start, end = cue.get("start"), cue.get("end")

        if _is_filler_only(text) and not _spoken_over(index):
            cuts.append(make_cut(
                "filler", start, end, "lift", 0.8,
                f"Filler-only cue: {text!r}", {"text": text},
            ))
        if start is None or end is None:
            continue
        if spoken_until is not None and start >= spoken_until:
            if _norm(prev_text) and _norm(text) == _norm(prev_text):
                cuts.append(make_cut(
                    "stammer", start, end, "lift", 0.6,
                    f"Repeated line: {text!r}", {"text": text},
                ))
            if start - spoken_until > long_pause_frames and not _may_hold_untimed_cue(spoken_until, start):
                cuts.append(make_cut(
                    "long_pause", spoken_until, start, "lift", 0.5,
                    f"Pause of {start - spoken_until} frames before {text!r}",
                    {"frames": start - spoken_until},
                ))
        prev_text = text
        spoken_until = end if spoken_until is None else max(spoken_until, end)
    return cuts


def build_cut_list(
    cues: List[Dict[str, Any]],
    *,
    long_pause_frames: int = 48,
) -> Dict[str, Any]:
    """Run Pass-1 and wrap the result as a (dry-run) CutList."""
    cuts = detect_cuts_pass1(cues, long_pause_frames=long_pause_frames)
    return {
        "cuts": cuts,
        "cut_count": len(cuts),
        "basis_cue_count": len(cues),
        "pass": "mechanical",
        "note": "Dry-run proposal. Review before applying; no edits were made.",
    }
