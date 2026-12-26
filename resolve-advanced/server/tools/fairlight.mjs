/**
 * fairlight tool — Fairlight audio BUS ROUTING (the thing the scripting API
 * cannot do). Patches the reverse-engineered FLStudioModelBA blob.
 *
 * Two surfaces:
 * - codec (offline, pure Node): decode/read a FLStudioModelBA blob you already have.
 * - DB path (validated, case-study 007): operate on a live Resolve project SQLite
 * DB. Requires the OPTIONAL native dep `better-sqlite3` — lazy-loaded so the
 * core server never depends on it.
 *
 * Native Limiter inspection and ceiling changes use only exported .drp copies.
 * They do not need SQLite or a running Resolve session.
 */

import { z } from 'zod';
import path from 'node:path';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import { withProjectDbWrite } from '../db-patch.mjs';
import { optionalDepMessage } from '../capabilities.mjs';
import { writeToolOutput } from '../output-root.mjs';

const require = createRequire(import.meta.url);
const patcher = require('../../vendor/fairlight/index.js');
const { inspectBuses } = require('../../vendor/fairlight/mixer-layout.js');
const { inspectProject, changeProject } = require('../../vendor/fairlight/limiter-project.js');

const drp = z.string().regex(/\.drp$/i);
const projectSchema = z.object({ inputPath: drp, timelineId: z.string().min(1).optional() }).strict();
const ceilingSchema = projectSchema.extend({
  target: z.enum(['bus', 'track']),
  expectedCeilingDbtp: z.number(),
  ceilingDbtp: z.number().min(-24).max(0),
  dryRun: z.boolean().default(true),
  outputPath: drp.optional(),
}).strict();

function openDb(dbPath) {
  let Database;
  try {
    Database = require('better-sqlite3');
  } catch {
    throw new Error(optionalDepMessage('better-sqlite3', 'Fairlight DB path'));
  }
  return new Database(dbPath, { readonly: true });
}

// Every write goes through withProjectDbWrite: the project closed, Resolve quit, a
// Fairlight-bearing Project.db (Sm2Sequence.FieldsBlob), a unique snapshot first.
const FAIRLIGHT_GUARD = { table: 'Sm2Sequence', column: 'FieldsBlob' };
const confirmClosed = z
  .boolean()
  .optional()
  .describe('REQUIRED true for writes: close the project in Resolve and quit Resolve first (it oversaves an open project)');

/** A restore reads only a blob this tool wrote: <dbDir>/.fairlight-backup/<name>.blob. */
function backupInsideDbFolder(dbPath, backupPath) {
  const dir = fs.realpathSync(path.dirname(path.resolve(dbPath)));
  const wanted = path.join(dir, '.fairlight-backup');
  let real;
  try {
    real = fs.realpathSync(path.resolve(backupPath));
  } catch {
    throw new Error(`Backup file not found: ${backupPath}`);
  }
  if (path.dirname(real) !== wanted || !real.endsWith('.blob')) {
    throw new Error(`backupPath refused: restore reads only a .blob file in ${wanted}, which the backup action writes`);
  }
  return real;
}

const readBlobSchema = z.object({ blobHex: z.string().describe('Hex of a FLStudioModelBA blob to decode + read buses from') });
const timelineName = z.string().optional().describe('Timeline name; required when several timelines in the project have a mixer');
const dbReadSchema = z.object({ dbPath: z.string().describe('Path to the Resolve project SQLite DB'), timeline: timelineName });
const expandSchema = z.object({
  dbPath: z.string(),
  iConfirmProjectClosed: confirmClosed,
  sourceTimeline: z.string(),
  targetTimeline: z.string(),
  targetBuses: z.array(z.object({}).passthrough()).describe('Bus specs: [{ name, format: "mono"|"stereo"|"5.1"|"5.1film"|"7.1"|"7.1.4" }] (or channels: 1, 2, 6, 8, 16); names are plain ASCII, at most 32 buses'),
  replaceTargetMixer: z.boolean().optional().describe('Needed when sourceTimeline is another timeline with a different mixer: the target\'s whole mixer (strips, EQ, dynamics, automation) is replaced by the source\'s'),
}).strict();

export const fairlightTool = {
  name: 'fairlight',
  // Every action this tool dispatches. The server advertises these in the tool's schema and
  // names them when an unknown one is asked for; test/tool-actions.test.mjs keeps the list equal
  // to the dispatch below.
  actions: [
    'read_buses_from_blob', 'read_buses_from_db', 'expand_buses', 'export_template',
    'import_template', 'backup', 'restore', 'inspect_limiters', 'set_limiter_ceiling',
  ],
  description:
    'Fairlight audio bus routing — patches the FLStudioModelBA blob (no scripting API exists for buses). Actions: read_buses_from_blob (offline codec); read_buses_from_db, expand_buses, export_template, import_template, backup, restore (DB path; needs optional better-sqlite3). The writes (expand_buses, import_template, restore) need iConfirmProjectClosed: true with Resolve fully quit, and take a snapshot of the Project.db first; restore reads only a .blob that backup wrote for that same timeline. export_template / import_template need timeline when several timelines have a mixer; expand_buses from another timeline needs replaceTargetMixer: true, because the whole mixer of the target is replaced. On an exported 21.2.2.9 .drp, inspect_limiters({inputPath}) reads native Limiter inserts or lists timelines when selection is required. For multiple timelines pass the returned timelineId to both actions. set_limiter_ceiling({inputPath,timelineId,target: bus or track,expectedCeilingDbtp,ceilingDbtp}) previews an edit to an existing insert on a timeline with one stereo track and one stereo bus. Set dryRun:false with a fresh outputPath to write a copy. Check the mix after importing it.',
  async handler({ action, args }) {
    if (action === 'inspect_limiters') {
      const p = projectSchema.parse(args);
      return inspectProject(p.inputPath, p.timelineId);
    }
    if (action === 'set_limiter_ceiling') {
      const p = ceilingSchema.parse(args);
      if (!p.dryRun && !p.outputPath) throw new Error('Choose a new .drp outputPath for the copy.');
      const { buffer, report } = await changeProject(p.inputPath, p);
      if (p.dryRun) return { dryRun: true, ...report };
      const outputPath = await writeToolOutput(p.outputPath, buffer);
      return { dryRun: false, ...report, outputPath };
    }
    if (action === 'read_buses_from_blob') {
      const p = readBlobSchema.parse(args);
      const raw = Buffer.from(p.blobHex, 'hex');
      const data = patcher.decompressFLModel(raw);
      // Do not extend the live database writer to a new layout by implication.
      return { buses: inspectBuses(data) };
    }
    if (action === 'read_buses_from_db') {
      const p = dbReadSchema.parse(args);
      const db = openDb(p.dbPath);
      try {
        // Summarize: the full readFromDatabase result carries the multi-
        // hundred-KB decompressed model + raw blobs — dumped into the tool
        // response as JSON byte arrays (measured E60). Return the facts.
        const m = patcher.readFromDatabase(db, { timeline: p.timeline });
        return {
          busFormat: m.busFormat,
          buses: m.buses,
          sequenceId: m.sequenceId,
          modelRowCount: m.modelRowCount,
          modelBytes: m.data.length,
          compressedBytes: m.rawBlob.length,
        };
      } finally {
        db.close();
      }
    }
    if (action === 'expand_buses') {
      const p = expandSchema.parse(args);
      return withProjectDbWrite(p.dbPath, p, { ...FAIRLIGHT_GUARD, label: 'fairlight-expand' },
        (db) => patcher.applyBusExpansion(db, p.sourceTimeline, p.targetTimeline, p.targetBuses, { replaceTargetMixer: p.replaceTargetMixer }));
    }
    if (action === 'export_template') {
      const p = dbReadSchema.parse(args);
      const db = openDb(p.dbPath);
      try {
        return patcher.exportTemplate(db, { timeline: p.timeline });
      } finally {
        db.close();
      }
    }
    if (action === 'import_template') {
      const p = z.object({ dbPath: z.string(), template: z.object({}).passthrough(), timeline: timelineName, iConfirmProjectClosed: confirmClosed }).strict().parse(args);
      return withProjectDbWrite(p.dbPath, p, { ...FAIRLIGHT_GUARD, label: 'fairlight-import' },
        (db) => patcher.importTemplate(db, p.template, { timeline: p.timeline }));
    }
    if (action === 'backup') {
      const p = z.object({ dbPath: z.string(), timeline: z.string() }).parse(args);
      const db = openDb(p.dbPath);
      try {
        return { backupPath: patcher.backupFieldsBlob(db, p.timeline) };
      } finally {
        db.close();
      }
    }
    if (action === 'restore') {
      const p = z.object({ dbPath: z.string(), backupPath: z.string(), timeline: z.string(), iConfirmProjectClosed: confirmClosed }).strict().parse(args);
      const blob = backupInsideDbFolder(p.dbPath, p.backupPath);
      return withProjectDbWrite(p.dbPath, p, { ...FAIRLIGHT_GUARD, label: 'fairlight-restore' },
        (db) => patcher.restoreFieldsBlob(db, blob, p.timeline));
    }
    throw new Error(`Unknown fairlight action: ${action}`);
  },
};
