/**
 * White-balance match on a KNOWN-NEUTRAL patch (C3 `white_balance_match`).
 *
 * Where shot_match's gray-world GUESSES that the whole frame averages neutral,
 * white_balance_match is told WHERE neutral is — a gray card, a white wall, a known-
 * neutral object the colourist points at via a normalized rect. Sampling only that
 * patch makes the WB correction accurate instead of content-dependent.
 *
 * mode 'neutralize' (default) — make the patch read neutral grey at its own luma.
 * mode 'hero' — match each clip's patch to a hero clip's patch (carry a deliberate
 * non-neutral key across a group).
 *
 * Gain-only → reuses exposure_level's round-trip-asserted DRX emission. LOCAL &
 * deterministic; no Resolve. rect = {x,y,w,h} as fractions 0..1 (per-clip rect allowed).
 */
import fs from 'node:fs';
import { generateAssertedGainDRX } from './exposure-level.mjs';
import { provenanceLabel, gist } from './node-provenance.mjs';
import { outputFileIn } from './safe-path.mjs';
import { readFramePixels, meanRGB } from './frame-pixels.mjs';
import { noSignal, pickHero } from './match-support.mjs';
import { intentSkip } from './shot-intent.mjs';

const clamp = (x, lo, hi) => Math.max(lo, Math.min(hi, x));

/** Mean RGB inside a fractional rect of a PNG. Returns null if unreadable or outside the picture. */
export async function measurePatchMeanRGB(pngPath, rect) {
  const px = await readFramePixels(pngPath, { feature: 'white-balance-match', maxSide: null, rect: rect || {} });
  return px && meanRGB(px);
}

/**
 * @param {Array<{id:string|number, png:string, group?:string, rect?:{x,y,w,h}}>} clips
 * @param {{outDir:string, mode?:'neutralize'|'hero', rect?:object, heroId?:string|number,
 * clampGain?:[number,number], maxCorrWarn?:number}} opts
 * @returns {Promise<{grades:Array, report:Object, warnings:string[], skipped:Array}>}
 */
export async function computeWhiteBalanceMatch(clips, opts = {}) {
  if (!opts.outDir) throw new Error('opts.outDir required');
  const mode = opts.mode || 'neutralize';
  if (mode !== 'neutralize' && mode !== 'hero') throw new Error(`white_balance_match mode '${mode}' unknown (neutralize | hero)`);
  if (mode === 'hero' && opts.heroId == null) throw new Error("white_balance_match mode 'hero' requires opts.heroId");
  const [lo, hi] = opts.clampGain || [0.5, 2];
  const maxCorrWarn = opts.maxCorrWarn ?? 0.2;
  fs.mkdirSync(opts.outDir, { recursive: true });

  const byGroup = new Map();
  for (const c of clips) {
    const k = c.group ?? '_all';
    if (!byGroup.has(k)) byGroup.set(k, []);
    byGroup.get(k).push(c);
  }

  const grades = [];
  const report = {};
  const warnings = [];
  const skipped = [];

  for (const [group, gclips] of byGroup) {
    for (const c of gclips) {
      c.patch = await measurePatchMeanRGB(c.png, c.rect || opts.rect);
    }
    const usable = [];
    for (const c of gclips) {
      const reason = c.patch ? noSignal(c.patch) : 'unreadable patch';
      if (reason) skipped.push({ id: c.id, group, reason });
      else usable.push(c);
    }
    if (!usable.length) {
      report[group] = { error: 'no usable patch' };
      continue;
    }

    let hero = null;
    if (mode === 'hero') {
      const picked = pickHero(gclips, usable, opts.heroId, skipped);
      if (picked.refused) {
        report[group] = { skipped: picked.refused };
        continue;
      }
      hero = picked.hero;
    }

    let maxCorr = 0;
    for (const c of usable) {
      const intended = intentSkip(opts.intentTags, c.id);
      if (intended) {
        skipped.push({ id: c.id, group, reason: intended });
        continue;
      }
      let gain;
      if (mode === 'neutralize') {
        const lumaT = (c.patch.r + c.patch.g + c.patch.b) / 3;
        gain = { r: clamp(lumaT / c.patch.r, lo, hi), g: clamp(lumaT / c.patch.g, lo, hi), b: clamp(lumaT / c.patch.b, lo, hi) };
      } else {
        gain = { r: clamp(hero.patch.r / c.patch.r, lo, hi), g: clamp(hero.patch.g / c.patch.g, lo, hi), b: clamp(hero.patch.b / c.patch.b, lo, hi) };
      }
      const corr = Math.max(...['r', 'g', 'b'].map((k) => Math.abs(gain[k] - 1)));
      maxCorr = Math.max(maxCorr, corr);
      const drxPath = outputFileIn(opts.outDir, { group, id: c.id }, '_wb.drx', opts);
      await generateAssertedGainDRX(gain, provenanceLabel('white_balance_match', { source: mode === 'hero' ? `hero:${opts.heroId}` : 'neutralize', gist: gist('gain', gain) }), drxPath);
      grades.push({ id: c.id, group, mode, gain, correctionPct: +(100 * corr).toFixed(2), drxPath, isHero: hero ? c === hero : false });
    }
    report[group] = { mode, clips: usable.length, hero_id: hero ? hero.id : null, max_correction_pct: +(100 * maxCorr).toFixed(2) };
    if (maxCorr > maxCorrWarn)
      warnings.push(
        `${group}: max WB correction ${(100 * maxCorr).toFixed(1)}% > ${(100 * maxCorrWarn).toFixed(0)}% — check the patch actually sits on a neutral surface (not a coloured object).`,
      );
  }
  return { grades, report, warnings, skipped };
}
