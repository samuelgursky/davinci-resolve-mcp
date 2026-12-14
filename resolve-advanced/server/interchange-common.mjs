/**
 * Shared by the interchange readers and writers: which sequence to read, what was left out, and how
 * a track is kept free of overlaps. PURE.
 */

/** A caller's or a file's dictionary, read by its own keys only: 'constructor' is a legal reel name. */
export const own = (map, key) => (map != null && Object.hasOwn(map, key) ? map[key] : undefined);

/** Two rates count the same timecode base: 23.976 and 24 do, 24 and 25 do not. */
export const sameBase = (a, b) => Math.round(a) === Math.round(b);

// ── what was left out ──────────────────────────────────────────────────

/** Record one thing a reader or writer could not carry: { kind, name?, track?, recIn?, recOut?, reason }. */
export function drop(list, item) {
  if (list) list.push(item);
}

const MAX_LISTED = 200;
/** The answer's fields for a drop list. Always present, so "nothing was lost" is a statement. */
export function droppedFields(list) {
  return {
    droppedCount: list.reduce((n, d) => n + (d.count ?? 1), 0),
    dropped: list.slice(0, MAX_LISTED),
    ...(list.length > MAX_LISTED ? { droppedListTruncated: true } : {}),
  };
}

const eventDrop = (e, reason) => ({
  kind: 'event', ...(e.index != null ? { index: e.index } : {}), name: e.source || e.name || '', track: e.track,
  recIn: e.recIn ?? null, recOut: e.recOut ?? null, reason,
});

// ── which sequence ─────────────────────────────────────────────────────

/**
 * The one sequence to read. A file with one top-level sequence that holds events needs no choice;
 * with more, the caller names one. Sequences are never merged: they share no timeline.
 * @param {Array<{name:string, events:Array, nestedIn?:string[]}>} sequences in list_sequences order
 * @param {{sequenceName?:string, sequenceIndex?:number}} [pick]
 * @returns {object|null} null when the file holds no sequence
 */
export function pickSequence(sequences, pick = {}) {
  const label = (s, i) => `${i}:${s.name}${s.nestedIn?.length ? ` (nested in ${s.nestedIn.join(', ')})` : ''}`;
  const listed = sequences.map(label).slice(0, 50).join(', ') + (sequences.length > 50 ? `, … (${sequences.length} in all; see editorial list_sequences)` : '');
  if (pick.sequenceIndex !== undefined) {
    const hit = Number.isInteger(pick.sequenceIndex) ? sequences[pick.sequenceIndex] : undefined;
    if (!hit) throw new Error(`sequenceIndex ${pick.sequenceIndex} out of range (${sequences.length} sequences: ${listed})`);
    if (pick.sequenceName !== undefined && hit.name !== pick.sequenceName) {
      throw new Error(`sequenceIndex ${pick.sequenceIndex} is ${JSON.stringify(hit.name)}, not ${JSON.stringify(pick.sequenceName)}`);
    }
    return hit;
  }
  if (pick.sequenceName !== undefined) {
    const hits = sequences.filter((s) => s.name === pick.sequenceName);
    if (!hits.length) throw new Error(`sequenceName ${JSON.stringify(pick.sequenceName)} not found — available: ${sequences.map((s) => s.name).slice(0, 50).join(', ')}`);
    if (hits.length > 1) {
      throw new Error(`${hits.length} sequences are named ${JSON.stringify(pick.sequenceName)} — pass sequenceIndex (${hits.map((s) => sequences.indexOf(s)).join(' or ')})`);
    }
    return hits[0];
  }
  const used = sequences.filter((s) => (s.events || []).length);
  // A nested sequence's clips come with the sequence that uses it, so it is not a rival to it.
  const top = used.filter((s) => !s.nestedIn?.length);
  if (top.length === 1) return top[0];
  if (used.length > 1) {
    throw new Error(`the file holds ${used.length} sequences with events — pass sequenceName or sequenceIndex (available: ${listed})`);
  }
  return used[0] || sequences[0] || null;
}

// ── trimming ───────────────────────────────────────────────────────────

/**
 * The source window left when `head` and `tail` record frames are cut off an event. srcIn is the
 * lowest source frame used either way round, so a reversed clip loses its HIGH end at the head.
 */
export function trimSource(e, head, tail) {
  const k = Math.abs(e.speed ?? 100) / 100;
  const [low, high] = e.reverse ? [tail, head] : [head, tail];
  return {
    srcIn: e.srcIn != null ? e.srcIn + low * k : e.srcIn,
    srcOut: e.srcOut != null ? e.srcOut - high * k : e.srcOut,
  };
}

// ── events a writer can place ──────────────────────────────────────────

/** Why an event's source position cannot be used, or null. */
export function unplaceable(e) {
  if (e.reverseOriginUnknown) return 'plays backwards and its media length is not in the file, so its source position is unknown';
  if (e.sourceRangeUnknown) return 'the file gives no source in or out point for it';
  return null;
}

/** The events a writer can place; the others are added to `dropped` with the reason. */
export function placeable(events, dropped) {
  return events.filter((e) => {
    const why = unplaceable(e);
    if (why) drop(dropped, eventDrop(e, why));
    return !why;
  });
}

const FRAME_FIELDS = ['srcIn', 'srcOut', 'recIn', 'recOut', 'mediaStartTcFrame', 'startTcFrame', 'mediaDuration', 'srcAvailDuration'];
/** `e` with its frames counted at `fps`. The same object when it already is. */
function atRate(e, fps) {
  const from = Number(e.fps) || fps;
  const tcFrom = Number(e.srcTcFps) || from;
  const tcOff = e.srcTcFrame != null && !sameBase(tcFrom, fps);
  if (sameBase(from, fps) && !tcOff) return e;
  const conv = (v, r) => Math.round((v * Math.round(fps)) / Math.round(r));
  const out = { ...e, fps };
  if (tcOff) { out.srcTcFrame = conv(e.srcTcFrame, tcFrom); out.srcTcFps = Math.round(fps); }
  if (sameBase(from, fps)) return out;
  for (const k of FRAME_FIELDS) if (e[k] != null) out[k] = conv(e[k], from);
  if (e.transition) {
    out.transition = { ...e.transition };
    for (const k of ['duration', 'inOffset', 'recStart', 'cutPoint']) if (out.transition[k] != null) out.transition[k] = conv(out.transition[k], from);
  }
  return out;
}

/**
 * One track's events, in record order, none over another.
 *
 * An AAF transition is an overlap: the incoming clip starts before the outgoing one ends. There the
 * outgoing clip's tail is cut back to the start of the overlap, which is where the writers put the
 * dissolve. Any other overlap cannot live on one track: the later event is left out and named,
 * because moving it would move every cut after it.
 */
function settleLane(list, dropped) {
  const sorted = [...list].sort((a, b) => (a.recIn ?? 0) - (b.recIn ?? 0) || (a.recOut ?? a.recIn ?? 0) - (b.recOut ?? b.recIn ?? 0));
  const placed = [];
  for (const e of sorted) {
    const prev = placed[placed.length - 1];
    const over = prev && e.recIn != null && prev.recOut != null ? prev.recOut - e.recIn : 0;
    if (over > 0) {
      if (e.transition && over <= (Number(e.transition.duration) || 0) && e.recIn > prev.recIn) {
        placed[placed.length - 1] = { ...prev, recOut: e.recIn, ...trimSource(prev, 0, over) };
      } else {
        drop(dropped, eventDrop(e, `overlaps ${prev.source || 'the previous event'} (record ${prev.recIn}-${prev.recOut}) on the same track`));
        continue;
      }
    }
    placed.push(e);
  }
  return placed;
}

/**
 * Events per lane, ready to write: V[0] is V1, V[1] is V2 …, and A the same way. The parsers number
 * lanes 'V', 'V2' … / 'A', 'A2' …; a lane no event uses stays as an empty list, so the ones above it
 * keep their number. Any other label lands on V1, including one of more than three digits: a stray
 * number must not ask for a million empty lanes. Markers are not clips, so they never take a lane.
 */
export function settledLanes(events, { fps, dropped } = {}) {
  const groups = { V: [], A: [] };
  for (const raw of placeable(events, dropped)) {
    if (raw.track === 'MARKER') {
      drop(dropped, { kind: 'marker', name: raw.name || '', recIn: raw.recIn ?? null, reason: 'timeline markers are not written to this format' });
      continue;
    }
    const e = fps ? atRate(raw, fps) : raw;
    const [, kind, num] = /^([VA])(\d{0,3})$/.exec(String(e.track)) || [null, 'V', ''];
    const lane = Math.max(1, Number(num));
    while (groups[kind].length < lane) groups[kind].push([]);
    groups[kind][lane - 1].push(e);
  }
  return { V: groups.V.map((l) => settleLane(l, dropped)), A: groups.A.map((l) => settleLane(l, dropped)) };
}

/** Every picture lane on one track, lower lanes first: what does not fit is left out and named. */
export function onePictureTrack(lanes, dropped) {
  const [base = [], ...upper] = lanes.V;
  const placed = [...base];
  for (const e of upper.flat()) {
    const hit = placed.find((p) => (e.recIn ?? 0) < (p.recOut ?? 0) && (p.recIn ?? 0) < (e.recOut ?? 0));
    if (hit) drop(dropped, eventDrop(e, `an EDL holds one picture track and ${hit.source || 'another event'} is already at this position`));
    else placed.push(e);
  }
  return placed.sort((a, b) => (a.recIn ?? 0) - (b.recIn ?? 0) || (a.recOut ?? 0) - (b.recOut ?? 0));
}
