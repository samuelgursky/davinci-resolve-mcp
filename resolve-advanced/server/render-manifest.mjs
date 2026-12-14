/**
 * Cluster D — render_manifest + reconcile. Build an expected-outputs manifest (checksums +
 * frame counts) BEFORE/AT render, then reconcile the actual outputs AFTER: every deliverable
 * rendered, right length, no dropped/duplicate frames (by frame-count mismatch), checksum match.
 *
 * Silent-lie discipline: a manifest entry asserts bytes-read>0; reconcile flags missing/extra/
 * size-mismatch/frame-count-mismatch rather than glossing. Black-frame-run detection is a
 * SAMPLED live follow-up (honest scope note) — this reconciles structure + checksum + count.
 *
 * Deps: node crypto (checksums, always available) + ffprobe (frame counts, peer/optional). No Resolve.
 */
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { probeMedia } from './ffprobe-media.mjs';
import { hasFfprobe } from './capabilities.mjs';
import { conclude } from './verdict.mjs';

const CHUNK = 4 * 1024 * 1024;

/** sha256 of a file, read in chunks: a master does not fit in one Buffer. Asserts bytes>0. */
export function checksumFile(file, { chunkBytes = CHUNK } = {}) {
  const st = fs.statSync(file);
  if (!st.size) throw new Error(`checksum: '${file}' is 0 bytes (empty-green silent-lie guard)`);
  const h = crypto.createHash('sha256');
  const fd = fs.openSync(file, 'r');
  try {
    const chunk = Buffer.allocUnsafe(Math.min(chunkBytes, st.size));
    let n;
    while ((n = fs.readSync(fd, chunk, 0, chunk.length, null)) > 0) h.update(chunk.subarray(0, n));
  } finally {
    fs.closeSync(fd);
  }
  return { sha256: h.digest('hex'), size: st.size };
}

/** What is missing when a manifest holds fewer (or more) entries than it was written with, or null. */
export function lostEntries(manifest, entries) {
  const have = (entries || []).length;
  return Number.isInteger(manifest.count) && manifest.count !== have ? `the manifest says ${manifest.count} file(s) and lists ${have}` : null;
}

/**
 * Build a manifest for a set of expected output files.
 * @param {Array<{name?:string, path:string, entity?:string}>} outputs
 * @param {{probeFrames?:boolean}} [opts]
 */
export function buildManifest(outputs, opts = {}) {
  const probeFrames = opts.probeFrames !== false && hasFfprobe();
  const entries = [];
  const missing = [];
  for (const o of outputs) {
    if (!fs.existsSync(o.path)) {
      missing.push({ name: o.name || path.basename(o.path), path: o.path });
      continue;
    }
    const { sha256, size } = checksumFile(o.path);
    const entry = { name: o.name || path.basename(o.path), path: o.path, entity: o.entity || null, sha256, size };
    if (probeFrames) {
      const p = probeMedia(o.path);
      if (p && p.video) {
        entry.frameCount = p.video.frameCount;
        entry.duration = p.format.duration;
        entry.fps = p.video.fps;
      }
    }
    entries.push(entry);
  }
  return { version: 1, count: entries.length, outputs: entries, missing };
}

/**
 * Reconcile a prior manifest against the actual files on disk NOW. An output that was not there
 * at build has no baseline: it must exist and hold bytes now, and is listed in withoutBaseline.
 * @param {object} manifest a buildManifest() result
 * @param {{probeFrames?:boolean, expectExtraIn?:string}} [opts]
 */
export function reconcileManifest(manifest, opts = {}) {
  const probeFrames = opts.probeFrames !== false && hasFfprobe();
  const results = [];
  for (const e of manifest.outputs || []) {
    const r = { name: e.name, path: e.path };
    if (!fs.existsSync(e.path)) {
      results.push({ ...r, status: 'missing', pass: false });
      continue;
    }
    if (!fs.statSync(e.path).size) {
      results.push({ ...r, status: 'empty', pass: false });
      continue;
    }
    const { sha256, size } = checksumFile(e.path);
    const checksumMatch = sha256 === e.sha256;
    const sizeMatch = size === e.size;
    let frameMatch = null;
    if (probeFrames && e.frameCount != null) {
      const p = probeMedia(e.path);
      const fc = p && p.video ? p.video.frameCount : null;
      frameMatch = fc === e.frameCount;
      r.frameCount = fc;
      r.expectedFrameCount = e.frameCount;
    }
    const pass = checksumMatch && sizeMatch && frameMatch !== false;
    results.push({ ...r, status: pass ? 'ok' : 'changed', pass, checksumMatch, sizeMatch, ...(frameMatch !== null ? { frameMatch } : {}) });
  }
  const withoutBaseline = [];
  for (const m of manifest.missing || []) {
    const size = fs.existsSync(m.path) ? fs.statSync(m.path).size : null;
    const status = size == null ? 'missing' : size ? 'present' : 'empty';
    if (status === 'present') withoutBaseline.push(m.name);
    results.push({ name: m.name, path: m.path, status, pass: status === 'present' });
  }
  const lost = lostEntries(manifest, manifest.outputs);
  if (lost) results.push({ name: lost, status: 'manifest_incomplete', pass: false });
  const failed = results.filter((r) => !r.pass);
  const { pass, verdict } = conclude(results);
  return {
    // A manifest that expects nothing proves nothing: that is `unknown`.
    pass,
    verdict,
    reconciled: results.length,
    failedCount: failed.length,
    withoutBaseline,
    results,
    gate: 'review',
    note: 'checksum + size + frame-count reconcile. Outputs in withoutBaseline were not there at build, so only their presence was checked. Black-frame/duplicate-run detection is a SAMPLED live follow-up, not covered here.',
  };
}
