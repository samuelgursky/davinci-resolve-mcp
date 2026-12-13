/**
 * Variable-speed ramps written straight into a CLOSED project's Project.db (Studio 21 schema).
 *
 * A ramp made on Resolve's retime bar changes exactly two Sm2TiItem columns: MediaTimemapBA
 * (an Sm2TimeMap with protobuf keyframes) and Duration. This writes the same two, render-verified
 * on Studio 21.0.4.5 (see buildRampTimemapR21), eased speed points included (segment
 * easeFrames). Written through withProjectDbWrite: Resolve fully quit (process list),
 * unique SQLite snapshot backup, schema guards, one transaction, readback.
 */
import { randomUUID } from 'node:crypto';
import { createRequire } from 'node:module';
import { z } from 'zod';
import { openGuarded, selectTimeline, trackVectorOrder, updateOne, withProjectDbWrite } from './db-patch.mjs';
const require = createRequire(import.meta.url);
const { decodeTimemap, buildRampTimemapR21 } = require('../vendor/drp-format/media-timemap.js');

// "In" is the clip's source in-point: plain decimal, or the first field of a pipe-joined composite
// ('47|0000eaffffffef3f'). Empty reads as 0; anything else unparseable is null.
function decodeIn(v) {
  if (v === null || v === undefined || v === '') return 0;
  const head = String(v).split('|', 1)[0];
  return /^-?\d+(\.\d+)?$/.test(head) ? Number(head) : null;
}

const target = { projectDb: z.string().optional(), projectName: z.string().optional() };
const segment = z.object({
  durationFrames: z.number().int().positive(), speed: z.number().positive(),
  easeFrames: z.union([z.number().positive(), z.literal('auto')]).optional()
    .describe('ease the speed point where this segment starts ("Ease In and Out"): half-width in record frames, or auto = a third of the shorter neighbour'),
}).strict();
export const retimeSchemas = {
  list_video_items: z.object({ ...target, timeline: z.string().optional() }).strict(),
  set_speed_ramp: z.object({
    ...target,
    itemId: z.string().optional().describe('Sm2TiItem_id from list_video_items'),
    timeline: z.string().optional(), track: z.number().int().min(1).default(1), index: z.number().int().min(0).default(0),
    segments: z.array(segment).min(1).describe('record-domain pieces from the clip head, e.g. [{durationFrames:30,speed:1},{durationFrames:90,speed:0.25}]'),
    allowRetimed: z.boolean().default(false).describe('replace an existing retime (default: only an unretimed 1x clip)'),
    dryRun: z.boolean().default(false), iConfirmProjectClosed: z.boolean().optional(),
  }).strict(),
};

const COLS = ['Sm2TiItem_id', 'Name', 'Start', 'Duration', 'MediaTimemapBA', 'Sm2TiTrack_id'];
function videoItems(db, timeline) {
  const rows = db.prepare(`SELECT it.Sm2TiItem_id id, it.Name name, it.Start start, it.Duration duration,
      it.MediaTimemapBA timemap, it."In" inRaw, tr.Sm2TiTrack_id trackId, tl.Sm2Timeline_id timelineId, tl.Name timeline, sq.FrameRate fpsBlob
    FROM Sm2TiItem it JOIN Sm2TiTrack tr ON it.Sm2TiTrack_id = tr.Sm2TiTrack_id
    JOIN Sm2Sequence sq ON tr.Sequence = sq.Sm2Sequence_id
    JOIN Sm2Timeline tl ON tl.Sm2Timeline_id = sq.Sm2Timeline_id
    WHERE tr.Type = 0 ORDER BY tl.rowid, tr.rowid, CAST(it.Start AS INTEGER)`).all();
  // V1 is the first track in Resolve's own order. Without it, tracks are numbered as created and
  // `trackOrderKnown` is false wherever a timeline has more than one.
  const vector = trackVectorOrder(db, 'VideoTrackVec');
  const tracksOf = new Map();
  // Every video track counts, an empty one included.
  const all = db.prepare(`SELECT tr.Sm2TiTrack_id trackId, sq.Sm2Timeline_id timelineId FROM Sm2TiTrack tr
    JOIN Sm2Sequence sq ON tr.Sequence = sq.Sm2Sequence_id WHERE tr.Type = 0 ORDER BY tr.rowid`).all();
  for (const r of all) tracksOf.set(r.timelineId, (tracksOf.get(r.timelineId) || new Set()).add(r.trackId));
  const ordered = new Map();
  for (const [id, set] of tracksOf) {
    const ids = [...set]; const known = ids.length === 1 || !!vector && ids.every((t) => vector.has(t));
    ordered.set(id, { known, ids: known && vector ? ids.sort((a, b) => vector.get(a) - vector.get(b)) : ids });
  }
  const perTrack = new Map();
  // Rows are ordered by Start within a track, so the next row on the same track is the next clip.
  const nextStart = new Map(); const lastOnTrack = new Map();
  for (const r of rows) {
    if (lastOnTrack.has(r.trackId)) nextStart.set(lastOnTrack.get(r.trackId), Number(r.start));
    lastOnTrack.set(r.trackId, r.id);
  }
  return rows.filter((r) => timeline == null || r.timeline === timeline).map((r) => {
    const { ids, known } = ordered.get(r.timelineId);
    const idx = perTrack.get(r.trackId) || 0; perTrack.set(r.trackId, idx + 1);
    const fps = r.fpsBlob && r.fpsBlob.length >= 8 ? Buffer.from(r.fpsBlob).readDoubleLE(0) : null;
    let retime = null;
    try { retime = r.timemap ? decodeTimemap(Buffer.from(r.timemap)) : null; } catch (e) { retime = { error: e.message }; }
    return { id: r.id, name: r.name, timelineId: r.timelineId, timeline: r.timeline, track: ids.indexOf(r.trackId) + 1, trackOrderKnown: known, index: idx,
      start: Number(r.start), duration: Number(r.duration), fps, retime,
      sourceIn: decodeIn(r.inRaw), nextStart: nextStart.has(r.id) ? nextStart.get(r.id) : null };
  });
}
const summary = (t) => (!t ? null : t.error ? { error: t.error } : t.form === 'identity'
  ? { form: 'identity', sourceFrames: null, seconds: t.seconds }
  : { form: 'retimed', variable: t.variable, segments: t.segments, eases: t.eases?.map(({ recordSec, easeSec }) => ({ recordSec, easeSec })),
    sourceDurationSec: t.sourceDurationSec, recordDurationSec: t.recordDurationSec });

export async function retimeDbAction(action, args, resolveDbPath) {
  const p = retimeSchemas[action].parse(args);
  const dbPath = await resolveDbPath(p);
  if (action === 'list_video_items') {
    const db = openGuarded(dbPath, { table: 'Sm2TiItem', column: 'MediaTimemapBA' });
    try { return { items: videoItems(db, p.timeline).map((i) => ({ ...i, retime: summary(i.retime) })) }; } finally { db.close(); }
  }
  // set_speed_ramp
  if (!p.itemId && !p.timeline) throw new Error('name the clip: itemId (from list_video_items), or timeline with track and index');
  const guard = { table: 'Sm2TiItem', column: 'MediaTimemapBA', label: 'speed-ramp' };
  if (p.dryRun) {
    const db = openGuarded(dbPath, guard);
    try {
      const { plan, overlapFrames } = planRamp(db, p);
      return { dryRun: true, ...plan, ...(overlapFrames ? { wouldRefuse: `ramp would overlap the next clip by ${overlapFrames} frame(s)` } : {}) };
    } finally { db.close(); }
  }
  const { backup, ...result } = await withProjectDbWrite(dbPath, p, guard, (db) => {
    const { plan, built, end, overlapFrames } = planRamp(db, p);
    if (overlapFrames) throw new Error(`ramp would overlap the next clip on the track by ${overlapFrames} frame(s): it ends at ${end}, the next clip starts at ${plan.next.start}`);
    updateOne(db, 'UPDATE Sm2TiItem SET MediaTimemapBA=?, Duration=? WHERE Sm2TiItem_id=?',
      built.timemap, String(built.durationFrames), plan.item.id);
    const back = db.prepare('SELECT MediaTimemapBA m, Duration d FROM Sm2TiItem WHERE Sm2TiItem_id=?').get(plan.item.id);
    if (!Buffer.from(back.m).equals(built.timemap) || Number(back.d) !== built.durationFrames) throw new Error('readback mismatch');
    return { ...plan, after: summary(decodeTimemap(built.timemap)),
      note: 'Readback only. Prove timing with a render (frame-coded clip), not this result.' };
  });
  return { ...result, backup, backupPath: backup };
}

function selectItem(db, p) {
  if (p.itemId) {
    const item = videoItems(db).find((i) => i.id === p.itemId);
    if (!item) throw new Error(`no video item ${p.itemId}`);
    if (p.timeline && item.timeline !== p.timeline) throw new Error(`video item ${p.itemId} is on timeline "${item.timeline}", not "${p.timeline}"`);
    return item;
  }
  const { id } = selectTimeline(db, { timelineName: p.timeline });
  const all = videoItems(db).filter((i) => i.timelineId === id);
  if (all.some((i) => !i.trackOrderKnown)) throw new Error(`cannot read the video track order of "${p.timeline}"; pass itemId from list_video_items`);
  const item = all.find((i) => i.track === p.track && i.index === p.index);
  if (!item) throw new Error(`no video item ${p.index} on V${p.track} of "${p.timeline}"`);
  return item;
}

/** Choose the clip and build its ramp, or refuse. Reads only. */
function planRamp(db, p) {
  const names = db.prepare('PRAGMA table_info("Sm2TiItem")').all().map((c) => c.name);
  for (const c of COLS) if (!names.includes(c)) throw new Error(`unsupported schema: missing Sm2TiItem.${c}`);
  const item = selectItem(db, p);
  if (!item.fps) throw new Error('unsupported timeline FrameRate encoding');
  // The ramp is built from the media head; a windowed start has not been measured.
  if (item.sourceIn === null) throw new Error('cannot read the clip source in-point (Sm2TiItem."In"); refusing to ramp it');
  if (item.sourceIn !== 0) throw new Error(`clip is trimmed (source in-point ${item.sourceIn}); the ramp is built from the media head, so a windowed start is not supported yet`);
  if (item.retime?.error) throw new Error(`existing MediaTimemapBA does not decode: ${item.retime.error}`);
  if (item.retime?.form !== 'identity' && !p.allowRetimed) throw new Error('item is already retimed; pass allowRetimed:true to replace it');
  // Identity map = [02][(sourceFrames-1)/fps ...]: the media extent in seconds.
  const extentSec = item.retime?.form === 'identity' ? item.retime.seconds[0] : item.retime?.sourceDurationSec;
  const sourceFrames = Math.round(extentSec * item.fps) + 1;
  if (!(sourceFrames > 1)) throw new Error('cannot derive the media frame count from the existing map');
  const built = buildRampTimemapR21({ segments: p.segments, sourceFrames, fps: item.fps, uniqueId: randomUUID() });
  // A slower segment lengthens the clip; it must not run into the next clip on the track.
  const end = item.start + built.durationFrames;
  const overlapFrames = item.nextStart !== null && end > item.nextStart ? end - item.nextStart : 0;
  const plan = { item: { id: item.id, name: item.name, timeline: item.timeline, track: item.track, index: item.index },
    fps: item.fps, sourceFrames, durationFrames: built.durationFrames, sourceEndFrame: built.sourceEndFrame, eased: built.eased,
    before: { duration: item.duration, retime: summary(item.retime) }, next: { start: item.nextStart, overlapFrames } };
  return { plan, built, end, overlapFrames };
}
