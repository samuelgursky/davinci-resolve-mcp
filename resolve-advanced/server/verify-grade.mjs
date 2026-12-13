/**
 * verify_grade (Layer-3 / Phase-2a) — the QC that turns "we GENERATED a grade" into "the
 * grade is PROVABLY on the clip." Decodes an INTENDED `.drx` and an APPLIED grade (the
 * readback the live Python server captured — a `.drx` from the group/clip via Route A) and
 * compares them node-by-node → a structured drift verdict.
 *
 * Verdict taxonomy:
 *   landed        — something was compared, all of it matches, and no node was left unjudged
 *   drifted       — lists per-node param deltas beyond tolerance (a switched-off node, another
 *                   LUT and a missing window or OFX count as drift)
 *   missing       — applied has no grade / fewer nodes than intended
 *   unverifiable  — cannot tell: nothing to compare, keyframed, or a value that differs but
 *                   cannot be judged (FLAGGED, never counted as landed)
 *
 * Tolerance: calibrated native params (primaries, log wheels, curves) compare within
 * UI-scaled rounding (~1e-3). Keyframed nodes and non-numeric/plugin params decode
 * unverifiable — flagged, never silently "landed" (that would be the silent-lie class).
 *
 * PURE: parses two decoded grades and compares. No Resolve. The live capture of the applied
 * grade is the caller's job (Python live server) — this module judges what it's handed.
 */
import fs from 'node:fs/promises';
import { createRequire } from 'node:module';
import { isDeepStrictEqual } from 'node:util';
import { drxTool } from './tools/drx.mjs';

const require = createRequire(import.meta.url);
const { neutralStored } = require('../vendor/drx-parameters');
const { extractNodeLutRef } = require('../vendor/drx-codec/extract-lut-refs.js');

// Flags Resolve writes beside plain grades; on their own they change nothing.
const NO_EFFECT_FLAGS = new Set([0x88300001, 0x8600009b]);

/** Every value of a node by name: { name: {value, type, enabled} }. */
function flattenParams(node) {
  const out = new Map();
  for (const cor of node.correctors || []) {
    for (const p of cor.parameters || []) {
      if (NO_EFFECT_FLAGS.has(p.id) && !(p.value && typeof p.value === 'object' ? p.value.F2 : p.value)) continue;
      // Two parameters may share a name (unknown ids, repeated blocks); keep them apart.
      let name = p.name || `param_${p.id}`;
      for (let n = 2; out.has(name); n++) name = `${p.name || `param_${p.id}`}#${n}`;
      out.set(name, { value: p.value, type: cor.type, enabled: cor.enabled !== false });
    }
  }
  return out;
}

const isNumber = (v) => typeof v === 'number';
const shown = (v) => (isNumber(v) ? +v.toFixed(5) : v);

/** Compare two nodes: what was compared, what differs, and what cannot be judged. */
function compareNodes(iN, aN, tol) {
  const deltas = [];
  const unjudged = [];
  let compared = 0;
  const differ = (param, intended, applied) => deltas.push({ param, intended: shown(intended), applied: shown(applied) });

  const iP = flattenParams(iN);
  const aP = flattenParams(aN);
  const iTypes = new Set([...iP.values()].map((p) => p.type));
  const aTypes = new Set([...aP.values()].map((p) => p.type));
  for (const name of new Set([...iP.keys(), ...aP.keys()])) {
    const i = iP.get(name);
    const a = aP.get(name);
    const known = i || a;
    const neutral = neutralStored(name);
    const iv = i ? i.value : neutral;
    const av = a ? a.value : neutral;
    if (i && a && i.enabled !== a.enabled) {
      compared++;
      differ(`${name}.enabled`, i.enabled, a.enabled);
    } else if (isNumber(known.value) && isNumber(iv) && isNumber(av)) {
      if (!Number.isFinite(iv) || !Number.isFinite(av)) {
        unjudged.push(name);
        continue;
      }
      compared++;
      const d = Math.abs(iv - av);
      if (d > tol) deltas.push({ param: name, intended: shown(iv), applied: shown(av), delta: shown(d) });
    } else if (i && a) {
      if (isDeepStrictEqual(i.value, a.value)) compared++;
      else unjudged.push(name);
    } else if (!(i ? aTypes : iTypes).has(known.type)) {
      // The whole tool (a window, a qualifier) is on one side only.
      compared++;
      differ(name, i ? 'set' : 'not set', a ? 'set' : 'not set');
    } else {
      unjudged.push(name); // only one side has it, and its neutral is not established
    }
  }

  const iLut = extractNodeLutRef(iN);
  const aLut = extractNodeLutRef(aN);
  if (iLut || aLut) {
    compared++;
    if (iLut?.lutPath !== aLut?.lutPath) differ('nodeLut', iLut?.lutPath ?? null, aLut?.lutPath ?? null);
    for (const list of [deltas, unjudged]) {
      // The LUT is judged by its path above, not by the raw parameter that holds it.
      for (let k = list.length - 1; k >= 0; k--) if (String(list[k].param ?? list[k]).startsWith('nodeLut.')) list.splice(k, 1);
    }
  }
  const plugins = (n) => (n.ofxTools || []).map((t) => t.pluginId);
  if (plugins(iN).length || plugins(aN).length) {
    compared++;
    if (!isDeepStrictEqual(plugins(iN), plugins(aN))) differ('ofx', plugins(iN), plugins(aN));
    else if (!isDeepStrictEqual(iN.ofxTools, aN.ofxTools)) unjudged.push('ofx');
  }
  const iOn = iN.enabled !== false;
  const aOn = aN.enabled !== false;
  if (iOn !== aOn) differ('node.enabled', iOn, aOn);
  return { deltas, unjudged, compared };
}

async function parseGrade(g) {
  if (g && Array.isArray(g.nodes)) return g; // already parsed
  const content = g.content != null ? g.content : await fs.readFile(g.drxPath, 'utf8');
  return drxTool.handler({ action: 'parse', args: { content } });
}

/**
 * @param {{intended:{drxPath?,content?,nodes?}, applied:{drxPath?,content?,nodes?}}} inp
 * @param {{tol?:number}} [opts]
 * @returns {Promise<{verdict:string, nodes:Array, counts:object, warnings:string[]}>}
 */
export async function verifyGrade(inp, opts = {}) {
  const tol = opts.tol ?? 1e-3;
  if (!Number.isFinite(tol) || tol < 0) throw new Error(`verify_grade: tol must be a number, 0 or more, got ${tol}`);
  const intended = await parseGrade(inp.intended);
  const applied = await parseGrade(inp.applied);
  const iNodes = intended.nodes || [];
  const aNodes = applied.nodes || [];
  const warnings = [];

  const nodes = [];
  for (let i = 0; i < iNodes.length; i++) {
    const iN = iNodes[i];
    const aN = aNodes[i];
    if (!aN) {
      nodes.push({ index: i, status: 'missing', reason: 'applied grade has no node at this index' });
      continue;
    }
    // Keyframed / animated grades relocate values out of the static param lists — can't judge statically.
    if (iN.keyframed || aN.keyframed) {
      nodes.push({ index: i, status: 'unverifiable', reason: 'keyframed/animated node — static compare not valid' });
      continue;
    }
    const { deltas, unjudged, compared } = compareNodes(iN, aN, tol);
    const node = { index: i, status: 'landed', compared };
    if (deltas.length) {
      node.status = 'drifted';
      node.deltas = deltas;
    } else if (unjudged.length) {
      node.status = 'unverifiable';
      node.reason = 'values differ, or are on one side only, and cannot be judged from the file';
    } else if (!compared) {
      node.status = 'empty';
      node.reason = 'no corrections on either side — nothing to compare';
    }
    if (unjudged.length) {
      node.unverifiableParams = unjudged;
      node.note = 'not judged — use live scopes';
    }
    nodes.push(node);
  }
  // Extra applied nodes beyond intended are reported but don't fail the verdict (an added trim).
  for (let i = iNodes.length; i < aNodes.length; i++) nodes.push({ index: i, status: 'extra', reason: 'applied has a node not in the intended grade' });

  const counts = { landed: 0, drifted: 0, missing: 0, unverifiable: 0, empty: 0, extra: 0 };
  for (const n of nodes) counts[n.status] = (counts[n.status] || 0) + 1;

  // Overall verdict, worst-of the meaningful statuses. Landed needs every judged node to match
  // and none left unjudged.
  let verdict;
  if (!iNodes.length) verdict = 'unverifiable';
  else if (counts.missing > 0) verdict = 'missing';
  else if (counts.drifted > 0) verdict = 'drifted';
  else if (counts.landed > 0 && !counts.unverifiable) verdict = 'landed';
  else verdict = 'unverifiable';

  if (verdict === 'drifted') warnings.push(`${counts.drifted} node(s) drifted beyond tol ${tol} — review the deltas before signing off.`);
  if (verdict === 'missing') warnings.push(`${counts.missing} intended node(s) missing from the applied grade — apply may not have landed.`);
  if (verdict === 'unverifiable' && !counts.unverifiable) warnings.push('Nothing was compared: the intended grade holds no corrections, so this check cannot tell whether a grade landed.');
  if (counts.unverifiable > 0) warnings.push(`${counts.unverifiable} node(s) unverifiable (keyframed/plugin) — confirm on live scopes, not decoded values.`);

  return { verdict, nodes, counts, tol, warnings, valueFidelity: intended.valueFidelity || applied.valueFidelity };
}
