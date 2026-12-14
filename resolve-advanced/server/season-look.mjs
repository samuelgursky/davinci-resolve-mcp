/**
 * grade_transfer season-look AUTHORING / versioning (the recurring PRODUCT) — carry the APPROVED
 * host/season look forward across episodes with lineage. Wraps the existing lossless grade_transfer
 * (Route A Body copy) with a versioned, hashed, provenance-stamped LOOK MANIFEST + a carry PLAN.
 *
 *   authorLook — decode a source group/DRX → apply-ready DRX + a versioned look manifest
 *                {name, version, approvedBy, sourceHash, drxPath, nodeCount}
 *   carryLook  — plan applying a versioned look onto target groups (per-target apply plan)
 *
 * PURE + deterministic (hash of the grade body = the look's identity; no timestamps baked in).
 * No Resolve — carryLook emits a PLAN the live server applies (safe_apply_drx at group scope).
 */
import crypto from 'node:crypto';
import { transferGrade } from './grade-transfer.mjs';
import { provenanceLabel } from './node-provenance.mjs';

/**
 * The identity of a grade: a hash of its <Body> as stored. The envelope around it gets a new id on
 * every write; the body is copied byte for byte. Hashing decoded values instead gave two looks one
 * identity when they differed in what is not a number: a LUT, a curve, a plug-in.
 */
function gradeIdentityHash(content) {
  const body = content.match(/<Body>([0-9a-fA-F]+)<\/Body>/);
  if (!body) throw new Error('authorLook: the grade has no <Body>');
  return crypto.createHash('sha256').update(body[1].toLowerCase()).digest('hex').slice(0, 16);
}

/**
 * Author a versioned season/host look from a source group/DRX.
 * @param {object} source { drpPath, group, which } OR { drxPath } OR { content } (as grade_transfer)
 * @param {{name:string, version:number, approvedBy?:string, outPath:string}} meta
 */
export async function authorLook(source, meta = {}) {
  if (!meta.name) throw new Error('authorLook: meta.name required (the look identity)');
  if (meta.version == null) throw new Error('authorLook: meta.version required');
  if (!meta.outPath) throw new Error('authorLook: meta.outPath required');
  const label = provenanceLabel('grade_transfer', { source: `look:${meta.name} v${meta.version}`, version: meta.version });
  const r = await transferGrade(source, { outPath: meta.outPath, label });
  const sourceHash = gradeIdentityHash(r.content || '');
  return {
    manifest: {
      name: meta.name,
      version: meta.version,
      approvedBy: meta.approvedBy || null,
      sourceHash,
      which: source.which || 'post',
      drxPath: r.outPath,
      nodeCount: r.nodeCount,
      bodyBytes: r.bodyBytes,
      label,
    },
    outPath: r.outPath,
  };
}

/**
 * What carryLook may send to timeline_item_color.safe_apply_drx. tests/test_runner_apply_contract.py
 * checks that the live server reads each of them.
 */
export const CARRY_ARG_KEYS = ['path', 'source', 'group_name', 'grade_mode'];

/**
 * Plan carrying a versioned look onto target groups. Emits the apply plan (Node can't apply).
 * @param {object} lookManifest an authorLook() manifest; its `which` says pre- or post-clip
 * @param {Array<string|{group:string, episode?:string}>} targets group names (or {group, episode})
 * @param {{gradeMode?:number}} [opts] ApplyGradeFromDRX's keyframe alignment, 0-2 (default 0)
 */
export function carryLook(lookManifest, targets = [], opts = {}) {
  if (!lookManifest || !lookManifest.drxPath) throw new Error('carryLook: a look manifest with drxPath is required');
  const { gradeMode } = opts;
  // 'group' was the only other value this took; the graph is named by `source` now.
  if (gradeMode != null && gradeMode !== 'group' && ![0, 1, 2].includes(gradeMode)) {
    throw new Error(`carryLook: gradeMode must be 0, 1 or 2, got ${JSON.stringify(gradeMode)}`);
  }
  const plan = targets.map((t) => {
    const group = typeof t === 'string' ? t : t?.group;
    if (!group) throw new Error('carryLook: every target needs a group name');
    return {
      action: 'timeline_item_color.safe_apply_drx',
      args: {
        path: lookManifest.drxPath,
        source: lookManifest.which === 'pre' ? 'color_group_pre' : 'color_group_post',
        group_name: group,
        ...(Number.isInteger(gradeMode) ? { grade_mode: gradeMode } : {}),
      },
      context: {
        episode: typeof t === 'object' ? t.episode || null : null,
        provenance: `${lookManifest.name} v${lookManifest.version} (${lookManifest.sourceHash})`,
        note: 'The call also looks up a clip of the open timeline (track_type, track_index, item_index; by default the first on V1), and that track must have one. The path must be under the system temp directory unless require_temp_path is false.',
      },
    };
  });
  return {
    look: { name: lookManifest.name, version: lookManifest.version, sourceHash: lookManifest.sourceHash },
    targetCount: plan.length,
    plan,
    gate: 'review',
  };
}
