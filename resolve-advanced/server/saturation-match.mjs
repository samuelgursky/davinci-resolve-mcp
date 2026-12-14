/**
 * saturation_match (P1d) — skin/overall saturation cohesion. Scale each clip's saturation
 * toward a hero/reference so a scene reads with consistent chroma. Emits a Primary saturation
 * grade (the codec maps value/50 → the multiplier, so value = 50·satScale).
 *
 * skin mode gates saturation to skin pixels (a face's chroma must be consistent across cameras);
 * overall mode uses the whole frame. LOCAL & deterministic; no Resolve. Round-trip-asserted.
 */
import fs from 'node:fs';
import { drxTool } from './tools/drx.mjs';
import { writeGeneratedDrx } from './drx-write.mjs';
import { provenanceLabel } from './node-provenance.mjs';
import { isSkin } from './skin-match.mjs';
import { outputFileIn } from './safe-path.mjs';
import { readFramePixels } from './frame-pixels.mjs';
import { pickHero } from './match-support.mjs';
import { intentSkip } from './shot-intent.mjs';

const clamp = (x, lo, hi) => Math.max(lo, Math.min(hi, x));
// Below this a frame is black and white, and scaling its saturation changes nothing.
const MIN_SAT = 0.005;
const satOf = (r, g, b) => {
  const mx = Math.max(r, g, b),
    mn = Math.min(r, g, b);
  return mx ? (mx - mn) / mx : 0;
};

/** Mean HSV saturation (0..1), whole-frame or skin-gated. Returns {sat, skinFrac}, with
 *  sat null when the gate let nothing through, or null for an unreadable frame. */
export async function measureSaturation(pngPath, opts = {}) {
  const px = await readFramePixels(pngPath, { feature: 'saturation-match', maxSide: opts.maxSide });
  if (!px) return null;
  const { data, ch, count: n } = px;
  let s = 0,
    cnt = 0,
    nSkin = 0;
  for (let i = 0; i < data.length; i += ch) {
    const r = data[i],
      g = data[i + 1],
      b = data[i + 2];
    const skin = isSkin(r, g, b, opts.skinOpts || {});
    if (skin) nSkin++;
    if (opts.skinGate && !skin) continue;
    s += satOf(r, g, b);
    cnt++;
  }
  return { sat: cnt ? s / cnt : null, skinFrac: nSkin / n };
}

/** Generate a saturation grade + THROW if a non-unity sat scale decodes empty. */
export async function generateAssertedSatDRX(satScale, label, outPath) {
  // satScale (neutral 1.0) -> panel units (neutral 50) -> pin space:'ui' so the
  // conversion stays correct regardless of the space default.
  const value = clamp(50 * satScale, 0, 100);
  await writeGeneratedDrx({ gradeParams: { space: 'ui', saturation: value }, metadata: { label } }, outPath);
  const back = await drxTool.handler({ action: 'parse', args: { content: fs.readFileSync(outPath, 'utf8') } });
  const got = (back.nodes || []).flatMap((n) => (n.correctors || []).flatMap((c) => c.parameters || [])).filter((p) => /sat/i.test(p.name)).length;
  if (Math.abs(satScale - 1) > 0.01 && got === 0) throw new Error(`round-trip assert FAILED: ${label} sat scale ${satScale} decoded EMPTY`);
  return outPath;
}

/**
 * @param {Array<{id, png, group?}>} clips
 * @param {{outDir, mode?:'overall'|'skin', heroId?, clampScale?:[number,number], minSkinFrac?}} opts
 */
export async function computeSaturationMatch(clips, opts = {}) {
  if (!opts.outDir) throw new Error('opts.outDir required');
  fs.mkdirSync(opts.outDir, { recursive: true });
  const mode = opts.mode || 'overall';
  const skinGate = mode === 'skin';
  const [lo, hi] = opts.clampScale || [0.5, 2];
  const minSkinFrac = opts.minSkinFrac ?? 0.02;

  for (const c of clips) {
    const m = await measureSaturation(c.png, { skinGate });
    c.readable = m != null;
    c.sat = m ? m.sat : null;
    c.skinFrac = m ? m.skinFrac : 0;
  }
  const usable = [];
  const skipped = [];
  for (const c of clips) {
    const reason = !c.readable ? 'unreadable frame'
      : skinGate && (c.sat == null || c.skinFrac < minSkinFrac) ? 'insufficient skin'
        : c.sat < MIN_SAT ? 'there is no colour in the frame to scale' : null;
    if (reason) skipped.push({ id: c.id, reason });
    else usable.push(c);
  }
  if (!usable.length) return { grades: [], report: { error: 'no usable clips' }, warnings: [], skipped };

  const { hero, refused } = pickHero(clips, usable, opts.heroId, skipped);
  if (refused) return { grades: [], report: { skipped: refused }, warnings: [], skipped };
  const grades = [];
  const warnings = [];
  let maxCorr = 0;
  for (const c of usable) {
    const intended = intentSkip(opts.intentTags, c.id);
    if (intended) {
      skipped.push({ id: c.id, reason: intended });
      continue;
    }
    const scale = clamp(hero.sat / c.sat, lo, hi);
    const corr = Math.abs(scale - 1);
    maxCorr = Math.max(maxCorr, corr);
    const drxPath = outputFileIn(opts.outDir, { id: c.id }, '_sat.drx', opts);
    await generateAssertedSatDRX(scale, provenanceLabel('saturation_match', { source: `hero:${hero.id}`, gist: `sat(${scale.toFixed(2)})` }), drxPath);
    grades.push({ id: c.id, satScale: +scale.toFixed(3), correctionPct: +(100 * corr).toFixed(2), drxPath, isHero: c === hero });
  }
  if (maxCorr > 0.4) warnings.push(`saturation correction up to ${(100 * maxCorr).toFixed(0)}% — check the hero is representative before applying.`);
  return { grades, report: { mode, hero_id: hero.id, max_correction_pct: +(100 * maxCorr).toFixed(2) }, warnings, skipped };
}
