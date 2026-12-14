/**
 * node-meta-db — set/clear a graded node's LABEL (F6) + COLOR (F15) directly in a live Project.db,
 * via the surgical grade-Body patcher (no UI, no lossy generator). Node-convention/provenance spec.
 *
 * Written through withProjectDbWrite: Resolve quit → snapshot → one transaction → read-back verify.
 * Resolve oversaves an open project, so the project MUST be closed in Resolve before patching.
 *
 * Join (RE'd 2026-06-22): Sm2TiItem.pLmVerTable → "ListMgt::LmVersion"(HasCorrection='1').Body, scoped to a
 * timeline via Sm2TiTrack.Sequence → Sm2Sequence.Sm2Timeline_id → Sm2Timeline.Name. Body is a BLOB.
 */

import { loadSqlite, resolveResponsiveDbPath, requireClosed, selectTimeline, updateOne, withProjectDbWrite } from './db-patch.mjs';
import { patchGradeBody, readNodeMeta } from './grade-body-patch.mjs';

const FIND_GRADES_SQL = `
 SELECT v.rowid AS vid, lower(hex(v.Body)) AS body, i.Sm2TiItem_id AS itemId, i.Name AS clip,
 v."ListMgt::LmVersion_id" = vt.pActive AS active
 FROM Sm2TiItem i
 JOIN Sm2TiTrack t ON i.Sm2TiTrack_id = t.Sm2TiTrack_id
 JOIN Sm2Sequence s ON t.Sequence = s.Sm2Sequence_id
 JOIN Sm2Timeline tl ON s.Sm2Timeline_id = tl.Sm2Timeline_id
 JOIN "ListMgt::LmVersion" v ON v."ListMgt::LmVersionTable_id" = i.pLmVerTable AND v.HasCorrection = '1'
 LEFT JOIN "ListMgt::LmVersionTable" vt ON vt."ListMgt::LmVersionTable_id" = i.pLmVerTable
 WHERE tl.Sm2Timeline_id = ? AND t.Type = 0`;

/** The active graded version of one clip: the named one, or the only graded one on the timeline. */
function selectGrade(db, { timeline, itemId, clip }) {
  const { id } = selectTimeline(db, { timelineName: timeline });
  const rows = db.prepare(FIND_GRADES_SQL).all(id)
    .filter((r) => (itemId == null || r.itemId === itemId) && (clip == null || r.clip === clip));
  const named = itemId != null ? ` with itemId ${itemId}` : clip != null ? ` named "${clip}"` : '';
  if (!rows.length) throw new Error(`no graded clip (HasCorrection=1)${named} on timeline "${timeline}" — apply a grade first`);
  const items = [...new Map(rows.map((r) => [r.itemId, r])).values()];
  if (items.length > 1) {
    throw new Error(`${items.length} graded clips${named} on timeline "${timeline}" — pass itemId: ${items.slice(0, 20).map((r) => `${r.itemId} (${r.clip})`).join(', ')}`);
  }
  if (rows.length === 1) return rows[0];
  const active = rows.filter((r) => r.active);
  if (active.length !== 1) throw new Error(`clip "${rows[0].clip}" has ${rows.length} graded versions and none is the active one`);
  return active[0];
}

/**
 * Set/clear a graded node's label/color in a project's timeline.
 * @param {object} opts
 * @param {string} [opts.projectDb] absolute Project.db path (or use projectName)
 * @param {string} [opts.projectName] disk-DB project name (resolved to its Project.db)
 * @param {string} opts.timeline timeline name; a name two timelines share is refused
 * @param {string} [opts.itemId] Sm2TiItem_id of the clip; needed when the timeline has several graded clips
 * @param {string} [opts.clip] clip name, when only one graded clip on the timeline has it
 * @param {number} [opts.nodeIndex=0] node to edit
 * @param {string|null} [opts.label] undefined=leave · null=clear · string=set
 * @param {string|null} [opts.color] undefined=leave · null=clear · string=set (e.g. "Blue")
 * @param {boolean} opts.iConfirmProjectClosed REQUIRED true — Resolve oversaves an open project
 * A unique, WAL-inclusive snapshot of the Project.db is always taken first; Resolve must be quit.
 */
export async function setNodeLabelColorInProject(opts) {
  const { nodeIndex = 0, label, color } = opts;
  requireClosed(opts);
  if (label === undefined && color === undefined) throw new Error('nothing to do: provide label and/or color');
  const dbPath = await resolveResponsiveDbPath(opts);
  const guard = { table: 'ListMgt::LmVersion', column: 'Body', label: 'node-meta' };
  return withProjectDbWrite(dbPath, opts, guard, async (db) => {
    const target = selectGrade(db, opts);
    const before = readNodeMeta(target.body, nodeIndex);
    const newHex = await patchGradeBody(target.body, nodeIndex, { label, color });
    updateOne(db, 'UPDATE "ListMgt::LmVersion" SET Body = ? WHERE rowid = ?', Buffer.from(newHex, 'hex'), target.vid);
    // read-back verify
    const after = db.prepare('SELECT lower(hex(Body)) AS body FROM "ListMgt::LmVersion" WHERE rowid = ?').get(target.vid);
    const meta = readNodeMeta(after.body, nodeIndex);
    const want = (v, got) => (v === undefined ? true : v === null ? got == null : got === v);
    const verified = want(label, meta.label) && want(color, meta.color);
    return { projectDb: dbPath, clip: target.clip, itemId: target.itemId, version: target.vid, nodeIndex, before, after: meta, verified };
  });
}

export { loadSqlite };
