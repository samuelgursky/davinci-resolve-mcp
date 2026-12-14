/**
 * Cluster M — media_inventory (ffprobe) + sync (TC/waveform). Turns cards/turnovers into a
 * manifest and a consistency report; pairs picture↔sound by timecode with drift + MOS flags.
 *
 * media_inventory: fps/codec/colorspace/TC/audio per file + consistency (mixed fps, wrong-space
 *   metadata, card-sequence gaps). Deps: ffprobe (peer).
 * sync: TC-based picture↔sound pairing with per-take offset, long-take drift, and MOS flags.
 *   PURE over a supplied metadata list (fps + TC in/out); waveform-correlation refinement is a
 *   documented follow-up (offset from TC is the deterministic core, honest about its scope).
 *
 * No Resolve, no LLM.
 */
import path from 'node:path';
import { probeMedia } from './ffprobe-media.mjs';

// ── timecode ───────────────────────────────────────────────────────────
/** "HH:MM:SS:FF" (or ';' DF) → integer frames at fps. Returns null if unparseable. */
export function tcToFrames(tc, fps) {
  if (typeof tc !== 'string' || !fps) return null;
  const raw = tc.trim();
  const m = /^(\d{1,2}):(\d{2}):(\d{2})[:;](\d{2,3})$/.exec(raw);
  if (!m) return null;
  const [, h, mm, s, f] = m.map(Number);
  // Nominal-base counting, matching framesToTc below and Resolve's own
  // GetStartFrame (measured, Studio 19.1.3.7) — the exact-rate product made
  // the tc->frames->tc round trip asymmetric at NTSC rates.
  const nominal = Math.round(fps);
  let frames = (h * 3600 + mm * 60 + s) * nominal + f;
  // Only the 30-based rates can drop; elsewhere a semicolon drops nothing.
  const dropped = { 30: 2, 60: 4, 120: 8 }[nominal] || 0;
  if (dropped && raw.includes(';')) {
    const totalMinutes = h * 60 + mm;
    frames -= dropped * (totalMinutes - Math.floor(totalMinutes / 10));
  }
  return frames;
}

const dropsFrames = (tc, fps) => String(tc).includes(';') && [30, 60, 120].includes(Math.round(fps));

/**
 * The frame count another clock shows at the timecode `tc`. "Same timecode, same moment" holds
 * across clocks that number frames differently: 14:30 is 1566000 frames at 29.97 and 1564434 at
 * 29.97 drop-frame.
 */
function tcOnClock(tc, fps, clockFps, clockDrops) {
  const own = tcToFrames(tc, fps);
  const nominal = Math.round(fps);
  const clockNominal = Math.round(clockFps);
  if (own == null || (nominal === clockNominal && dropsFrames(tc, fps) === clockDrops)) return own;
  const [h, m, s, f] = tc.trim().split(/[:;]/).map(Number);
  const minutes = h * 60 + m;
  let count = (f * clockNominal) / nominal;
  let skipped = 0;
  if (clockDrops) {
    const perMinute = clockNominal / 15;
    if (s === 0 && minutes % 10) count = Math.max(count, perMinute); // that minute's first label
    skipped = perMinute * (minutes - Math.floor(minutes / 10));
  }
  return Math.round((minutes * 60 + s) * clockNominal + count - skipped);
}

export function framesToTc(frames, fps) {
  if (!fps) return null;
  const fpsI = Math.round(fps);
  if (frames < 0) return `-${framesToTc(-frames, fps)}`;
  const f = frames % fpsI;
  const totalSec = Math.floor(frames / fpsI);
  const s = totalSec % 60;
  const mm = Math.floor(totalSec / 60) % 60;
  const h = Math.floor(totalSec / 3600);
  const p2 = (n) => String(n).padStart(2, '0');
  return `${p2(h)}:${p2(mm)}:${p2(s)}:${p2(f)}`;
}

// ── media_inventory ────────────────────────────────────────────────────
// Reel/clip parse for card-gap detection, e.g. A001C012, A001_C012, A001 C012.
const REEL_CLIP_RE = /([A-Z]\d{2,3})[_ ]?C(\d{2,4})/i;

/**
 * @param {Array<{id?:string, path:string, expectedColorspace?:string}>} files
 * @param {{ffprobe?:string}} [opts]
 */
export function mediaInventory(files, opts = {}) {
  const items = [];
  const skipped = [];
  for (const f of files) {
    const p = typeof f === 'string' ? f : f.path;
    let probe = null;
    let reason = 'unreadable / not media';
    try {
      probe = probeMedia(p, opts);
    } catch (e) {
      // One path that is not a local file must not end the inventory.
      if (e.code !== 'MEDIA_INPUT_REFUSED' && e.code !== 'OPTION_LIKE_PATH_REFUSED') throw e;
      reason = e.message;
    }
    if (!probe) {
      skipped.push({ path: p, reason });
      continue;
    }
    const v = probe.video || {};
    const a0 = (probe.audio || [])[0] || {};
    items.push({
      id: (typeof f === 'object' && f.id) || path.basename(p),
      name: path.basename(p),
      fps: v.fps || null,
      codec: v.codec || null,
      width: v.width || null,
      height: v.height || null,
      colorTransfer: v.colorTransfer || null,
      colorPrimaries: v.colorPrimaries || null,
      colorMatrix: v.colorMatrix || null,
      timecode: probe.format.timecode || null,
      audioChannels: (probe.audio || []).reduce((n, a) => n + (a.channels || 0), 0),
      audioSampleRate: a0.sampleRate || null,
      duration: probe.format.duration,
      expectedColorspace: (typeof f === 'object' && f.expectedColorspace) || null,
    });
  }
  // Consistency.
  const distinct = (key) => [...new Set(items.map((i) => i[key]).filter((x) => x != null))];
  const fpsSet = distinct('fps');
  const warnings = [];
  if (fpsSet.length > 1) warnings.push(`mixed frame rates across cards: ${fpsSet.join(', ')}`);
  for (const it of items) {
    if (it.expectedColorspace && it.colorTransfer && it.colorTransfer !== 'unknown' && it.colorTransfer.toLowerCase() !== it.expectedColorspace.toLowerCase())
      warnings.push(`${it.name}: color transfer '${it.colorTransfer}' ≠ expected '${it.expectedColorspace}'`);
    if (it.audioChannels === 0) warnings.push(`${it.name}: no audio channels (MOS?)`);
  }
  // Card-sequence gaps.
  const byReel = new Map();
  for (const it of items) {
    const m = REEL_CLIP_RE.exec(it.name);
    if (!m) continue;
    const reel = m[1].toUpperCase();
    const clip = Number(m[2]);
    if (!byReel.has(reel)) byReel.set(reel, []);
    byReel.get(reel).push(clip);
  }
  const cardGaps = [];
  for (const [reel, nums] of byReel) {
    nums.sort((a, b) => a - b);
    const missing = [];
    for (let n = nums[0]; n <= nums[nums.length - 1]; n++) if (!nums.includes(n)) missing.push(n);
    if (missing.length) cardGaps.push({ reel, present: nums, missing });
  }
  if (cardGaps.length) warnings.push(`card-sequence gaps: ${cardGaps.map((g) => `${g.reel}[${g.missing.join(',')}]`).join(' ')}`);

  return {
    count: items.length,
    items,
    consistency: { frameRates: fpsSet, codecs: distinct('codec'), colorTransfers: distinct('colorTransfer'), mixedFps: fpsSet.length > 1, cardGaps },
    warnings,
    skipped,
  };
}

/** The rate a clip really runs at: 23.976, 29.97 and 59.94 are short for n × 1000/1001. */
function exactRate(fps) {
  const nominal = Math.round(fps);
  return Math.abs(fps - nominal) < 0.005 ? nominal : (nominal * 1000) / 1001;
}

/** Frames from tcStart to tcEnd, or null when tcEnd does not say. An end before the start is the next day. */
function framesTo(c, start) {
  const end = tcToFrames(c.tcEnd, c.fps);
  if (end == null) return null;
  if (end >= start) return end - start;
  const day = tcToFrames(dropsFrames(c.tcEnd, c.fps) ? '24:00:00;00' : '24:00:00:00', c.fps);
  const len = end - start + day;
  return len < day / 2 ? len : null;
}

// ── sync (TC-based) ────────────────────────────────────────────────────
/**
 * Pair picture↔sound by timecode overlap; per-take offset + long-take drift + MOS flags. PURE.
 * @param {Array<{id, type:'picture'|'sound', tcStart:string, tcEnd?:string, fps:number, hasAudio?:boolean, durationFrames?:number}>} clips
 * @param {{driftToleranceFrames?:number, longTakeFrames?:number}} [opts]
 */
export function syncByTC(clips, opts = {}) {
  const driftTol = opts.driftToleranceFrames ?? 2;
  const longTake = opts.longTakeFrames ?? 3600; // ~2min @30 → "long take" where drift matters
  const pics = clips.filter((c) => c.type === 'picture');
  const sounds = clips.filter((c) => c.type === 'sound');
  // Spans are in timecode frames of `baseFps` (the picture's rate), so a sound clip at another
  // rate is compared at the same timecode, not at the same frame count.
  const spanOf = (c, base = c) => {
    const start = tcToFrames(c.tcStart, c.fps);
    if (start == null) return null;
    const len = c.durationFrames ?? framesTo(c, start);
    // Lengths are running time, so they convert by the true rates; 30 and 29.97 are not the same.
    const k = exactRate(base.fps) / exactRate(c.fps);
    const at = (n) => (k === 1 ? n : Math.round(n * k));
    const onBase = tcOnClock(c.tcStart, c.fps, base.fps, dropsFrames(base.tcStart, base.fps));
    return { start: onBase, end: len != null ? onBase + at(len) : null, len: len != null ? at(len) : null };
  };
  const pairs = [];
  const mos = [];
  const usedSound = new Set();
  for (const pic of pics) {
    const ps = spanOf(pic);
    if (pic.hasAudio === false) {
      mos.push({ id: pic.id, reason: 'flagged MOS (no sync audio)' });
      continue; // or it would take the sound of the picture it was shot beside
    }
    // Find the sound whose TC span overlaps the most.
    let best = null,
      bestOverlap = -1;
    for (const snd of sounds) {
      if (usedSound.has(snd.id)) continue;
      const ss = spanOf(snd, pic);
      if (!ps || !ss || ps.end == null || ss.end == null) continue;
      const overlap = Math.min(ps.end, ss.end) - Math.max(ps.start, ss.start);
      if (overlap > bestOverlap) {
        bestOverlap = overlap;
        best = { snd, ss };
      }
    }
    if (best && bestOverlap > 0) {
      usedSound.add(best.snd.id);
      const offsetFrames = best.ss.start - ps.start;
      // Drift: on a long take, a length mismatch beyond tol suggests clock drift / pulldown slip.
      let drift = null;
      if (ps.len != null && best.ss.len != null) {
        const lenDelta = best.ss.len - ps.len;
        const isLong = Math.max(ps.len, best.ss.len) >= longTake;
        drift = { lenDeltaFrames: lenDelta, longTake: isLong, flagged: Math.abs(lenDelta) > driftTol && isLong };
      }
      pairs.push({ picture: pic.id, sound: best.snd.id, offsetFrames, drift });
    } else {
      mos.push({ id: pic.id, reason: 'no overlapping sound found (guide-track only / MOS?)' });
    }
  }
  const unmatchedSound = sounds.filter((s) => !usedSound.has(s.id)).map((s) => s.id);
  const driftFlags = pairs.filter((p) => p.drift && p.drift.flagged).map((p) => p.picture);
  return { pairs, mos, unmatchedSound, driftFlags, note: 'TC-based pairing (deterministic). Waveform cross-correlation is a follow-up refinement.' };
}
