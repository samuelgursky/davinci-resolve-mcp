/**
 * ffmpeg sampler adapter for frame-QC (Phase 9 wiring). Builds the two injected
 * samplers qcSnapshot expects, from real media:
 * sampleReference(cut) — the reference render at the cut's QC record frame (the record
 * start, or the first frame clear of a transition window — E107), burn-in masked.
 * sampleConform(cut) — the highres source at the matching QC source frame, scaled by the
 * corrected zoom and centre-cropped to the sequence frame (the picture Resolve
 * shows). Residual pan is left to classify's findOffset → OFFSET (still flagged).
 *
 * Needs system ffmpeg on PATH + the optional `sharp` dep (decodeGrayNormalized). Pure
 * IO — the comparison/orchestration lives in qc-frame.mjs.
 */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const metrics = require('../vendor/conform-qc/compare/metrics.js');
const ff = require('../vendor/ffmpeg-filter.js');
const { ffmpegInput, MEDIA_FILE_UNUSABLE } = require('../vendor/local-media.js');

// Shared with the conform.qc schema, which checks the same ranges before anything runs.
export const DIMENSION = Object.freeze({ min: 1, max: 32768, integer: true });
export const FPS = Object.freeze({ min: 1, max: 1000 });
export const REF_OFFSET = Object.freeze({ min: -10_000_000, max: 10_000_000, integer: true });
const MAX_SCALED = 4 * DIMENSION.max;

function grab(src, label, sec, out, vf, ffmpegPath) {
  const a = ['-nostdin', '-v', 'error', '-y', '-ss', sec.toFixed(3), ...ffmpegInput(src, label), '-frames:v', '1'];
  if (vf) a.push('-vf', vf);
  a.push(out);
  const r = spawnSync(ffmpegPath || 'ffmpeg', a, { timeout: 60000 });
  // Without ffmpeg every cut would read as offline.
  if (r.error && r.error.code === 'ENOENT') throw Object.assign(new Error('conform.qc run needs ffmpeg on PATH; it was not found'), { code: 'FFMPEG_MISSING' });
  return r.status === 0 && fs.existsSync(out);
}

/**
 * opts: { referenceMovie, mediaMap?:{basename:path}, refOffset=0, fps=24, seqW, seqH,
 * hrW, hrH, decodeW=1200, decodeH=720, ffmpegPath?, tmpDir?, burnInRegions? }
 * Returns { sampleConform, sampleReference, mask, settings, width, height }. `settings` is every
 * number that shapes a sampled frame, defaults filled in; qcSnapshot keys its cache by it.
 */
export function makeSamplers(opts = {}) {
  const dim = (field, fallback) => ff.number(opts[field] === undefined ? fallback : opts[field], { field, ...DIMENSION });
  const DW = dim('decodeW', 1200);
  const DH = dim('decodeH', 720);
  const seqW = dim('seqW');
  const seqH = dim('seqH');
  const hrW = dim('hrW');
  const hrH = dim('hrH');
  const fps = ff.number(opts.fps === undefined ? 24 : opts.fps, { field: 'fps', ...FPS });
  const refOffset = ff.number(opts.refOffset === undefined ? 0 : opts.refOffset, { field: 'refOffset', ...REF_OFFSET });
  const { decodeGrayNormalized } = require('../vendor/conform-qc/compare/decode.js'); // lazy → sharp
  // Absolute, so the output path ffmpeg reads positionally can never start with '-'.
  // Always a new folder: ffmpeg -y would write over, or through, whatever tmpDir already holds.
  const parent = path.resolve(opts.tmpDir || os.tmpdir());
  fs.mkdirSync(parent, { recursive: true });
  const tmp = fs.mkdtempSync(path.join(parent, 'qc-sample-'));
  const mask = metrics.buildBurnInMask(DW, DH, opts.burnInRegions);
  let n = 0;

  const sampleReference = async (cut) => {
    const recFrame = cut.qc_record_frame ?? cut.record_start;
    if (recFrame == null) return null;
    const frame = recFrame + refOffset;
    const p = path.join(tmp, `ref-${n}.png`);
    try {
      if (!grab(opts.referenceMovie, 'referenceMovie', frame / fps, p, ff.filter('scale', [DW, DH]), opts.ffmpegPath)) return null;
    } catch (e) {
      // A URL here would otherwise read as "no reference frame" on every cut.
      if (e.code !== MEDIA_FILE_UNUSABLE) throw e;
      return null;
    }
    // classify()/referenceIsBlank() consume a raw Float64Array — unwrap the decode result.
    return (await decodeGrayNormalized(p, { width: DW, height: DH })).data;
  };

  const sampleConform = async (cut) => {
    const src = (opts.mediaMap && opts.mediaMap[cut.source_basename]) || cut.source_path;
    const srcFrame = cut.qc_source_frame ?? cut.oracle_source_frame;
    if (!src || srcFrame == null) return null;
    const zoom = cut.scale_corrected != null ? cut.scale_corrected / 100 : 1;
    const H = Math.round(seqH * zoom);
    const W = Math.round(H * (hrW / hrH));
    // A scale read from the lineage db that is not a usable zoom cannot be sampled.
    if (!(H >= 1 && W >= 1 && H <= MAX_SCALED && W <= MAX_SCALED)) return null;
    const vf = ff.chain([
      ff.filter('scale', [W, H]),
      ff.filter('crop', [seqW, seqH, ff.text(`(iw-${seqW})/2`), ff.text(`(ih-${seqH})/2`)]),
      ff.filter('scale', [DW, DH]),
    ]);
    const p = path.join(tmp, `conf-${n++}.png`);
    try {
      if (!grab(src, 'source', srcFrame / fps, p, vf, opts.ffmpegPath)) return null;
    } catch (e) {
      if (e.code === 'FFMPEG_MISSING') throw e;
      return null; // not a usable local file: this cut has no source picture
    }
    // classify() consumes a raw Float64Array — unwrap the decode result.
    return (await decodeGrayNormalized(p, { width: DW, height: DH })).data;
  };

  const settings = { decodeW: DW, decodeH: DH, seqW, seqH, hrW, hrH, fps, refOffset };
  return { sampleConform, sampleReference, mask, settings, width: DW, height: DH, tmpDir: tmp };
}
