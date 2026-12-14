/**
 * Cluster P — provenance / bookkeeping / audit. The trust/defense layer: "why is this clip
 * graded this way", the stills lineage, CDL round-trip for DIT/VFX, revision history, and the
 * producer's one-page episode report.
 *
 *   gallery_lineage   — stills label convention (SC##_approved_v##) + albums + TIFF-for-VFX export plan
 *   grade_provenance  — parse the AUTO provenance labels off a grade → per-node "why"
 *   cdl_export (+diff)— export ASC CDL from a DRX with a round-trip assert + diff two CDLs
 *   revision_tracking — v001→v004: what changed, who approved (normalized history)
 *   episode_report    — one-page readback: stages/gates/who-when/drift/deliverables/tool+spec version
 *
 * PURE + deterministic. No Resolve, no LLM.
 */
import { drxTool } from './tools/drx.mjs';
import { drxCdl } from './libs.mjs';
import { parseProvenanceLabel } from './node-provenance.mjs';

// ── gallery_lineage ────────────────────────────────────────────────────
const LABEL_RE = /^SC(\d{1,3})_(approved|wip|ref|review)_v(\d{1,3})$/i;

export function makeStillLabel({ scene, status = 'wip', version = 1 }) {
  const sc = String(scene).replace(/^SC/i, '');
  return `SC${String(sc).padStart(2, '0')}_${status}_v${String(version).padStart(2, '0')}`;
}
export function validateStillLabel(label) {
  const m = LABEL_RE.exec(String(label).trim());
  if (!m) return { valid: false, label };
  return { valid: true, label, scene: Number(m[1]), status: m[2].toLowerCase(), version: Number(m[3]) };
}

/**
 * Model a stills lineage: validate/assign labels, group into albums, compute next version per
 * scene, and plan a TIFF-for-VFX export of the APPROVED stills.
 * @param {Array<{id, scene?, status?, version?, label?, album?}>} stills
 */
export function galleryLineage(stills, opts = {}) {
  const labels = [];
  const nextVersions = {};
  const albums = new Map(); // album names are free text, "constructor" included
  for (const s of stills) {
    let label = s.label;
    if (!label && s.scene != null) label = makeStillLabel({ scene: s.scene, status: s.status || 'wip', version: s.version || 1 });
    const v = label ? validateStillLabel(label) : { valid: false, label: null };
    labels.push({ id: s.id, label, ...v });
    if (v.valid) nextVersions[v.scene] = Math.max(nextVersions[v.scene] || 0, v.version + 1);
    const album = s.album || 'default';
    if (!albums.has(album)) albums.set(album, []);
    albums.get(album).push(s.id);
  }
  // TIFF-for-VFX export: approved stills only.
  const exportPlan = labels
    .filter((l) => l.valid && l.status === 'approved')
    .map((l) => ({ id: l.id, filename: `${l.label}.tif`, format: opts.exportFormat || 'tiff' }));
  const invalid = labels.filter((l) => l.label && !l.valid).map((l) => ({ id: l.id, label: l.label }));
  return { labels, albums: Object.fromEntries(albums), nextVersions, exportPlan, invalidLabels: invalid, gate: 'review' };
}

// ── grade_provenance ───────────────────────────────────────────────────
async function parseNodes(ref) {
  const parsed = await drxTool.handler({ action: 'parse', args: ref.content != null ? { content: ref.content } : { drxPath: ref.drxPath } });
  return parsed.nodes || [];
}

/**
 * Answer "why is this clip graded this way" by reading the AUTO provenance labels off a grade.
 * @param {{drxPath?:string, content?:string}} ref
 */
export async function gradeProvenance(ref) {
  const nodes = await parseNodes(ref);
  const rows = nodes.map((n, i) => {
    const p = parseProvenanceLabel(n.label);
    return {
      index: i,
      label: n.label || null,
      auto: p.auto,
      tool: p.auto ? p.tool : null,
      version: p.auto ? p.version : null,
      source: p.auto ? p.source : null,
      gist: p.auto ? p.gist : null,
    };
  });
  const autoCount = rows.filter((r) => r.auto).length;
  const humanCount = rows.filter((r) => r.label && !r.auto).length;
  const unlabeled = rows.filter((r) => !r.label).length;
  return {
    nodeCount: rows.length,
    autoCount,
    humanCount,
    unlabeled,
    nodes: rows,
    summary: rows.map((r) =>
      r.auto
        ? `#${r.index}: ${r.tool} v${r.version}${r.source ? ` ← ${r.source}` : ''}`
        : r.label
          ? `#${r.index}: (human) ${r.label}`
          : `#${r.index}: (unlabeled)`,
    ),
  };
}

// ── cdl_export (+ diff) ────────────────────────────────────────────────
/**
 * Export ASC CDL from a DRX with a round-trip assert: all ten numbers of the CDL text must match
 * the parameters decoded from the exported (first) node (guards the silent-identity-CDL lie).
 * @param {{drxPath?:string, content?:string}} ref
 */
export async function cdlExport(ref, opts = {}) {
  const content = ref.content != null ? ref.content : undefined;
  const exportArgs = content != null ? { content, format: opts.format || 'cdl' } : { drxPath: ref.drxPath, format: opts.format || 'cdl' };
  const out = await drxTool.handler({ action: 'export_cdl', args: exportArgs });
  // Work the ten numbers out again from the parameters as decoded, and compare them with the CDL
  // text that was written.
  const parsed = await drxTool.handler({ action: 'parse', args: content != null ? { content } : { drxPath: ref.drxPath } });
  const stored = {};
  for (const c of parsed.nodes?.[0]?.correctors || [])
    for (const p of c.parameters || []) if (typeof p.value === 'number') stored[p.name] = p.value;
  const wheel = (name) => Object.fromEntries(['r', 'g', 'b', 'master'].map((ch) => [ch, stored[`${name}.${ch}`]]));
  const codec = drxCdl();
  const want = codec.drxToCDL({ gain: wheel('gain'), offset: wheel('offset'), lift: wheel('lift'), gamma: wheel('gamma'), saturation: stored['saturation.primary'] });
  const { deltas } = cdlDiff(want, codec.parseCDL(out.xml)[0].cdlValues, { tol: 1e-5 });
  if (deltas.length)
    throw new Error(`cdl_export: the CDL does not match the grade (round-trip assert failed): ${JSON.stringify(deltas)}`);
  return { format: out.format, cdl: out.cdl, xml: out.xml, warnings: out.warnings, verified: true, valueFidelity: out.valueFidelity };
}

/** Diff two ASC CDL objects (slope/offset/power/saturation) → per-param deltas. */
// Accept BOTH common CDL shapes — {r,g,b} objects (this repo's internal
// vocabulary) and [r,g,b] arrays (the common interchange form) — and REFUSE
// anything else. The old reader indexed .r/.g/.b unconditionally, so an
// array-shaped CDL silently decayed to identity and cdl_diff reported two
// different grades as matching everywhere but saturation (measured, E60).
function cdlChannels(value, grp, side) {
  if (value == null) return { r: undefined, g: undefined, b: undefined };
  if (Array.isArray(value)) {
    if (value.length !== 3 || value.some((v) => typeof v !== 'number')) {
      throw new Error(`cdlDiff: ${side}.${grp} array must be exactly [r, g, b] numbers`);
    }
    return { r: value[0], g: value[1], b: value[2] };
  }
  if (typeof value === 'object' && ['r', 'g', 'b'].every((k) => value[k] === undefined || typeof value[k] === 'number')) {
    return value;
  }
  throw new Error(`cdlDiff: ${side}.${grp} must be {r,g,b} or [r,g,b] — refusing to silently treat it as identity`);
}

export function cdlDiff(a, b, opts = {}) {
  const tol = opts.tol ?? 1e-4;
  const deltas = [];
  for (const grp of ['slope', 'offset', 'power']) {
    const ac = cdlChannels(a[grp], grp, 'a');
    const bc = cdlChannels(b[grp], grp, 'b');
    for (const k of ['r', 'g', 'b']) {
      const av = ac[k] ?? (grp === 'offset' ? 0 : 1);
      const bv = bc[k] ?? (grp === 'offset' ? 0 : 1);
      if (Math.abs(av - bv) > tol) deltas.push({ param: `${grp}.${k}`, a: +av.toFixed(5), b: +bv.toFixed(5), delta: +(bv - av).toFixed(5) });
    }
  }
  const asat = a.saturation ?? 1,
    bsat = b.saturation ?? 1;
  if (Math.abs(asat - bsat) > tol) deltas.push({ param: 'saturation', a: asat, b: bsat, delta: +(bsat - asat).toFixed(5) });
  return { identical: deltas.length === 0, deltas };
}

// ── revision_tracking ──────────────────────────────────────────────────
/**
 * Normalize a revision history (v001→v004): ordering, per-step changes, approvals.
 * @param {Array<{version, label?, changes?, approvedBy?, approvedAt?, hash?}>} revisions
 */
export function revisionHistory(revisions) {
  const parseVer = (v) => Number(String(v).replace(/[^\d]/g, '')) || 0;
  const sorted = [...revisions].sort((a, b) => parseVer(a.version) - parseVer(b.version));
  const history = sorted.map((r, i) => ({
    version: r.version,
    order: i + 1,
    label: r.label || null,
    changes: r.changes || [],
    approvedBy: r.approvedBy || null,
    approvedAt: r.approvedAt || null,
    approved: !!r.approvedBy,
    hash: r.hash || null,
    changedFromPrev: i > 0 ? (r.hash && sorted[i - 1].hash ? r.hash !== sorted[i - 1].hash : (r.changes || []).length > 0) : null,
  }));
  const latest = history[history.length - 1] || null;
  const lastApproved = [...history].reverse().find((h) => h.approved) || null;
  return { count: history.length, history, latest: latest ? latest.version : null, lastApproved: lastApproved ? lastApproved.version : null };
}

// ── episode_report ─────────────────────────────────────────────────────
/**
 * One-page human-readable readback (structured + markdown). PURE over a supplied data object.
 * @param {{episode, toolVersion?, specVersion?, stages?, drift?, deliverables?, revisions?}} data
 */
export function episodeReport(data = {}) {
  const stages = (data.stages || []).map((s) => ({
    stage: s.stage,
    status: s.status || 'unknown',
    gate: s.gate || null,
    approvedBy: s.approvedBy || null,
    approvedAt: s.approvedAt || null,
  }));
  // `pass` comes from whoever ran the check, as a bool or a word; "failed" is a word too.
  const recorded = (d) => d.pass !== undefined && d.pass !== null && d.pass !== '';
  const passed = (d) => d.pass === true || /^(pass|passed|true|ok|yes)$/i.test(String(d.pass ?? '').trim());
  const deliverables = (data.deliverables || []).map((d) => ({ name: d.name, pass: passed(d), recorded: recorded(d) }));
  const drift = data.drift || [];
  const gatesApproved = stages.filter((s) => s.approvedBy).length;
  const gatesPending = stages.filter((s) => s.gate && !s.approvedBy).length;
  const allDeliverablesPass = deliverables.length > 0 && deliverables.every((d) => d.pass);

  const md = [];
  md.push(`# Episode report — ${data.episode || 'episode'}`);
  md.push(`tool v${data.toolVersion ?? '?'} · spec v${data.specVersion ?? '?'}`);
  md.push('');
  md.push('## Stages');
  for (const s of stages)
    md.push(
      `- ${s.stage}: ${s.status}${s.gate ? ` [gate: ${s.approvedBy ? `approved by ${s.approvedBy}${s.approvedAt ? ` @ ${s.approvedAt}` : ''}` : 'PENDING'}]` : ''}`,
    );
  md.push('');
  md.push('## Drift');
  md.push(drift.length ? drift.map((d) => `- ${JSON.stringify(d)}`).join('\n') : '- none');
  md.push('');
  md.push('## Deliverables');
  for (const d of deliverables) md.push(`- ${d.name}: ${d.pass ? 'PASS' : d.recorded ? 'FAIL' : 'NOT RECORDED'}`);
  if (!deliverables.length) md.push('- none recorded');

  return {
    episode: data.episode || null,
    toolVersion: data.toolVersion ?? null,
    specVersion: data.specVersion ?? null,
    summary: { stageCount: stages.length, gatesApproved, gatesPending, driftCount: drift.length, deliverableCount: deliverables.length, allDeliverablesPass },
    stages,
    drift,
    deliverables: deliverables.map(({ name, pass }) => ({ name, pass })),
    markdown: md.join('\n'),
    gate: 'review',
  };
}
