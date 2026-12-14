/**
 * project_read tool — "project as a database" READ tier. Read-only SQLite
 * over a Resolve Project.db — full offline introspection, analytics, diff, and a
 * guarded raw-query escape hatch. The Resolve API is a slow GUI-bound RPC that
 * can't expose most of this; SQL exposes all of it instantly.
 *
 * ZERO-RISK: opens the DB READ-ONLY (safe even while the project is open in
 * Resolve), no close/reopen, no backup needed. Pure SQLite → cloud-clean, no
 * Resolve required. Needs optional `better-sqlite3` (lazy).
 *
 * introspect — structured project overview (timelines, folders, media, offline-ref)
 * tables — table inventory + row counts (schema introspection)
 * query — guarded raw SELECT/WITH/PRAGMA (read-only enforced)
 * diff — structural diff of two project DBs
 */

import { z } from 'zod';
import { resolveResponsiveDbPath, openGuarded } from '../db-patch.mjs';
import { describeRetime } from '../retime-window.mjs';

const dbTarget = {
  projectDb: z.string().optional().describe('Path to a Project.db (a copy is fine)'),
  projectName: z.string().optional().describe('Project name — auto-found under the Resolve Disk Database'),
};

const introspectSchema = z.object({ ...dbTarget });
const timelineClipsSchema = z.object({ ...dbTarget, timeline: z.string().describe('Timeline name'), trackType: z.enum(['video', 'audio', 'all']).optional() });

// Timeline → clips join (RE'd 2026-06-22): the track links to its sequence via
// Sm2TiTrack.Sequence (NOT Sm2Sequence_id, which is empty); the sequence carries
// Sm2Timeline_id. Type: 0=video, 1=audio. The grade Body (DRX-format 0x81+zstd) is
// reached via Sm2TiItem.pLmVerTable → LmVersion(HasCorrection='1').Body.
// 🚨 mediaStart (Sm2TiItem.MediaStartTime) is the MEDIA FILE's start time in
// seconds — NOT the item's in-point. Reading it as the in-point produced two
// phantom conform bugs in a row (retracted). The in-point is the "In"
// column: file-relative source frames, calibrated frame-EXACT against a real
// turnover's AAF ground truth (A006C001 run: 36069/8863/8919/12804, through-
// edit continuity intact). Emitted as sourceIn.
// Identity columns for color_trace (2026-09-08): MediaRef → Sm2MpMedia gives the
// pool item's UniqueMediaPoolItemId (poolId); the version table's pActive names
// the ACTIVE grade version, so an item carrying several corrected versions
// reads back ONE row — the active one, with no grade when the active version is clean. Measured on a 21k-item show DB: no item
// held two corrected versions, but the dedupe below is what keeps that from
// becoming a duplicate-clip bug the day one does.
const TIMELINE_CLIPS_SQL = `
 SELECT i.Sm2TiItem_id AS itemId, i.Name AS name, t.Type AS trackType, i.Start AS start, i.Duration AS duration,
 i.MediaReelNumber AS reel, i.MediaStartTime AS mediaStart, i."In" AS sourceIn,
 i.MediaFilePath AS mediaPath,
 m.UniqueMediaPoolItemId AS poolId,
 i.Sm2TiTrack_id AS trackId,
 i.MediaTimemapBA AS timemap,
 i.pLmVerTable AS versionTable, vt.pActive AS activeVersion,
 v.Name AS gradeVersion,
 CASE WHEN vt.pActive IS NOT NULL AND v."ListMgt::LmVersion_id" = vt.pActive THEN 1 ELSE 0 END AS gradeIsActive,
 lower(hex(v.Body)) AS gradeBody
 FROM Sm2TiItem i
 JOIN Sm2TiTrack t ON i.Sm2TiTrack_id = t.Sm2TiTrack_id
 JOIN Sm2Sequence s ON t.Sequence = s.Sm2Sequence_id
 JOIN Sm2Timeline tl ON s.Sm2Timeline_id = tl.Sm2Timeline_id
 LEFT JOIN Sm2MpMedia m ON m.Sm2MpMedia_id = i.MediaRef
 LEFT JOIN "ListMgt::LmVersionTable" vt ON vt."ListMgt::LmVersionTable_id" = i.pLmVerTable
 LEFT JOIN "ListMgt::LmVersion" v ON v."ListMgt::LmVersionTable_id" = i.pLmVerTable AND v.HasCorrection = '1'
 WHERE tl.Name = ?`;
const tablesSchema = z.object({ ...dbTarget, withRowCounts: z.boolean().optional() });
const reportSchema = z.object({ ...dbTarget });
const auditSchema = z.object({ ...dbTarget });

// Per-timeline clip counts (video) via the cracked join — shared by report + audit.
const PER_TIMELINE_SQL = `
 SELECT tl.Name AS timeline, SUM(CASE WHEN t.Type=0 THEN 1 ELSE 0 END) AS video,
 SUM(CASE WHEN t.Type!=0 THEN 1 ELSE 0 END) AS audio
 FROM Sm2Timeline tl
 LEFT JOIN Sm2Sequence s ON s.Sm2Timeline_id = tl.Sm2Timeline_id
 LEFT JOIN Sm2TiTrack t ON t.Sequence = s.Sm2Sequence_id
 LEFT JOIN Sm2TiItem i ON i.Sm2TiTrack_id = t.Sm2TiTrack_id
 GROUP BY tl.Sm2Timeline_id ORDER BY tl.Name`;
const querySchema = z.object({
  ...dbTarget,
  sql: z.string().describe('A single read-only statement (SELECT/WITH/PRAGMA)'),
  limit: z.number().int().positive().optional(),
});
const diffSchema = z.object({ dbA: z.string(), dbB: z.string() });

// Rows counted past the limit. A feature project's largest table is in the tens of thousands.
const MAX_COUNTED_ROWS = 200000;

const READ_ONLY_RE = /^\s*(SELECT|WITH|PRAGMA)\b/i;

async function open(opts) {
  return openGuarded(await resolveResponsiveDbPath(opts), { writable: false });
}
function tableExists(db, t) {
  return !!db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?").get(t);
}
function count(db, t) {
  return tableExists(db, t) ? db.prepare(`SELECT COUNT(*) c FROM "${t}"`).get().c : null;
}

/** Read a timeline's clips from a Project.db (read-only). Shared by the
 * timeline_clips action + the color_trace tool. trackType: 'video'|'audio'|'all'. */
/**
 * Sm2TiItem."In" — the item's file-relative source in-point — arrives in TWO
 * encodings in one 'character varying' column (both measured on Resolve
 * 19.1.3 disk DBs, same show):
 *   - a plain decimal string: '48', '36069' (older/edited rows)
 *   - 'frame|double': '48|000000bb7493a83f', where the little-endian double is the
 *     part of a frame past that whole frame, in [0, 1] (issue #450), not frames/1000
 * Calibrated against AAF ground truth on both encodings. Anything else is
 * null — an unreadable in-point must read as absent, not as 0.
 */
function decodeItemIn(v) {
  if (v == null || v === '') return null;
  // Two shapes measured on Resolve 19.1.3 disk DBs (same show, different
  // projects): a plain decimal ('48', '36069'), and a pipe-joined composite
  // ('48|000000bb7493a83f') whose FIRST field is the whole frame — the
  // hex tail is the part-frame past it and is ignored.
  // The pipe in the value is also why a naive `sqlite3` CLI dump appears to
  // grow an extra column. Anything else reads as ABSENT, never as 0.
  const head = String(v).split('|', 1)[0];
  return /^-?\d+(\.\d+)?$/.test(head) ? Number(head) : null;
}

export function readTimelineClips(dbPath, timeline, trackType = 'all', includeGrade = false) {
  const db = openGuarded(dbPath, { writable: false });
  try {
    let rows = db.prepare(TIMELINE_CLIPS_SQL).all(timeline);
    rows = dedupeVersionRows(rows);
    if (trackType === 'video') rows = rows.filter((r) => r.trackType === 0);
    else if (trackType === 'audio') rows = rows.filter((r) => r.trackType !== 0);
    rows.sort((a, b) => a.trackType - b.trackType || Number(a.start) - Number(b.start));
    // grade Body is large + only needed for ColorTrace — strip it by default to avoid bloat.
    markActiveGrades(db, rows);
    for (const r of rows) {
      if (r.gradeActive === false) { r.gradeVersion = null; r.gradeBody = null; } // the version in use is clean
      r.retime = describeRetime(r.timemap); // with a retime, sourceIn counts record frames
      delete r.timemap;
      r.hasGrade = !!r.gradeBody;
      if (!includeGrade) delete r.gradeBody;
      delete r.gradeIsActive;
      r.sourceIn = decodeItemIn(r.sourceIn);
    }
    return rows;
  } finally {
    db.close();
  }
}

/**
 * gradeActive: true when the row's grade is the version in use, false when the item uses
 * another version (which then has no correction), null when the database does not say.
 */
function markActiveGrades(db, rows) {
  let counts = null;
  for (const r of rows) {
    r.gradeActive = null;
    if (r.gradeBody && r.activeVersion) r.gradeActive = !!r.gradeIsActive;
    else if (r.gradeBody) {
      // No active version recorded: an item's only version is the one in use.
      counts ||= new Map(
        db.prepare('SELECT "ListMgt::LmVersionTable_id" AS id, COUNT(*) AS n FROM "ListMgt::LmVersion" GROUP BY 1').all().map((v) => [v.id, v.n]),
      );
      if (counts.get(r.versionTable) === 1) r.gradeActive = true;
    }
    delete r.versionTable;
    delete r.activeVersion;
  }
}

/** One row per timeline item: an item with several corrected grade versions
 * joins to several rows — keep the ACTIVE version's row, else the first. */
export function dedupeVersionRows(rows) {
  const byItem = new Map();
  for (const r of rows) {
    const key = r.itemId || `${r.trackId}|${r.start}|${r.name}`;
    const prev = byItem.get(key);
    if (!prev || (!prev.gradeIsActive && r.gradeIsActive)) byItem.set(key, r);
  }
  return [...byItem.values()];
}

export const projectReadTool = {
  name: 'project_read',
  // Every action this tool dispatches. The server advertises these in the tool's schema and
  // names them when an unknown one is asked for; test/tool-actions.test.mjs keeps the list equal
  // to the dispatch below.
  actions: [
    'introspect', 'timeline_clips', 'tables', 'report', 'audit', 'query', 'diff',
  ],
  description:
    "Read a Resolve Project.db as a database (READ-ONLY, zero-risk, no Resolve needed) — full offline introspection the scripting API can't give. Actions: introspect, timeline_clips (any timeline's clips, even cross/closed-project), report (analytics), audit (QC checks), tables, query (guarded SELECT), diff. Needs optional better-sqlite3.",
  async handler({ action, args }) {
    if (action === 'introspect') {
      const p = introspectSchema.parse(args);
      const dbPath = await resolveResponsiveDbPath(p);
      const db = openGuarded(dbPath, { writable: false });
      try {
        const projectVersion = tableExists(db, 'SM_Project') ? (db.prepare('SELECT ProjectVersion v FROM SM_Project LIMIT 1').get()?.v ?? null) : null;
        const tls = tableExists(db, 'Sm2Timeline') ? db.prepare('SELECT Name, OfflineClip FROM Sm2Timeline ORDER BY Name').all() : [];
        const folders = tableExists(db, 'Sm2MpFolder') ? db.prepare('SELECT Name, ColorTag FROM Sm2MpFolder ORDER BY Name').all() : [];
        return {
          projectDb: dbPath,
          projectVersion,
          timelines: { count: tls.length, withOfflineRef: tls.filter((t) => t.OfflineClip).length, names: tls.map((t) => t.Name) },
          folders,
          mediaClips: count(db, 'Sm2MpMedia'),
        };
      } finally {
        db.close();
      }
    }

    if (action === 'timeline_clips') {
      const p = timelineClipsSchema.parse(args);
      const rows = readTimelineClips(await resolveResponsiveDbPath(p), p.timeline, p.trackType || 'all');
      if (!rows.length) throw new Error(`no timeline named "${p.timeline}" (or it has no clips)`);
      return { timeline: p.timeline, clipCount: rows.length, clips: rows };
    }

    if (action === 'tables') {
      const p = tablesSchema.parse(args);
      const db = await open(p);
      try {
        const names = db
          .prepare("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
          .all()
          .map((r) => r.name);
        if (!p.withRowCounts) return { count: names.length, tables: names };
        return { count: names.length, tables: names.map((n) => ({ name: n, rows: count(db, n) })) };
      } finally {
        db.close();
      }
    }

    if (action === 'report') {
      const p = reportSchema.parse(args);
      const db = await open(p);
      try {
        const per = db.prepare(PER_TIMELINE_SQL).all();
        const totalVideo = per.reduce((a, r) => a + (r.video || 0), 0);
        return {
          timelines: per.length,
          totalVideoClips: totalVideo,
          mediaClips: count(db, 'Sm2MpMedia'),
          folders: count(db, 'Sm2MpFolder'),
          offlineRefTimelines: tableExists(db, 'Sm2Timeline') ? db.prepare('SELECT COUNT(OfflineClip) c FROM Sm2Timeline').get().c : 0,
          clipsPerTimeline: per.map((r) => ({ timeline: r.timeline, video: r.video || 0, audio: r.audio || 0 })),
        };
      } finally {
        db.close();
      }
    }

    if (action === 'audit') {
      const p = auditSchema.parse(args);
      const db = await open(p);
      try {
        const per = db.prepare(PER_TIMELINE_SQL).all();
        const issues = [];
        const empty = per.filter((r) => !r.video && !r.audio).map((r) => r.timeline);
        if (empty.length) issues.push({ check: 'empty_timelines', severity: 'warn', count: empty.length, timelines: empty });
        if (!per.length) issues.push({ check: 'no_timelines', severity: 'warn' });
        return { timelines: per.length, issues, ok: issues.length === 0 };
      } finally {
        db.close();
      }
    }

    if (action === 'query') {
      const p = querySchema.parse(args);
      if (!READ_ONLY_RE.test(p.sql)) throw new Error('query: only read-only statements allowed (SELECT / WITH / PRAGMA)');
      if (/;\s*\S/.test(p.sql.trim().replace(/;\s*$/, ''))) throw new Error('query: a single statement only (no ";")');
      const db = await open(p);
      try {
        const limit = p.limit ?? 1000;
        const rows = [];
        let rowCount = 0;
        // Row by row: a join without a condition, or a WITH RECURSIVE without an end, would
        // otherwise be collected in full before the limit applies.
        for (const row of db.prepare(p.sql).iterate()) {
          rowCount += 1;
          if (rows.length < limit) rows.push(row);
          if (rowCount >= Math.max(MAX_COUNTED_ROWS, limit + 1)) {
            return { rowCount, rowCountIsMinimum: true, truncated: true, rows };
          }
        }
        return { rowCount, truncated: rowCount > limit, rows };
      } finally {
        db.close();
      }
    }

    if (action === 'diff') {
      const p = diffSchema.parse(args);
      const a = openGuarded(p.dbA, { writable: false });
      const b = openGuarded(p.dbB, { writable: false });
      try {
        const tlNames = (db) => new Set((tableExists(db, 'Sm2Timeline') ? db.prepare('SELECT Name FROM Sm2Timeline').all() : []).map((r) => r.Name));
        const na = tlNames(a);
        const nb = tlNames(b);
        return {
          timelines: {
            added: [...nb].filter((n) => !na.has(n)),
            removed: [...na].filter((n) => !nb.has(n)),
            countA: na.size,
            countB: nb.size,
          },
          mediaClips: { a: count(a, 'Sm2MpMedia'), b: count(b, 'Sm2MpMedia') },
          folders: { a: count(a, 'Sm2MpFolder'), b: count(b, 'Sm2MpFolder') },
        };
      } finally {
        a.close();
        b.close();
      }
    }

    throw new Error(`Unknown project_read action: ${action}`);
  },
};
