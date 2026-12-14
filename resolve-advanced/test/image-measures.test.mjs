/**
 * The frame measures and the matchers built on them, against pictures whose answer is known:
 * flat fields, ramps and two-tone frames made here. Covers every way a PNG can store the same
 * picture, frames with nothing to measure, the reference clip that was asked for, and clips
 * whose look is marked as intended.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import sharp from 'sharp';

import { measureToneRGB, computeShotMatch } from '../server/shot-match.mjs';
import { measurePatchMeanRGB, computeWhiteBalanceMatch } from '../server/white-balance-match.mjs';
import { measureMeanRGB, computeLevels, generateAssertedGainDRX } from '../server/exposure-level.mjs';
import { measureBWPoints, computeContrastNormalize, generateAssertedAffineDRX } from '../server/contrast-normalize.mjs';
import { measureBlackPoint, computeBlackBalance } from '../server/black-balance.mjs';
import { measureLegal } from '../server/gamut-legal.mjs';
import { scopeRead } from '../server/scope-read.mjs';
import { measureSaturation, computeSaturationMatch } from '../server/saturation-match.mjs';
import { computeSkinMatch } from '../server/skin-match.mjs';
import { measureMeanStd, computeMatchToReference } from '../server/match-to-reference.mjs';
import { measureLumaCDF, computeToneCurve } from '../server/tone-curve-transfer.mjs';
import { reframeBlankingCheck } from '../server/deliverable-qc.mjs';
import { drxTool } from '../server/tools/drx.mjs';

const SERVER = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'server');
const tmp = (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'measures-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return { dir, out: path.join(dir, 'out') };
};
const near = (got, want, tol, what) => assert.ok(Math.abs(got - want) <= tol, `${what || 'value'}: ${got}, expected ${want}`);

/** A picture made of equal horizontal bands of [r,g,b]. */
function bands(colours, size = 64) {
  const data = Buffer.alloc(size * size * 3);
  for (let y = 0; y < size; y++) {
    const c = colours[Math.floor((y * colours.length) / size)];
    for (let x = 0; x < size; x++) data.set(c, (y * size + x) * 3);
  }
  return sharp(data, { raw: { width: size, height: size, channels: 3 } });
}
async function png(dir, name, colours) {
  const file = path.join(dir, `${name}.png`);
  await bands(Array.isArray(colours[0]) ? colours : [colours]).png().toFile(file);
  return file;
}

const SKIN = [200, 150, 120];
const GREY = [120, 120, 120];
const BLACK = [0, 0, 0];

test('the same grey reads the same however the PNG stores it', async (t) => {
  const { dir } = tmp(t);
  const grey = bands([[40, 40, 40], [200, 200, 200]]);
  const files = {};
  const store = async (name, img) => {
    files[name] = path.join(dir, `${name}.png`);
    await img.toFile(files[name]);
  };
  await store('rgb', grey.clone().png());
  await store('rgba', grey.clone().ensureAlpha(0.5).png());
  await store('rgb16', grey.clone().toColourspace('rgb16').png());
  await store('grey', grey.clone().toColourspace('b-w').png());
  await store('greyAlpha', grey.clone().toColourspace('b-w').ensureAlpha(0.5).png());
  await store('grey16', grey.clone().toColourspace('grey16').png());
  await store('palette', grey.clone().png({ palette: true }));
  assert.equal((await sharp(files.greyAlpha).metadata()).channels, 2, 'the two-channel case is really made');

  const measures = {
    tone: measureToneRGB,
    mean: measureMeanRGB,
    patch: (f) => measurePatchMeanRGB(f, { x: 0, y: 0, w: 1, h: 0.5 }),
    blackWhite: measureBWPoints,
    black: measureBlackPoint,
    legal: measureLegal,
    scope: scopeRead,
    saturation: measureSaturation,
    meanStd: measureMeanStd,
    lumaCdf: measureLumaCDF,
    blanking: reframeBlankingCheck,
  };
  for (const [name, measure] of Object.entries(measures)) {
    const want = await measure(files.rgb);
    for (const kind of Object.keys(files)) assert.deepEqual(await measure(files[kind]), want, `${name} of a ${kind} PNG`);
  }
  // And the answer is the right one, not just the same one.
  near((await measureMeanRGB(files.grey16)).g, 120, 0.01);
  near((await measurePatchMeanRGB(files.greyAlpha, { x: 0, y: 0, w: 1, h: 0.5 })).b, 40, 0.01);
  assert.deepEqual((await measureBWPoints(files.rgb16)).r, { black: 40 / 255, white: 200 / 255 });
  assert.equal((await measureSaturation(files.greyAlpha)).sat, 0);
});

test('frames are read in one place, so every measure gets three channels', () => {
  const direct = fs.readdirSync(SERVER, { recursive: true })
    .map(String)
    .filter((f) => f.endsWith('.mjs') && path.basename(f) !== 'frame-pixels.mjs')
    .filter((f) => /\.raw\(|\.stats\(\)/.test(fs.readFileSync(path.join(SERVER, f), 'utf8').replace(/\/\/.*$/gm, '')));
  assert.deepEqual(direct, [], 'read the frame with readFramePixels instead');
});

test('a patch outside the picture has no reading', async (t) => {
  const { dir } = tmp(t);
  const f = await png(dir, 'f', GREY);
  assert.equal(await measurePatchMeanRGB(f, { x: 1.2, y: 0, w: 0.1, h: 0.1 }), null);
  assert.equal(await scopeRead(f, { rect: { x: 0, y: 100, w: 50, h: 50 } }), null);
  near((await measurePatchMeanRGB(f, { x: 0.9, y: 0.9, w: 0.5, h: 0.5 })).r, 120, 0.01, 'a patch over the edge');
});

test('a frame with a black channel is left out, not given an endless gain', async (t) => {
  const { dir, out } = tmp(t);
  const black = { id: 'black', png: await png(dir, 'black', BLACK), group: 'A' };
  const noBlue = { id: 'noBlue', png: await png(dir, 'noBlue', [120, 90, 0]), group: 'A' };
  const ok = { id: 'ok', png: await png(dir, 'ok', [120, 100, 80]), group: 'A' };
  const ok2 = { id: 'ok2', png: await png(dir, 'ok2', [110, 100, 90]), group: 'A' };
  const clips = () => [black, noBlue, ok, ok2].map((c) => ({ ...c }));
  const runs = {
    level: () => computeLevels(clips(), { outDir: path.join(out, 'l') }),
    shot: () => computeShotMatch(clips(), { outDir: path.join(out, 's') }),
    shotHero: () => computeShotMatch(clips(), { outDir: path.join(out, 'sh'), mode: 'hero', heroId: 'ok' }),
    wb: () => computeWhiteBalanceMatch(clips(), { outDir: path.join(out, 'w') }),
    wbHero: () => computeWhiteBalanceMatch(clips(), { outDir: path.join(out, 'wh'), mode: 'hero', heroId: 'ok' }),
  };
  for (const [name, run] of Object.entries(runs)) {
    const r = await run();
    assert.deepEqual(r.grades.map((g) => g.id), ['ok', 'ok2'], name);
    assert.deepEqual(r.skipped.map((s) => s.id), ['black', 'noBlue'], name);
    for (const s of r.skipped) assert.match(s.reason, /black/, name);
    for (const g of r.grades) for (const k of 'rgb') assert.ok(Number.isFinite(g.gain[k]), name);
  }
  // The first frame of the group is black: the next one leads, at no change to itself.
  const level = await computeLevels(clips(), { outDir: path.join(out, 'l2') });
  assert.equal(level.report.A.hero_id, 'ok');
  assert.deepEqual(level.grades[0].gain, { r: 1, g: 1, b: 1 });
});

test('a grade with a value that is not a number is never written', async (t) => {
  const { dir } = tmp(t);
  const file = path.join(dir, 'x.drx');
  await assert.rejects(() => generateAssertedGainDRX({ r: NaN, g: 1, b: 1 }, 'x', file), /finite number/);
  await assert.rejects(() => generateAssertedAffineDRX({ r: 1, g: 1, b: 1 }, { r: 0, g: NaN, b: 0 }, 'x', file), /finite number/);
  assert.equal(fs.existsSync(file), false);
});

test('contrast: a flat frame has no range to match, and a range maps onto the known answer', async (t) => {
  const { dir, out } = tmp(t);
  const flat = { id: 'flat', png: await png(dir, 'flat', GREY), group: 'A' };
  const wide = { id: 'wide', png: await png(dir, 'wide', [[51, 51, 51], [204, 204, 204]]), group: 'A' };
  const half = { id: 'half', png: await png(dir, 'half', [[76, 76, 76], [178, 178, 178]]), group: 'A' };
  const r = await computeContrastNormalize([{ ...flat }, { ...wide }, { ...half }], { outDir: out });
  assert.deepEqual(r.skipped.map((s) => s.id), ['flat']);
  assert.equal(r.report.A.hero_id, 'wide');
  near(r.grades[0].gain.r, 1, 1e-9, 'the leading clip keeps its own contrast');
  near(r.grades[1].gain.r, 1.5, 1e-9);
  near(r.grades[1].offset.r, (51 - 1.5 * 76) / 255, 1e-9);
  const asked = await computeContrastNormalize([{ ...flat }, { ...wide }], { outDir: path.join(dir, 'o2'), heroId: 'flat' });
  assert.equal(asked.grades.length, 0);
  assert.match(asked.report.A.skipped, /flat/);
});

test('match_to_reference: a flat side moves the level and leaves contrast alone', async (t) => {
  const { dir, out } = tmp(t);
  const target = await png(dir, 't', GREY);
  const reference = await png(dir, 'r', [[130, 130, 110], [150, 150, 130]]);
  const r = await computeMatchToReference([{ id: 't', png: target }], { outDir: out, reference, lumaPreserve: false });
  assert.deepEqual(r.grades[0].gain, { r: 1, g: 1, b: 1 });
  near(r.grades[0].offset.r, 20 / 255, 1e-6);
  near(r.grades[0].offset.b, 0, 1e-6);
});

test('match_to_reference: a target with hardly any skin is not matched on it, and an unreadable one is called that', async (t) => {
  const { dir, out } = tmp(t);
  const reference = await png(dir, 'r', [SKIN, GREY]);
  const speck = await png(dir, 'speck', [SKIN, ...Array(63).fill(GREY)]);
  const face = await png(dir, 'face', [[180, 130, 100], GREY]);
  const missing = path.join(dir, 'missing.png');
  const r = await computeMatchToReference(
    [{ id: 'speck', png: speck }, { id: 'missing', png: missing }, { id: 'none', png: await png(dir, 'none', GREY) }, { id: 'face', png: face }],
    { outDir: out, reference },
  );
  assert.deepEqual(r.grades.map((g) => g.id), ['face']);
  const why = Object.fromEntries(r.skipped.map((s) => [s.id, s.reason]));
  assert.match(why.speck, /skin/);
  assert.match(why.none, /skin/);
  assert.match(why.missing, /unreadable/);
});

test('the clip asked for leads, whether its id came as a number or as text', async (t) => {
  const { dir, out } = tmp(t);
  const a = { id: 1, png: await png(dir, 'a', [SKIN, [60, 60, 60]]), group: 'A' };
  const b = { id: 2, png: await png(dir, 'b', [[170, 120, 90], [40, 40, 40]]), group: 'A' };
  const runs = {
    contrast: (o) => computeContrastNormalize([{ ...a }, { ...b }], o),
    skin: (o) => computeSkinMatch([{ ...a }, { ...b }], o),
    saturation: (o) => computeSaturationMatch([{ ...a }, { ...b }], o),
    shot: (o) => computeShotMatch([{ ...a }, { ...b }], { ...o, mode: 'hero' }),
    wb: (o) => computeWhiteBalanceMatch([{ ...a }, { ...b }], { ...o, mode: 'hero', rect: { x: 0, y: 0, w: 1, h: 0.4 } }),
  };
  for (const [name, run] of Object.entries(runs)) {
    const r = await run({ outDir: path.join(out, name), heroId: '2' });
    assert.deepEqual(r.grades.filter((g) => g.isHero).map((g) => g.id), [2], name);
    const gone = await run({ outDir: path.join(out, `${name}-gone`), heroId: 'nobody' });
    assert.equal(gone.grades.length, 0, `${name}: another clip must not stand in`);
    assert.match(JSON.stringify(gone.report), /nobody/, name);
  }
  // With nobody asked for, the first clip leads as before.
  assert.equal((await computeSkinMatch([{ ...a }, { ...b }], { outDir: path.join(out, 'first') })).report.A.hero_id, 1);
});

test('a requested clip that cannot lead is named, with the reason', async (t) => {
  const { dir, out } = tmp(t);
  const face = { id: 'face', png: await png(dir, 'a', [SKIN, GREY]), group: 'A' };
  const wall = { id: 'wall', png: await png(dir, 'b', GREY), group: 'A' };
  const skin = await computeSkinMatch([face, wall], { outDir: out, heroId: 'wall' });
  assert.equal(skin.grades.length, 0);
  assert.match(skin.report.A.skipped, /wall.*skin/);
  const sat = await computeSaturationMatch([face, { ...wall, png: path.join(dir, 'missing.png') }], { outDir: out, heroId: 'wall' });
  assert.equal(sat.grades.length, 0);
  assert.match(sat.report.skipped, /wall.*unreadable/);
});

test('saturation: a colourless frame is left out, and a known ratio comes back', async (t) => {
  const { dir, out } = tmp(t);
  const r = await computeSaturationMatch(
    [
      { id: 'hero', png: await png(dir, 'h', [200, 100, 100]) },
      { id: 'half', png: await png(dir, 'l', [200, 150, 150]) },
      { id: 'mono', png: await png(dir, 'm', GREY) },
    ],
    { outDir: out, clampScale: [0.25, 4] },
  );
  assert.deepEqual(r.grades.map((g) => [g.id, g.satScale]), [['hero', 1], ['half', 2]]);
  assert.match(r.skipped[0].reason, /no colour/);
});

test('a clip whose look is marked as intended is left alone by every matcher', async (t) => {
  const { dir } = tmp(t);
  const warm = { id: 7, png: await png(dir, 'warm', [[210, 140, 100], [40, 20, 10]]), group: 'A' };
  const plain = { id: 'plain', png: await png(dir, 'plain', [SKIN, [30, 20, 15]]), group: 'A' };
  const reference = await png(dir, 'ref', [[190, 150, 130], [30, 30, 30]]);
  const actions = {
    level_clips: {}, skin_match: {}, shot_match: {}, white_balance_match: {}, contrast_normalize: {},
    saturation_match: {}, black_balance: {}, match_to_reference: { reference }, tone_curve_transfer: { reference },
  };
  for (const [action, extra] of Object.entries(actions)) {
    const run = (more) => drxTool.handler({ action, args: { clips: [{ ...plain }, { ...warm }], outDir: path.join(dir, `${action}${Object.keys(more).length}`), ...extra, ...more } });
    const free = await run({});
    assert.ok(free.grades.some((g) => g.id === 7), `${action}: graded when nothing is marked`);
    const kept = await run({ intentTags: { 7: ['motivated_warm'], plain: ['day'] } });
    assert.deepEqual(kept.grades.map((g) => g.id), ['plain'], action);
    assert.match(kept.skipped.find((s) => s.id === 7).reason, /intent/, action);
  }
});

test('a tone curve never gets steeper than its limit, up to and including white', () => {
  const cdfOf = (levels) => Array.from({ length: 256 }, (_, i) => levels.filter((l) => l <= i).length / levels.length);
  const ramp = Array.from({ length: 256 }, (_, i) => i);
  const steepest = (pts) => Math.max(...pts.slice(1).map((p, i) => (p.y - pts[i].y) / (p.x - pts[i].x)));
  for (const maxSlope of [1.5, 3]) {
    const dark = computeToneCurve(cdfOf(ramp), cdfOf(ramp.map((v) => v / 8)), { strength: 1, maxSlope });
    assert.ok(steepest(dark) <= maxSlope + 0.002, `${steepest(dark)} over ${maxSlope}`);
    assert.deepEqual([dark[0].y, dark.at(-1).y], [0, 1]);
    for (let i = 1; i < dark.length; i++) assert.ok(dark[i].y >= dark[i - 1].y);
  }
  // A picture already like its reference keeps a straight line.
  for (const p of computeToneCurve(cdfOf(ramp), cdfOf(ramp), { strength: 1 })) near(p.y, p.x, 0.005);
});
