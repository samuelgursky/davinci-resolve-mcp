/**
 * drp tool — DaVinci Resolve project (.drp) authoring + editing. All actions
 * local/offline (the server-only validate/validate_async/status from a
 * managed/API-backed build are intentionally omitted — this MCP has no API backend).
 *
 * Author: create_empty_project, assemble_timeline, add_media_clip
 * Place: place_fusion_title, place_generator, place_transition
 * Edit: move_clip, delete_clip, trim_clip, trim_clip_head, split_clip, ripple_timeline
 * Media: relink_media, repoint_media
 * Grade: inject_grades, extract_node_graphs, relayout_node_graphs, diff
 * Nested: list_nested, read_nested, read_nested_titles, set_nested_title_text (compounds + nested timelines)
 */

import fs from 'node:fs/promises';
import { writeToolOutput, resolveOutputPath, wantsOverwrite } from '../output-root.mjs';
import { z } from 'zod';
import { drp } from '../libs.mjs';
import { decodeGroupGrades } from '../group-grade-read.mjs';
import { relayoutDrpNodeGraphs, GRAPH_KINDS } from '../drp-node-graph-relayout.mjs';

/** Say which mappings named no clip, so a mistyped path does not read as a relink. */
function unmatchedMappings(relinked) {
  const unmatched = relinked.filter((r) => !r.blobsEdited && !r.textRefs).map((r) => r.from);
  return unmatched.length
    ? { unmatched, warning: 'No clip is stored with these paths, so nothing was changed for them. Paths must match exactly, including upper and lower case.' }
    : {};
}

/**
 * Write a relinked project, then read the file back: if it is not the buffer the library
 * checked, delete it and fail rather than leave an unchecked project behind.
 */
async function writeVerifiedMedia(outputPath, buffer, args) {
  const out = await writeToolOutput(outputPath, buffer, { field: 'outputPath', args });
  const written = await fs.readFile(out);
  if (!written.equals(buffer)) {
    await fs.rm(out, { force: true });
    throw new Error(`The project written to ${out} did not read back as checked; it was deleted.`);
  }
  return out;
}

const xmlEscape = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&apos;');

// Selector fields shared by the in-place edit ops.
const sel = {
  clipIndex: z.number().int().nonnegative().optional().describe('0-based clip on the track (default 0)'),
  clipDbId: z.string().optional().describe('Select the clip by DbId'),
  nameContains: z.string().optional().describe('Select the clip by Name substring; refused when it fits more than one clip'),
  timelineUuid: z.string().optional().describe('Which timeline: its SeqContainer, sequence, timeline or media-pool DbId. Needed when the archive holds more than one'),
  trackType: z.enum(['video', 'audio']).optional().describe('Track vector: video (default) or audio'),
};
const io = {
  drpPath: z.string().describe('Absolute path to the source.drp'),
  outputPath: z.string().describe('Absolute path for the written .drp'),
};
// An edit names its target. An argument it does not know (a mistyped selector) is refused: dropped,
// it would leave the default target, which is the first clip.
const overwrite = z.boolean().optional().describe('Replace outputPath if it exists');
const edit = (shape) => z.object({ ...io, overwrite, ...shape }).strict();

const strList = z.union([z.string(), z.array(z.string())]);
const graphScope = z
  .object({
    timelines: strList.optional().describe('Timeline name(s), exact or glob. Clip graphs only — group/remote graphs never match a timeline selector.'),
    tracks: z.array(z.number().int().positive()).optional().describe('1-based video track indices'),
    clipIds: z.array(z.string()).optional().describe('Timeline-item DbIds (= the scripting API unique ids)'),
    excludeClipIds: z.array(z.string()).optional(),
    names: strList.optional().describe('Clip name glob(s), e.g. "A0*.mov"'),
    media: strList.optional().describe('Media file name or full path glob(s)'),
    frames: z.tuple([z.number().int(), z.number().int()]).optional().describe('Record-frame range [in, out] (absolute timeline frames, as the .drp stores them); any overlapping clip matches'),
    clipRange: z.tuple([z.number().int().positive(), z.number().int().positive()]).optional().describe('1-based clip position range on the track [from, to]'),
    groups: z.array(z.string()).optional().describe('Color group name glob(s) — clip graphs in the group plus the group graphs themselves'),
    excludeGroups: z.array(z.string()).optional(),
    kinds: z.array(z.enum(GRAPH_KINDS)).optional().describe('local (clip versions), remote (media-pool versions), group (pre/post clip), sequence (timeline-level). Default all.'),
    versions: z.enum(['all', 'active']).optional().describe('all versions of a clip (default) or only the active one'),
    versionNames: strList.optional().describe('Version name glob(s), e.g. "Version 2" or "Pre*"'),
    gradedOnly: z.boolean().optional().describe('Default true: HasCorrection set OR ≥2 nodes. false sweeps single-node ungraded graphs too'),
    minNodes: z.number().int().nonnegative().optional(),
    maxNodes: z.number().int().nonnegative().optional(),
    nodeLabels: strList.optional().describe('Match graphs containing a node whose label matches the glob(s)'),
  })
  .strict();

const nestedSel = {
  name: z.string().optional().describe('Compound or nested-timeline name as it appears in the media pool; refused when two share it'),
  sequenceDbId: z.string().optional().describe('Select by the sequenceDbId that list_nested reports'),
};

const S = {
  create_empty_project: z.object({ outputPath: io.outputPath, overwrite, timelineName: z.string().optional() }).strict(),
  assemble_timeline: z.object({
    outputPath: io.outputPath,
    overwrite,
    spec: z
      .object({})
      .passthrough()
      .describe('{ timelineName?, elements:[{type:"title"|"generator",track,startFrame,...}], transitions? } — startFrame >= 86400'),
  }).strict(),
  add_media_clip: z.object({
    outputPath: io.outputPath,
    overwrite,
    mediaFile: z.string(),
    spec: z.object({ width: z.number().int(), height: z.number().int(), frameCount: z.number().int(), fps: z.number() }),
    timelineName: z.string().optional(),
    durationFrames: z.number().int().positive().optional(),
  }).strict(),
  place_fusion_title: edit({
    startFrame: z.number().int(),
    trackIndex: z.number().int().positive().optional(),
    durationFrames: z.number().int().positive().optional(),
    name: z.string().optional(),
    text: z.string().optional(),
    font: z.string().optional(),
    style: z.string().optional(),
    size: z.number().optional(),
    vJustify: z.number().int().optional(),
    hJustify: z.number().int().optional(),
    color: z.object({ r: z.number(), g: z.number(), b: z.number() }).partial().optional(),
    timelineUuid: sel.timelineUuid,
  }),
  place_generator: edit({
    startFrame: z.number().int(),
    generatorName: z.string().optional(),
    trackIndex: z.number().int().positive().optional(),
    durationFrames: z.number().int().positive().optional(),
    timelineUuid: sel.timelineUuid,
  }),
  place_transition: edit({
    track: z.number().int().positive(),
    atFrame: z.number().int(),
    durationFrames: z.number().int().positive().optional(),
    trackType: z.enum(['video', 'audio']).optional().describe('video (default) or audio (a cross-fade)'),
    type: z.enum(['dissolve', 'wipe', 'dip', 'additive', 'smooth-cut', 'non-additive']).optional().describe('Video style (default dissolve)'),
    spanStart: z.number().int().optional().describe('First frame of the transition; default centres it on the cut'),
    timelineUuid: sel.timelineUuid,
  }),
  move_clip: edit({ fromTrack: z.number().int().positive(), toTrack: z.number().int().positive(), toStart: z.number().int().optional(), ...sel }),
  delete_clip: edit({ fromTrack: z.number().int().positive(), ripple: z.boolean().optional(), ...sel }),
  trim_clip: edit({ track: z.number().int().positive(), newDuration: z.number().int().positive(), ripple: z.boolean().optional(), ...sel }),
  trim_clip_head: edit({ track: z.number().int().positive(), frames: z.number().int().positive(), ripple: z.boolean().optional(), ...sel }),
  split_clip: edit({ track: z.number().int().positive(), at: z.number().int(), timelineUuid: sel.timelineUuid, trackType: sel.trackType }),
  ripple_timeline: edit({ at: z.number().int(), delta: z.number().int(), timelineUuid: sel.timelineUuid }),
  relink_media: edit({ mappings: z.array(z.object({ from: z.string(), to: z.string(), clipId: z.string().optional() })).describe('[{from,to,clipId?}] absolute paths. Changes only the clips whose stored path is exactly `from` (clipId = a Media Pool item DbId or UniqueMediaPoolItemId narrows it to that one item); other clips, including ones in the same folder, are left byte-identical. The written file is read back offline and must differ only there (readBackVerified); it has not been opened in Resolve. Refused when a stored media identity cannot be decoded') }),
  repoint_media: edit({ mappings: z.array(z.object({ from: z.string(), to: z.string(), clipId: z.string().optional(), fromSpec: z.object({}).passthrough().optional(), toSpec: z.object({}).passthrough().optional() })).describe('[{from,to,clipId?,fromSpec?,toSpec?}] spec={width,height,frameCount,fps}. Same matching as relink_media, plus writes toSpec into the matched clip\'s cached specs; a fromSpec that does not match what is stored is refused') }),
  inject_grades: edit({ grades: z.array(z.object({}).passthrough()).describe('[{ clipId|resolveId, drxContent }] — each grade replaces the clip\'s ACTIVE version; other versions are untouched. A grade that cannot be decoded is refused') }),
  extract_node_graphs: z.object({ drpPath: io.drpPath, includeBodyHex: z.boolean().optional() }),
  list_nested: z.object({
    drpPath: io.drpPath,
  }),
  read_nested: z.object({
    drpPath: io.drpPath,
    ...nestedSel,
  }),
  read_nested_titles: z.object({
    drpPath: io.drpPath,
    ...nestedSel,
  }),
  set_nested_title_text: edit({
    ...nestedSel,
    titleIndex: z.number().int().nonnegative().optional().describe('Which title inside, if several (default 0)'),
    text: z.string().optional().describe('New on-screen text. No double quotes.'),
    font: z.string().optional(),
    style: z.string().optional(),
    size: z.number().optional(),
  }),
  relayout_node_graphs: z.object({
    drpPath: io.drpPath,
    outputPath: z.string().optional().describe('Where to write the relaid-out .drp (never the source). Omit for a dry run.'),
    overwrite,
    dryRun: z.boolean().optional().describe('Report without writing (default: true when outputPath is omitted)'),
    scope: z.union([graphScope, z.array(graphScope)]).optional().describe('One scope (selectors AND) or several (rows union). Omit = every graded graph in the project.'),
    layout: z
      .object({
        originX: z.number().int().optional().describe('Clean-row start x (default 290 — matches native Cleanup Node Graph)'),
        originY: z.number().int().optional().describe('Clean-row y (default 428)'),
        spacingX: z.number().int().optional().describe('Clean-row x spacing (default 495)'),
        spacingY: z.number().int().optional().describe('Lane pitch for stacked branches (default 178 — Resolve\'s vertical placement grid; not yet measured against native Cleanup on a mixer graph)'),
        mode: z.enum(['topology', 'row']).optional().describe('topology (default): rank by wiring, stack branches into lanes; row: one row in list order (pre-2026-09-14 behaviour)'),
      })
      .optional(),
    includeLabels: z.boolean().optional().describe('Decode node labels into every item (slower; implied by scope.nodeLabels)'),
    itemLimit: z.number().int().positive().optional().describe('Cap on report items (default 2000)'),
  }).strict(),
  extract_group_grades: z.object({
    drpPath: io.drpPath,
    groups: z.array(z.string()).optional().describe('Color group names; default = all groups in the project'),
    includePreClip: z.boolean().optional(),
  }),
  diff: z.object({ pathA: z.string(), pathB: z.string() }),
  extract_lut_refs: z.object({ drpPath: io.drpPath }),
};

// Ops that take (drpPath, opts) and return { buffer,...accounting }. We strip
// the buffer from the response after writing it.
async function writeOp(fnName, drpPath, opts, outputPath, args) {
  const gen = drp();
  if (typeof gen[fnName] !== 'function') return { error: `drp-format does not expose ${fnName}` };
  const res = await gen[fnName](drpPath, opts);
  outputPath = await writeToolOutput(outputPath, res.buffer, { field: 'outputPath', args });
  return { outputPath, bytes: res.buffer.length, ...res, buffer: undefined };
}

export const drpTool = {
  name: 'drp',
  // Every action this tool dispatches. The server advertises these in the tool's schema and
  // names them when an unknown one is asked for; test/tool-actions.test.mjs keeps the list equal
  // to the dispatch below.
  actions: [
    'create_empty_project', 'assemble_timeline', 'add_media_clip', 'place_fusion_title',
    'place_generator', 'place_transition', 'move_clip', 'delete_clip', 'trim_clip', 'trim_clip_head',
    'split_clip', 'ripple_timeline', 'relink_media', 'repoint_media', 'inject_grades', 'diff',
    'extract_lut_refs', 'extract_node_graphs', 'list_nested', 'read_nested', 'read_nested_titles',
    'set_nested_title_text', 'relayout_node_graphs', 'extract_group_grades',
  ],
  description:
    'DaVinci Resolve project (.drp) authoring + editing — offline, no Resolve required. Actions: create_empty_project, assemble_timeline, add_media_clip, place_fusion_title, place_generator, place_transition, move_clip, delete_clip, trim_clip, trim_clip_head, split_clip, ripple_timeline, relink_media, repoint_media, inject_grades, extract_node_graphs, relayout_node_graphs (whole-project "Cleanup Node Graph" on an exported .drp — every node graph the project carries: every LOCAL version of every clip, remote versions, group pre/post, timeline-level; scoped by timeline/track/clip id/name/media/frame range/clip position/color group/version/node count/node label; grade content byte-preserved, HasCorrection untouched, dry-run report + read-back verify; round trip: project_manager.export_project → relayout_node_graphs → project_manager.import_project as a sibling project), extract_group_grades, diff, extract_lut_refs, list_nested, read_nested, read_nested_titles, set_nested_title_text.',
  async handler({ action, args }) {
    const gen = drp();

    if (action === 'create_empty_project') {
      const p = S.create_empty_project.parse(args);
      const res = await gen.createEmptyProject({ timelineName: p.timelineName });
      p.outputPath = await writeToolOutput(p.outputPath, res.buffer, { field: 'outputPath', args });
      return { outputPath: p.outputPath, bytes: res.buffer.length, timelineName: res.timelineName, startFrame: res.startFrame };
    }
    if (action === 'assemble_timeline') {
      const p = S.assemble_timeline.parse(args);
      const res = await gen.assembleTimeline(p.spec);
      p.outputPath = await writeToolOutput(p.outputPath, res.buffer, { field: 'outputPath', args });
      return { outputPath: p.outputPath, bytes: res.buffer.length, timelineName: res.timelineName, startFrame: res.startFrame };
    }
    if (action === 'add_media_clip') {
      const p = S.add_media_clip.parse(args);
      const res = await gen.addMediaClip({ mediaFile: p.mediaFile, spec: p.spec, timelineName: p.timelineName, durationFrames: p.durationFrames });
      p.outputPath = await writeToolOutput(p.outputPath, res.buffer, { field: 'outputPath', args });
      return { outputPath: p.outputPath, bytes: res.buffer.length, timelineName: res.timelineName, mediaFile: res.mediaFile };
    }

    if (action === 'place_fusion_title') {
      const p = S.place_fusion_title.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('placeFusionTitle', drpPath, opts, outputPath, args);
    }
    if (action === 'place_generator') {
      const p = S.place_generator.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('placeGenerator', drpPath, opts, outputPath, args);
    }
    if (action === 'place_transition') {
      const p = S.place_transition.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('placeTransition', drpPath, opts, outputPath, args);
    }
    if (action === 'move_clip') {
      const p = S.move_clip.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('moveClip', drpPath, opts, outputPath, args);
    }
    if (action === 'delete_clip') {
      const p = S.delete_clip.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('deleteClip', drpPath, opts, outputPath, args);
    }
    if (action === 'trim_clip') {
      const p = S.trim_clip.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('trimClip', drpPath, opts, outputPath, args);
    }
    if (action === 'trim_clip_head') {
      const p = S.trim_clip_head.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('trimClipHead', drpPath, opts, outputPath, args);
    }
    if (action === 'split_clip') {
      const p = S.split_clip.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('splitClip', drpPath, opts, outputPath, args);
    }
    if (action === 'ripple_timeline') {
      const p = S.ripple_timeline.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('rippleTimeline', drpPath, opts, outputPath, args);
    }

    if (action === 'relink_media') {
      const p = S.relink_media.parse(args);
      const res = await gen.relinkMedia(p.drpPath, { mappings: p.mappings });
      p.outputPath = await writeVerifiedMedia(p.outputPath, res.buffer, args);
      return { outputPath: p.outputPath, bytes: res.buffer.length, relinked: res.relinked, clipBlobsPatched: res.clipBlobsPatched, readBackVerified: true, ...unmatchedMappings(res.relinked) };
    }
    if (action === 'repoint_media') {
      const p = S.repoint_media.parse(args);
      const res = await gen.repointMedia(p.drpPath, { mappings: p.mappings });
      p.outputPath = await writeVerifiedMedia(p.outputPath, res.buffer, args);
      return { outputPath: p.outputPath, bytes: res.buffer.length, relinked: res.relinked, specPatched: res.specPatched, clipBlobsPatched: res.clipBlobsPatched, readBackVerified: true, ...unmatchedMappings(res.relinked) };
    }

    if (action === 'inject_grades') {
      const p = S.inject_grades.parse(args);
      // Refuse a bad destination before the work, and check it again at the write itself.
      resolveOutputPath(p.outputPath, { field: 'outputPath', overwrite: wantsOverwrite(args), args });
      const report = await gen.injectGrades(p.drpPath, p.grades, {
        write: async (data) => { p.outputPath = await writeToolOutput(p.outputPath, data, { field: 'outputPath', args }); },
      });
      return { outputPath: p.outputPath, gradeCount: p.grades.length, bytes: report.bytes, clipsInjected: report.clipsInjected, misses: report.misses };
    }
    if (action === 'diff') {
      const p = S.diff.parse(args);
      return gen.diff(p.pathA, p.pathB);
    }
    if (action === 'extract_lut_refs') {
      const p = S.extract_lut_refs.parse(args);
      if (typeof gen.extractProjectLUTRefs !== 'function') return { error: 'drp-format does not expose extractProjectLUTRefs' };
      const refs = await gen.extractProjectLUTRefs(p.drpPath);
      return { drpPath: p.drpPath, recognizedSlots: gen.LUT_RECOGNIZED_SLOTS, refs,
        ...(refs.length ? {} : { note: 'None of the recognized slots are in this file. A .drp exported by Resolve does not use them, so this is not evidence that the project has no LUTs.' }) };
    }
    if (action === 'extract_node_graphs') {
      const p = S.extract_node_graphs.parse(args);
      const internals = gen.diffInternals || gen._diffInternals;
      const indexFn = internals && internals.indexDrp;
      if (!indexFn) return { error: 'drp-format does not expose diff internals (indexDrp)' };
      const index = await indexFn(p.drpPath);
      const graphs = [];
      for (const clip of index.clipsById.values()) {
        if (!clip.bodyHex) continue;
        const drxContent = `<?xml version="1.0" encoding="UTF-8"?>\n<Resolve_Color_Exchange>\n <Label>${xmlEscape(clip.mediaFilePath || clip.clipId)}</Label>\n <Width>1920</Width>\n <Height>1080</Height>\n <Body>${clip.bodyHex}</Body>\n</Resolve_Color_Exchange>\n`;
        const entry = { clipId: clip.clipId, trackType: clip.trackType, sequence: clip.sequence, mediaFilePath: clip.mediaFilePath, drxContent };
        if (p.includeBodyHex) entry.bodyHex = clip.bodyHex;
        graphs.push(entry);
      }
      return { drpPath: p.drpPath, clipsWithGrade: graphs.length, totalClips: index.clipsById.size, graphs };
    }
    // --- Nested sequences: compounds AND nested timelines. The scripting API
    // cannot walk into a COMPOUND at all (MediaPoolItem.GetTimeline() is None
    // for Type='Compound'), so these have no live counterpart.
    if (action === 'list_nested') {
      const p = S.list_nested.parse(args);
      return { nested: await gen.listNestedSequences(p.drpPath) };
    }
    if (action === 'read_nested') {
      const p = S.read_nested.parse(args);
      return await gen.readNestedSequence(p.drpPath, p);
    }
    if (action === 'read_nested_titles') {
      const p = S.read_nested_titles.parse(args);
      return { titles: await gen.readNestedTitles(p.drpPath, p) };
    }
    if (action === 'set_nested_title_text') {
      const p = S.set_nested_title_text.parse(args);
      const { drpPath, outputPath, ...opts } = p;
      return writeOp('setNestedTitleText', drpPath, opts, outputPath, args);
    }
    if (action === 'relayout_node_graphs') {
      const p = S.relayout_node_graphs.parse(args);
      const dryRun = p.dryRun === undefined ? !p.outputPath : Boolean(p.dryRun);
      if (!dryRun && p.outputPath) p.outputPath = resolveOutputPath(p.outputPath, { field: 'outputPath', overwrite: wantsOverwrite(args), args });
      return relayoutDrpNodeGraphs(p.drpPath, p);
    }
    if (action === 'extract_group_grades') {
      const p = S.extract_group_grades.parse(args);
      const groups = await decodeGroupGrades(p.drpPath, { groups: p.groups, includePreClip: p.includePreClip });
      return { drpPath: p.drpPath, groupCount: Object.keys(groups).length, groups };
    }

    throw new Error(`Unknown drp action: ${action}`);
  },
};
