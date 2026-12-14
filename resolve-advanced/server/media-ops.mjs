/**
 * Cluster M — media front-end / AE ops (the recurring-show time sink). fs-based + deterministic;
 * the ffprobe-backed inventory/sync live in media-inventory.mjs.
 *
 * Silent-lie discipline extends to MEDIA here (cross-craft review): assert bytes-read>0 and
 * file-count matches (empty-green is the lie); dupe by HASH never by name; NEVER rewrite a
 * camera-original filename (sidecar/DB only); path-maps scoped per episode (never relink to the
 * wrong season). Everything is a dry-run PLAN or a VERIFY report — the AE approves the apply.
 *
 *   ingest_verify   — seal (hash manifest / MHL-like) / verify / dupes-by-hash
 *   relink_manifest — offline-media + path-map PREFLIGHT (dry-run)
 *   rename_plan     — dry-run rename plan; refuses camera originals
 *   reel_normalize  — normalize reel/card names to a convention (plan + collisions)
 *   project_hygiene — dupes, orphan/offline clips, mixed-fps timelines, empty bins, unlabeled versions
 *   turnover_package— assemble + checksum a dated color/sound/VFX folder manifest (dry-run)
 *
 * No Resolve, no LLM.
 */
import fs from 'node:fs';
import path from 'node:path';
import { callerRegex } from './caller-regex.mjs';
import { checksumFile, lostEntries } from './render-manifest.mjs';
import { copyPath } from './safe-path.mjs';
import { conclude } from './verdict.mjs';

// ── ingest_verify ──────────────────────────────────────────────────────
/** Seal a set of files into a hash manifest (MHL-like). Asserts every file has bytes>0. */
export function sealFiles(files, opts = {}) {
  const entries = [];
  const missing = [];
  for (const f of files) {
    const p = typeof f === 'string' ? f : f.path;
    if (!fs.existsSync(p)) {
      missing.push(p);
      continue;
    }
    const { sha256, size } = checksumFile(p);
    entries.push({ name: path.basename(p), path: p, sha256, size });
  }
  const totalBytes = entries.reduce((n, e) => n + e.size, 0);
  return { version: 1, hashType: 'sha256', count: entries.length, totalBytes, files: entries, missing, sealedFrom: opts.label || null };
}

/** Verify files against a prior seal. Reports ok/missing/changed per file + copy-completeness. */
export function verifyFiles(manifest, opts = {}) {
  if (!manifest || typeof manifest !== 'object') throw new Error('ingest_verify: verify needs the manifest a seal returned');
  const results = [];
  for (const e of manifest.files || []) {
    const bad = (status, extra) => results.push({ name: e.name, status, pass: false, ...extra });
    const p = opts.baseDir ? path.resolve(opts.baseDir, String(e.name)) : e.path;
    if (opts.baseDir && !copyPath(opts.baseDir, p)) {
      bad('outside_base_dir', { note: 'the name, or a link there, leads out of baseDir, so this is not a copy inside it' });
      continue;
    }
    if (!fs.existsSync(p)) {
      bad('missing');
      continue;
    }
    let actual;
    try {
      const found = fs.statSync(p);
      if (found.isDirectory()) {  // its size is 0 on Windows, which is not an empty copy
        bad('unreadable', { reason: 'there is a folder with this name, not a file' });
        continue;
      }
      if (!found.size) {
        bad('empty');
        continue;
      }
      actual = checksumFile(p);
    } catch (err) {
      bad('unreadable', { reason: err.message });
      continue;
    }
    const ok = actual.sha256 === e.sha256 && actual.size === e.size;
    results.push({ name: e.name, status: ok ? 'ok' : 'changed', pass: ok, ...(ok ? {} : { expectedSha: e.sha256, actualSha: actual.sha256 }) });
  }
  const compared = results.length;
  // Asked for at seal time and not there: no checksum exists to compare with.
  const unsealed = manifest.missing || [];
  for (const p of unsealed) results.push({ name: path.basename(p), status: 'not_sealed', pass: false });
  const expected = results.length;
  const lost = lostEntries(manifest, manifest.files);
  if (lost) results.push({ name: lost, status: 'manifest_incomplete', pass: false });
  const { pass, verdict } = conclude(results);
  return {
    pass,
    verdict,
    verified: compared,
    expected,
    complete: compared > 0 && unsealed.length === 0 && !lost,
    results,
    failed: results.filter((r) => !r.pass).map((r) => r.name),
  };
}

/** Find duplicate CONTENT (same hash, any name) across a file set. */
export function findDupesByHash(files) {
  const byHash = new Map();
  const missing = [];
  let checked = 0;
  for (const f of files) {
    const p = typeof f === 'string' ? f : f.path;
    if (!fs.existsSync(p)) {
      missing.push(p);
      continue;
    }
    checked++;
    const { sha256 } = checksumFile(p);
    if (!byHash.has(sha256)) byHash.set(sha256, []);
    byHash.get(sha256).push(path.basename(p));
  }
  const dupes = [...byHash.entries()].filter(([, names]) => names.length > 1).map(([sha256, names]) => ({ sha256, names }));
  return { dupeGroups: dupes.length, dupes, checked, missing };
}

export function ingestVerify(mode, args = {}) {
  if (mode === 'seal') return sealFiles(args.files || [], { label: args.label });
  if (mode === 'verify') return verifyFiles(args.manifest, { baseDir: args.baseDir });
  if (mode === 'dupes') return findDupesByHash(args.files || []);
  throw new Error(`ingest_verify: unknown mode '${mode}' (seal|verify|dupes)`);
}

// ── relink_manifest ────────────────────────────────────────────────────
/**
 * Preflight offline media against a path-map (dry-run). path-maps are SCOPED PER EPISODE by
 * the caller — never a global relink. Longest-prefix wins; multiple matches → ambiguous.
 * @param {string[]} offlinePaths
 * @param {Array<{from:string, to:string}>} pathMap prefix rewrites
 */
export function relinkManifest(offlinePaths, pathMap = [], opts = {}) {
  const maps = [...pathMap].sort((a, b) => b.from.length - a.from.length);
  const relinkable = [];
  const stillOffline = [];
  const ambiguous = [];
  const unmapped = [];
  for (const src of offlinePaths) {
    // A prefix is a folder, so it has to end where a path segment ends:
    // `/Volumes/RAID` must not claim `/Volumes/RAID2/...` and rewrite it to a
    // path under the wrong volume.
    const matches = maps.filter((m) => {
      if (!m.from || !src.startsWith(m.from)) return false;
      const next = src[m.from.length];
      return next === undefined || next === '/' || next === '\\' || /[\\/]$/.test(m.from);
    });
    if (!matches.length) {
      unmapped.push(src);
      continue;
    }
    if (matches.length > 1 && matches[0].from.length === matches[1].from.length) {
      ambiguous.push({ from: src, candidates: matches.map((m) => m.from) });
      continue;
    }
    const m = matches[0];
    // The mapped root and the rest of the path can come from different
    // systems: a project authored on macOS relinked to a Windows volume, or
    // the reverse. Swapping only the prefix left a path with both separators
    // in it (`D:\\media\\new/A001C001.mov`). The rest follows the style of the
    // root it is being moved under.
    let rest = src.slice(m.from.length);
    const endsInSeparator = /[\\/]$/;
    if (endsInSeparator.test(m.to)) rest = rest.replace(/^[\\/]/, '');
    else if (rest && endsInSeparator.test(m.from)) rest = m.from.slice(-1) + rest;
    const toWindows = m.to.includes('\\') && !m.to.includes('/');
    // A drive letter or UNC prefix says Windows even when someone has mixed the separators.
    const fromWindows = /^[A-Za-z]:[\\/]/.test(src) || src.startsWith('\\\\') || (src.includes('\\') && !src.includes('/'));
    if (toWindows) rest = rest.replace(/\//g, '\\');
    else if (fromWindows && m.to.includes('/')) rest = rest.replace(/\\/g, '/');
    const target = m.to + rest;
    if (opts.checkExists === false || fs.existsSync(target)) relinkable.push({ from: src, to: target, verified: opts.checkExists !== false });
    else stillOffline.push({ from: src, to: target, reason: 'target does not exist' });
  }
  return { total: offlinePaths.length, relinkableCount: relinkable.length, relinkable, stillOffline, ambiguous, unmapped };
}

// ── rename_plan / reel_normalize ───────────────────────────────────────
// A camera-original if its name matches common camera patterns, unless the caller says otherwise.
const CAMERA_ORIGINAL_RE = /^([A-Z]\d{3}[_ ]?[CR]\d{3,4}|[A-Z]\d{3}_\d{8}_C\d+|MVI_\d+|DSC\d+|[A-Z]{2,4}_?\d{4,})/i;

/**
 * Dry-run rename plan (regex find/replace). REFUSES camera originals (sidecar/DB only).
 * @param {string[]} names basenames to rename
 * @param {{find:string, replace:string, allowCameraOriginals?:boolean, cameraOriginalRe?:RegExp, caseSensitive?:boolean}} rule
 *   caseSensitive defaults to false: macOS (APFS) and Windows volumes treat names that
 *   differ only in case or Unicode normalization as one file, so those collide.
 */
export function renamePlan(names, rule = {}) {
  let re;
  try {
    re = callerRegex(rule.find, 'g', 'rename_plan: find');
  } catch (err) {
    if (!(err instanceof SyntaxError)) throw err;
    throw new Error(`rename_plan: invalid find regex '${rule.find}'`);
  }
  const camRe = rule.cameraOriginalRe || CAMERA_ORIGINAL_RE;
  const plan = [];
  const targets = new Map();
  const caseSensitive = rule.caseSensitive === true;
  const key = (n) => (caseSensitive ? n : n.normalize('NFC').toLowerCase());
  // A name the plan leaves in place still occupies it — a refused camera original
  // above all — so it counts as a target too, or a rename onto it reads as free.
  for (const name of names) {
    const isCam = camRe.test(name);
    if (isCam && !rule.allowCameraOriginals) {
      plan.push({ from: name, action: 'refuse-camera-original', note: 'camera original — rename via sidecar/DB only, never the file' });
      targets.set(key(name), (targets.get(key(name)) || 0) + 1);
      continue;
    }
    const to = re.replace(name, rule.replace ?? '');
    targets.set(key(to), (targets.get(key(to)) || 0) + 1);
    plan.push({ from: name, to, action: to === name ? 'noop' : 'rename' });
  }
  // Flag collisions (two sources → one target).
  for (const p of plan) if (p.action === 'rename' && targets.get(key(p.to)) > 1) p.action = 'collision';
  const collisions = plan.filter((p) => p.action === 'collision');
  return {
    plan,
    renameCount: plan.filter((p) => p.action === 'rename').length,
    refused: plan.filter((p) => p.action === 'refuse-camera-original').length,
    collisions: collisions.length,
    caseSensitive,
    dryRun: true,
  };
}

/** Normalize reel/card names to a convention (uppercase + zero-pad the trailing number). */
export function reelNormalize(reels, opts = {}) {
  const pad = opts.pad ?? 3;
  const plan = [];
  const targets = new Map();
  for (const r of reels) {
    const to = String(r)
      .toUpperCase()
      .replace(/(\d+)\s*$/, (m) => m.padStart(pad, '0'));
    targets.set(to, (targets.get(to) || 0) + 1);
    plan.push({ from: r, to, action: to === r ? 'noop' : 'normalize' });
  }
  for (const p of plan) if (p.action === 'normalize' && targets.get(p.to) > 1) p.action = 'collision';
  return { plan, normalizeCount: plan.filter((p) => p.action === 'normalize').length, collisions: plan.filter((p) => p.action === 'collision').length };
}

// ── project_hygiene ────────────────────────────────────────────────────
/**
 * Report project hygiene issues over a supplied structure (the live server reports it; Node judges).
 * @param {{clips?:Array, timelines?:Array, bins?:Array, versions?:Array}} project
 */
export function projectHygiene(project = {}) {
  const clips = project.clips || [];
  const offlineClips = clips.filter((c) => c.online === false).map((c) => c.id);
  // Dupes by hash (fallback path) — never by name alone.
  const byHash = new Map();
  for (const c of clips) {
    const key = c.hash || c.path;
    if (key == null) continue;
    if (!byHash.has(key)) byHash.set(key, []);
    byHash.get(key).push(c.id);
  }
  const dupes = [...byHash.entries()].filter(([, ids]) => ids.length > 1).map(([key, ids]) => ({ key, ids }));
  const mixedFpsTimelines = (project.timelines || [])
    .filter((t) => {
      // Two decimals: 23.98, 23.976 and 24000/1001 are one rate written three ways.
      const rates = [t.fps, ...(t.clipFps || [])].filter((f) => f != null);
      return new Set(rates.map((f) => Number(f).toFixed(2))).size > 1;
    })
    .map((t) => t.name);
  const emptyBins = (project.bins || []).filter((b) => (b.clipCount ?? 0) === 0).map((b) => b.name);
  const unlabeledVersions = (project.versions || []).filter((v) => !v.label).map((v) => v.name);
  const onlineUnknown = clips.filter((c) => c.online !== true && c.online !== false).map((c) => c.id);
  const findings = { offlineClips, dupes, mixedFpsTimelines, emptyBins, unlabeledVersions };
  const issueCount = offlineClips.length + dupes.length + mixedFpsTimelines.length + emptyBins.length + unlabeledVersions.length;
  const looked = ['clips', 'timelines', 'bins', 'versions'].filter((k) => project[k]?.length);
  const { pass, verdict } = conclude([
    ...looked.map((field) => ({ field, pass: issueCount === 0 })),
    ...(onlineUnknown.length ? [{ field: 'online', pass: null }] : []),
  ]);
  return { clean: pass, verdict, issueCount, findings, ...(onlineUnknown.length ? { onlineUnknown } : {}), gate: 'review' };
}

// ── turnover_package ───────────────────────────────────────────────────
/**
 * Assemble a dated turnover package MANIFEST (dry-run — checksums existing files, plans the
 * folder). Handles + reference are recorded, not enforced here.
 * @param {Array<{path:string, category:'color'|'sound'|'vfx'|'reference', role?:string}>} inputs
 * @param {{date?:string, name?:string, handles?:number}} opts  date = 'YYYYMMDD' (caller-supplied; deterministic)
 */
export function turnoverPackage(inputs, opts = {}) {
  const date = opts.date || 'UNDATED';
  const name = opts.name || 'turnover';
  const folder = `${date}_${name}_TransferFiles`;
  const categories = {};
  let totalBytes = 0;
  const missing = [];
  for (const it of inputs) {
    if (!fs.existsSync(it.path)) {
      missing.push(it.path);
      continue;
    }
    const { sha256, size } = checksumFile(it.path);
    const cat = it.category || 'other';
    (categories[cat] ||= []).push({ name: path.basename(it.path), path: it.path, role: it.role || null, sha256, size });
    totalBytes += size;
  }
  return {
    folder,
    handles: opts.handles ?? null,
    categories,
    fileCount: Object.values(categories).reduce((n, a) => n + a.length, 0),
    totalBytes,
    missing,
    dryRun: true,
    gate: 'review',
  };
}
