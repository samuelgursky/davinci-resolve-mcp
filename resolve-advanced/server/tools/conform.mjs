/**
 * conform tool — conform/relink QC engine (the offline core of the conform-qc library).
 *
 * Core principle: a filename match is NOT a conform — the only truth is the frame
 * the target tool actually shows (the Oracle), compared to a reference.
 *
 * Offline (pure, no deps beyond fast-xml-parser):
 * parse_geometry — turnover XML (XMEML/FCP7) → per-clip geometry/conform fields
 * oracle_derive — clip + context → the frame Resolve will show + transform (per target)
 * list_targets — supported target tools + their frame-math
 * repair_ladder — the strategy ladder (diagnosis order) for relink repair
 * build_manifest — conformed clips → relink manifest
 * report — build a per-cut QC report
 *
 * Gated (needs optional `sharp` for brightness-robust frame compare):
 * verify — math + frame-compare verification (lazy; clear error if sharp absent)
 *
 * Frame sampling + live `clip_where` read-back (the cloud/local adapters) are NOT
 * part of this offline tool — those belong to the live Python MCP / a Resolve session.
 */

import fs from 'node:fs/promises';
import { resolveOutputPath, writeToolOutput } from '../output-root.mjs';
import path from 'node:path';
import { z } from 'zod';
import { createRequire } from 'node:module';
import { hasSharp, optionalDepMessage } from '../capabilities.mjs';

const require = createRequire(import.meta.url);
const V = '../../vendor/conform-qc';
const parse = require(`${V}/parse/index.js`);
const oracle = require(`${V}/oracle/index.js`);
const repair = require(`${V}/repair/index.js`);
const packaging = require(`${V}/packaging/index.js`);
const report = require(`${V}/report/index.js`);
const { MediaIndex } = require(`${V}/repair/media-index.js`);
const { surgicalRelink } = require(`${V}/packaging/surgical-relink.js`);
const { decodePercent, unescapeXml } = require('../../vendor/conform-qc/packaging/path-url.js');
const { analyzeMediaList } = require(`${V}/repair/media-analysis.js`);
import { locateReverseClip, writeReverseClip, calibrateK, inForTarget } from '../reverse-clip-db.mjs';
import * as lineage from '../lineage-db.mjs';
import { hostBasename } from '../host-path.mjs';

const pgScope = z
  .object({
    host: z.string().optional(),
    IpAddress: z.string().optional(),
    port: z.number().int().optional(),
    user: z.string().optional(),
    password: z.string().optional().describe('Needed unless PGPASSWORD is set in the server environment and host is its PGHOST (this machine when unset)'),
    database: z.string().optional(),
    DbName: z.string().optional(),
  })
  .optional()
  .describe('PostgreSQL connection (studio DB) instead of a SQLite projectDb');

const fixReverseSchema = z
  .object({
    projectDb: z.string().optional().describe('SQLite Project.db path (or pass postgres)'),
    postgres: pgScope,
    timelineId: z.string().optional().describe('Sm2Timeline_id (preferred)'),
    timelineName: z.string().optional(),
    mediaPathContains: z.string().describe('Source-name fragment to find the reversed clip (e.g. "A01-A03")'),
    mode: z.enum(['locate', 'fix']).default('locate'),
    itemId: z.string().optional().describe('fix: the reversed Sm2TiItem id from a locate call'),
    targetFrame: z.number().int().optional().describe('fix: desired get_source_start_frame (oracle = (masterFrames-1-endoffset)-in)'),
    K: z.number().optional().describe('fix: mirror constant (displayed = K - In); if absent, supply probeIn+displayedAtProbe, else this is a probe'),
    probeIn: z.number().int().optional().describe('fix: In set during calibration probe (default = targetFrame)'),
    displayedAtProbe: z.number().int().optional().describe('fix: the get_source_start_frame read AFTER a probe reopen (solves K)'),
    restoreReverse: z.boolean().optional().describe('fix: copy a generic reverse MediaTimemapBA blob (default true)'),
    blobSourceItemId: z.string().optional().describe('fix: override the reverse-blob source item'),
    iConfirmProjectClosed: z.boolean().optional().describe('fix: required true — close the project in Resolve first (SQLite: quit Resolve)'),
  })
  .refine((a) => a.projectDb || a.postgres, { message: 'provide projectDb or postgres' });

const parseSchema = z
  .object({
    filePath: z.string().optional().describe('Turnover file (XMEML/FCP7 XML)'),
    content: z.string().optional().describe('Turnover XML content (alternative to filePath)'),
    format: z.enum(['xmeml', 'otio', 'aaf']).optional().describe('default xmeml'),
  })
  .refine((a) => a.filePath || a.content, { message: 'provide filePath or content' });

const deriveSchema = z.object({
  clip: z.object({}).passthrough().describe('A parsed clip (geometry/conform fields)'),
  ctx: z.object({}).passthrough().describe('Context: { seqResolution, fps,... }'),
  target: z.string().optional().describe('Target tool id (default resolve)'),
});

const clipList = z.array(z.object({}).passthrough());
const manifestSchema = z.object({ conformed: z.union([clipList, z.object({ clips: clipList }).passthrough()]).describe('The conformed clips, as a list or as { clips: [...] }'), opts: z.object({}).passthrough().optional() });
const reportSchema = z.object({ meta: z.object({}).passthrough().optional(), cuts: z.array(z.object({}).passthrough()).optional() });

// Exclude markers are written with forward slashes ("/PROXY/"), and a Windows
// path joins with backslashes, so compare both sides in one separator. A
// marker may also be written with backslashes.
function isExcluded(filePath, excludeMarkers) {
  const slashPath = path.sep === '\\' ? filePath.replaceAll('\\', '/') : filePath;
  return excludeMarkers.some((marker) => slashPath.includes(marker.replaceAll('\\', '/')));
}

async function indexFootageRoots(roots, excludeMarkers) {
  // Treat every root as a filesystem path, never as an external command argument.
  // Validate the complete list before traversal so malformed roots fail closed.
  const directories = [];
  for (const root of roots) {
    if (typeof root !== 'string' || !root.length || root.startsWith('-')) {
      throw new Error(`conform.relink_scalefix: invalid footage root: ${root}`);
    }
    const directory = path.resolve(root);
    const stat = await fs.stat(directory).catch(() => null);
    if (!stat?.isDirectory()) throw new Error(`conform.relink_scalefix: invalid footage root (expected directory): ${root}`);
    directories.push(directory);
  }
  const media = [];
  const seen = new Set();
  const pending = [...directories].reverse();
  while (pending.length) {
    const directory = pending.pop();
    if (seen.has(directory)) continue;
    seen.add(directory);
    for (const entry of await fs.readdir(directory, { withFileTypes: true })) {
      const filePath = path.join(directory, entry.name);
      if (filePath.includes(`${path.sep}._`) || isExcluded(filePath, excludeMarkers)) continue;
      // Do not follow nested directory symlinks (including cycles).
      if (entry.isDirectory()) pending.push(filePath);
      else if (
        /\.(mov|mp4)$/i.test(entry.name) &&
        !seen.has(filePath) &&
        (entry.isFile() || (entry.isSymbolicLink() && (await fs.stat(filePath).catch(() => null))?.isFile()))
      ) {
        seen.add(filePath);
        media.push({ path: filePath, basename: entry.name });
      }
    }
  }
  return media;
}

export const conformTool = {
  name: 'conform',
  // Every action this tool dispatches. The server advertises these in the tool's schema and
  // names them when an unknown one is asked for; test/tool-actions.test.mjs keeps the list equal
  // to the dispatch below.
  actions: [
    'parse_geometry', 'oracle_derive', 'list_targets', 'repair_ladder', 'build_manifest', 'report',
    'analyze_media', 'relink_scalefix', 'verify', 'fix_reverse_clip', 'snapshot', 'qc',
  ],
  description:
    "Conform/relink QC engine (offline core). Actions: parse_geometry, oracle_derive, list_targets, repair_ladder, build_manifest, analyze_media (ffprobe target media → res/aspect/codec/bitdepth/fps + quality rank), relink_scalefix (surgical: repoint proxy→highres pathurls + fix the scale double-count per clip, preserving retimes/tracks/audio byte-for-byte; index MULTIPLE footage roots via footageDirs, PROXY excluded; a source links only to the one file that is the same clip — every number, letter and word equal, apart from extension, case, separators and proxy/codec words; anything less, or two files that fit equally well, stays unlinked and is offered in warnings.nearMatches; a source already as wide as the sequence is left alone, with any other file for it in warnings.fullFrameWithOtherFile; returns warnings.leftOnProxyOrTest + unresolvedSources so a source stuck on its proxy cannot slip through), report; verify (gated on optional sharp); fix_reverse_clip (LIVE DB patch — restore a reversed clip dropped on import: copy a generic reverse MediaTimemapBA blob + set the mirrored \"In\"; SQLite or PostgreSQL; project must be CLOSED, and for SQLite Resolve fully QUIT (checked); a SQLite fix is one transaction after a whole-database snapshot; locate (by timelineId, or a timelineName only one timeline has)→probe→calibrate K→apply); snapshot (sequence LINEAGE store — ingest_xml/ingest_live an editorial-or-conform XML or a live timeline into one content-hashed schema, then list/diff/show/rollback_plan, which open the store read-only; the diff is the incremental frame-QC worklist; ingest_xml reads Resolve's OWN FCP7 export: `-1` clip edges resolve to the adjacent transition's junction in record order, each cut records the transition windows its edges sit in, and a missing pproTicksIn (Resolve writes none — measured) falls back to `<in>` for the oracle frame instead of losing it, reported as resolvedEdges/unresolvedEdges/ticksAbsent); qc (comprehensive per-cut frame diff vs the reference render → MATCH/OFFSET/WRONG/REF_OFFLINE/UNREADABLE cached per snapshot and reused only while the source file, the reference file (path, size, modification time) and every setting are unchanged — `stale` counts the ones checked again, and a frame that could not be read is never remembered; fps defaults to the snapshot's own rate; each cut is compared at the first frame CLEAR of its transition windows — inside a window the reference is a blend, or black for a fade — with the source frame advanced at the cut's speed, and the result says where it sampled (sample_note); a flat/untextured frame is UNREADABLE (review), never a fake MATCH; a cut that is a FLATTENED COMPOUND (Resolve's XML writer leaves a media-less clipitem named after the compound — ingest tags is_compound) is never sampled: review with a note pointing at the OTIO export, never a false WRONG; conform frame is sampled at the oracle source frame AND scale-corrected to the edit framing before diffing, so reversed/scaled clips compare apples-to-apples; REF_OFFLINE = the reference is black/flat at that record position because the shot was offline upstream in editorial — inconclusive, NOT a conform error; op run [ffmpeg+sharp; seqW/seqH/hrW/hrH/decodeW/decodeH are whole numbers 1–32768, fps 1–1000; tmpDir, when given, must be inside the output root] / markers [red conform / yellow turnover / blue ref-offline / cyan review marker plan] / propagate [carry unchanged verdicts to a new snapshot]). Frame-math is the truth, not filename matches.",
  async handler({ action, args }) {
    if (action === 'parse_geometry') {
      const p = parseSchema.parse(args);
      const xml = p.content != null ? p.content : await fs.readFile(p.filePath, 'utf8');
      if (p.format === 'otio') return parse.parseGeometryOTIO(xml);
      if (p.format === 'aaf') return parse.parseGeometryAAF(xml);
      return parse.parseGeometry(xml);
    }
    if (action === 'oracle_derive') {
      const p = deriveSchema.parse(args);
      return oracle.derive(p.clip, p.ctx, p.target || oracle.DEFAULT_TARGET);
    }
    if (action === 'list_targets') {
      return { targets: oracle.TARGETS, default: oracle.DEFAULT_TARGET };
    }
    if (action === 'repair_ladder') {
      const p = z.object({ opts: z.object({}).passthrough().optional() }).parse(args);
      const ladder = repair.makeRepairLadder(p.opts || {});
      return {
        order: repair.DEFAULT_ORDER,
        strategies: Object.keys(repair.strategies || {}),
        ladder: typeof ladder === 'object' ? Object.keys(ladder) : ladder,
      };
    }
    if (action === 'build_manifest') {
      const p = manifestSchema.parse(args);
      return packaging.buildManifest(Array.isArray(p.conformed) ? { clips: p.conformed } : p.conformed, p.opts || {});
    }
    if (action === 'report') {
      const p = reportSchema.parse(args);
      const r = report.makeReport(p.meta || {});
      for (const cut of p.cuts || []) report.addCut(r, cut);
      return r;
    }
    if (action === 'analyze_media') {
      const p = z.object({ paths: z.array(z.string()).min(1).describe('Media file paths to probe (ffprobe)') }).parse(args);
      return { media: analyzeMediaList(p.paths) };
    }
    if (action === 'relink_scalefix') {
      const p = z
        .object({
          filePath: z.string().describe('Turnover XMEML to relink + scale-correct'),
          footageDir: z.string().optional().describe('A single high-res tree to index'),
          footageDirs: z
            .array(z.string())
            .optional()
            .describe('MULTIPLE high-res roots to index (index ALL of them — a source in a folder you forgot stays stuck on its proxy)'),
          media: z.array(z.object({ path: z.string(), basename: z.string().optional() }).passthrough()).optional(),
          sequenceWidth: z.number().describe('Sequence width, for the scale double-count fix'),
          sequenceHeight: z.number().describe('Sequence height — needed for the aspect-aware scaleToFit fix'),
          minScore: z.number().optional(),
          outPath: z.string().optional().describe('If set, write the transformed XML here'),
          indexExcludeMarkers: z
            .array(z.string())
            .optional()
            .describe('Path fragments to EXCLUDE from the footage index (default ["/PROXY/"]) so relink targets highres, not proxies'),
          proxyMarkers: z
            .array(z.string())
            .optional()
            .describe('Case-insensitive path fragments that mark a proxy/test path (default ["PROXY","TEST"]) — flagged as left-on-proxy after relink'),
        })
        .refine((a) => a.footageDir || a.footageDirs?.length || a.media, { message: 'provide footageDir, footageDirs, or media' })
        .parse(args);
      const xml = await fs.readFile(p.filePath, 'utf8');
      const excludeMarkers = p.indexExcludeMarkers || ['/PROXY/'];
      const proxyMarkers = (p.proxyMarkers || ['PROXY', 'TEST']).map((m) => m.toLowerCase());
      let media = p.media;
      if (!media) {
        const roots = p.footageDirs && p.footageDirs.length ? p.footageDirs : [p.footageDir];
        media = await indexFootageRoots(roots, excludeMarkers);
      } else {
        media = media.map((m) => ({ ...m, basename: m.basename || hostBasename(m.path) }));
      }
      const index = new MediaIndex(media);
      const res = surgicalRelink(xml, index, { sequenceWidth: p.sequenceWidth, sequenceHeight: p.sequenceHeight, minScore: p.minScore });
      if (p.outPath) p.outPath = await writeToolOutput(p.outPath, res.xml, { field: 'outPath', args });
      // Warn on any source still on a proxy/test path — the 0913 footprint: a clip
      // left unresolved (not in the index) stays stuck on its proxy pathurl.
      const pathurls = [...new Set([...res.xml.matchAll(/<pathurl>([^<]*)<\/pathurl>/g)].map((m) => decodePercent(unescapeXml(m[1]))))];
      const leftOnProxyOrTest = pathurls.filter((u) => proxyMarkers.some((mk) => u.toLowerCase().includes(mk)));
      const warnings = {
        unresolvedSources: (res.relink.unresolved || []).map((u) => u.basename || u.id),
        nearMatches: res.relink.unresolved.filter((u) => u.suggestions.length).map((u) => ({ source: u.basename, candidates: u.suggestions.map((s) => s.path) })),
        fullFrameWithOtherFile: res.relink.skipped.filter((s) => s.availableMatch).map((s) => ({ source: s.basename, available: s.availableMatch })),
        leftOnProxyOrTest,
        hasIssues: (res.relink.unresolved || []).length > 0 || leftOnProxyOrTest.length > 0,
      };
      const { xml: outXml, ...summary } = res;
      return {
        ...summary,
        warnings,
        mediaIndexed: media.length,
        indexRoots: p.media ? null : p.footageDirs || [p.footageDir],
        outPath: p.outPath || null,
        xml: p.outPath ? undefined : outXml,
      };
    }
    if (action === 'verify') {
      if (!hasSharp()) throw new Error(optionalDepMessage('sharp', 'conform.verify (brightness-robust frame compare)'));
      const verifyFn = require(`${V}/ops/verify.js`).verify;
      const p = z.object({ model: z.object({}).passthrough(), opts: z.object({}).passthrough().optional() }).parse(args);
      return verifyFn(p.model, p.opts || {});
    }
    if (action === 'fix_reverse_clip') {
      const p = fixReverseSchema.parse(args);
      const scope = { projectDb: p.projectDb, postgres: p.postgres };
      const locate = (extra = {}) =>
        locateReverseClip({ ...scope, timelineId: p.timelineId, timelineName: p.timelineName, mediaPathContains: p.mediaPathContains, ...extra });
      if (p.mode === 'locate') return locate();
      // mode 'fix' (project must be CLOSED)
      if (!p.itemId) throw new Error("fix needs itemId — run mode 'locate' first and pick the reversed clip");
      if (p.targetFrame == null && p.probeIn == null) throw new Error('fix needs targetFrame (or probeIn to calibrate)');
      const restoreReverse = p.restoreReverse !== false;
      let blobSourceItemId = p.blobSourceItemId;
      if (restoreReverse && !blobSourceItemId) {
        const loc = await locate();
        blobSourceItemId = loc.blobSource && loc.blobSource.id;
        if (!blobSourceItemId)
          throw new Error('no generic reverse blob source for this media — pass blobSourceItemId (a reversed clip of the same media in any project)');
      }
      let K = p.K;
      if (K == null && p.probeIn != null && p.displayedAtProbe != null) K = calibrateK(p.probeIn, p.displayedAtProbe);
      let setIn;
      let calibration = null;
      if (K != null && p.targetFrame != null) {
        setIn = inForTarget(K, p.targetFrame);
      } else {
        setIn = p.probeIn != null ? p.probeIn : p.targetFrame; // probe
        calibration = {
          needsCalibration: true,
          probeIn: setIn,
          hint: 'Reopen the project, read get_source_start_frame (= displayed), then call fix again with probeIn + displayedAtProbe (or K = probeIn + displayed) and targetFrame to land the frame.',
        };
      }
      const res = await writeReverseClip({
        ...scope,
        itemId: p.itemId,
        setIn,
        restoreBlobFromItemId: restoreReverse ? blobSourceItemId : undefined,
        iConfirmProjectClosed: p.iConfirmProjectClosed,
      });
      return { ...res, setIn, K: K ?? null, targetFrame: p.targetFrame ?? null, restoredReverseFrom: restoreReverse ? blobSourceItemId : null, calibration };
    }
    if (action === 'snapshot') {
      const p = z
        .object({
          lineageDb: z.string().describe('Path to the lineage SQLite sidecar'),
          op: z.enum(['ingest_xml', 'ingest_live', 'list', 'diff', 'show', 'rollback_plan']),
        })
        .passthrough()
        .parse(args);
      const a = args;
      if (p.op === 'ingest_xml') return lineage.ingestXml(a.lineageDb, a.xmlPath, a);
      if (p.op === 'ingest_live') return await lineage.ingestLiveTimeline(a.lineageDb, a);
      if (p.op === 'list') return { snapshots: lineage.listSnapshots(a.lineageDb, { reel: a.reel }) };
      if (p.op === 'show') return lineage.getSnapshot(a.lineageDb, a.snapshotId);
      if (p.op === 'diff') return lineage.diffSnapshots(a.lineageDb, a.aId, a.bId);
      if (p.op === 'rollback_plan') return lineage.rollbackPlan(a.lineageDb, a.currentId, a.targetId);
      throw new Error(`unknown snapshot op: ${p.op}`);
    }
    if (action === 'qc') {
      const a = args;
      const op = a.op || 'run';
      const qc = await import('../qc-frame.mjs');
      if (op === 'markers') return { markers: qc.markerPlan(a.lineageDb, a.snapshotId, a.referenceRef ?? null) };
      if (op === 'propagate') return qc.propagateVerdicts(a.lineageDb, a.fromSnapshotId, a.toSnapshotId, a.referenceRef ?? null);
      // op === 'run' — comprehensive per-cut frame diff vs the reference (ffmpeg + sharp).
      const { makeSamplers, DIMENSION, FPS, REF_OFFSET } = await import('../qc-sampler.mjs');
      const need = ['lineageDb', 'snapshotId', 'referenceMovie', 'seqW', 'seqH', 'hrW', 'hrH'];
      for (const k of need) if (a[k] == null) throw new Error(`conform.qc run needs ${k}`);
      // These numbers end up in an ffmpeg filter graph: numbers in range only.
      const num = (r) => z.number().finite().min(r.min).max(r.max).refine((v) => !r.integer || Number.isInteger(v), 'expected a whole number');
      z.object({
        seqW: num(DIMENSION), seqH: num(DIMENSION), hrW: num(DIMENSION), hrH: num(DIMENSION),
        decodeW: num(DIMENSION).optional(), decodeH: num(DIMENSION).optional(),
        fps: num(FPS).optional(), refOffset: num(REF_OFFSET).optional(),
      }).passthrough().parse(a);
      const tmpDir = a.tmpDir === undefined ? undefined : resolveOutputPath(a.tmpDir, { field: 'tmpDir', kind: 'dir' });
      if (!hasSharp()) throw new Error(optionalDepMessage('sharp', 'conform.qc run (frame decode)'));
      // Never hand the raw tool arguments to a helper that spawns: makeSamplers
      // reads opts.ffmpegPath as the program to run (GHSA-h2fm-rcfg-jch9).
      const { ffmpegPath: _callerFfmpeg, ...samplerOpts } = a;
      // The snapshot knows the rate its frames are counted in.
      const fps = a.fps ?? lineage.getSnapshot(a.lineageDb, a.snapshotId)?.fps ?? undefined;
      const s = makeSamplers({ ...samplerOpts, fps, tmpDir });
      // basic satisfiability: a sampled-null conform = source can't deliver → handled as turnover upstream
      const satisfiability = (cut) => {
        const src = (a.mediaMap && a.mediaMap[cut.source_basename]) || cut.source_path;
        const fsmod = require('node:fs');
        return { sourceOnline: src ? fsmod.existsSync(src) : false, frameInRange: true, aspectOk: true };
      };
      return await qc.qcSnapshot(a.lineageDb, a.snapshotId, {
        referenceRef: a.referenceRef ?? a.referenceMovie,
        referencePath: a.referenceMovie,
        mediaMap: a.mediaMap,
        samplerSettings: s.settings,
        width: s.width,
        height: s.height,
        mask: s.mask,
        sampleConform: s.sampleConform,
        sampleReference: s.sampleReference,
        satisfiability,
        incremental: a.incremental,
        now: a.now,
      });
    }
    throw new Error(`Unknown conform action: ${action}`);
  },
};
