"""Word-level transcript editing: cut plans with a reason per cut, and search.

Silence-based tightening (`silence_ripple`) can only remove the quiet. It cannot
remove an "um" that lands mid-phrase, a stammered restart, or a trailing "you
know" — those are *audible*, so no gate finds them. This module works on the
words themselves and is complementary, not a replacement.

What already existed and is reused rather than reimplemented:

- `transcript_words` — word-level timings in the strata DB.
- `detect_hesitations` — filler words (uh/um/er...), already an event track.
- `pause` events — already detected from the energy curve.

What is new here:

- **False-start detection.** Immediate self-repetition ("I— I think we", "we we
  went"), which nothing upstream models.
- **Cut-plan assembly.** Turning those signals into `keep_ranges` with a
  human-readable reason attached to every removal, so a plan can be argued with
  rather than only accepted or rejected.
- **Cross-clip spoken search.** `query_transcript_words` matches a substring
  within one clip; this searches phrases, word sets, or regex across a whole
  shoot and returns hits with surrounding context.

## Why every cut carries a reason

A keep-range list is not reviewable. "Removed 4.2s" tells an editor nothing;
"removed 'um' at 12.4s" and "removed a false start: 'I think— I think'" tells
them whether the pass understood the material. Reasons are the difference
between a plan a human can approve and one they have to re-derive.

## Honest limits

False-start detection is a heuristic and is flagged as such. It cannot tell
rhetorical repetition ("no, no, no") from a stammer, so it only fires on tight
repeats — emphasis is spoken evenly, a stammer truncates. It will still
occasionally take a deliberate repetition; that is why nothing here executes,
it only proposes.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_left, bisect_right
from typing import Any, Collection, Dict, List, Optional, Sequence, Tuple

from .caller_regex import find_spans
from .captions import join_words

#: Filler words. Shared with the strata analyzer's set so the two agree; kept as
#: a local import to avoid a heavy module-level dependency.
try:
    from src.utils.strata_analyzers import HESITATION_WORDS as _HESITATION_WORDS
except Exception:  # pragma: no cover - defensive; the set is small enough to inline
    _HESITATION_WORDS = {"uh", "um", "er", "erm", "uhm", "hmm", "mm", "mhm", "ah", "eh"}

FILLER_WORDS = frozenset(_HESITATION_WORDS)

#: Trailing verbal tics — removable only at a phrase end, where they are padding.
#: Mid-phrase they usually carry meaning ("you know what I mean").
TRAILING_TICS = frozenset({"you know", "i mean", "sort of", "kind of", "right"})

#: Two identical tokens closer than this read as a stammer; wider apart they
#: read as deliberate emphasis, which must survive.
FALSE_START_MAX_GAP_S = 0.6
#: Longest repeated run treated as a restart. Beyond this it is a real re-take
#: and a human should choose.
FALSE_START_MAX_NGRAM = 4
#: Pauses longer than this are candidates for collapsing.
DEFAULT_MAX_PAUSE_S = 0.6
#: ...leaving this much either side, so speech does not butt against a cut.
DEFAULT_HANDLE_S = 0.15
#: Removals shorter than this are not worth an edit point.
DEFAULT_MIN_CUT_S = 0.15

_PUNCT_RE = re.compile(r"^[^\w']+|[^\w']+$")


def normalize_token(word: Any) -> str:
    return _PUNCT_RE.sub("", str(word or "").strip().lower())


def _word_span(word: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    start = word.get("start_seconds", word.get("start"))
    end = word.get("end_seconds", word.get("end"))
    if not isinstance(start, (int, float)):
        return None
    if not isinstance(end, (int, float)) or end < start:
        end = start
    return float(start), float(end)


def end_is_known(word: Dict[str, Any]) -> bool:
    """Whether the transcriber gave this word a length, not just a position."""
    start = word.get("start_seconds", word.get("start"))
    end = word.get("end_seconds", word.get("end"))
    return isinstance(start, (int, float)) and isinstance(end, (int, float)) and end > start


# ── detection ────────────────────────────────────────────────────────────────


def detect_false_starts(words: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Immediate self-repetition — the first run of the pair is the discard.

    Scans longest-run-first (4 words down to 1) so "I think that / I think that"
    is reported as one restart rather than three separate word repeats.

    Heuristic, and deliberately tight: both runs must be adjacent in the word
    stream and the gap between them under `FALSE_START_MAX_GAP_S`. Evenly-spaced
    repetition is rhetorical and is left alone.
    """
    tokens = [normalize_token(w.get("word")) for w in words]
    spans = [_word_span(w) for w in words]
    found: List[Dict[str, Any]] = []
    consumed: set[int] = set()

    for size in range(FALSE_START_MAX_NGRAM, 0, -1):
        for i in range(len(tokens) - 2 * size + 1):
            idx_first = range(i, i + size)
            idx_second = range(i + size, i + 2 * size)
            if any(j in consumed for j in list(idx_first) + list(idx_second)):
                continue
            first = tokens[i : i + size]
            second = tokens[i + size : i + 2 * size]
            if not all(first) or first != second:
                continue
            span_a, span_b = spans[i], spans[i + size]
            if span_b is None or not all(end_is_known(words[j]) for j in idx_first):
                continue  # untimed words cannot say where the restart sits
            gap = span_b[0] - spans[i + size - 1][1]
            if gap > FALSE_START_MAX_GAP_S:
                continue  # evenly spaced — emphasis, not a stammer
            end_of_first = spans[i + size - 1][1]
            found.append({
                "start_seconds": round(span_a[0], 3),
                "end_seconds": round(end_of_first, 3),
                "words": join_words([words[j] for j in idx_first]),
                "repeated_as": join_words([words[j] for j in idx_second]),
                "gap_seconds": round(gap, 3),
                "confidence": "low" if size == 1 else "medium",
                "word_indexes": list(idx_first),
            })
            consumed.update(idx_first)
    found.sort(key=lambda item: item["start_seconds"])
    return found


def detect_fillers(words: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Standalone filler words. Mirrors the strata analyzer's word set."""
    out: List[Dict[str, Any]] = []
    for index, word in enumerate(words):
        span = _word_span(word)
        if span is None:
            continue
        if normalize_token(word.get("word")) in FILLER_WORDS:
            out.append({
                "start_seconds": round(span[0], 3),
                "end_seconds": round(span[1], 3),
                "words": str(word.get("word") or "").strip(),
                "confidence": "high",
                "word_indexes": [index],
            })
    return out


#: Terminal punctuation on the *preceding* word. A pause after one of these is
#: where a thought ended, which is where an audience expects to breathe.
_SENTENCE_FINAL_PUNCT = (".", "?", "!", "…")
#: A pause here separates clauses — a real beat, but a smaller one.
_CLAUSE_FINAL_PUNCT = (",", ";", ":", "—", "–")

#: How much longer a *sentence-final* pause must be before it counts as dead air.
#:
#: A silence gate cannot tell these apart, because acoustically they are
#: identical: 900 ms of room tone after "…and that changed everything." and
#: 900 ms of room tone in the middle of "the thing is — uh — we had to leave"
#: measure the same. Editorially they are opposites. The first is the beat that
#: lets the line land; removing it is the single most common way an automated
#: tighten makes a cut feel machine-made. The second is a stumble.
#:
#: So sentence-final pauses are not exempt — a four-second hole after a full
#: stop is still dead air — they simply have to be much longer before we touch
#: them. Clause-final sits between the two.
BREATHING_ROOM_MULTIPLIER = 2.5
CLAUSE_PAUSE_MULTIPLIER = 1.5


def classify_pause(prev_word: Optional[Dict[str, Any]], next_word: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Where a pause sits syntactically, which decides whether it is craft or noise.

    Honest limit: this reads punctuation, so it is only as good as the
    transcriber's. ASR output with no punctuation at all cannot be classified —
    that returns `unpunctuated` with low confidence rather than silently
    assuming every pause is removable, which would reintroduce exactly the
    behaviour this function exists to prevent.
    """
    raw = str((prev_word or {}).get("word") or "").strip()
    if not raw:
        return {"position": "unknown", "is_breathing_room": False,
                "multiplier": 1.0, "confidence": "low",
                "reason": "no preceding word text"}
    if raw.endswith(_SENTENCE_FINAL_PUNCT):
        return {"position": "sentence_final", "is_breathing_room": True,
                "multiplier": BREATHING_ROOM_MULTIPLIER, "confidence": "high",
                "reason": f"pause follows end of sentence ({raw[-1]!r}) — breathing room"}
    if raw.endswith(_CLAUSE_FINAL_PUNCT):
        return {"position": "clause_final", "is_breathing_room": True,
                "multiplier": CLAUSE_PAUSE_MULTIPLIER, "confidence": "medium",
                "reason": f"pause follows a clause break ({raw[-1]!r})"}
    # No terminal punctuation. If nothing in the transcript is punctuated at all
    # we must not read that as "every pause is mid-sentence".
    return {"position": "intra_clause", "is_breathing_room": False,
            "multiplier": 1.0, "confidence": "high",
            "reason": "pause falls inside a phrase — not a beat the writing asked for"}


def transcript_is_punctuated(words: Sequence[Dict[str, Any]]) -> bool:
    """Whether this transcript carries sentence punctuation at all.

    Used to downgrade pause classification honestly: without punctuation every
    pause looks intra-clause, and acting on that would strip every beat in the
    programme.
    """
    for w in words:
        raw = str((w or {}).get("word") or "").strip()
        if raw.endswith(_SENTENCE_FINAL_PUNCT) or raw.endswith(_CLAUSE_FINAL_PUNCT):
            return True
    return False


def detect_long_pauses(
    words: Sequence[Dict[str, Any]],
    *,
    max_pause: float,
    handle: float,
    min_cut: float,
    preserve_breathing_room: bool = True,
) -> List[Dict[str, Any]]:
    """Gaps between words longer than `max_pause`, trimmed by a handle each side.

    Word-boundary based, so unlike a silence gate this never cuts into a word
    that merely dipped below a threshold.

    With `preserve_breathing_room` (the default), the threshold is scaled by the
    pause's syntactic position — see `classify_pause`. A pause after a full stop
    has to be markedly longer than one mid-phrase before it is proposed for
    removal, because the first is usually deliberate and the second usually is
    not. Set it False to treat every gap as equal, which is the older behaviour.
    """
    out: List[Dict[str, Any]] = []
    indexed = [(i, s) for i, s in enumerate(_word_span(w) for w in words) if s is not None]
    punctuated = transcript_is_punctuated(words) if preserve_breathing_room else False
    for (i_prev, (_, prev_end)), (_, (next_start, _)) in zip(indexed, indexed[1:]):
        gap = next_start - prev_end
        if preserve_breathing_room and punctuated:
            classification = classify_pause(words[i_prev], None)
        else:
            classification = {
                "position": "unpunctuated" if preserve_breathing_room else "unclassified",
                "is_breathing_room": False,
                "multiplier": 1.0,
                "confidence": "low" if preserve_breathing_room else "high",
                "reason": (
                    "transcript carries no punctuation, so a pause cannot be placed "
                    "syntactically — treated as removable, review before accepting"
                    if preserve_breathing_room
                    else "breathing-room preservation disabled by caller"
                ),
            }
        effective_max = max_pause * float(classification["multiplier"])
        if gap <= effective_max:
            continue
        start, end = prev_end + handle, next_start - handle
        if end - start >= min_cut:
            out.append({
                "start_seconds": round(start, 3),
                "end_seconds": round(end, 3),
                "pause_seconds": round(gap, 3),
                "confidence": classification["confidence"],
                "pause_position": classification["position"],
                "threshold_seconds": round(effective_max, 3),
                "classification_reason": classification["reason"],
            })
    return out


# ── plan assembly ────────────────────────────────────────────────────────────


def kept_spans(words: Sequence[Dict[str, Any]], removed: Collection[int] = ()) -> List[Tuple[float, float]]:
    """The time no removal may touch: every word (or segment) that stays.

    A word whose times are missing could be anywhere between its neighbours, so
    all of that stays too. Keeping a pause costs a second pass; cutting a word
    costs the line.
    """
    spans = [_word_span(w) for w in words]
    starts = sorted(span[0] for span in spans if span)
    kept: List[Tuple[float, float]] = []
    for index, span in enumerate(spans):
        if index in removed:
            continue
        if span is None:
            start = max((s[1] for s in spans[:index] if s), default=-math.inf)
            end = min((s[0] for s in spans[index + 1 :] if s), default=math.inf)
        elif end_is_known(words[index]):
            start, end = span
        else:
            start = span[0]
            end = next((s for s in starts if s > start), math.inf)
        if end > start:
            kept.append((start, end))
    return kept


def _clear_of_words(removal: Dict[str, Any], kept: Sequence[Tuple[float, float]]) -> List[Dict[str, Any]]:
    """`removal` with the kept words taken out of it — zero, one or more pieces."""
    pieces = [(removal["start_seconds"], removal["end_seconds"])]
    for start, end in kept:
        # Rounded away from the word, so the millisecond grid cannot shave it.
        before = start if math.isinf(start) else math.floor(start * 1000 + 1e-6) / 1000
        after = end if math.isinf(end) else math.ceil(end * 1000 - 1e-6) / 1000
        pieces = [
            part
            for lo, hi in pieces
            for part in ([(lo, hi)] if hi <= start or lo >= end else [(lo, before), (after, hi)])
            if part[1] > part[0]
        ]
    return [dict(removal, start_seconds=lo, end_seconds=hi) for lo, hi in pieces]


def _merge(
    removals: List[Dict[str, Any]],
    *,
    bridge_gap: float = 0.0,
    kept: Sequence[Tuple[float, float]] = (),
) -> List[Dict[str, Any]]:
    """Merge overlapping removals, keeping every contributing reason.

    `bridge_gap` also absorbs removals separated by less than one minimum cut.
    Two cuts either side of a 25 ms sliver do not produce an edit a human wants —
    they produce a 25 ms clip nobody can see and an extra pair of edit points.
    If the fragment that would survive is too short to be a shot, it is not
    worth keeping, so the removals either side become one — unless the fragment
    holds one of the `kept` words, which is worth keeping at any length.
    """
    if not removals:
        return []
    ordered = sorted(removals, key=lambda r: (r["start_seconds"], r["end_seconds"]))
    merged = [dict(ordered[0], reasons=[ordered[0]["reason"]])]
    for item in ordered[1:]:
        last = merged[-1]
        gap_start, gap_end = last["end_seconds"], item["start_seconds"]
        holds_word = any(start < gap_end and end > gap_start for start, end in kept)
        if gap_end <= gap_start or (gap_end <= gap_start + bridge_gap and not holds_word):
            last["end_seconds"] = max(last["end_seconds"], item["end_seconds"])
            if item["reason"] not in last["reasons"]:
                last["reasons"].append(item["reason"])
        else:
            merged.append(dict(item, reasons=[item["reason"]]))
    for item in merged:
        item.pop("reason", None)
        item["duration_seconds"] = round(item["end_seconds"] - item["start_seconds"], 3)
    return merged


def plan_transcript_cuts(
    words: Sequence[Dict[str, Any]],
    *,
    range_start: float = 0.0,
    range_end: Optional[float] = None,
    remove_fillers: bool = True,
    remove_false_starts: bool = True,
    collapse_pauses: bool = True,
    max_pause: float = DEFAULT_MAX_PAUSE_S,
    handle: float = DEFAULT_HANDLE_S,
    min_cut: float = DEFAULT_MIN_CUT_S,
) -> Dict[str, Any]:
    """Propose word-level removals and the keep-ranges that survive them.

    Returns `keep_ranges` in the same shape the variant assembler already takes,
    plus `removals` where every entry states *why* — see the module docstring.
    No removal reaches into a word that stays, and `counts` covers only what is
    actually cut. Nothing here executes; it proposes.
    """
    spans = [s for s in (_word_span(w) for w in words) if s is not None]
    if not spans:
        return {
            "success": False,
            "error": "No word timings in this transcript — run transcription first.",
            "keep_ranges": [],
            "removals": [],
        }
    end_of_speech = max(span[1] for span in spans)
    limit = float(range_end) if range_end is not None else end_of_speech

    removals: List[Dict[str, Any]] = []
    counts = {"filler": 0, "false_start": 0, "pause": 0}

    fillers = [
        hit for hit in (detect_fillers(words) if remove_fillers else [])
        if end_is_known(words[hit["word_indexes"][0]])
    ]
    false_starts = detect_false_starts(words) if remove_false_starts else []
    kept = kept_spans(
        words, {index for hit in (*fillers, *false_starts) for index in hit["word_indexes"]}
    )

    def propose(signal: str, removal: Dict[str, Any]) -> None:
        pieces = [
            piece for piece in _clear_of_words(removal, kept)
            if piece["end_seconds"] - piece["start_seconds"] >= min_cut
        ]
        removals.extend(pieces)
        counts[signal] += bool(pieces)

    for hit in fillers:
        propose("filler", {
            "start_seconds": max(range_start, hit["start_seconds"] - handle / 2),
            "end_seconds": min(limit, hit["end_seconds"] + handle / 2),
            "reason": f"filler word {hit['words']!r}",
        })
    for hit in false_starts:
        propose("false_start", {
            "start_seconds": max(range_start, hit["start_seconds"]),
            "end_seconds": min(limit, hit["end_seconds"] + handle / 2),
            "reason": (
                f"false start: {hit['words']!r} restarted as {hit['repeated_as']!r} "
                f"after {hit['gap_seconds']}s ({hit['confidence']} confidence)"
            ),
        })
    if collapse_pauses:
        for hit in detect_long_pauses(words, max_pause=max_pause, handle=handle, min_cut=min_cut):
            propose("pause", {
                "start_seconds": max(range_start, hit["start_seconds"]),
                "end_seconds": min(limit, hit["end_seconds"]),
                "reason": f"pause of {hit['pause_seconds']}s collapsed to {max_pause}s",
            })

    merged = _merge(removals, bridge_gap=min_cut, kept=kept)

    keep: List[Dict[str, float]] = []
    cursor = float(range_start)
    for item in merged:
        if item["start_seconds"] > cursor:
            keep.append({"start": round(cursor, 3), "end": round(item["start_seconds"], 3)})
        cursor = max(cursor, item["end_seconds"])
    if limit > cursor:
        keep.append({"start": round(cursor, 3), "end": round(limit, 3)})
    if not keep:
        keep = [{"start": round(range_start, 3), "end": round(limit, 3)}]

    removed = round(sum(item["duration_seconds"] for item in merged), 3)
    return {
        "success": True,
        "keep_ranges": keep,
        "removals": merged,
        "counts": counts,
        "source_duration_seconds": round(limit - range_start, 3),
        "removed_seconds": removed,
        "tightened_duration_seconds": round((limit - range_start) - removed, 3),
        "note": (
            "Proposal only. Every removal states its reason so the pass can be argued "
            "with; false starts are a heuristic and may occasionally take a deliberate "
            "repetition."
        ),
    }


# ── search ───────────────────────────────────────────────────────────────────


def _context(words: Sequence[Dict[str, Any]], lo: int, hi: int, context_s: float) -> Dict[str, Any]:
    # Read only the hit and its neighbours. Scanning the whole clip for every
    # match makes a search for a common word quadratic in transcript length.
    first = _word_span(words[lo])
    last = first if lo == hi else _word_span(words[hi])
    hit_start = first[0] if first else 0.0
    hit_end = last[1] if last else hit_start
    ctx_lo, ctx_hi = lo, hi
    ctx_start, ctx_end = hit_start, hit_end
    while (ctx_lo > 0 and (previous := _word_span(words[ctx_lo - 1])) is not None
           and hit_start - previous[0] <= context_s):
        ctx_lo -= 1
        ctx_start = previous[0]
    while (ctx_hi + 1 < len(words) and (following := _word_span(words[ctx_hi + 1])) is not None
           and following[1] - hit_end <= context_s):
        ctx_hi += 1
        ctx_end = following[1]
    return {
        "start_seconds": round(hit_start, 3),
        "end_seconds": round(hit_end, 3),
        "text": join_words(words[lo : hi + 1]),
        "context": join_words(words[ctx_lo : ctx_hi + 1]),
        "context_start_seconds": round(ctx_start, 3),
        "context_end_seconds": round(ctx_end, 3),
    }


def search_words(
    words: Sequence[Dict[str, Any]],
    query: str,
    *,
    mode: str = "phrase",
    context_seconds: float = 1.5,
) -> List[Dict[str, Any]]:
    """Find `query` in one clip's word stream. See `SEARCH_MODES` for modes.

    Raises ValueError for an unknown mode, and for a regex that is invalid or too slow.
    """
    return search_word_streams([words], query, mode=mode, context_seconds=context_seconds)[0]


def _running_text(normalized: Sequence[str]) -> Tuple[str, List[int], List[int]]:
    """The non-empty tokens joined by spaces, with each one's start offset and word index."""
    starts: List[int] = []
    indexes: List[int] = []
    cursor = 0
    for idx, token in enumerate(normalized):
        if token:
            starts.append(cursor)
            indexes.append(idx)
            cursor += len(token) + 1
    return " ".join(token for token in normalized if token), starts, indexes


def search_word_streams(
    streams: Sequence[Sequence[Dict[str, Any]]],
    query: str,
    *,
    mode: str = "phrase",
    context_seconds: float = 1.5,
) -> List[List[Dict[str, Any]]]:
    """`search_words` over several clips. A regex runs once for all of them, under one deadline."""
    if mode not in SEARCH_MODES:
        raise ValueError(f"unknown search mode {mode!r}; valid: {', '.join(SEARCH_MODES)}")
    if mode == "regex":
        texts = [_running_text([normalize_token(w.get("word")) for w in words]) for words in streams]
        found = find_spans(query, [text for text, _, _ in texts])
        out = []
        for words, (text, starts, indexes), spans in zip(streams, texts, found):
            hits = []
            for lo, hi in spans:
                # The tokens overlapping [lo, hi): from the first that ends after `lo` to the
                # last that starts before `hi`.
                last = bisect_left(starts, hi) - 1
                first = max(0, bisect_right(starts, lo) - 1)
                if first <= last:
                    end = starts[first + 1] - 1 if first + 1 < len(starts) else len(text)
                    if end <= lo:
                        first += 1
                if first <= last:
                    hits.append(_context(words, indexes[first], indexes[last], context_seconds))
            out.append(hits)
        return out
    return [_search_tokens(words, query, mode, context_seconds) for words in streams]


def _search_tokens(
    words: Sequence[Dict[str, Any]], query: str, mode: str, context_seconds: float
) -> List[Dict[str, Any]]:
    tokens = [t for t in (normalize_token(t) for t in query.split()) if t]
    normalized = [normalize_token(w.get("word")) for w in words]
    hits: List[Dict[str, Any]] = []

    if mode == "phrase":
        if not tokens:
            return []
        size = len(tokens)
        for i in range(len(normalized) - size + 1):
            if normalized[i : i + size] == tokens:
                hits.append(_context(words, i, i + size - 1, context_seconds))
    else:  # all_words
        # File-level AND gate: every query word must appear somewhere in this
        # clip, else the clip contributes nothing.
        present = set(normalized)
        if not tokens or not all(t in present for t in tokens):
            return []
        wanted = set(tokens)
        hits = [_context(words, i, i, context_seconds) for i, t in enumerate(normalized) if t in wanted]
    return hits


SEARCH_MODES = ("phrase", "all_words", "regex")
