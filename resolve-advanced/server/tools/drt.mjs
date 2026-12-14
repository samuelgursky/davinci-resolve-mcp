/**
 * drt tool — DaVinci Resolve Timeline (.drt) format. All actions local/offline.
 *
 * parse — .drt/.drp path → { timelines, metadata, seqContainers }
 * author — spec → .drt bytes written to outputPath. TEMPLATE SCHEMA: the
 *   output serves offline/DB workflows (inject_into_drp, parsing, diffing);
 *   Resolve's ImportTimelineFromFile REFUSES it (measured 19.1.3.7 — the
 *   native format is blob-based with a project.xml this shape lacks). For a
 *   file Resolve imports, author OTIO, or extract a REAL container with
 *   extract_from_drp.
 * validate — .drt path → { valid, errors }
 * inject_into_drp — graft a .drt's SeqContainers into an existing .drp
 * extract_from_drp — pull a SeqContainer out of a .drp as a .drt
 *
 * inject/extract piggy-back on the shared SeqContainer schema — DRT and DRP
 * differ only by the project shell, so timeline surgery is a zip-entry copy.
 */

import fs from 'node:fs/promises';
import path from 'node:path';
import { writeToolOutput } from '../output-root.mjs';
import { z } from 'zod';
import JSZip from 'jszip';
import { drt, drp } from '../libs.mjs';
import { summarizeDrtTimelines } from '../sequences.mjs';
import boundedRead from '../../vendor/bounded-read.js';

const { openArchive } = boundedRead;

// A version is written into an XML comment and into attributes, so only characters a version can hold.
const versionText = z.string().regex(/^\d{1,4}(?:\.\d{1,6}){0,4}[A-Za-z]?\d{0,3}$/, 'must be a version number such as 19.1.3');
const targetVersion = z.union([versionText, z.number().positive().finite()]);

const parseSchema = z.object({ drtPath: z.string().describe('Absolute path to a .drt (or .drp) file') });
const listSequencesSchema = z.object({ drpPath: z.string().describe('Absolute path to a .drp (or .drt) file') });
const authorSchema = z.object({
  spec: z.object({}).passthrough().describe('{ timelines, mediaPool?, metadata? } — buildDRP shape minus the project shell'),
  outputPath: z.string().describe('Absolute path where the .drt will be written'),
});
const validateSchema = z.object({ drtPath: z.string().describe('Absolute path to a .drt file') });
const assembleFromInterchangeSchema = z.object({
  format: z.enum(['edl', 'otio', 'xml', 'aaf', 'prproj']).describe('Interchange format of the input'),
  path: z.string().optional().describe('Path to the interchange file (aaf REQUIRES a path)'),
  content: z.string().optional().describe('Inline interchange text (edl/otio/xml)'),
  fps: z.number().optional().describe('Event frame rate for parsing. An EDL carries none (24 is assumed and reported as fpsAssumed; use e.g. 29.97 for NTSC EDLs); the other formats state their own'),
  sourceMap: z
    .record(z.object({ mediaFilePath: z.string(), spec: z.object({}).passthrough() }))
    .describe('reel/source name → {mediaFilePath, spec:{width,height,frameCount,fps}, mediaStartTcFrame?}; every video event must map. mediaStartTcFrame is the media start timecode in frames at spec.fps: with it, AAF cuts of consolidated media are placed by source timecode'),
  timelineName: z.string().optional(),
  outputPath: z.string().describe('Where the importable .drt is written'),
  targetAppVersion: targetVersion.optional()
    .describe("Host Resolve version, e.g. '19.1' for pre-21"),
  subtitlesSrtPath: z.string().optional().describe('Sidecar .srt for the turnover: cues are authored onto the subtitle track (anchored at the timeline origin)'),
  sequenceName: z.string().optional().describe('File with several sequences (AAF/prproj/xml/otio): assemble THIS one (see editorial.list_sequences)'),
  sequenceIndex: z.number().int().optional().describe('The same choice by 0-based index'),
  preserveStartTimecode: z.boolean().optional()
    .describe('Keep the interchange\'s ABSOLUTE record start: the assembled timeline starts at the turnover\'s real first record frame instead of 01:00:00:00 (start-TC patch render-verified on 19). AAF conforms should pass true.'),
});
const assembleSchema = z.object({
  spec: z
    .object({})
    .passthrough()
    .describe("assembleTimeline spec: { timelineName?, startFrame? (timeline start frame @24, default 86400=01:00:00:00 — sets the start TIMECODE, render-verified on 19), media?: {mediaFilePath, spec:{width,height,frameCount,fps}, cuts:[{startFrame,durationFrames,srcIn?,track? (1-based video track; >1 = video-only, render-verified stacking),speed?/reverse? (constant retime, e.g. 0.5, forward or backwards; video-only; readback+render-verified on 19),freeze? (true = hold source frame srcIn for the whole cut; video-only; render-proven frozen on 19 via freezedetect),ramp? ([{durationFrames,speed},...] >=2 LINEAR segments from the cut head, srcIn honored; video-only; render-proven cadence on 19 — eased/curved ramps are NOT authorable, an interp!=0 keyframe crashes Resolve on import (measured)),audioOnly?+track? (explicit AUDIO placement on audio track 1-16; presence suppresses the A1 mirror; A1-A8 and the raised A9-A16 ceiling render-verified on 19),markers? (ITEM markers/clip locators: [{frame ITEM-relative, color?, name?, note?, duration?, customData?}] — readback-verified on 19; NOTE Resolve's own EXPORT_DRT drops item markers, this authoring path is the only .drt carrier)}]} | [same, ...] (multi-source needs media_pool.capture_media_template run once per file), transitions?: [{track, atFrame, durationFrames?, trackType? ('video' | 'audio' cross-fade), type? ('dissolve' default | 'wipe' | 'dip' | 'additive' | 'smooth-cut' | 'non-additive' — all render-verified on 19 w/ midpoint fingerprints; XMEML/EDL transition codes route automatically, and NOTE Resolve's own XMEML importer writes transitions that render INERT, so this route beats it)}], markers?: [{frame (timeline-absolute), color? (16 names), name?, note?, duration?, customData?}] (readback-verified on 19), compounds?: [{name, startFrame (parent, absolute), durationFrames, track?, cuts:[{mediaFilePath, startFrame (INNER, 0-based), durationFrames, srcIn?}], compounds?: [same, nested — frames inner-relative]}] (multiple PARALLEL compounds compose AND compounds NEST recursively — depth-2 through depth-4 playback render-verified on 19 (the old depth-2 black was a missing SequenceSetup key, fixed); inner cuts need captured templates w/ native clips), subtitles?: [{startFrame (timeline-absolute), durationFrames, text}] + subtitlesSrt? (raw SRT, cues anchor at the origin; readback-verified on 19; angle-bracket runs read as SRT markup), elements?: [{type:'title'|'generator', track, startFrame, durationFrames?, text?, generatorName? ('Solid Color'|'SMPTE Color Bar'|'Grey Scale' render-verified on 19), color? ({r,g,b[,a]} 0..1 floats or 0..255 ints — a Solid Color FILL; authored as the EffectFiltersBA Resolve's own writer emits, render-verified E110: white 235, BT.601-exact colours), ...}] }. startFrame is timeline-absolute (origin 86400)."),
  outputPath: z.string().describe('Absolute path where the importable .drt will be written'),
  targetAppVersion: targetVersion
    .optional()
    .describe("Resolve version that must import it, e.g. '19.1' — stamps ProjectVersion down from the template's Resolve-21 capture. Omit for 21+ hosts."),
});

/** Rewrite version stamps across every XML entry of a JSZip; returns patch counts. */
async function applyVersionStamps(zip, targetPV, appVer) {
  const out = new JSZip();
  let elementPatches = 0;
  let stampPatches = 0;
  const jobs = [];
  zip.forEach((path, e) => {
    if (e.dir) return;
    jobs.push(
      (async () => {
        if (!path.endsWith('.xml')) {
          out.file(path, await e.async('nodebuffer'));
          return;
        }
        let xml = await e.async('string');
        xml = xml.replace(/<ProjectVersion>\d+<\/ProjectVersion>/g, () => {
          elementPatches += 1;
          return `<ProjectVersion>${targetPV}</ProjectVersion>`;
        });
        xml = xml.replace(/DbAppVer="[^"]*" DbPrjVer="[^"]*"/g, () => {
          stampPatches += 1;
          return `DbAppVer="${appVer}" DbPrjVer="${targetPV}"`;
        });
        out.file(path, xml);
      })(),
    );
  });
  await Promise.all(jobs);
  return { out, elementPatches, stampPatches };
}
const injectIntoDrpSchema = z.object({
  drtPath: z.string().describe('Source .drt'),
  drpPath: z.string().describe('Target.drp to inject into'),
  outputPath: z.string().describe('Path for the modified .drp'),
});
const extractFromDrpSchema = z.object({
  drpPath: z.string().describe('Source .drp'),
  outputPath: z.string().describe('Path for the emitted .drt'),
  timelineIndex: z.number().int().nonnegative().optional().describe('Which SeqContainer to extract (0-based). Omitted: the first container the pool kinds as a TIMELINE — SeqContainers list name-sorted by DbId, so index 0 is often a compound\'s inner container (measured, E128)'),
  timelineName: z.string().optional().describe('Extract the container the pool names this (timeline or compound) — see list_sequences'),
});

// Verified Resolve app-version → on-disk <ProjectVersion> map (the import GATE).
// A.drt/.drp whose ProjectVersion is NEWER than the target app is refused
// ("A newer version of DaVinci Resolve is needed to import"). Downgrading the
// element lets an older app open it. Add points as they're confirmed.
const PROJECT_VERSION_BY_APP = Object.freeze({
  '18.0': 11,
  18: 11,
  '19.0': 14,
  19.1: 14,
  19: 14,
  '21.0': 17,
  21: 17,
});
function resolveTargetProjectVersion({ targetProjectVersion, targetAppVersion }) {
  if (Number.isInteger(targetProjectVersion)) return targetProjectVersion;
  if (targetAppVersion) {
    const parts = String(targetAppVersion).split('.');
    for (const key of [`${parts[0]}.${parts[1]}`, parts[0]]) {
      if (Object.hasOwn(PROJECT_VERSION_BY_APP, key)) return PROJECT_VERSION_BY_APP[key];
    }
    throw new Error(
      `unknown targetAppVersion "${targetAppVersion}" — pass targetProjectVersion explicitly (known apps: ${Object.keys(PROJECT_VERSION_BY_APP).join(', ')})`,
    );
  }
  throw new Error('provide targetProjectVersion (int) or targetAppVersion (e.g. "19.1.3")');
}

/**
 * The verified registry row (vendor/drt-format/resolve-versions.js) for a targetAppVersion, keyed
 * by MAJOR version like the registry's own resolveVersion. null when the major has no row — the
 * caller must then say it fell back, never borrow another version's stamp.
 */
function registryRowFor(targetAppVersion) {
  if (targetAppVersion === undefined || targetAppVersion === null || targetAppVersion === '') return null;
  const { VERSIONS } = drt().resolveVersions;
  const major = String(targetAppVersion).split('.')[0];
  return Object.hasOwn(VERSIONS, major) ? VERSIONS[major] : null;
}

/**
 * The gate value and comment stamp a downgrade writes, and where each came from. Precedence:
 * - <ProjectVersion>/DbPrjVer: explicit targetProjectVersion, else the registry row's dbPrjVer,
 *   else PROJECT_VERSION_BY_APP (confirmed gate points with no full stamp, e.g. 18 → 11).
 * - DbAppVer: explicit appVersionString, else the registry row's dbAppVer — only when the row's
 *   dbPrjVer is the gate being written (a 19 build stamp beside DbPrjVer 11 would be a lie) —
 *   else a PADDED fallback ("18.0" → "18.0.0.0") that names no real build and is labelled so.
 */
function resolveDowngradeStamp(p) {
  const row = registryRowFor(p.targetAppVersion);
  let targetPV;
  let projectVersionSource;
  if (Number.isInteger(p.targetProjectVersion)) {
    targetPV = p.targetProjectVersion;
    projectVersionSource = 'targetProjectVersion';
  } else if (row) {
    targetPV = Number(row.dbPrjVer);
    projectVersionSource = 'registry';
  } else {
    targetPV = resolveTargetProjectVersion(p);
    projectVersionSource = 'version-map';
  }

  const warnings = [];
  let appVer;
  let appVersionSource;
  if (p.appVersionString) {
    appVer = p.appVersionString;
    appVersionSource = 'appVersionString';
  } else if (row && Number(row.dbPrjVer) === targetPV) {
    appVer = row.dbAppVer;
    appVersionSource = 'registry';
  } else if (p.targetAppVersion) {
    const parts = String(p.targetAppVersion).split('.');
    appVer = `${p.targetAppVersion}${'.0'.repeat(Math.max(0, 4 - parts.length))}`;
    appVersionSource = 'padded-fallback';
    warnings.push(
      row
        ? `DbAppVer "${appVer}" is padded, not a verified build: the registry row for Resolve ${row.marketing} is schema ${row.dbPrjVer}, not the ${targetPV} being written. Pass appVersionString to stamp a real build.`
        : `DbAppVer "${appVer}" is padded, not a verified build: the registry has no row for Resolve ${parts[0]} (known: ${Object.values(drt().resolveVersions.VERSIONS).map((v) => v.marketing).join(', ')}). The gate (<ProjectVersion> ${targetPV}) is unaffected; pass appVersionString to stamp a real build.`,
    );
  } else {
    appVer = `${targetPV}.0.0.0000`;
    appVersionSource = 'placeholder';
    warnings.push(`DbAppVer "${appVer}" is a placeholder (only targetProjectVersion was given). Pass targetAppVersion or appVersionString to stamp a real build.`);
  }
  return {
    targetPV,
    appVer,
    projectVersionSource,
    appVersionSource,
    registryRow: row ? { marketing: row.marketing, dbAppVer: row.dbAppVer, dbPrjVer: row.dbPrjVer } : null,
    warnings,
  };
}

const downgradeSchema = z.object({
  drtPath: z.string().describe('Source .drt/.drp (e.g. exported from a newer Resolve)'),
  outputPath: z.string().describe('Where to write the downgraded file'),
  targetProjectVersion: z.number().int().optional().describe('On-disk <ProjectVersion> to stamp (overrides targetAppVersion)'),
  targetAppVersion: versionText.optional().describe('Target Resolve app version, e.g. "19.1.3" — a major with a verified registry row (19, 20, 21) takes its DbAppVer/DbPrjVer from it; other majors use the ProjectVersion map'),
  appVersionString: versionText.optional().describe('DbAppVer comment to stamp (overrides the registry; default = the verified registry build for targetAppVersion, else a padded fallback, labelled in appVersionSource)'),
});

/**
 * .drt/.drp are ZIP containers, so every reader here takes a FILE PATH. A caller reaching for the
 * content-shaped convention its sibling text formats use (`{ content }`) otherwise gets a bare zod
 * dump that never names the key it wanted.
 */
function requirePathArg(args, key, action) {
  const a = args && typeof args === 'object' ? args : {};
  if (typeof a[key] === 'string' && a[key]) return a;
  const given = Object.keys(a).filter((k) => a[k] !== undefined);
  throw new Error(
    `drt.${action}: pass \`${key}\` — an absolute path to the .drt/.drp. A .drt/.drp is a ZIP container, so this action reads a FILE PATH, never file content` +
      `${given.length ? ` (got: ${given.join(', ')})` : ' (got no arguments)'}.`,
  );
}

export const drtTool = {
  name: 'drt',
  // Every action this tool dispatches. The server advertises these in the tool's schema and
  // names them when an unknown one is asked for; test/tool-actions.test.mjs keeps the list equal
  // to the dispatch below.
  actions: [
    'parse', 'list_sequences', 'author', 'validate', 'inject_into_drp', 'assemble_from_interchange',
    'assemble_project', 'assemble', 'extract_from_drp', 'downgrade',
  ],
  description:
    'DaVinci Resolve Timeline (.drt) operations — offline, no Resolve required. Actions: assemble_from_interchange (a file with several sequences needs sequenceName or sequenceIndex; what could not be read or placed is in the report\'s `dropped`; EDL/OTIO/XML/AAF + sourceMap → IMPORTABLE RENDERING native .drt in one call; retimes AUTHOR — constant speed fwd/rev AND zero-speed freezes (EDL M2 000.0; render-proven frozen); cross-dissolves are AUTHORED when the cut abuts with handles both sides (render-verified on 19), else dropped with reason; audio events above lane A16 drop with a reason in audioLanesBeyondCeiling (flattened nested sequences can stack lanes to A40 — measured); fades AUTHOR across ALL FOUR formats (EDL BL legs, OTIO gap-adjacent Transitions, XMEML edge transitionitems, AAF filler-adjacent Transitions) and AAF overlap-consuming dissolves reconcile+author (CutPoint honored; before E93 they threw at the overlap gate) — BL legs become Solid Color generators and the fade a real clip-to-generator dissolve, luma-ramp render-verified, while Resolve\'s OWN EDL importer drops BL dissolves silently; ledger in `conform`), assemble (spec → IMPORTABLE native-schema .drt via template-spliced real structures; pass targetAppVersion e.g. \'19.1\' for pre-21 hosts), parse, list_sequences (enumerate the timelines inside a .drp/.drt → [{id,name,eventCount,index,kind,nestedIn}] to drive a "which sequence?" picker — names and kind (timeline|compound) come from the pool folder, since a SeqContainer carries no timeline name and its first <Name> is a CLIP\'s (measured, E127); a compound container is nestedIn every timeline that places it, and a media-less clip named after a compound is tagged `compound` in parse), author, validate, inject_into_drp, extract_from_drp (pull one SeqContainer out as a .drt — by timelineName, an explicit timelineIndex, or by default the first container the pool kinds as a TIMELINE (index 0 is name-sorted by DbId and was an inner compound on Resolve\'s own export, E128); a timeline keeps its compound containers recursively; feed the .drt to the Python davinci-resolve MCP timeline.import_timeline_checked, or use timeline.import_from_drp to do both), downgrade (stamp <ProjectVersion> down so an OLDER Resolve will import a .drt/.drp from a newer one — pass targetAppVersion like "19.1.3" or targetProjectVersion).',
  async handler({ action, args }) {
    if (action === 'parse') {
      const p = parseSchema.parse(requirePathArg(args, 'drtPath', 'parse'));
      return drt().parseDRT(p.drtPath);
    }
    if (action === 'list_sequences') {
      const p = listSequencesSchema.parse(requirePathArg(args, 'drpPath', 'list_sequences'));
      const parsed = await drt().parseDRT(p.drpPath);
      const sequences = summarizeDrtTimelines(parsed);
      return { path: p.drpPath, count: sequences.length, sequences };
    }
    if (action === 'author') {
      const p = authorSchema.parse(args);
      const buf = await drt().buildDRT(p.spec);
      p.outputPath = await writeToolOutput(p.outputPath, buf, { field: 'outputPath', args });
      return { outputPath: p.outputPath, bytes: buf.length };
    }
    if (action === 'validate') {
      const p = validateSchema.parse(requirePathArg(args, 'drtPath', 'validate'));
      return drt().validateDRT(p.drtPath);
    }
    if (action === 'inject_into_drp') {
      const p = injectIntoDrpSchema.parse(args);
      const drpZip = await openArchive(p.drpPath);
      const drtZip = await openArchive(p.drtPath);
      const sources = drt().listSeqContainerEntries(drtZip);
      if (!sources.length) throw new Error('inject_into_drp: the .drt holds no timeline container — nothing to graft');
      if (sources.some((e) => /SeqContainer\/[^/]+\.xml$/.test(e))) {
        throw new Error(
          "inject_into_drp: this .drt is in Resolve's own format, where a timeline also lives in the media pool and the project's timeline list. " +
            'Copying its container alone would leave a timeline Resolve never shows. Import the .drt in Resolve (timeline.import_timeline_checked), or build one file with drt.assemble_project.',
        );
      }
      const existing = drt().listSeqContainerEntries(drpZip);
      const flat = existing.map((e) => e.match(/^(?:(.*)\/)?SeqContainer(\d*)\.xml$/)).filter(Boolean);
      const projectFolder = flat.map((m) => m[1]).filter(Boolean).pop() || 'Primary1';
      let next = flat.reduce((top, m) => Math.max(top, Number(m[2] || 0)), 0);
      for (const entry of sources) {
        next += 1;
        drpZip.file(`${projectFolder}/SeqContainer${next}.xml`, await drtZip.file(entry).async('string'));
      }
      const injected = sources.length;
      const nativeTarget = existing.length > flat.length;
      const outBuf = await drpZip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
      p.outputPath = await writeToolOutput(p.outputPath, outBuf, { field: 'outputPath', args });
      return { outputPath: p.outputPath, bytes: outBuf.length, seqContainersInjected: injected, projectFolder,
        ...(nativeTarget ? { warning: "The target .drp is in Resolve's own format; the grafted timelines are readable offline but Resolve will not show them." } : {}) };
    }
    if (action === 'assemble_from_interchange') {
      // Coast-to-coast conform: interchange in, importable RENDERING .drt out.
      const p = assembleFromInterchangeSchema.parse(args);
      if (p.format === 'aaf' || p.format === 'prproj') {
        if (!p.path) return { error: `${p.format} input requires path` };
      } else if (!p.content && !p.path) return { error: 'provide content or path' };
      const { readTurnover } = await import('../turnover-read.mjs');
      const { droppedFields } = await import('../interchange-common.mjs');
      const { eventsToAssembleSpec } = await import('../author-interchange.mjs');
      const read = await readTurnover({
        ...p, path: p.path, content: p.format === 'aaf' || p.format === 'prproj' ? undefined : p.content || undefined,
      });
      if (!read.events.length) return { error: 'no events parsed from the interchange input', ...droppedFields(read.dropped) };
      // An AAF's events count from 0; its start is a fact of the sequence.
      const { startFrame, startTimecodeFps } = read.picked;
      const { spec, report } = eventsToAssembleSpec(read.events, {
        sourceMap: p.sourceMap, timelineName: p.timelineName,
        preserveStartTimecode: p.preserveStartTimecode,
        ...(p.format === 'aaf' && startFrame != null ? { recordStart: { frame: startFrame, fps: startTimecodeFps } } : {}),
      });
      Object.assign(report, { sequence: read.sequence, ...(read.fpsAssumed ? { fpsAssumed: read.fpsAssumed } : {}), ...droppedFields(read.dropped) });
      if (p.targetAppVersion !== undefined) {
        spec.templateVersion = parseFloat(p.targetAppVersion) >= 21 ? 21 : 19;
      }
      if (p.subtitlesSrtPath) {
        spec.subtitlesSrt = await fs.readFile(p.subtitlesSrtPath, 'utf8');
      }
      const { assembleTimeline } = drp();
      const { buffer, timelineName, mediaDescriptor } = await assembleTimeline(spec);
      let outBuf = buffer;
      let stamped = null;
      if (p.targetAppVersion !== undefined) {
        const targetPV = resolveTargetProjectVersion({ targetAppVersion: p.targetAppVersion });
        const appVer = `${p.targetAppVersion}${'.0'.repeat(Math.max(0, 4 - String(p.targetAppVersion).split('.').length))}`;
        const zip = await openArchive(buffer);
        const { out } = await applyVersionStamps(zip, targetPV, appVer);
        outBuf = await out.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
        stamped = { targetProjectVersion: targetPV };
      }
      p.outputPath = await writeToolOutput(p.outputPath, outBuf, { field: 'outputPath', args });
      return {
        outputPath: p.outputPath,
        bytes: outBuf.length,
        timelineName,
        mediaDescriptor,
        stamped,
        conform: report,
        note:
          'Import with timeline.import_timeline_checked (timeline is named after the FILE). Dissolves/cross-fades, forward+reverse retimes, multi-track video, audio events and markers are AUTHORED when geometry allows; everything else drops WITH a reason — see `conform` for the ledger.',
      };
    }
    if (action === 'assemble_project') {
      // MULTI-TIMELINE archive (E85): assemble each timeline spec with the
      // full single-timeline engine, then merge the later archives into the
      // first — SeqContainers copied wholesale, MpFolder elements merged with
      // DbId dedup (captured media templates carry FIXED pool DbIds, so the
      // same source assembled twice IS the same element and every clip's
      // MediaRef already points at it), and LocableBlobSet marker blobs
      // carried over. Import the result as a PROJECT
      // (project_manager.import_project / safe_project_import) — the
      // single-timeline .drt import path only takes one timeline per file.
      const p = z.object({
        timelines: z.array(z.object({}).passthrough()).min(2)
          .describe("Two or more assembleTimeline specs (same shape as `assemble` spec); timelineName required and unique per entry. Optional per-entry `folder` places that timeline's pool clip in a named Master subfolder (bins for reel-per-timeline packages; entries sharing a name share the bin)."),
        outputPath: z.string().describe('Where the multi-timeline .drp is written'),
        targetAppVersion: targetVersion.optional(),
      }).parse(args);
      const names = p.timelines.map((t, i) => t.timelineName || `Timeline ${i + 1}`);
      if (new Set(names).size !== names.length) throw new Error(`assemble_project: timelineName must be unique per timeline (got: ${names.join(', ')})`);
      const folders = p.timelines.map((t) => {
        if (t.folder === undefined) return null;
        const f = String(t.folder).trim();
        if (!f || /[\/\\\u0000-\u001f]/.test(f) || /^\.+$/.test(f)) throw new Error(`assemble_project: folder must be a plain bin name (no path separators): ${JSON.stringify(t.folder)}`);
        return f;
      });
      const { assembleTimeline, escapeXml } = drp();
      const buffers = [];
      for (const [i, spec] of p.timelines.entries()) {
        const s = { ...spec, timelineName: names[i] };
        delete s.folder;
        if (s.templateVersion === undefined && p.targetAppVersion !== undefined) {
          s.templateVersion = parseFloat(p.targetAppVersion) >= 21 ? 21 : 19;
        }
        buffers.push((await assembleTimeline(s)).buffer);
      }
      // Every assembly reuses the TEMPLATE's fixed identities across the
      // whole TIMELINE CLUSTER — pool clip element (which nests a version
      // table with back-references: MpTimelineClip, pActive, UniqueSequenceId,
      // UniqueMediaPoolItemId, numeric IDs), the parent container, its shared
      // sequence and track ids — so archives 2..n silently collide with
      // archive 1 (measured twice: the merge imported as ONE timeline, first
      // via container overwrite, then via UniqueMediaPoolItemId dedup).
      // Rather than freshening named fields one by one, remap EVERY uuid the
      // later archive's cluster shares with the first archive's cluster —
      // except media-element ids, which are shared BY DESIGN (captured
      // templates carry fixed pool DbIds so identical sources dedup and
      // MediaRefs keep pointing at the survivor). The keyed SeqRef inside the
      // pool clip's embedded sequence blob is patched through the codec.
      const { createRequire } = await import('node:module');
      const requireCjs = createRequire(import.meta.url);
      const { decodeKeyedDict, encodeKeyedDict } = requireCjs('../../vendor/drp-format/keyed-dict.js');
      const { addSubfolders } = requireCjs('../../vendor/drp-format/subfolder-registry.js');
      const { randomUUID } = await import('node:crypto');
      const UUID_RE = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g;
      const TL_EL_RE = /<Element>\s*<Sm2MpTimelineClip DbId="[^"]+">[\s\S]*?<\/Sm2MpTimelineClip>\s*<\/Element>/g;
      // Media pool elements: Sm2MpVideoClip/Sm2MpAudioClip (captured
      // template media — the tag is NOT Sm2MpMedia; measured the hard way
      // when an over-narrow pattern left media ids in the remap set and
      // every item MediaRef in the merged reel went dangling → offline)
      // plus Sm2MpCompoundClip clusters.
      const MEDIA_EL_RE = /<Element>\s*<Sm2Mp(?:VideoClip|AudioClip|Media|CompoundClip) DbId="[^"]+">[\s\S]*?<\/Sm2Mp(?:VideoClip|AudioClip|Media|CompoundClip)>\s*<\/Element>/g;
      const base = await openArchive(buffers[0]);
      const mpP = 'MediaPool/Master/MpFolder.xml';
      let mpXml = await base.file(mpP).async('string');
      let pjXml = await base.file('project.xml').async('string');
      const masterFolderId = (mpXml.match(/<Sm2MpFolder DbId="([^"]+)"/) || [])[1];
      if (!masterFolderId) throw new Error('assemble_project: the assembled media pool has no Master folder');
      // An element moved in from another archive names that archive's Master folder.
      const inMaster = (el) => el.replace(/<MpFolder>[^<]*<\/MpFolder>/, () => `<MpFolder>${masterFolderId}</MpFolder>`);
      // media pool id → the file its clips play, to notice one id standing for two files
      const filesById = new Map();
      const noteFiles = (xml) => {
        for (const [, inner] of xml.matchAll(/<Sm2Ti(?:Video|Audio)Clip\b[^>]*>([\s\S]*?)<\/Sm2Ti(?:Video|Audio)Clip>/g)) {
          const ref = (inner.match(/<MediaRef>([^<]+)<\/MediaRef>/) || [])[1];
          const file = (inner.match(/<MediaFilePath>([^<]+)<\/MediaFilePath>/) || [])[1];
          if (!ref || !file) continue;
          if (filesById.has(ref) && filesById.get(ref) !== file) {
            throw new Error(
              `assemble_project: ${filesById.get(ref)} and ${file} would share one media pool clip, so one timeline would play the other's media. ` +
                'Run media_pool.capture_media_template(media_path) once for each file with Resolve open, then assemble again.',
            );
          }
          filesById.set(ref, file);
        }
      };
      const baseIds = new Set((mpXml + pjXml).match(UUID_RE) || []);
      for (const n of Object.keys(base.files)) {
        if (!base.files[n].dir && /SeqContainer\/.+\.xml$/.test(n)) {
          const xml = await base.file(n).async('string');
          noteFiles(xml);
          for (const id of xml.match(UUID_RE) || []) baseIds.add(id);
        }
      }
      let nextPoolId = 101; // template pool clips carry <ID>100</ID>
      for (const buf of buffers.slice(1)) {
        const zip = await openArchive(buf);
        let mp2 = await zip.file(mpP).async('string');
        const mediaEls = mp2.match(MEDIA_EL_RE) || [];
        const mediaIds = new Set(mediaEls.flatMap((el) => el.match(UUID_RE) || []));
        const tlEl = (mp2.match(TL_EL_RE) || [])[0];
        if (!tlEl) throw new Error('assemble_project: merged archive has no timeline pool clip');
        // cluster text: the pool clip element + every SeqContainer entry
        const containers = {};
        for (const n of Object.keys(zip.files)) {
          if (!zip.files[n].dir && /SeqContainer\/.+\.xml$/.test(n)) {
            containers[n] = await zip.file(n).async('string');
            noteFiles(containers[n]);
          }
        }
        const clusterText = tlEl + Object.values(containers).join('');
        const remap = new Map();
        for (const id of new Set(clusterText.match(UUID_RE) || [])) {
          if (baseIds.has(id) && !mediaIds.has(id)) remap.set(id, randomUUID());
        }
        const apply = (text) => { let t = text; for (const [a, b] of remap) t = t.split(a).join(b); return t; };
        // Keyed FieldsBlobs store uuid VALUES as UTF-16 — invisible to the
        // plaintext remap. (Measured the hard way: the pool clip's top
        // FieldsBlob is keyed {ActiveVer→uuid}; left unpatched it pointed
        // REEL_02's active version at REEL_01's cluster and the timeline
        // silently never materialized.) Decode every keyed blob, remap any
        // string entry matching a remapped uuid, re-encode. Non-keyed blobs
        // (zstd bodies etc.) decode-fail and pass through untouched.
        const applyBlobs = (text) => text.replace(/<FieldsBlob>([0-9a-fA-F]+)<\/FieldsBlob>/g, (whole, hex) => {
          try {
            const dict = decodeKeyedDict(Buffer.from(hex, 'hex'));
            let changed = false;
            for (const e of dict.entries) {
              if (typeof e.value === 'string' && remap.has(e.value)) { e.value = remap.get(e.value); changed = true; }
            }
            if (!changed) return whole;
            return `<FieldsBlob>${encodeKeyedDict({ hdr: dict.hdr, entries: dict.entries }).toString('hex')}</FieldsBlob>`;
          } catch { return whole; }
        });
        // pool clip: uuid remap + keyed SeqRef patch + fresh numeric IDs
        let tlNew = applyBlobs(apply(tlEl)).replace(/<ID>\d+<\/ID>/g, () => `<ID>${nextPoolId}<\/ID>`.replace('<\/ID>', '</ID>'));
        nextPoolId += 1;
        const fbM = tlNew.match(/(<Sm2Sequence DbId="[^"]+">\s*<FieldsBlob>)([0-9a-fA-F]+)(<\/FieldsBlob>)/);
        if (fbM) {
          const dict = decodeKeyedDict(Buffer.from(fbM[2], 'hex'));
          const seqRef = dict.entries.find((e) => e.key === 'SeqRef');
          if (seqRef && remap.has(String(seqRef.value))) {
            seqRef.value = remap.get(String(seqRef.value));
            tlNew = tlNew.replace(fbM[0], () => `${fbM[1]}${encodeKeyedDict({ hdr: dict.hdr, entries: dict.entries }).toString('hex')}${fbM[3]}`);
          }
        }
        for (const [n, xml] of Object.entries(containers)) {
          const remapped = applyBlobs(apply(xml));
          const cid = (remapped.match(/<Sm2SequenceContainer DbId="([^"]+)"/) || [])[1];
          base.file(cid ? `SeqContainer/${cid}.xml` : n, remapped);
        }
        // Children live INSIDE <MediaVec> — an element appended after its
        // close parses fine and is silently invisible (measured: the whole
        // REEL_02 subtree vanished while every id chain checked out).
        mpXml = mpXml.replace('</MediaVec>', () => `${inMaster(tlNew)}\n</MediaVec>`);
        for (const el of mediaEls) {
          const id = el.match(/DbId="([^"]+)"/)[1];
          if (!mpXml.includes(`DbId="${id}"`)) mpXml = mpXml.replace('</MediaVec>', () => `${inMaster(el)}\n</MediaVec>`);
        }
        const pj2 = await zip.file('project.xml').async('string');
        for (const blob of pj2.match(/<Element>\s*<Sm2(?:Sequence|TiItem)LockableBlob DbId="[^"]+">[\s\S]*?<\/Sm2(?:Sequence|TiItem)LockableBlob>\s*<\/Element>/g) || []) {
          pjXml = pjXml.replace('</LocableBlobSet>', () => `${apply(blob)}</LocableBlobSet>`);
        }
        // THE timeline registry (found the hard way — two invisible merges):
        // project.xml's <TimelineHandleVec> lists each pool clip's embedded
        // Sm2Timeline DbId; a pool clip absent from the vec imports as pool
        // furniture but never materializes as a timeline. Carry the later
        // archive's handles over, remapped with its cluster.
        const vec2 = pj2.match(/<TimelineHandleVec>([\s\S]*?)<\/TimelineHandleVec>/);
        if (vec2) {
          for (const h of vec2[1].match(/<Element>[^<]*<\/Element>/g) || []) {
            pjXml = pjXml.replace('</TimelineHandleVec>', () => ` ${apply(h)}\n </TimelineHandleVec>`);
          }
        }
        // future merges must not collide with THIS timeline's fresh ids either
        for (const id of remap.values()) baseIds.add(id);
        for (const id of clusterText.match(UUID_RE) || []) if (!remap.has(id)) baseIds.add(id);
      }
      // SUBFOLDERS (E87): a bin is just a directory + its own MpFolder.xml —
      // the directory TREE is the registry (measured: no folder vec exists;
      // children carry <MpFolder> back-refs). Move each foldered timeline's
      // pool clip from Master's MediaVec into its bin's, and repoint the
      // back-ref. Media elements stay in Master (shared by design).
      if (folders.some(Boolean)) {
        const poolId = (mpXml.match(/<MediaPool>([^<]+)<\/MediaPool>/) || [])[1] || '';
        const bins = new Map();
        for (const [i, folder] of folders.entries()) {
          if (!folder) continue;
          if (!bins.has(folder)) {
            const binId = randomUUID();
            const bin = { id: binId, entry: `MediaPool/Master/${folder}/MpFolder.xml`, clips: [] };
            bins.set(folder, bin);
          }
          const bin = bins.get(folder);
          // The name reached the pool clip through escapeXml: `Reel 1 & 2` is stored
          // `Reel 1 &amp; 2`, and the raw name matched nothing.
          const nameXml = escapeXml(names[i]).replace(/[.*+?^$()|[\]{}\\]/g, '\\$&');
          const tlRe = new RegExp(`<Element>\\s*<Sm2MpTimelineClip DbId="[^"]+">(?:(?!<\\/Element>\\s*<Element>)[\\s\\S])*?<Name>${nameXml}<\\/Name>[\\s\\S]*?<\\/Sm2MpTimelineClip>\\s*<\\/Element>`);
          const hit = mpXml.match(tlRe);
          if (!hit) throw new Error(`assemble_project: could not locate pool clip for timeline ${names[i]} to move into folder ${folder}`);
          mpXml = mpXml.replace(hit[0], '');
          bin.clips.push(hit[0].replace(/<MpFolder>[^<]*<\/MpFolder>/, () => `<MpFolder>${bin.id}</MpFolder>`));
        }
        // Register the bins in Master's FieldsBlob (measured: with it blanked, a bin's
        // directory + MpFolder.xml import as NOTHING — its clips and their timelines vanish).
        mpXml = addSubfolders(mpXml, [...bins.values()].map((b) => b.id));
        for (const [folder, bin] of bins) {
          base.file(bin.entry,
            `<?xml version="1.0" encoding="UTF-8"?>\n` +
            `<Sm2MpFolder DbId="${bin.id}">\n <FieldsBlob/>\n <Name>${escapeXml(folder)}</Name>\n` +
            ` <MpFolder>${masterFolderId}</MpFolder>\n <UniqueMediaPoolItemId>${randomUUID()}</UniqueMediaPoolItemId>\n` +
            ` <MediaVec>\n${bin.clips.join('\n')}\n </MediaVec>\n` +
            ` <MediaPool>${poolId}</MediaPool>\n <Folded>false</Folded>\n <ColorTag>FOLDER_COLOR_NONE</ColorTag>\n` +
            ` <LockSysId/>\n <DbSavedTime>0</DbSavedTime>\n</Sm2MpFolder>\n`);
        }
      }
      base.file(mpP, mpXml);
      base.file('project.xml', pjXml);
      let outBuf = await base.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
      let stamped = null;
      if (p.targetAppVersion !== undefined) {
        const targetPV = resolveTargetProjectVersion({ targetAppVersion: p.targetAppVersion });
        const appVer = `${p.targetAppVersion}${'.0'.repeat(Math.max(0, 4 - String(p.targetAppVersion).split('.').length))}`;
        const zip = await openArchive(outBuf);
        const { out, elementPatches, stampPatches } = await applyVersionStamps(zip, targetPV, appVer);
        outBuf = await out.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
        stamped = { targetProjectVersion: targetPV, elementPatches, stampPatches };
      }
      p.outputPath = await writeToolOutput(p.outputPath, outBuf, { field: 'outputPath', args });
      return {
        outputPath: p.outputPath, bytes: outBuf.length, timelines: names, stamped,
        note: 'Import as a PROJECT (project_manager.safe_project_import); timeline.import_timeline_checked takes one timeline per file — use drt.extract_from_drp to pull singles.',
      };
    }
    if (action === 'assemble') {
      const p = assembleSchema.parse(args);
      // Native-schema authoring: template-spliced real Resolve structures
      // (drp-format assembleTimeline), which ImportTimelineFromFile accepts —
      // unlike drt.author's flat template. Measured live on Studio 19.1.3.7:
      // assembled + stamped to the host's ProjectVersion imports with every
      // element intact.
      const { assembleTimeline } = drp();
      // The template GENERATION must match the target host: a Resolve-21
      // template stamped down imports on 19 but renders BLACK (measured) —
      // the stamp clears the gate, not the blob semantics.
      const spec = { ...p.spec };
      if (spec.templateVersion === undefined && p.targetAppVersion !== undefined) {
        spec.templateVersion = parseFloat(p.targetAppVersion) >= 21 ? 21 : 19;
      }
      const { buffer, timelineName, startFrame, mediaDescriptor } = await assembleTimeline(spec);
      let outBuf = buffer;
      let stamped = null;
      if (p.targetAppVersion !== undefined) {
        const targetPV = resolveTargetProjectVersion({ targetAppVersion: p.targetAppVersion });
        const appVer = `${p.targetAppVersion}${'.0'.repeat(Math.max(0, 4 - String(p.targetAppVersion).split('.').length))}`;
        const zip = await openArchive(buffer);
        const { out, elementPatches, stampPatches } = await applyVersionStamps(zip, targetPV, appVer);
        outBuf = await out.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
        stamped = { targetProjectVersion: targetPV, elementPatches, stampPatches };
      }
      p.outputPath = await writeToolOutput(p.outputPath, outBuf, { field: 'outputPath', args });
      return {
        outputPath: p.outputPath,
        bytes: outBuf.length,
        timelineName,
        startFrame,
        stamped,
        templateVersion: spec.templateVersion ?? 21,
        mediaDescriptor: mediaDescriptor ?? 'none',
        ...((spec.elements || []).some((e) => e && e.type === 'title') && (spec.templateVersion ?? 21) < 21
          ? {
              elementsWarning:
                'On a pre-21 host, imported Fusion TITLE comps render only via the machine\'s ' +
                'Fusion disk cache, keyed to the EXACT comp bytes (measured: an identity ' +
                'recompression rendered black) — offline-authored titles may render black and ' +
                'offline text patching cannot work there. The working pre-21 title flow: assemble ' +
                'without title text, then set it post-import with timeline.set_title_text (its ' +
                'Fusion-comp path is live-verified on 19.1.3). Media cuts and built-in GENERATORS ' +
                '(Solid Color / SMPTE Color Bar / Grey Scale — plain Sm2TiGenerator, no Fusion ' +
                'comp) render everywhere: generator kinds render-verified on 19.1.3.',
            }
          : {}),
        ...(mediaDescriptor === 'repoint-fallback'
          ? {
              warning:
                'No native media template cached for this file — the archive imports and reads back ' +
                'correctly but its media may not RENDER (black frames / "Full resolution media not ' +
                'found"). Run media_pool.capture_media_template(media_path) once with Resolve open, ' +
                'then re-assemble for a render-verified transplant.',
            }
          : {}),
        note:
          'Import with timeline.import_timeline_checked — the imported timeline is named after the FILE. ' +
          'On a host older than Resolve 21, pass targetAppVersion or the version gate refuses the archive.',
      };
    }
    if (action === 'extract_from_drp') {
      const p = extractFromDrpSchema.parse(args);
      const drpZip = await openArchive(p.drpPath);
      const seqEntries = drt().listSeqContainerEntries(drpZip);
      // Which container (E128): SeqContainers list name-sorted by DbId, so a
      // bare index 0 picked whichever container's uuid sorted first — on
      // Resolve's export of a compound timeline that was an INNER compound.
      // Resolve by pool name/kind unless an index is given explicitly.
      const poolNames = await drt().loadPoolSequenceNames(drpZip);
      const containerInfo = [];
      for (const entryName of seqEntries) {
        const sx = await drpZip.file(entryName).async('string');
        const sid = (sx.match(/<Sequence>([0-9a-f-]{36})<\/Sequence>/) || [])[1];
        const pool = sid ? poolNames.get(sid) : null;
        containerInfo.push({ entry: entryName, name: pool ? pool.name : null, kind: pool ? pool.kind : null });
      }
      let idx;
      let pickedBy;
      if (p.timelineName != null) {
        idx = containerInfo.findIndex((c) => c.name === p.timelineName);
        if (idx < 0) return { error: `no SeqContainer named ${JSON.stringify(p.timelineName)} — containers: ${containerInfo.map((c) => `${c.name ?? '?'}${c.kind ? ` (${c.kind})` : ''}`).join(', ')}` };
        pickedBy = 'timelineName';
      } else if (p.timelineIndex != null) {
        idx = p.timelineIndex;
        pickedBy = 'timelineIndex';
      } else {
        idx = containerInfo.findIndex((c) => c.kind === 'timeline');
        pickedBy = idx >= 0 ? 'first timeline in the pool' : 'first container (pool carries no kinds)';
        if (idx < 0) idx = 0;
      }
      if (idx >= seqEntries.length) {
        return { error: `timelineIndex ${idx} out of range (${seqEntries.length} SeqContainers)` };
      }
      // The importable-.drt recipe, measured by bisection on Studio 19.1.3.7:
      // a .drt IS a .drp that ImportTimelineFromFile accepts. project.xml and
      // MediaPool/ are REQUIRED (the Sm2Sequence/Sm2Timeline objects live in
      // MpFolder.xml); the SeqContainer must keep its ORIGINAL uuid path —
      // renaming it imports an EMPTY timeline with no error; Gallery.xml is
      // droppable. Other timelines' MpFolder blocks must go too, or each
      // arrives as a ghost empty timeline (matched via the container tracks'
      // <Sequence> DbId, which appears inside exactly one Sm2MpTimelineClip).
      const keepEntry = seqEntries[idx];
      const keepXml = await drpZip.file(keepEntry).async('string');
      const keepSeqIds = [...keepXml.matchAll(/<Sequence>([0-9a-f-]{36})<\/Sequence>/g)].map((m) => m[1]);
      // COMPOUND CLIPS (and nested timelines, the same shape with an
      // Sm2MpTimelineClip): a compound is a pool Sm2MpCompoundClip with an
      // EMBEDDED Sm2Sequence whose tracks live in their OWN SeqContainer —
      // dropping that container ships a compound that imports and reads back
      // but is hollow. Walk MediaRefs of the kept container(s) → compound
      // pool elements → embedded sequence ids → keep those containers too,
      // recursively (compounds nest). Live-proven: a .drt that keeps the
      // inner container renders the compound's content (E45, 19.1.3.7).
      const mpXmlByName = {};
      for (const name of Object.keys(drpZip.files)) {
        if (!drpZip.files[name].dir && name.endsWith('MpFolder.xml')) {
          mpXmlByName[name] = await drpZip.file(name).async('string');
        }
      }
      const seqXmlByEntry = { [keepEntry]: keepXml };
      const keepContainers = new Set([keepEntry]);
      const compoundIds = new Set();
      const queue = [keepXml];
      while (queue.length) {
        const xml = queue.pop();
        for (const m of xml.matchAll(/<MediaRef>([0-9a-f-]{36})<\/MediaRef>/g)) {
          const ref = m[1];
          if (compoundIds.has(ref)) continue;
          for (const mpXml of Object.values(mpXmlByName)) {
            const cm = mpXml.match(new RegExp(`<(Sm2MpCompoundClip|Sm2MpTimelineClip) DbId="${ref}">[\\s\\S]*?</\\1>`));
            if (!cm) continue;
            compoundIds.add(ref);
            const innerSeq = (cm[0].match(/<Sm2Sequence DbId="([0-9a-f-]{36})">/) || [])[1];
            if (!innerSeq) continue;
            keepSeqIds.push(innerSeq);
            for (const entryName of seqEntries) {
              if (keepContainers.has(entryName)) continue;
              const sx = seqXmlByEntry[entryName] ?? (seqXmlByEntry[entryName] = await drpZip.file(entryName).async('string'));
              if (sx.includes(`<Sequence>${innerSeq}</Sequence>`)) {
                keepContainers.add(entryName);
                queue.push(sx);
              }
            }
          }
        }
      }
      const out = new JSZip();
      let droppedTimelines = 0;
      const droppedHandles = new Set();
      // project.xml last: its timeline list loses the timelines dropped from the pool.
      const outNames = Object.keys(drpZip.files).sort((x, y) => Number(x === 'project.xml') - Number(y === 'project.xml'));
      for (const name of outNames) {
        const entry = drpZip.files[name];
        if (entry.dir) continue;
        if (name === 'Gallery.xml') continue;
        const isSeq = seqEntries.includes(name);
        if (isSeq && !keepContainers.has(name)) continue;
        let content = await entry.async(name.endsWith('.xml') ? 'string' : 'nodebuffer');
        if (name.endsWith('MpFolder.xml') && seqEntries.length > 1) {
          content = content.replace(
            /<Element>\s*<Sm2MpTimelineClip DbId="[^"]+">(?:(?!<\/Sm2MpTimelineClip>)[\s\S])*?<\/Sm2MpTimelineClip>\s*<\/Element>/g,
            (block) => {
              if (keepSeqIds.some((id) => block.includes(id))) return block;
              droppedTimelines += 1;
              for (const h of block.matchAll(/<Sm2Timeline DbId="([^"]+)"/g)) droppedHandles.add(h[1]);
              return '';
            },
          );
        }
        if (name === 'project.xml' && droppedHandles.size) {
          content = content.replace(/<TimelineHandleVec>[\s\S]*?<\/TimelineHandleVec>/, (vec) =>
            vec.replace(/\s*<Element>([^<]*)<\/Element>/g, (el, id) => (droppedHandles.has(id.trim()) ? '' : el)));
        }
        out.file(name, content);
      }
      out.file(
        'metadata.json',
        JSON.stringify(
          {
            source: 'extract_from_drp',
            sourceDrp: path.basename(p.drpPath),
            sourceSeqContainer: keepEntry,
            droppedTimelines,
            exportedFrom: 'davinci-resolve-advanced-mcp drt.extract_from_drp',
          },
          null,
          2,
        ),
      );
      const outBuf = await out.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
      p.outputPath = await writeToolOutput(p.outputPath, outBuf, { field: 'outputPath', args });
      return {
        outputPath: p.outputPath,
        bytes: outBuf.length,
        sourceSeqContainer: keepEntry,
        pickedBy,
        container: { name: containerInfo[idx].name, kind: containerInfo[idx].kind },
        keptContainers: [...keepContainers].map((e) => ({ entry: e, name: (containerInfo.find((c) => c.entry === e) || {}).name ?? null })),
        droppedTimelines,
        note: 'The imported timeline is named after the FILE. Source must be a SAVED project export — ExportProject snapshots the saved DB state, so unsaved edits are absent.',
      };
    }
    if (action === 'downgrade') {
      const p = downgradeSchema.parse(args);
      const stamp = resolveDowngradeStamp(p);
      const { targetPV, appVer } = stamp;
      const zip = await openArchive(p.drtPath);
      const out = new JSZip();
      let elementPatches = 0;
      let stampPatches = 0;
      const jobs = [];
      zip.forEach((path, e) => {
        if (e.dir) return;
        jobs.push(
          (async () => {
            if (!path.endsWith('.xml')) {
              out.file(path, await e.async('nodebuffer'));
              return;
            }
            let xml = await e.async('string');
            xml = xml.replace(/<ProjectVersion>\d+<\/ProjectVersion>/g, () => {
              elementPatches += 1;
              return `<ProjectVersion>${targetPV}</ProjectVersion>`;
            });
            // align the decorative comment stamp too (not the gate, but keep consistent)
            xml = xml.replace(/DbAppVer="[^"]*" DbPrjVer="[^"]*"/g, () => {
              stampPatches += 1;
              return `DbAppVer="${appVer}" DbPrjVer="${targetPV}"`;
            });
            out.file(path, xml);
          })(),
        );
      });
      await Promise.all(jobs);
      // STORE-friendly DEFLATE; JSZip emits no explicit dir entries for.file() adds.
      const buf = await out.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
      p.outputPath = await writeToolOutput(p.outputPath, buf, { field: 'outputPath', args });
      return {
        outputPath: p.outputPath,
        bytes: buf.length,
        targetProjectVersion: targetPV,
        appVersion: appVer,
        projectVersionSource: stamp.projectVersionSource,
        appVersionSource: stamp.appVersionSource,
        registryRow: stamp.registryRow,
        ...(stamp.warnings.length ? { warnings: stamp.warnings } : {}),
        projectVersionElementsPatched: elementPatches,
        commentStampsPatched: stampPatches,
        note: 'Stamp downgrade clears the import GATE only; verify content imports cleanly (fine clip corrections can drop across a multi-version gap).',
      };
    }
    throw new Error(`Unknown drt action: ${action}`);
  },
};
