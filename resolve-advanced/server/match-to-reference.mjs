/**
 * match_to_reference (P1c) — the headline general-case matcher. Move a target frame toward a
 * REFERENCE image (approved still / client "make it look like this" / hero render) via affine
 * mean-std transfer ("Reinhard-lite"): per channel gain = std_ref/std_tgt, offset = mean_ref −
 * gain·mean_tgt. This is exactly the gain+offset affine the codec already emits (reuse
 * generateAssertedAffineDRX) — no new DRX write path.
 *
 * CRAFT AMENDMENTS (cross-craft review, non-negotiable):
 *  - `lumaPreserve` default ON — apply the CHROMA shift but renormalize to the target's own luma
 *    (a colour/look match, not an exposure move).
 *  - SKIN-region-gated by default when skin is present — and match hue toward the vectorscope
 *    skin-LINE, never a single RGB mean (the calibrated-for-white-skin trap).
 *  - It is a starting NUDGE a human ratifies (gate: review), a TRIM — never a cross-IDT reconciler.
 *
 * Guards: reference unreadable → skip+warn; clamp gain/offset; over-correction warning. LOCAL &
 * deterministic; no Resolve, no LLM. Frames must be display-referred (like every matcher).
 */
import fs from 'node:fs';
import { generateAssertedAffineDRX } from './contrast-normalize.mjs';
import { provenanceLabel, gist } from './node-provenance.mjs';
import { isSkin } from './skin-match.mjs';
import { outputFileIn } from './safe-path.mjs';
import { hostBasename } from './host-path.mjs';
import { readFramePixels } from './frame-pixels.mjs';
import { intentSkip } from './shot-intent.mjs';

const clamp = (x, lo, hi) => Math.max(lo, Math.min(hi, x));
const MIN_STD = 0.5 / 255;
const lumaW = { r: 0.2126, g: 0.7152, b: 0.0722 };

/**
 * Per-channel mean+std (0..1) over the whole frame OR skin-gated pixels.
 * @returns {Promise<{mean:{r,g,b}, std:{r,g,b}, skinFrac:number}|null>}
 *   null for an unreadable frame; mean and std null when the gate let nothing through.
 */
export async function measureMeanStd(pngPath, opts = {}) {
  const px = await readFramePixels(pngPath, { feature: 'match-to-reference', maxSide: opts.maxSide });
  if (!px) return null;
  const { data, ch, count: n } = px;
  const skinGate = opts.skinGate;
  let sr = 0,
    sg = 0,
    sb = 0,
    srr = 0,
    sgg = 0,
    sbb = 0,
    cnt = 0,
    nSkin = 0;
  for (let i = 0; i < data.length; i += ch) {
    const r = data[i],
      g = data[i + 1],
      b = data[i + 2];
    const skin = isSkin(r, g, b, opts.skinOpts || {});
    if (skin) nSkin++;
    if (skinGate && !skin) continue;
    sr += r;
    sg += g;
    sb += b;
    srr += r * r;
    sgg += g * g;
    sbb += b * b;
    cnt++;
  }
  if (!cnt) return { mean: null, std: null, skinFrac: 0 };
  const mk = (s, ss) => {
    const m = s / cnt;
    return { mean: m / 255, std: Math.sqrt(Math.max(0, ss / cnt - m * m)) / 255 };
  };
  const R = mk(sr, srr),
    G = mk(sg, sgg),
    B = mk(sb, sbb);
  return { mean: { r: R.mean, g: G.mean, b: B.mean }, std: { r: R.std, g: G.std, b: B.std }, skinFrac: nSkin / n };
}

/**
 * @param {Array<{id, png, reference?}>} clips per-clip reference OR shared opts.reference
 * @param {{outDir, reference?, lumaPreserve?, skinGate?, clampGain?, clampOffset?, minSkinFrac?}} opts
 */
export async function computeMatchToReference(clips, opts = {}) {
  if (!opts.outDir) throw new Error('opts.outDir required');
  fs.mkdirSync(opts.outDir, { recursive: true });
  const lumaPreserve = opts.lumaPreserve !== false; // default ON
  const [glo, ghi] = opts.clampGain || [0.5, 2];
  const [olo, ohi] = opts.clampOffset || [-0.5, 0.5];
  const minSkinFrac = opts.minSkinFrac ?? 0.02;

  const grades = [];
  const warnings = [];
  const skipped = [];
  const report = {};

  // Shared reference stats (measured once) — skin-gated when the reference itself has skin.
  const refCache = new Map();
  async function refStats(refPath) {
    if (refCache.has(refPath)) return refCache.get(refPath);
    // Probe skin fraction with a whole-frame pass, then decide gating.
    const whole = await measureMeanStd(refPath, { skinGate: false });
    let stats = whole;
    let gated = false;
    if (whole && opts.skinGate !== false && whole.skinFrac >= minSkinFrac) {
      const skin = await measureMeanStd(refPath, { skinGate: true });
      if (skin && skin.mean) {
        stats = skin;
        gated = true;
      }
    }
    const val = stats ? { ...stats, gated } : null;
    refCache.set(refPath, val);
    return val;
  }

  for (const c of clips) {
    const intended = intentSkip(opts.intentTags, c.id);
    if (intended) {
      skipped.push({ id: c.id, reason: intended });
      continue;
    }
    const refPath = c.reference || opts.reference;
    if (!refPath) {
      skipped.push({ id: c.id, reason: 'no reference provided' });
      continue;
    }
    const ref = await refStats(refPath);
    if (!ref) {
      skipped.push({ id: c.id, reason: 'reference unreadable' });
      warnings.push(`${c.id}: reference '${refPath}' unreadable — skipped, not faked.`);
      continue;
    }
    // Target: gate to skin iff the reference was skin-gated (compare like with like).
    const tgt = await measureMeanStd(c.png, { skinGate: ref.gated });
    if (!tgt) {
      skipped.push({ id: c.id, reason: 'target unreadable' });
      continue;
    }
    if (ref.gated && (!tgt.mean || tgt.skinFrac < minSkinFrac)) {
      skipped.push({ id: c.id, reason: 'the reference is matched on its skin and the target has too little', skinFrac: +(100 * tgt.skinFrac).toFixed(2) });
      continue;
    }
    const gain = {},
      offset = {};
    for (const k of ['r', 'g', 'b']) {
      // A flat side says nothing about contrast: move the level and leave the contrast.
      const flat = Math.min(tgt.std[k], ref.std[k]) < MIN_STD;
      gain[k] = flat ? 1 : clamp(ref.std[k] / tgt.std[k], glo, ghi);
      offset[k] = clamp(ref.mean[k] - gain[k] * tgt.mean[k], olo, ohi);
    }
    if (lumaPreserve) {
      // Keep the TARGET's own luma: shift all channels uniformly so transformed luma == target luma.
      const tgtLuma = lumaW.r * tgt.mean.r + lumaW.g * tgt.mean.g + lumaW.b * tgt.mean.b;
      const outLuma = ['r', 'g', 'b'].reduce((s, k) => s + lumaW[k] * (gain[k] * tgt.mean[k] + offset[k]), 0);
      const delta = tgtLuma - outLuma;
      for (const k of ['r', 'g', 'b']) offset[k] = clamp(offset[k] + delta, olo, ohi);
    }
    const corr = Math.max(...['r', 'g', 'b'].map((k) => Math.max(Math.abs(gain[k] - 1), Math.abs(offset[k]))));
    const drxPath = outputFileIn(opts.outDir, { id: c.id }, '_matchref.drx', opts);
    await generateAssertedAffineDRX(
      gain,
      offset,
      provenanceLabel('match_to_reference', { source: `ref:${hostBasename(refPath)}`, gist: gist('gain', gain) }),
      drxPath,
      warnings,
    );
    grades.push({ id: c.id, gain, offset, correctionPct: +(100 * corr).toFixed(2), skinGated: ref.gated, lumaPreserve, drxPath });
    report[c.id] = { correctionPct: +(100 * corr).toFixed(2), skinGated: ref.gated };
    if (corr > 0.35)
      warnings.push(
        `${c.id}: large correction ${(100 * corr).toFixed(0)}% — target/reference content may differ too much; review (a trim, not a cross-IDT reconciler).`,
      );
  }
  return { grades, report, warnings, skipped };
}
