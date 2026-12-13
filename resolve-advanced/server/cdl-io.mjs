/**
 * ASC CDL import (C3 `cdl_io`).
 *
 * DITs and on-set colour ship looks as ASC CDL (.cc single,.ccc collection,.cdl) —
 * slope/offset/power + saturation. This brings those into the grade as per-clip.drx
 * so an on-set CDL can seed the look. The reverse (DRX → CDL) already exists as the
 * `export_cdl` action; this is the import direction.
 *
 * Pure composition of the validated codec: parseCDL → cdlToDRX → generateDRX, with a
 * round-trip non-empty assert (a non-identity CDL that decodes to an EMPTY grade is the
 * silent-drop bug — throw, don't ship a no-op). slope→gain, offset→offset ×5, power→gamma
 * (model conversion, approximate by design — flagged), saturation→saturation, and Lum Mix 0 so
 * the channels act one by one, as Resolve's own SetCDL writes it. A value outside what Resolve
 * stores is written at its limit and named in the warnings.
 * LOCAL & deterministic; no Resolve.
 */
import fs from 'node:fs';
import { createRequire } from 'node:module';
import { drxCdl, drxGenerator, drxParser } from './libs.mjs';
import { outputFileIn } from './safe-path.mjs';

const { writeFileAtomicSync } = createRequire(import.meta.url)('../vendor/atomic-write.js');

const { toPanel } = createRequire(import.meta.url)('../vendor/drx-parameters');

const isIdentityCDL = (c) => {
  const s = c.slope || {},
    o = c.offset || {},
    p = c.power || {};
  const near = (v, t) => Math.abs((v ?? t) - t) < 1e-4;
  return (
    near(s.r, 1) &&
    near(s.g, 1) &&
    near(s.b, 1) &&
    near(o.r, 0) &&
    near(o.g, 0) &&
    near(o.b, 0) &&
    near(p.r, 1) &&
    near(p.g, 1) &&
    near(p.b, 1) &&
    near(c.saturation, 1)
  );
};

function paramCount(parsed) {
  return (parsed.nodes || []).flatMap((n) => (n.correctors || []).flatMap((cor) => cor.parameters || [])).length;
}

/** { 'slope.r': …, 'saturation': … } */
const flatCDL = (c) => ({
  ...Object.fromEntries(['slope', 'offset', 'power'].flatMap((g) => ['r', 'g', 'b'].map((ch) => [`${g}.${ch}`, c[g][ch]]))),
  saturation: c.saturation,
});

/**
 * @param {string} cdlContent — raw .cc/.ccc/.cdl XML
 * @param {{outDir:string}} opts
 * @returns {Promise<{grades:Array<{id,drxPath,identity:boolean}>, warnings:string[]}>}
 */
export async function importCDL(cdlContent, opts = {}) {
  if (!opts.outDir) throw new Error('opts.outDir required');
  const cdl = drxCdl();
  const corrections = cdl.parseCDL(cdlContent);
  if (!corrections.length) throw new Error('no <ColorCorrection> found — not a CDL/CCC/CC document');
  // Convert them all before the first file is written: one bad value refuses the document.
  const converted = corrections.map((c) => {
    const values = c.cdlValues || c; // parseCDL nests under cdlValues
    return { id: c.id, values, stored: cdl.cdlToDRX(values) };
  });
  fs.mkdirSync(opts.outDir, { recursive: true });

  const grades = [];
  const warnings = [];
  const used = new Set();
  let i = 0;
  for (const c of converted) {
    const base = (c.id || `cc${i}`).replace(/[^\w.-]/g, '_');
    // Distinct ids can sanitize to the same name (镜头01, 场景01 -> __01); each keeps its own .drx.
    let id = base;
    for (let n = 2; used.has(id); n++) id = `${base}_${n}`;
    used.add(id);
    const { values, stored } = c;
    // The encoder takes wheels as stored values and saturation as the panel shows it.
    const out = await drxGenerator().generateDRX({ ...stored, saturation: toPanel('saturation.primary', stored.saturation) }, { label: `CDL ${id}` });
    const content = typeof out === 'string' ? out : out?.content || out?.drxContent;
    const identity = isIdentityCDL(values);
    const parsed = await drxParser().parseDRXContent(content);
    if (!identity && paramCount(parsed) === 0) {
      throw new Error(`round-trip assert FAILED: CDL '${id}' is non-identity but generated an EMPTY grade (${JSON.stringify(values)})`);
    }
    const written = flatCDL(cdl.drxToCDL(parsed.nodes[0].params));
    for (const [name, want] of Object.entries(flatCDL(values))) {
      if (Math.abs(written[name] - want) > 1e-3) {
        warnings.push(`CDL '${id}': ${name} ${want} is outside what Resolve stores; ${+written[name].toFixed(4)} was written.`);
      }
    }
    const drxPath = outputFileIn(opts.outDir, { id }, '.drx', opts);
    writeFileAtomicSync(drxPath, content);
    grades.push({ id, drxPath, identity });
    i++;
  }
  warnings.push(
    'power→gamma is a model conversion (Resolve gamma ≠ ASC power); the look is approximate by design, not a 1:1 transfer. Validate against the on-set reference.',
  );
  return { grades, warnings };
}
