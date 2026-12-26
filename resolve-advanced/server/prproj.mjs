/**
 * Premiere .prproj offline reader — enumeration + normalized events, NO Premiere, NO new deps.
 *
 * A .prproj is gzip-compressed XML (Premiere CC 2013+; CS6 was plain XML). The XML is a FLAT
 * object-reference graph: every object carries an `ObjectID` and is linked from elsewhere by
 * `ObjectRef`. We gunzip (node `zlib`), parse (`fast-xml-parser`, already a dep), index every
 * object by ObjectID, then walk Sequence → Video/AudioTracks → Track → TrackItems → *ClipTrackItem.
 *
 * Time is in TICKS (254,016,000,000 per second — factors by every standard frame/sample rate).
 * We derive from tick geometry alone: cuts, source in/out, timeline position, SPEED/retime
 * (srcDur/recDur), REVERSE (in>out), transitions (VideoTransitionTrackItem span, recStart-explicit; edge spans synthesize BL fade legs), and markers.
 *
 * HONEST limits (skip-not-fake): the schema is proprietary and version-drifting (Project Version
 * 25→42+); editorial timing/structure decodes with high fidelity, but per-clip EFFECTS / Lumetri
 * COLOR are NOT translated (that's the Premiere→Resolve semantic gap present in every turnover
 * format, not a reader limit). Resolve has no native .prproj importer — this is offline READ; to
 * conform, convert the events to OTIO/EDL/DRT (see authorInterchange) and import that.
 */
import { createRequire } from 'node:module';
import boundedRead from '../vendor/bounded-read.js';
import { drop, pickSequence, trimSource } from './interchange-common.mjs';

const require = createRequire(import.meta.url);

export const TICKS_PER_SECOND = 254016000000;

/** Read a .prproj into its XML string, transparently handling gzip (CC) and plain XML (CS6). */
export function readPrprojXml(pathOrBuffer) {
  const buf = Buffer.isBuffer(pathOrBuffer) ? pathOrBuffer : boundedRead.readFileBoundedSync(pathOrBuffer, 'documentBytes', 'the .prproj file');
  if (buf.length >= 2 && buf[0] === 0x1f && buf[1] === 0x8b) return boundedRead.gunzipDocument(buf, 'the .prproj file').toString('utf8');
  const s = buf.toString('utf8');
  if (s.includes('<PremiereData')) return s; // CS6 / uncompressed
  throw new Error('Not a .prproj: no gzip magic and no <PremiereData> root. A .prproj is gzip-compressed XML (CC) or plain XML (CS6).');
}

const asArray = (v) => (v == null ? [] : Array.isArray(v) ? v : [v]);

/** Text of a child element, tolerating fast-xml-parser's {#text} wrapping when the node has attrs. */
function childText(node, tag) {
  if (!node) return null;
  const v = node[tag];
  if (v == null) return null;
  if (typeof v === 'object') return v['#text'] != null ? v['#text'] : null;
  return v;
}

// A real Premiere 2025 object carries its name as a direct <Name> child
// (E132); the legacy/synthetic shape keeps it under Node/Properties.
const nodeName = (node) => {
  const direct = childText(node, 'Name');
  if (direct != null && String(direct).trim() !== '') return String(direct).trim();
  return childText(node?.Node?.Properties, 'Name');
};

/** A tick value, or NaN when the file has none: Number(null) is 0, which would read as a real position. */
const ticksOf = (v) => (v == null || v === '' ? NaN : Number(v));

/** ticks → whole frames at fps. */
function ticksToFrames(ticks, fps) {
  const t = ticksOf(ticks);
  if (!Number.isFinite(t) || !fps) return null;
  return Math.round(t / (TICKS_PER_SECOND / fps));
}

/** Sequence FrameRate is a rate (e.g. 25) OR ticks-per-frame (huge); normalize to fps. */
function normalizeFps(raw) {
  const v = Number(raw);
  if (raw == null || raw === '' || !Number.isFinite(v) || v <= 0) return null;
  if (v > 100000) return +(TICKS_PER_SECOND / v).toFixed(3); // stored as ticks-per-frame
  return v;
}

/**
 * The sequence's video rate. Older/synthetic files keep it in Node/Properties/FrameRate;
 * Premiere 2026 projects (Project Version 43) keep it ONLY on the VideoTrackGroup that
 * TrackGroups/TrackGroup/Second references. Missing both used to return a silent 24 — on a
 * 23.976 sequence that put every record position 0.1% late, which grows to over a hundred
 * frames across a feature-length reel. Still 24 when neither exists, but only then.
 */
function deriveFps(seqNode, byId) {
  const direct = normalizeFps(childText(seqNode?.Node?.Properties, 'FrameRate'));
  if (direct != null) return direct;
  if (byId) {
    for (const tg of asArray(seqNode?.TrackGroups?.TrackGroup)) {
      const second = asArray(tg.Second)[0];
      const grp = byId.get(second ? String(second['@_ObjectRef'] ?? second['@_ObjectURef'] ?? '') : '');
      if (!grp || !/^Video/.test(grp.tag)) continue;
      const fromGroup = normalizeFps(childText(grp.node?.TrackGroup, 'FrameRate') ?? childText(grp.node, 'FrameRate'));
      if (fromGroup != null) return fromGroup;
    }
  }
  return 24;
}

/** Parse the XML into an ObjectID → {tag, node} index. Objects are flat children of PremiereData. */
function indexObjects(xml) {
  const { XMLParser } = require('fast-xml-parser');
  // Text stays as written: read as a number, a clip named 12.10 became 12.1 and 0012 became 12.
  // Numeric fields are converted where they are used. htmlEntities decodes references like &#233;.
  const parser = new XMLParser({ ignoreAttributes: false, attributeNamePrefix: '@_', parseTagValue: false, htmlEntities: true });
  const doc = parser.parse(xml);
  const pd = doc.PremiereData;
  if (!pd) throw new Error('Not a .prproj: missing <PremiereData> root.');
  // Two id spaces (E132, measured on a real Premiere 2025 turnover): objects
  // are defined by numeric `ObjectID` (referenced by `ObjectRef`) OR by a
  // uuid `ObjectUID` (referenced by `ObjectURef`) — sequences, project items,
  // master clips, media and clip tracks are all UID-defined there, so a map
  // keyed on ObjectID alone listed ZERO sequences. Key both; the spaces do
  // not collide (integers vs uuids).
  const byId = new Map();
  for (const [tag, val] of Object.entries(pd)) {
    if (tag.startsWith('@_')) continue;
    for (const node of asArray(val)) {
      if (!node || typeof node !== 'object') continue;
      if (node['@_ObjectID'] != null) byId.set(String(node['@_ObjectID']), { tag, node });
      if (node['@_ObjectUID'] != null) byId.set(String(node['@_ObjectUID']), { tag, node });
    }
  }
  return { byId, projectVersion: firstProjectVersion(byId) };
}

function firstProjectVersion(byId) {
  for (const { tag, node } of byId.values()) {
    if (tag === 'Project' && node['@_Version'] != null) return Number(node['@_Version']);
  }
  return null;
}

/** The id a reference element names: numeric ObjectRef or uuid ObjectURef (E132). */
const refId = (r) => (r ? String(r['@_ObjectRef'] ?? r['@_ObjectURef'] ?? '') : '');
const ref = (node, tag) => {
  const r = asArray(node?.[tag])[0];
  return r ? refId(r) : null;
};

/** Best-effort source label for a clip item: media basename, else project-item name, else UNKNOWN. */
function resolveSourceName(clipNode, byId) {
  const cpiId = ref(clipNode, 'ClipProjectItem') || ref(clipNode, 'SubClip') || ref(clipNode, 'ProjectItem');
  const cpi = cpiId ? byId.get(cpiId) : null;
  if (cpi) {
    const path = findFirstText(cpi.node, ['ActualMediaFilePath', 'FilePath', 'RelativePath'], 6);
    if (path) return String(path).split(/[\\/]/).pop();
    const nm = nodeName(cpi.node);
    if (nm) return nm;
  }
  return nodeName(clipNode) || 'UNKNOWN';
}

/** Shallow recursive search for the first non-empty text under any of `tags` (depth-bounded). */
function findFirstText(node, tags, depth) {
  if (!node || typeof node !== 'object' || depth < 0) return null;
  for (const tag of tags) {
    const t = childText(node, tag);
    if (t) return t;
  }
  for (const k of Object.keys(node)) {
    if (k.startsWith('@_') || k === '#text') continue;
    for (const child of asArray(node[k])) {
      const found = findFirstText(child, tags, depth - 1);
      if (found) return found;
    }
  }
  return null;
}

/**
 * Record timing of a track item in either shape: Start/End directly on the
 * item (synthetic/legacy) or under its <ClipTrackItem>/<TransitionTrackItem>
 * <TrackItem> child (real Premiere 2025, E132).
 */
function itemTiming(node) {
  // A ZERO is written as ABSENCE (measured E132: the counting leader at
  // record 0 carries <End> and no <Start>), so a present End with no Start
  // means Start 0 — never "unknown".
  const norm = (t) => ({ start: t.start != null ? t.start : (t.end != null ? 0 : null), end: t.end });
  const direct = { start: childText(node, 'Start'), end: childText(node, 'End') };
  if (direct.end != null) return norm(direct);
  for (const k of Object.keys(node || {})) {
    if (!/TrackItem$/.test(k)) continue;
    const inner = asArray(node[k])[0];
    const ti = inner && asArray(inner.TrackItem)[0];
    if (ti && childText(ti, 'End') != null) return norm({ start: childText(ti, 'Start'), end: childText(ti, 'End') });
  }
  return norm(direct);
}

/**
 * Source timing + name of a real Premiere clip item: ClipTrackItem.SubClip →
 * SubClip.Clip → VideoClip/AudioClip (InPoint/OutPoint, Source) →
 * VideoMediaSource.MediaSource.Media → Media (file path). Null when the item
 * is the synthetic shape (InPoint/OutPoint on the item itself).
 */
function realClipSource(clipNode, byId) {
  const cti = asArray(clipNode.ClipTrackItem)[0];
  if (!cti) return null;
  const sub = byId.get(ref(cti, 'SubClip') || '');
  if (!sub) return null;
  const clip = byId.get(ref(sub.node, 'Clip') || '');
  const inner = clip && (asArray(clip.node.Clip)[0] || clip.node);
  const outPt = inner ? childText(inner, 'OutPoint') : null;
  // Same omitted-zero law for the source in-point.
  const inPt = inner ? (childText(inner, 'InPoint') != null ? childText(inner, 'InPoint') : (outPt != null ? 0 : null)) : null;
  let name = null;
  const srcEntry = inner && byId.get(ref(inner, 'Source') || '');
  // A NESTED SEQUENCE used as a clip (E133, measured: 3607 such items in one
  // real turnover): the clip's Source is a Video/AudioSequenceSource whose
  // SequenceSource.Sequence references another Sequence object.
  if (srcEntry && /SequenceSource$/.test(srcEntry.tag)) {
    const ss = asArray(srcEntry.node.SequenceSource)[0];
    const nestedId = ss ? ref(ss, 'Sequence') : null;
    const nested = nestedId ? byId.get(nestedId) : null;
    if (nested && nested.tag === 'Sequence') {
      return { inPt, outPt, name: nodeName(nested.node) || 'NESTED', nestedSequence: nested };
    }
  }
  const ms = srcEntry && asArray(srcEntry.node.MediaSource)[0];
  const media = ms && byId.get(ref(ms, 'Media') || '');
  let generator = false;
  if (media) {
    const path = findFirstText(media.node, ['ActualMediaFilePath', 'FilePath', 'RelativePath'], 6);
    // A synthetic Premiere item (Universal Counting Leader, Black Video, colour
    // matte…) has NO file: its Media writes a bare numeric id as the path and
    // carries the human name in <Title> (E141, measured: FilePath 1279607108 /
    // Title "Universal Counting Leader"). Name it by the title and tag it a
    // generator so a changelist pairs it with the online cut's generator by
    // NAME instead of reporting a numeric id replaced.
    const title = findFirstText(media.node, ['Title'], 3);
    if (path && /^\d+$/.test(String(path).trim()) && title) { name = String(title); generator = true; }
    else if (path) name = String(path).split(/[\\/]/).pop();
  }
  if (!name) {
    const master = byId.get(ref(sub.node, 'MasterClip') || '');
    name = (master && nodeName(master.node)) || nodeName(sub.node) || null;
  }
  // Clip > Speed/Duration > Reverse Speed writes <PlayBackwards>true</PlayBackwards> and keeps
  // In < Out, both measured from the END of the media (In 300 s on a 1000 s file is the shot
  // 700 s in). The media's length is the source's <OriginalDuration>. Without it the window
  // cannot be placed, and the caller says so.
  const playBackwards = inner ? String(childText(inner, 'PlayBackwards')).toLowerCase() === 'true' : false;
  const odRaw = srcEntry ? childText(srcEntry.node, 'OriginalDuration') : null;
  const mediaDurationTicks = odRaw != null && Number.isFinite(Number(odRaw)) && Number(odRaw) > 0 ? Number(odRaw) : null;
  return { inPt, outPt, name, generator, playBackwards, mediaDurationTicks };
}

function clipEvent(clipNode, byId, track, fps, index) {
  const timing = itemTiming(clipNode);
  const real = realClipSource(clipNode, byId);
  const start = timing.start;
  const end = timing.end;
  let inPt = real && real.inPt != null ? real.inPt : childText(clipNode, 'InPoint');
  let outPt = real && real.outPt != null ? real.outPt : childText(clipNode, 'OutPoint');
  if (inPt == null && outPt != null) inPt = 0; // a zero is written as absence
  // Reverse Speed (PlayBackwards): mirror the end-relative In/Out into head-relative media
  // positions and express it the way a geometric reverse is expressed (in > out), so every
  // reader below — speed, srcIn/srcOut, the raw ticks — sees one convention.
  const flaggedReverse = Boolean(real && real.playBackwards);
  let reverseOriginUnknown = false;
  if (flaggedReverse) {
    const d = real.mediaDurationTicks;
    if (d != null && Number.isFinite(ticksOf(inPt)) && Number.isFinite(ticksOf(outPt))) {
      const a = d - Number(inPt);
      const b = d - Number(outPt);
      inPt = a; // plays FROM here (later in the media)…
      outPt = b; // …back to here
    } else {
      reverseOriginUnknown = true;
    }
  }
  const recIn = ticksToFrames(start, fps);
  const recOut = ticksToFrames(end, fps);
  const srcIn = ticksToFrames(inPt, fps);
  const srcOut = ticksToFrames(outPt, fps);
  // Speed from tick geometry: |source span| / |timeline span|. Reverse when in > out.
  let speed = 100;
  let reverse = false;
  const srcSpan = ticksOf(outPt) - ticksOf(inPt);
  const recSpan = ticksOf(end) - ticksOf(start);
  if (Number.isFinite(srcSpan) && Number.isFinite(recSpan) && recSpan !== 0) {
    speed = +(Math.abs(srcSpan / recSpan) * 100).toFixed(2);
    reverse = srcSpan < 0;
  }
  if (flaggedReverse) reverse = true;
  return {
    index,
    track,
    source: (real && real.name) || resolveSourceName(clipNode, byId),
    ...(real && real.nestedSequence ? { __nested: real.nestedSequence } : {}),
    ...(real && real.generator ? { generatorName: real.name } : {}),
    srcIn: reverse ? srcOut : srcIn,
    srcOut: reverse ? srcIn : srcOut,
    recIn,
    recOut,
    speed,
    reverse,
    transition: null,
    fps,
    // Raw tick positions (254,016,000,000/s), kept because srcIn/srcOut above are
    // rounded to SEQUENCE frames: on 29.97 media in a 23.976 sequence that rounding can
    // move a source in-point by ~0.6 of a media frame. Convert ticks at the MEDIA's rate.
    ...(Number.isFinite(ticksOf(reverse ? outPt : inPt)) ? { srcInTicks: Number(reverse ? outPt : inPt) } : {}),
    ...(Number.isFinite(ticksOf(reverse ? inPt : outPt)) ? { srcOutTicks: Number(reverse ? inPt : outPt) } : {}),
    ...(flaggedReverse ? { playBackwards: true } : {}),
    // A PlayBackwards clip whose media length is unknown: srcIn/srcOut are still Premiere's
    // END-relative numbers, so they are NOT head-relative positions. Say so; never place it.
    ...(reverseOriginUnknown ? { reverseOriginUnknown: true } : {}),
    // No in or out point in the file: the speed above is the default, not a reading.
    ...(Number.isFinite(srcSpan) ? {} : { sourceRangeUnknown: true }),
  };
}

/**
 * One count for a whole document. The depth guard alone does not bound a walk: sequences that
 * each use the next one ten times reach 10^8 clips from a few kilobytes of XML.
 */
function eventBudget() {
  const { LimitError, LIMITS } = boundedRead;
  let left = LIMITS.timelineEvents;
  return () => {
    left -= 1;
    if (left < 0) {
      throw new LimitError(
        'the .prproj file', 'timelineEvents',
        `more than ${LIMITS.timelineEvents} timeline items once its nested sequences are flattened`, LIMITS.timelineEvents,
      );
    }
  };
}

function walkSequence(seqEntry, byId, spend, dropped, depth = 0, seen = new Set()) {
  const fps = deriveFps(seqEntry.node, byId);
  const events = [];
  let idx = 1;
  const seqKey = String(seqEntry.node['@_ObjectUID'] ?? seqEntry.node['@_ObjectID'] ?? '');
  const seenHere = new Set(seen);
  if (seqKey) seenHere.add(seqKey);
  // Two sequence shapes (E132): the synthetic/legacy one lists tracks under
  // <VideoTracks>/<AudioTracks>; a real Premiere 2025 project lists
  // <TrackGroups> whose <Second> references a VideoTrackGroup /
  // AudioTrackGroup carrying <TrackGroup><Tracks><Track ObjectURef>.
  const trackLists = [];
  for (const [container, trackKind] of [['VideoTracks', 'V'], ['AudioTracks', 'A']]) {
    const refs = asArray(seqEntry.node[container]?.Track);
    if (refs.length) trackLists.push({ trackKind, refs });
  }
  for (const tg of asArray(seqEntry.node.TrackGroups?.TrackGroup)) {
    const grp = byId.get(refId(asArray(tg.Second)[0]));
    if (!grp) continue;
    const trackKind = /^Audio/.test(grp.tag) ? 'A' : /^Video/.test(grp.tag) ? 'V' : null;
    if (!trackKind) continue;
    const refs = asArray(grp.node.TrackGroup?.Tracks?.Track);
    if (refs.length) trackLists.push({ trackKind, refs });
  }
  // Lanes number per kind in track order — V, V2, V3 … / A, A2 … — like
  // every other parser (E109/E135): labelling every track 'V'/'A' stacked
  // 687 of 741 real sequences' cuts onto one lane (4631 overlapping pairs).
  const laneCount = { V: 0, A: 0 };
  for (const { trackKind, refs: trackRefs } of trackLists) {
    for (const tref of trackRefs) {
      const tEntry = byId.get(refId(tref));
      if (!tEntry) { drop(dropped, { kind: 'track', track: trackKind, reason: 'the project refers to a track that is not in the file' }); continue; }
      laneCount[trackKind] += 1;
      const laneNum = laneCount[trackKind];
      const trackLabel = laneNum === 1 ? trackKind : `${trackKind}${laneNum}`;
      // Real Premiere 2025 keeps a track's TRANSITIONS in a separate list,
      // ClipTrack.TransitionItems (E134, measured: 2 video + 1 audio on the
      // reel — none reached the parser from ClipItems alone).
      const itemRefs = asArray(tEntry.node.TrackItems?.TrackItem).concat(
        asArray(tEntry.node.ClipTrack?.ClipItems?.TrackItems?.TrackItem),
        asArray(tEntry.node.ClipItems?.TrackItems?.TrackItem),
        asArray(tEntry.node.ClipTrack?.TransitionItems?.TrackItems?.TrackItem),
        asArray(tEntry.node.TransitionItems?.TrackItems?.TrackItem),
      );
      const transitions = [];
      const clipEvents = [];
      for (const iref of itemRefs) {
        spend();
        const cEntry = byId.get(refId(iref));
        if (!cEntry) {
          drop(dropped, { kind: 'track item', track: trackLabel, reason: 'the project refers to a clip that is not in the file' });
          continue;
        }
        if (/ClipTrackItem$/.test(cEntry.tag)) {
          const ev = clipEvent(cEntry.node, byId, trackLabel, fps, idx++);
          if (ev.recIn == null || ev.recOut == null) {
            drop(dropped, { kind: 'clip', name: ev.source, track: trackLabel, reason: 'it has no position in the sequence' });
            continue;
          }
          const nested = ev.__nested;
          delete ev.__nested;
          const nestedKey = nested ? String(nested.node['@_ObjectUID'] ?? nested.node['@_ObjectID'] ?? '') : '';
          if (nested && depth < 8 && !seenHere.has(nestedKey)) {
            // Defer the FLATTEN (E133/E135): expanded after every parent lane
            // is known, so a nested block's inner lanes can first-fit above
            // whatever the parent already stacks there — two nested
            // sequences on different parent lanes each bring their own inner
            // lanes, and a fixed offset collides (measured: 7615 overlapping
            // pairs on the reels project).
            ev.__nestedExpand = { nested, laneNum, trackKind, seenHere };
            clipEvents.push(ev);
            continue;
          }
          if (nested) ev.compound = ev.source; // cycle/depth guard: keep it as a named compound hole
          clipEvents.push(ev);
        } else if (/Transition/.test(cEntry.tag)) {
          const ti = itemTiming(cEntry.node);
          const dur = ticksToFrames(Number(ti.end) - Number(ti.start), fps);
          // Real shape carries the type and the fade semantics on the item
          // (E134): DisplayName/MatchName name the effect; HasOutgoingClip
          // false = a fade-IN from black/silence, HasIncomingClip false = a
          // fade-OUT — the BL synthesis below keys on the missing neighbour.
          const tti = asArray(cEntry.node.TransitionTrackItem)[0] || {};
          const type = childText(tti, 'DisplayName') || childText(tti, 'MatchName') || childText(cEntry.node, 'DisplayName') || null;
          transitions.push({ recIn: ticksToFrames(ti.start, fps), duration: dur || 0, type });
        } else {
          const ti = itemTiming(cEntry.node);
          drop(dropped, {
            kind: 'track item', name: cEntry.tag, track: trackLabel,
            recIn: ticksToFrames(ti.start, fps), recOut: ticksToFrames(ti.end, fps), reason: 'not a clip or a transition',
          });
        }
      }
      // Attach each transition to the INCOMING clip whose record-in falls
      // inside its span — Premiere stores the explicit record span, so
      // recStart carries it and the bridge reproduces the editor's actual
      // alignment (the old exact-start match silently dropped every
      // centered transition). A span with no outgoing clip is a fade-IN,
      // one with no incoming a fade-OUT — both synthesize BL legs for the
      // bridge's black machinery (E91-E96).
      for (const tr of transitions) {
        const end = tr.recIn + tr.duration;
        const trans = { type: tr.type || 'dissolve', duration: tr.duration, recStart: tr.recIn };
        const incoming = clipEvents.find((e) => e.recIn > tr.recIn - 1 && e.recIn <= end);
        if (incoming) {
          incoming.transition = trans;
          const outgoing = clipEvents.find((e) => e !== incoming && e.recOut > tr.recIn - 1 && e.recOut <= end);
          if (!outgoing) {
            clipEvents.push({ index: idx++, track: trackLabel, source: 'BL', srcIn: 0, srcOut: 0, recIn: incoming.recIn, recOut: incoming.recIn, speed: 100, reverse: false, transition: null, fps });
          }
        } else {
          const outgoing = clipEvents.find((e) => e.recOut > tr.recIn - 1 && e.recOut <= end);
          if (outgoing) {
            clipEvents.push({ index: idx++, track: trackLabel, source: 'BL', srcIn: 0, srcOut: 0, recIn: outgoing.recOut, recOut: outgoing.recOut, speed: 100, reverse: false, transition: trans, fps });
          } else {
            drop(dropped, { kind: 'transition', name: trans.type, track: trackLabel, recIn: tr.recIn, recOut: end, reason: 'no clip starts or ends inside it' });
          }
        }
      }
      events.push(...clipEvents);
    }
  }
  return expandNestedPlaceholders(events, byId, fps, depth, spend, dropped);
}

/**
 * One cut of a nested sequence, as the clip `ev` that uses the sequence plays it: cut to the used
 * window, at the two speeds combined, in the parent's frames. Null when the window misses it.
 */
function placeNested(e, ev, fps, dropped) {
  const rate = fps / (e.fps || fps); // both are real time, so the true rates, not the timecode bases
  const use = Math.abs(ev.speed) / 100;
  const winStart = ev.srcIn ?? 0;
  const winEnd = winStart + (ev.recOut - ev.recIn) * use;
  const inner = { speed: e.speed, reverse: e.reverse, srcIn: e.srcIn * rate, srcOut: e.srcOut * rate };
  const from = e.recIn * rate, to = e.recOut * rate;
  const head = Math.max(0, winStart - from), tail = Math.max(0, to - winEnd);
  if (to - tail <= from + head) return null;
  const at = (frame) => (ev.reverse ? ev.recOut - (frame - winStart) / use : ev.recIn + (frame - winStart) / use);
  const [recIn, recOut] = [at(from + head), at(to - tail)].sort((a, b) => a - b).map(Math.round);
  if (recOut <= recIn) return null;
  const out = { ...e, recIn, recOut, fps, speed: +(e.speed * use).toFixed(2), reverse: e.reverse !== ev.reverse, fromCompound: ev.source };
  if (e.srcIn != null && e.srcOut != null) {
    const src = trimSource(inner, head, tail);
    out.srcIn = Math.round(src.srcIn);
    out.srcOut = Math.round(src.srcOut);
  }
  if (e.srcInTicks != null && e.srcOutTicks != null && (head || tail)) {
    const perFrame = TICKS_PER_SECOND / fps;
    const src = trimSource({ ...inner, srcIn: e.srcInTicks, srcOut: e.srcOutTicks }, head * perFrame, tail * perFrame);
    out.srcInTicks = Math.round(src.srcIn);
    out.srcOutTicks = Math.round(src.srcOut);
  }
  if (e.transition) {
    if (head || ev.reverse) {
      drop(dropped, {
        kind: 'transition', name: e.transition.type, track: ev.track, recIn, recOut,
        reason: ev.reverse ? `inside ${ev.source}, which plays backwards` : `cut off by the part of ${ev.source} that is used`,
      });
      out.transition = null;
    } else {
      out.transition = { ...e.transition, duration: Math.round((e.transition.duration * rate) / use) };
      if (e.transition.recStart != null) out.transition.recStart = Math.round(at(e.transition.recStart * rate));
    }
  }
  return out;
}

/**
 * Flatten every deferred nested-sequence placeholder into the parent record
 * time (E133/E135). Inner lanes land on the parent's lane and the lanes above
 * it, shifted up by the smallest offset at which none of the block's cuts
 * overlap what the parent (or an earlier block) already holds on those lanes.
 */
function expandNestedPlaceholders(events, byId, fps, depth, spend, dropped) {
  const laneOf = (t) => parseInt(String(t).replace(/\D/g, '') || '1', 10);
  const label = (kind, n) => (n === 1 ? kind : `${kind}${n}`);
  // lane label → the taken spans, in order and not overlapping, so a lookup is a binary search:
  // a project that nests the same sequence often has hundreds of thousands of spans to ask about.
  const occupancy = new Map();
  const firstEndingAfter = (spans, at) => {
    let lo = 0, hi = spans.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (spans[mid][1] > at) hi = mid; else lo = mid + 1; }
    return lo;
  };
  const occupy = (e) => {
    if (e.recIn == null || e.recOut == null) return;
    if (!occupancy.has(e.track)) occupancy.set(e.track, []);
    const spans = occupancy.get(e.track);
    let a = Math.min(e.recIn, e.recOut), b = Math.max(e.recIn, e.recOut);
    const from = firstEndingAfter(spans, a);
    let to = from;
    for (; to < spans.length && spans[to][0] < b; to += 1) { a = Math.min(a, spans[to][0]); b = Math.max(b, spans[to][1]); }
    spans.splice(from, to - from, [a, b]);
  };
  const free = (lane, a, b) => {
    const spans = occupancy.get(lane) || [];
    const at = firstEndingAfter(spans, a);
    return at === spans.length || spans[at][0] >= b;
  };
  for (const e of events) if (!e.__nestedExpand) occupy(e);
  const out = [];
  let idx = 1;
  for (const ev of events) {
    const ph = ev.__nestedExpand;
    if (!ph) { out.push({ ...ev, index: idx++ }); continue; }
    delete ev.__nestedExpand;
    const { nested, laneNum, trackKind, seenHere } = ph;
    // A freeze of a sequence, or one whose position is unknown, has no cuts to lay out: it stays one
    // named compound.
    if (ev.speed === 0 || ev.reverseOriginUnknown) { out.push({ ...ev, index: idx++, compound: ev.source }); continue; }
    const lost = [];
    const inner = walkSequence(nested, byId, spend, lost, depth + 1, seenHere).filter((e) => e.track.charAt(0) === trackKind);
    for (const d of lost) if (!d.track || d.track.charAt(0) === trackKind) drop(dropped, { ...d, inSequence: d.inSequence || ev.source });
    const block = [];
    for (const e of inner) {
      const placed = placeNested(e, ev, fps, dropped);
      if (placed) block.push({ ...placed, __innerLane: laneOf(e.track) });
    }
    if (ev.reverse) block.sort((a, b) => a.__innerLane - b.__innerLane || a.recIn - b.recIn);
    // First-fit: the smallest upward shift at which every cut of the block finds its lane free.
    let shift = 0;
    for (; shift < 64; shift += 1) {
      if (block.every((e) => free(label(trackKind, laneNum + e.__innerLane - 1 + shift), e.recIn, e.recOut))) break;
    }
    let first = true;
    for (const e of block) {
      const placed = { ...e, index: idx++, track: label(trackKind, laneNum + e.__innerLane - 1 + shift) };
      delete placed.__innerLane;
      if (shift) placed.laneShift = shift;
      if (first && ev.transition && !placed.transition) placed.transition = ev.transition;
      first = false;
      occupy(placed);
      out.push(placed);
    }
    if (!block.length) out.push({ ...ev, index: idx++, compound: ev.source });
  }
  return out;
}

/**
 * A sequence's OWN markers (E136). Real Premiere 2025: Sequence.MarkerOwner.
 * Markers → a Markers container → <Markers><Marker><Second ObjectRef> → a
 * Marker object whose payload is a DVAMarker JSON string ({mStartTime.ticks,
 * mName, mComment, mType, mMarkerID}; a duration/end when present). The old
 * walk returned EVERY Marker object in the project on EVERY sequence, with
 * frame 0 and an empty name (1228 bogus markers per sequence on a real
 * turnover). Legacy/synthetic Marker objects (Position/Name/Comment fields)
 * are read the same way when a sequence owns them; without an owner chain a
 * sequence reports none.
 */
function markerFromObject(node, fps) {
  const raw = childText(node, 'DVAMarker');
  if (raw) {
    try {
      const m = JSON.parse(String(raw)).DVAMarker || {};
      const startTicks = m.mStartTime && m.mStartTime.ticks != null ? Number(m.mStartTime.ticks) : null;
      const endTicks = m.mEndTime && m.mEndTime.ticks != null ? Number(m.mEndTime.ticks) : null;
      const frame = startTicks != null ? ticksToFrames(startTicks, fps) : null;
      const duration = startTicks != null && endTicks != null ? Math.max(0, ticksToFrames(endTicks - startTicks, fps) || 0) : 0;
      return { frame, duration, name: m.mName || '', note: m.mComment || '', type: m.mType || 'Comment', id: m.mMarkerID || null };
    } catch {
      return null;
    }
  }
  return {
    frame: ticksToFrames(childText(node, 'Position'), fps),
    duration: ticksToFrames(childText(node, 'Duration'), fps) || 0,
    name: childText(node, 'Name') || '',
    note: childText(node, 'Comment') || '',
    type: Number(childText(node, 'MarkerType')) || 0,
    colorIndex: Number(childText(node, 'ColorIndex')) || 0,
  };
}

function collectMarkers(seqEntry, byId, fps, dropped) {
  const owner = asArray(seqEntry.node.MarkerOwner)[0];
  const container = owner ? byId.get(ref(owner, 'Markers') || '') : null;
  if (!container) return [];
  const list = asArray(container.node.Markers && container.node.Markers.Marker);
  const markers = [];
  for (const pair of list) {
    const mk = byId.get(refId(asArray(pair.Second)[0]) || '');
    if (!mk || mk.tag !== 'Marker') continue;
    const m = markerFromObject(mk.node, fps);
    if (m && m.frame != null) markers.push(m);
    else drop(dropped, { kind: 'marker', name: m?.name || '', reason: 'its position is missing or unreadable' });
  }
  return markers.sort((a, b) => a.frame - b.frame);
}

function sequenceEntries(byId) {
  const seqs = [];
  for (const entry of byId.values()) if (entry.tag === 'Sequence') seqs.push(entry);
  return seqs;
}

/**
 * Parse a .prproj into per-sequence structure.
 * @returns {{projectVersion:number|null, sequences:Array<{id,name,fps,eventCount,events,markers,dropped}>, mediaPaths:string[]}}
 */
export function parsePrprojDoc(pathOrBuffer) {
  const xml = readPrprojXml(pathOrBuffer);
  const { byId, projectVersion } = indexObjects(xml);
  const spend = eventBudget();
  const sequences = sequenceEntries(byId).map((entry) => {
    const fps = deriveFps(entry.node, byId);
    const dropped = [];
    const events = walkSequence(entry, byId, spend, dropped);
    return {
      id: String(entry.node['@_ObjectID'] ?? entry.node['@_ObjectUID']),
      name: nodeName(entry.node) || `Sequence ${entry.node['@_ObjectID'] ?? entry.node['@_ObjectUID']}`,
      fps,
      eventCount: events.length,
      events,
      markers: collectMarkers(entry, byId, fps, dropped),
      dropped,
    };
  });
  const mediaPaths = [...new Set(collectMediaPaths(byId))].sort();
  return { projectVersion, sequences, mediaPaths };
}

function collectMediaPaths(byId) {
  const paths = [];
  for (const { node } of byId.values()) {
    for (const tag of ['ActualMediaFilePath', 'FilePath']) {
      const t = childText(node, tag);
      if (t) paths.push(String(t));
    }
  }
  return paths;
}

/** One sequence's normalized events (mirrors parseEDL/parseOTIO output); `pick` chooses when several hold any. */
export function parsePrproj(pathOrBuffer, pick = {}) {
  return pickSequence(parsePrprojDoc(pathOrBuffer).sequences, pick)?.events ?? [];
}

/** Enumerate sequences for the picker. */
export function listPrprojSequences(pathOrBuffer) {
  const { sequences } = parsePrprojDoc(pathOrBuffer);
  return sequences.map((s, index) => ({ id: s.id, name: s.name, eventCount: s.eventCount, index }));
}
