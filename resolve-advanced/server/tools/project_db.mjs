/**
 * project_db tool — "beyond-the-API" LIVE Project.db patches (Tier-1 plain columns).
 *
 * Closes documented scripting-API gaps by direct SQLite UPDATE. Every write is gated:
 * project must be CLOSED + auto-backup + schema guard + read-back verify (db-patch.mjs).
 * Uses better-sqlite3 or the node:sqlite fallback.
 *
 * list_folders — read media-pool folders (name + color + lock)
 * rename_folder — Sm2MpFolder.Name (API has NO RenameSubFolder)
 * set_folder_color — Sm2MpFolder.ColorTag (enum, e.g. FOLDER_COLOR_BLUE)
 * list_clips — read media-pool clips (name + mark in/out)
 * set_clip_marks — Sm2MpMedia.MarkIn/MarkOut (set clip in/out points)
 * relayout_node_graphs — rewrite node x/y in every graded ListMgt::LmVersion Body
 *   (whole-project "Cleanup Node Graph"; the UI command has NO scripting API)
 * list_subtitle_styles — read caption style per subtitle track (font + position)
 * set_subtitle_style — patch Sm2TiTrack.FieldsBlob caption style (font family/size/
 *   italic/weight + normalised position). The API exposes NO subtitle styling at all.
 */

import { z } from 'zod';
import { subtitleDbAction, subtitleSchemas } from '../subtitle-db.mjs';
import { retimeDbAction, retimeSchemas } from '../retime-db.mjs';
import { createRequire } from 'node:module';
import { resolveDbPath as _resolveDbPathRaw, responsiveRoots, openGuarded, openProjectDbForWrite, withProjectDbWrite, requireClosed } from '../db-patch.mjs';

// projectName discovery walks library roots that macOS can render UNRESPONSIVE
// (measured: a hung Lite sandbox container froze every lookup). Probe the
// roots with a deadline first and search only the ones that answer; the
// not-found error then names any skipped root.
async function resolveDbPath(p) {
  if (p.projectDb || !p.projectName) return _resolveDbPathRaw(p);
  const { roots, skipped } = await responsiveRoots();
  return _resolveDbPathRaw({ ...p, roots, skippedRoots: skipped });
}

const require = createRequire(import.meta.url);

const dbTarget = {
  projectDb: z.string().optional().describe('Path to Project.db (else resolved from projectName)'),
  projectName: z.string().optional().describe('Project name — auto-found under the Resolve Disk Database'),
};
const confirm = z.boolean().optional().describe('Required true — project must be CLOSED in Resolve before patching');
const dryRun = z.boolean().optional().describe('Report what would change without writing');

// Writers are strict: an unknown key (a misspelled safety flag included) is refused, not dropped.
const listFoldersSchema = z.object({ ...dbTarget });
const renameFolderSchema = z.object({ ...dbTarget, folder: z.string().describe('Current folder name'), newName: z.string(), dryRun, iConfirmProjectClosed: confirm }).strict();
const folderColorSchema = z.object({
  ...dbTarget,
  folder: z.string(),
  color: z.string().describe('e.g. FOLDER_COLOR_BLUE / FOLDER_COLOR_NONE'),
  dryRun,
  iConfirmProjectClosed: confirm,
}).strict();
const listClipsSchema = z.object({ ...dbTarget });
const clipMarksSchema = z.object({
  ...dbTarget,
  clip: z.string().describe('Media-pool clip name'),
  markIn: z.number().int().optional(),
  markOut: z.number().int().optional(),
  dryRun,
  iConfirmProjectClosed: confirm,
}).strict();

const DRY_RUN_NOTE = 'Dry run — nothing written. Re-run with dryRun:false + iConfirmProjectClosed:true (project CLOSED in Resolve).';

/** A writer's dry run: read the target row on a read-only, schema-guarded open. */
function previewRow(dbPath, guard, table, name, describe) {
  const db = openGuarded(dbPath, guard);
  try {
    const row = selectOne(db, table, 'Name', name);
    return { dryRun: true, backup: null, ...describe(db, row), note: DRY_RUN_NOTE };
  } finally {
    db.close();
  }
}

const relayoutSchema = z.object({
  ...dbTarget,
  dryRun: z.boolean().optional().describe('Report what would change without writing'),
  originX: z.number().int().optional().describe('Clean-row start x (default 290 — matches native Cleanup Node Graph)'),
  originY: z.number().int().optional().describe('Clean-row y (default 428)'),
  spacingX: z.number().int().optional().describe('Clean-row x spacing (default 495)'),
  spacingY: z.number().int().optional().describe('Lane pitch for stacked branches (default 178)'),
  layout: z.enum(['topology', 'row']).optional().describe('topology (default) or row'),
  iConfirmProjectClosed: confirm,
}).strict();

const listSubtitleStylesSchema = z.object({ ...dbTarget });
const setSubtitleStyleSchema = z.object({
  ...dbTarget,
  timeline: z.string().describe('Timeline name carrying the subtitle track'),
  track: z.number().int().min(1).optional().describe('1-based subtitle track index within that timeline (default 1)'),
  family: z.string().optional().describe('Font family, e.g. "Montserrat"'),
  pointSize: z.number().int().optional().describe('Font point size'),
  weight: z.number().int().optional().describe('Qt font weight (50 = Regular, 75 = Bold)'),
  italic: z.boolean().optional(),
  styleName: z.string().optional().describe('Qt style name, e.g. "Regular" / "Bold" / "Oblique"'),
  positionX: z.number().optional().describe('Normalised X (0-1, 0.5 = centre)'),
  positionY: z.number().optional().describe('Normalised Y (0-1)'),
  dryRun: z.boolean().optional().describe('Report the decoded before/after without writing'),
  iConfirmProjectClosed: confirm,
}).strict();

// Subtitle tracks are Sm2TiTrack rows with Type = 2, linked to their timeline via
// Sm2TiTrack.Sequence -> Sm2Sequence.Sm2Sequence_id -> Sm2Timeline. (Note the join
// column is `Sequence`, NOT the same-table `Sm2Sequence_id`, which is null here.)
const SUBTITLE_TRACK_QUERY = `
  SELECT tl.Name AS timeline, tr.Sm2TiTrack_id AS id, tr.FieldsBlob AS blob
  FROM Sm2TiTrack tr
  JOIN Sm2Sequence sq ON tr.Sequence = sq.Sm2Sequence_id
  JOIN Sm2Timeline tl ON sq.Sm2Timeline_id = tl.Sm2Timeline_id
  WHERE tr.Type = 2
  ORDER BY tl.Name, tr.rowid`;

function selectOne(db, table, col, value) {
  const rows = db.prepare(`SELECT rowid AS rid, Name FROM ${table} WHERE Name = ?`).all(value);
  if (!rows.length) throw new Error(`no ${table} named "${value}"`);
  if (rows.length > 1) throw new Error(`multiple ${table} named "${value}" (${rows.length}) — ambiguous`);
  return rows[0];
}

export const projectDbTool = {
  name: 'project_db',
  // Every action this tool dispatches. The server advertises these in the tool's schema and
  // names them when an unknown one is asked for; test/tool-actions.test.mjs keeps the list equal
  // to the dispatch below.
  actions: [
    'list_folders', 'rename_folder', 'set_folder_color', 'list_clips', 'set_clip_marks',
    'relayout_node_graphs', 'list_subtitle_styles', 'set_subtitle_style',
    ...Object.keys(subtitleSchemas),
    ...Object.keys(retimeSchemas),
  ],
  description:
    'Beyond-the-API Project.db patches: list_folders, rename_folder, set_folder_color, list_clips, set_clip_marks, relayout_node_graphs, list_subtitle_styles, set_subtitle_style (basic track font/position, NOT animation presets). ' +
    'Subtitle actions: list_subtitle_presets(projectName|projectDb, timeline?) reads linked Fusion animation presets; ' +
    'copy_subtitle_preset(sourceProject|sourceProjectDb, sourceTimeline, sourceTrack?, projectName|projectDb, timeline, track?, replace?, inputs?); ' +
    'set_subtitle_preset(projectName|projectDb, timeline, track?, inputs) edits Word Highlight controls: font, fontStyle, size, position:[x,y], textRed/Green/Blue/Alpha, highlightRed/Green/Blue, outlineRed/Green/Blue, outlineEnabled:0|1, thickness, shadowEnabled:0|1, shadowRed/Green/Blue, shadowOffset:[x,y], shadowSoftness/X/Y, horizontalAlign/verticalAlign (justification integers; the centred reference stores 3); RGB 0..1. Shadow is shading element 8, a drop shadow, not a stroke on every word. allWordsOutlineEnabled:0|1, allWordsOutlineRed/Green/Blue, allWordsOutlineThickness draw an outline on every word (Text+ element 4; outline* above is the spoken word only). Spoken-word highlight: highlightFillEnabled:0|1, highlightSoftness/Glow/Blend, and a background pill highlightBackgroundEnabled:0|1, highlightBackgroundRed/Green/Blue, highlightBackgroundOffsetX/OffsetY/Width/Height/Round/Softness/Glow/Blend. Layout: wordsPerLine (integer >=1), writeOn:0|1, showSpeaker:0|1. Per-word scale and cue transitions are not literal inputs and are refused. ' +
    'list_captions(projectName|projectDb, timeline, track?) returns text, start/end and words plus originalWords; ' +
    'write_captions(same selectors, add:[{text,start,end,words:[{text,start,end}]}]?, replace:[{id,text,start,end,words}]?, delete:[id]?, templateCaptionId?) edits/adds/deletes in one transaction; all times are absolute timeline frames, end exclusive, caption frames integers, word frames may be fractional; ' +
    'check_captions(same selectors, maxCharacters?:24) flags timing gaps/zero lengths/overflow heuristics. Subtitle track defaults to 1. ' +
    'Speed ramps: list_video_items(projectName|projectDb, timeline?) lists video items with their decoded retime; '+
    'set_speed_ramp(projectName|projectDb, itemId | timeline+track?+index?, segments:[{durationFrames, speed, easeFrames?}], allowRetimed?, dryRun?) writes a variable-speed ramp from the clip head (Studio 21 protobuf Sm2TimeMap + Duration; render-verified on 21.0.4.5); easeFrames (frames, or auto) eases the speed point where that segment starts, like Ease In and Out. ' +
    'rename_folder, set_folder_color and set_clip_marks also take dryRun:true to preview the change without writing. Writes refuse keys they do not know rather than ignoring them. ' +
    'New subtitle and speed-ramp writes require Resolve fully QUIT (checked through the process list) and iConfirmProjectClosed:true; dryRun:true previews without writing. Unique SQLite snapshot backup, schema guards, atomic transaction and readback. Readback is not render verification. Uses better-sqlite3 or node:sqlite (Node 22.16+ / 23.8+); automatic Windows/macOS/Linux library discovery.',
  async handler({ action, args }) {
    if (Object.hasOwn(subtitleSchemas, action)) return subtitleDbAction(action, args, resolveDbPath);
    if (Object.hasOwn(retimeSchemas, action)) return retimeDbAction(action, args, resolveDbPath);
    if (action === 'list_folders') {
      const p = listFoldersSchema.parse(args);
      const db = openGuarded(await resolveDbPath(p), { table: 'Sm2MpFolder', column: 'Name' });
      try {
        return { folders: db.prepare('SELECT Name, ColorTag FROM Sm2MpFolder ORDER BY Name').all() };
      } finally {
        db.close();
      }
    }
    if (action === 'rename_folder') {
      const p = renameFolderSchema.parse(args);
      const guard = { table: 'Sm2MpFolder', column: 'Name', label: 'rename-folder' };
      if (p.dryRun) {
        return previewRow(await resolveDbPath(p), guard, 'Sm2MpFolder', p.folder, () => ({ from: p.folder, to: p.newName }));
      }
      requireClosed(p);
      const dbPath = await resolveDbPath(p);
      return withProjectDbWrite(dbPath, p, guard, (db) => {
        const row = selectOne(db, 'Sm2MpFolder', 'Name', p.folder);
        db.prepare('UPDATE Sm2MpFolder SET Name = ? WHERE rowid = ?').run(p.newName, row.rid);
        const after = db.prepare('SELECT Name FROM Sm2MpFolder WHERE rowid = ?').get(row.rid);
        return { from: p.folder, to: p.newName, verified: after.Name === p.newName };
      });
    }
    if (action === 'set_folder_color') {
      const p = folderColorSchema.parse(args);
      const guard = { table: 'Sm2MpFolder', column: 'ColorTag', label: 'folder-color' };
      if (p.dryRun) {
        return previewRow(await resolveDbPath(p), guard, 'Sm2MpFolder', p.folder, (db, row) => ({
          folder: p.folder,
          before: db.prepare('SELECT ColorTag FROM Sm2MpFolder WHERE rowid = ?').get(row.rid).ColorTag,
          color: p.color,
        }));
      }
      requireClosed(p);
      const dbPath = await resolveDbPath(p);
      return withProjectDbWrite(dbPath, p, guard, (db) => {
        const row = selectOne(db, 'Sm2MpFolder', 'Name', p.folder);
        db.prepare('UPDATE Sm2MpFolder SET ColorTag = ? WHERE rowid = ?').run(p.color, row.rid);
        const after = db.prepare('SELECT ColorTag FROM Sm2MpFolder WHERE rowid = ?').get(row.rid);
        return { folder: p.folder, color: p.color, verified: after.ColorTag === p.color };
      });
    }
    if (action === 'list_clips') {
      const p = listClipsSchema.parse(args);
      const db = openGuarded(await resolveDbPath(p), { table: 'Sm2MpMedia', column: 'MarkIn' });
      try {
        return { clips: db.prepare('SELECT Name, MarkIn, MarkOut FROM Sm2MpMedia ORDER BY Name LIMIT 500').all() };
      } finally {
        db.close();
      }
    }
    if (action === 'set_clip_marks') {
      const p = clipMarksSchema.parse(args);
      if (p.markIn == null && p.markOut == null) throw new Error('provide markIn and/or markOut');
      const guard = { table: 'Sm2MpMedia', column: 'MarkIn', label: 'clip-marks' };
      if (p.dryRun) {
        return previewRow(await resolveDbPath(p), guard, 'Sm2MpMedia', p.clip, (db, row) => {
          const now = db.prepare('SELECT MarkIn, MarkOut FROM Sm2MpMedia WHERE rowid = ?').get(row.rid);
          return {
            clip: p.clip,
            before: { markIn: now.MarkIn, markOut: now.MarkOut },
            after: { markIn: p.markIn ?? now.MarkIn, markOut: p.markOut ?? now.MarkOut },
          };
        });
      }
      requireClosed(p);
      const dbPath = await resolveDbPath(p);
      return withProjectDbWrite(dbPath, p, guard, (db) => {
        const row = selectOne(db, 'Sm2MpMedia', 'Name', p.clip);
        if (p.markIn != null) db.prepare('UPDATE Sm2MpMedia SET MarkIn = ? WHERE rowid = ?').run(p.markIn, row.rid);
        if (p.markOut != null) db.prepare('UPDATE Sm2MpMedia SET MarkOut = ? WHERE rowid = ?').run(p.markOut, row.rid);
        const after = db.prepare('SELECT MarkIn, MarkOut FROM Sm2MpMedia WHERE rowid = ?').get(row.rid);
        const verified = (p.markIn == null || after.MarkIn === p.markIn) && (p.markOut == null || after.MarkOut === p.markOut);
        return { clip: p.clip, markIn: after.MarkIn, markOut: after.MarkOut, verified };
      });
    }
    if (action === 'relayout_node_graphs') {
      const p = relayoutSchema.parse(args);
      const layout = require('../../vendor/drx-codec/node-layout.js');
      const layoutOpts = { originX: p.originX, originY: p.originY, spacingX: p.spacingX, spacingY: p.spacingY, layout: p.layout };
      const dbPath = await resolveDbPath(p);
      const write = !p.dryRun;
      if (write) requireClosed(p);
      const guard = { table: 'ListMgt::LmVersion', column: 'HasCorrection', label: 'relayout' };
      const { db, backup: bak } = write
        ? await openProjectDbForWrite(dbPath, p, guard)
        : { db: openGuarded(dbPath, guard), backup: null };
      try {
        const rows = db
          .prepare('SELECT "ListMgt::LmVersion_id" AS id, Body FROM "ListMgt::LmVersion" WHERE HasCorrection = 1 AND Body IS NOT NULL')
          .all();
        const update = write ? db.prepare('UPDATE "ListMgt::LmVersion" SET Body = ? WHERE "ListMgt::LmVersion_id" = ?') : null;
        let relaid = 0;
        let alreadyClean = 0;
        const changed = [];
        const skipped = [];
        for (const row of rows) {
          let r;
          try {
            r = await layout.relayoutBody(Buffer.from(row.Body), layoutOpts);
          } catch (e) {
            // Not every HasCorrection row is a rewritable graph (e.g. odd still bodies) —
            // skip and REPORT rather than corrupting or failing the whole sweep.
            skipped.push({ id: row.id, reason: e.message });
            continue;
          }
          const before = await layout.readNodePositions(Buffer.from(row.Body));
          // ≤2px tolerance: native Cleanup rounds spacing slightly differently
          // (786 vs our even 785) — don't churn rows that are already clean.
          const clean =
            before.length === r.positions.length &&
            before.every(([bx, by], i) => bx != null && Math.abs(bx - r.positions[i][0]) <= 2 && Math.abs(by - r.positions[i][1]) <= 2);
          if (clean) {
            alreadyClean++;
            continue;
          }
          if (write) {
            update.run(r.body, row.id);
            // Read-back verify: the stored blob must decode to the new positions.
            const back = db.prepare('SELECT Body FROM "ListMgt::LmVersion" WHERE "ListMgt::LmVersion_id" = ?').get(row.id);
            const verify = await layout.readNodePositions(Buffer.from(back.Body));
            if (JSON.stringify(verify) !== JSON.stringify(r.positions)) {
              throw new Error(`read-back verify failed on row ${row.id} — restore from backup ${bak}`);
            }
          }
          relaid++;
          if (changed.length < 50) changed.push({ id: row.id, nodes: r.nodeCount, before, after: r.positions });
        }
        return {
          dryRun: !write,
          backup: bak,
          gradedVersions: rows.length,
          [write ? 'relaidOut' : 'wouldRelayout']: relaid,
          alreadyClean,
          skipped,
          changed,
          note: write
            ? 'Resolve caches open projects IN MEMORY: fully QUIT Resolve and relaunch before reopening this project, or the patched layout will not be visible (and an oversave could revert it).'
            : 'Dry run — nothing written. Re-run with dryRun:false + iConfirmProjectClosed:true (project CLOSED in Resolve).',
        };
      } finally {
        db.close();
      }
    }
    if (action === 'list_subtitle_styles') {
      const p = listSubtitleStylesSchema.parse(args);
      const style = require('../../vendor/drp-format/subtitle-style.js');
      const db = openGuarded(await resolveDbPath(p), { table: 'Sm2TiTrack', column: 'FieldsBlob' });
      try {
        const counts = new Map();
        const tracks = [];
        for (const row of db.prepare(SUBTITLE_TRACK_QUERY).all()) {
          const n = (counts.get(row.timeline) || 0) + 1;
          counts.set(row.timeline, n);
          const entry = { timeline: row.timeline, track: n };
          try {
            const dec = style.decodeSubtitleStyle(Buffer.from(row.blob));
            entry.styled = dec.styled;
            if (dec.styled) {
              entry.font = dec.font && {
                family: dec.font.family,
                pointSize: dec.font.pointSize,
                weight: dec.font.weight,
                italic: dec.font.italic,
                styleName: dec.font.styleName,
              };
              entry.position = dec.position;
              entry.opaqueParams = dec.opaque.length;
            }
          } catch (e) {
            // Report an undecodable track rather than failing the whole listing.
            entry.error = e.message;
          }
          tracks.push(entry);
        }
        return {
          tracks,
          note: tracks.some((t) => t.styled === false)
            ? 'Tracks with styled:false carry no style blob (Resolve writes a NumLayers-only stub until the track is styled once in the UI); set_subtitle_style cannot patch those. This covers scripted routes too: a track built by MediaPool.ImportMedia(srt) + AppendToTimeline([srtClip]) reports styled:false (confirmed on Studio 21.0.4.5, issue #169), so style once in the UI regardless of how the track was created.'
            : undefined,
        };
      } finally {
        db.close();
      }
    }
    if (action === 'set_subtitle_style') {
      const p = setSubtitleStyleSchema.parse(args);
      const style = require('../../vendor/drp-format/subtitle-style.js');
      const changes = {};
      for (const k of ['family', 'pointSize', 'weight', 'italic', 'styleName']) {
        if (p[k] != null) changes[k] = p[k];
      }
      if ((p.positionX == null) !== (p.positionY == null)) {
        throw new Error('positionX and positionY must be given together');
      }
      if (p.positionX != null) changes.position = { x: p.positionX, y: p.positionY };
      if (!Object.keys(changes).length) throw new Error('nothing to change — pass family/pointSize/weight/italic/styleName and/or positionX+positionY');

      const write = !p.dryRun;
      if (write) requireClosed(p);
      const dbPath = await resolveDbPath(p);
      const guard = { table: 'Sm2TiTrack', column: 'FieldsBlob', label: 'subtitle-style' };
      const { db, backup: bak } = write
        ? await openProjectDbForWrite(dbPath, p, guard)
        : { db: openGuarded(dbPath, guard), backup: null };
      try {
        const wanted = p.track || 1;
        let seen = 0;
        let target = null;
        for (const row of db.prepare(SUBTITLE_TRACK_QUERY).all()) {
          if (row.timeline !== p.timeline) continue;
          seen += 1;
          if (seen === wanted) { target = row; break; }
        }
        if (!target) {
          throw new Error(`timeline "${p.timeline}" has no subtitle track ${wanted} (found ${seen}) — run list_subtitle_styles`);
        }
        const before = style.decodeSubtitleStyle(Buffer.from(target.blob));
        const patched = style.encodeSubtitleStyle(Buffer.from(target.blob), changes);
        const after = style.decodeSubtitleStyle(patched);
        if (write) {
          db.prepare('UPDATE Sm2TiTrack SET FieldsBlob = ? WHERE Sm2TiTrack_id = ?').run(patched, target.id);
          const back = db.prepare('SELECT FieldsBlob FROM Sm2TiTrack WHERE Sm2TiTrack_id = ?').get(target.id);
          const verify = style.decodeSubtitleStyle(Buffer.from(back.FieldsBlob));
          if (verify.font.raw !== after.font.raw || JSON.stringify(verify.position) !== JSON.stringify(after.position)) {
            throw new Error(`read-back verify failed on track ${target.id} — restore from backup ${bak}`);
          }
        }
        return {
          dryRun: !write,
          backup: bak,
          timeline: p.timeline,
          track: wanted,
          before: { font: before.font && before.font.raw, position: before.position },
          after: { font: after.font && after.font.raw, position: after.position },
          opaqueParamsPreserved: JSON.stringify(before.opaque) === JSON.stringify(after.opaque),
          note: write
            ? 'Resolve caches open projects IN MEMORY: fully QUIT Resolve and relaunch before reopening this project, or the patched style will not be visible (and an oversave could revert it). This is a whole-TRACK style, not per-caption.'
            : 'Dry run — nothing written. Re-run with dryRun:false + iConfirmProjectClosed:true (project CLOSED in Resolve).',
        };
      } finally {
        db.close();
      }
    }
    throw new Error(`Unknown project_db action: ${action}`);
  },
};
