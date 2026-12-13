/**
 * One unit per grade parameter: a panel value written into a .drx reads back as the same panel
 * value, for every parameter the encoder supports. Also: null means "not set", and a value that is
 * not a number never reaches the file. Offline, no Resolve.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import { drxTool } from '../server/tools/drx.mjs';
import { scaleParam } from '../server/group-grade-read.mjs';

const require = createRequire(import.meta.url);
const units = require('../vendor/drx-parameters/parameter-units.js');
const HERE = path.dirname(fileURLToPath(import.meta.url));

const generate = (gradeParams, extra = {}) => drxTool.handler({ action: 'generate', args: { gradeParams, ...extra } });
const parse = (content) => drxTool.handler({ action: 'parse', args: { content } });
const decoded = async (gradeParams, extra) => {
  const { content } = await generate(gradeParams, extra);
  const { nodes } = await parse(content);
  return { content, node: nodes[0], params: nodes[0].correctors.flatMap((c) => c.parameters) };
};

// [path in gradeParams, decoded names, panel default, panel values to try]. Values cover low, high
// and, where the panel allows it, negative. `with` adds what the encoder needs beside the value.
const RGB = ['r', 'g', 'b'];
const SUPPORTED = [
  ...RGB.concat('master').flatMap((ch) => [
    [`lift.${ch}`, [`lift.${ch}`], 0, [-0.4, -0.05, 0.05, 0.4]],
    [`gamma.${ch}`, [`gamma.${ch}`], 0, [-0.2, -0.05, 0.05, 0.2]],
    [`gain.${ch}`, [`gain.${ch}`], 1, [0, 0.9, 1.1, 4]],
  ]),
  ...RGB.flatMap((ch) => [
    [`offset.${ch}`, [`offset.${ch}`], 0, [-20, -1, 1, 20]],
    [`logShadow.${ch}`, [`logShadow.${ch}`], 0, [-0.9, 0.1, 0.9]],
    [`logMid.${ch}`, [`logMidtone.${ch}`], 0, [-0.9, 0.1, 0.9]],
    [`logHigh.${ch}`, [`logHighlight.${ch}`], 0, [-0.9, 0.1, 0.9]],
  ]),
  ['saturation', ['saturation.primary'], 50, [0, 40, 60, 100]],
  ['contrast', ['contrast.master'], 1, [0, 0.9, 1.2, 2]],
  ['pivot', ['pivot.master'], 0.435, [0, 0.2, 0.8, 1]],
  ['hueRotate', ['hueRotate.master'], 50, [0, 40, 60, 100]],
  ['temperature', ['temperature.master'], 0, [-4000, -100, 100, 4000]],
  ['tint', ['tint.master'], 0, [-100, -5, 5, 100]],
  ['midtoneDetail', ['midtoneDetail.master'], 0, [-100, -5, 5, 100]],
  ['colorBoost', ['colorBoost.master'], 0, [-100, -20, 20, 100]],
  ['highlights', ['highlights.master'], 0, [-100, 20, 100]],
  ['shadows', ['shadows.master'], 0, [-100, 20, 100]],
  ['lumMixSlider', ['lumMixSlider.master'], 100, [0, 30, 99]],
  ['blackOffset', ['hdrBlackOffset.master'], 0, [-1, 0.1, 1]],
  ['contrastHighRange', ['highRange.master'], 0.55, [0, 0.3, 0.7, 1]],
  ['contrastLowRange', ['lowRange.master'], 0.333, [0, 0.2, 0.7, 1]],
  ['softClipHigh', RGB.map((c) => `softClipHigh.${c}`), 1, [0, 0.7]],
  ['softClipLow', RGB.map((c) => `softClipLow.${c}`), 0, [0.1, 1]],
  ['softClipHighSoft', RGB.map((c) => `softClipHighSoft.${c}`), 0, [20, 100]],
  ['softClipLowSoft', RGB.map((c) => `softClipLowSoft.${c}`), 0, [30, 100]],
  ...RGB.flatMap((a) => RGB.map((b) => [`rgbMixer.${a}${b}`, [`rgbMixer.${a}${b}`], a === b ? 1 : 0, [-2, -0.3, 0.3, 2]])),
  ['colorSlice.density', ['colorSlice.density'], 0, [-1, 0.3]],
  ['colorSlice.densityDepth', ['colorSlice.densityDepth'], 0, [0.3, 1]],
  ['colorSlice.sat', ['colorSlice.sat'], 1, [0, 1.3]],
  ['colorSlice.satBalance', ['colorSlice.satBalance'], 0, [-1, 0.3]],
  ['colorSlice.satDepth', ['colorSlice.satDepth'], 0, [0.3, 1]],
  ['colorSlice.hue', ['colorSlice.hue'], 0, [-0.5, 0.3]],
  ['key.inputGain', ['key.inputGain'], 1, [0, 0.5]],
  ['key.inputOffset', ['key.inputOffset'], 0, [-0.5, 0.5]],
  ['key.outputGain', ['key.outputGain'], 1, [0, 0.5]],
  ['key.outputOffset', ['key.outputOffset'], 0, [-0.5, 0.5]],
  ...['denoise', 'blackClip', 'whiteClip', 'inOutRatio', 'cleanBlack', 'cleanWhite', 'morphRadius', 'preFilter', 'postFilter', 'shadow', 'midtone', 'highlight']
    .map((k) => [`matteFinesse.${k}`, [`matteFinesse.${k}`], undefined, [0, 5, 100]]),
  ['blur.radius', ['R', 'G', 'B'].map((c) => `blur.radius${c}`), 0.5, [0, 0.3, 0.7, 1]],
  ['blur.hvRatio', ['R', 'G', 'B'].map((c) => `blur.hvRatio${c}`), 0.5, [0, 0.3, 0.7, 1]],
  ['blur.scaling', ['R', 'G', 'B'].map((c) => `blur.scaling${c}`), 0.25, [0, 0.31, 1]],
  ...['spatialLuma', 'spatialChroma', 'spatialBlend', 'temporalLuma', 'temporalChroma', 'temporalBlend', 'motionBlur']
    .map((k) => [`motionEffects.${k}`, [`motionEffects.${k}`], 0, [0.25, 60]]),
  ['motionEffects.temporalMotion', ['motionEffects.temporalMotion'], undefined, [0, 35, 80]],
  ...['hueCenter', 'hueWidth', 'hueSoft', 'satLow', 'satHigh', 'satLowSoft', 'satHighSoft', 'lumLow', 'lumHigh', 'lumLowSoft', 'lumHighSoft']
    .map((k) => [`qualifier.${k}`, [`qualifier.${k}`], undefined, [0, 10, 100]]),
  ...['Low', 'High', 'LowSoft', 'HighSoft'].flatMap((k) => RGB.map((c) => [`rgbQualifier.${c}${k}`, [`qualifier.rgb${c.toUpperCase()}${k}`], undefined, [0, 10, 100]])),
  ...['lumLow', 'lumHigh', 'lumLowSoft', 'lumHighSoft'].map((k) => [`lumaQualifier.${k}`, [`qualifier.${k}`], undefined, [0, 10, 100]]),
  ['window.pan', ['window.pan'], undefined, [0, 40, 100], { type: 1 }],
  ['window.tilt', ['window.tilt'], undefined, [0, 40, 100], { type: 1 }],
  ['window.size', ['window.size'], undefined, [10, 60, 90], { type: 1 }],
  ['window.aspect', ['window.aspect'], undefined, [0, 60, 100], { type: 1 }],
  ['window.rotate', ['window.rotate'], undefined, [-90, 30, 180], { type: 1 }],
  ['window.opacity', ['window.opacity'], undefined, [0, 50], { type: 1 }],
  ['window.soft1', ['window.softRef'], undefined, [5, 100], { type: 1 }],
  ...[1, 2, 3, 4].map((n) => [`window.soft${n}`, [`window.soft${n}`], undefined, [5, 100], { type: 2 }]),
  ['window.pan', ['gradientWindow.handle1Pos'], undefined, [0, 40, 100], { type: 5 }],
  ['window.tilt', ['gradientWindow.handle2Pos'], undefined, [0, 40, 100], { type: 5 }],
  ['window.rotate', ['gradientWindow.rotation'], undefined, [-90, 30], { type: 5 }],
  ['window.soft1', ['gradientWindow.softness'], undefined, [5, 100], { type: 5 }],
  ['window.opacity', ['gradientWindow.opacity'], undefined, [0, 50], { type: 5 }],
  ...['Black', 'Dark', 'Shadow', 'Light', 'Highlight', 'Specular', 'Global'].flatMap((z) => [
    [`hdr${z}.exposure`, [`hdrZone.${z.toLowerCase()}.exposure`], 0, [-6, 0.5, 6]],
    [`hdr${z}.saturation`, [`hdrZone.${z.toLowerCase()}.saturation`], 1, [0, 1.3, 4]],
    [`hdr${z}.colorBalanceX`, [`hdrZone.${z.toLowerCase()}.colorBalanceX`], 0, [-1, 0.2]],
    [`hdr${z}.colorBalanceY`, [`hdrZone.${z.toLowerCase()}.colorBalanceY`], 0, [-1, 0.2]],
  ]),
];

const gradeWith = ([key, , , , beside], value) => {
  const [group, channel] = key.split('.');
  return { [group]: channel ? { ...beside, [channel]: value } : value };
};
// float32 storage, plus the offset of the affine conversions
const close = (a, b) => Math.abs(a - b) <= 1e-4 + Math.abs(b) * 1e-5;

test('every supported parameter survives panel -> file -> panel', async () => {
  const failures = [];
  for (const row of SUPPORTED) {
    const [key, names, dflt, values] = row;
    for (const value of dflt === undefined ? values : [dflt, ...values]) {
      const { params } = await decoded(gradeWith(row, value));
      for (const name of names) {
        const hit = params.find((p) => p.name === name);
        // A parameter at its default may be left out of the file; it then reads as its neutral.
        const stored = hit ? hit.value : value === dflt ? units.neutralStored(name) : undefined;
        const panel = units.toPanel(name, stored);
        if (!(typeof panel === 'number' && close(panel, value))) failures.push(`${key}=${value}: ${name} stored ${stored} reads ${panel}`);
        const back = units.toStored(name, value);
        if (hit && !close(hit.value, back)) failures.push(`${key}=${value}: wrote ${hit.value}, the units table says ${back}`);
      }
    }
  }
  assert.deepEqual(failures, []);
});

test('every parameter the encoder writes has a name and a unit', async () => {
  // Flags and structures carry no unit.
  const noUnit = /^(qualifier\.mode(Flag)?|window\.type|gradientWindow\.type)$/;
  const missing = new Set();
  for (const row of SUPPORTED) {
    for (const p of (await decoded(gradeWith(row, row[3].find((v) => v !== 0)))).params) {
      if (!noUnit.test(p.name) && !units.unitFor(p.name)) missing.add(p.name);
    }
  }
  assert.deepEqual([...missing], []);
});

test('a parsed grade can be generated again from its stored values without changing it', async () => {
  // The neutral a node reports for a parameter that is not in the file has the same unit as one that is.
  const { node } = await decoded({ gain: { r: 1.2 } });
  const again = await decoded({ space: 'drx', ...node.params });
  assert.equal(again.params.find((p) => p.name === 'saturation.primary'), undefined);
  assert.equal(node.params.saturation, 1);
  const sat = await decoded({ saturation: 60 });
  assert.ok(close(sat.node.params.saturation, 1.2));
});

test('the group-grade reader reports the same panel values', async () => {
  const { params } = await decoded({ saturation: 60, contrast: 1.2, offset: { r: 3 }, lift: { g: 0.05 }, gamma: { b: 0.05 } });
  const ui = Object.fromEntries(params.map((p) => [p.name, scaleParam(p.name, p.value)]));
  for (const [name, want] of [['saturation.primary', 60], ['contrast.master', 1.2], ['offset.r', 3], ['lift.g', 0.05], ['gamma.b', 0.05]]) {
    assert.ok(close(ui[name], want), `${name}: ${ui[name]}`);
  }
});

const shape = (params) => params.map((p) => [p.id, typeof p.value === 'number' ? p.value : JSON.stringify(p.value)]);

test('null is "not set": it writes exactly what leaving the key out writes', async () => {
  const failures = [];
  for (const row of SUPPORTED) {
    const [key] = row;
    const [group, channel] = key.split('.');
    const absent = channel ? { [group]: { ...row[4] } } : {};
    const a = shape((await decoded(absent)).params);
    const b = shape((await decoded(gradeWith(row, null))).params);
    if (JSON.stringify(a) !== JSON.stringify(b)) failures.push(`${key}: ${JSON.stringify(b)}`);
  }
  assert.deepEqual(failures, []);
});

test('missing wheel array elements are "not set", not black', async () => {
  for (const gain of [[1.1], [1.1, null, null, null], [1.1, undefined, 1]]) {
    const { node } = await decoded({ gain });
    assert.deepEqual([node.params.gain.g, node.params.gain.b, node.params.gain.master], [1, 1, 1]);
    assert.ok(close(node.params.gain.r, 1.1));
  }
  const flat = await decoded({ gainR: 1.1, gainG: null });
  assert.equal(flat.node.params.gain.g, 1);
  // Control: an explicit zero is still written.
  assert.equal((await decoded({ gain: [1, 0, 1, 1] })).node.params.gain.g, 0);
});

test('a value that is not a finite number is refused, not written', async () => {
  const accepted = [];
  for (const row of SUPPORTED) {
    for (const bad of [NaN, Infinity, 'abc']) {
      await generate(gradeWith(row, bad)).then(() => accepted.push(`${row[0]}=${bad}`), () => {});
    }
  }
  assert.deepEqual(accepted, []);
});

test('null in an appended node is "not set" too', async () => {
  const base = (await generate({ gain: { r: 1.1 } })).content;
  const out = await drxTool.handler({ action: 'merge', args: { baseContent: base, newNodes: [{ params: { saturation: null, contrast: null, lift: { r: 0.05, g: null } } }] } });
  const { nodes } = await parse(out.content);
  assert.deepEqual(nodes[1].correctors.flatMap((c) => c.parameters).map((p) => p.name).filter((n) => n !== 'qualifier.mode'), ['lift.r']);
});

test('a grade key the encoder does not know is named in the warnings', async () => {
  const out = await generate({ satturation: 60, offset: { r: 1, master: 2 }, gain: { r: 1.1, red: 2 } });
  for (const key of ['satturation', 'offset.master', 'gain.red']) assert.ok(out.warnings.some((w) => w.includes(key)), `${key}: ${JSON.stringify(out.warnings)}`);
  // Control: every supported key passes without a word.
  assert.equal((await generate({ offset: [1, 0, 0], gain: [1.1, 1, 1], lift: [0, 0, 0, 0] })).warnings, undefined);
  assert.equal((await generate({ offset: { r: 1, master: 0 }, offsetG: 1 })).warnings.length, 1);
  for (const row of SUPPORTED) {
    const { warnings } = await generate(gradeWith(row, row[3][0]));
    assert.ok(!(warnings || []).some((w) => /not a grade parameter/.test(w)), `${row[0]}: ${warnings}`);
  }
});

test('the parse action breaks down the grade it was given', async () => {
  const { content } = await generate({ gain: { r: 1.2 }, saturation: 60 });
  const { toolBreakdown } = await parse(content);
  assert.deepEqual(toolBreakdown.activeTools, ['Gain', 'Saturation']);
  assert.ok(close(toolBreakdown.saturation, 1.2));
  const neutral = await parse((await generate({})).content);
  assert.deepEqual(neutral.toolBreakdown.activeTools, []);
});

test('two parses of one file do not share objects', async () => {
  const { content } = await generate({ gain: { r: 1.2 } });
  const first = await parse(content);
  first.nodes[0].params.gain.r = 9;
  assert.ok(close((await parse(content)).nodes[0].params.gain.r, 1.2));
});

test('the custom-curve channel names agree with the channel that was written', async () => {
  const { node } = await decoded({ customCurves: { r: [{ x: 0.5, y: 0.7 }] } });
  assert.ok(node.params.curvePoints['customCurves.rSpline'].some((p) => Math.abs(p.y - 0.7 * 1023) < 1));
  assert.ok(!node.params.curvePoints['customCurves.ySpline'].some((p) => Math.abs(p.y - 0.7 * 1023) < 1));
  assert.ok(Math.abs(node.customCurves.r[0].y - 0.7) < 1e-3);
});

test('saturation and offset factors live in the units table only', () => {
  // The encoder side (drx-generator.js, tools/drx.mjs) writes panel -> file; every reader goes
  // through parameter-units.js. A reader that scales a parsed grade by itself is how one value
  // came to be divided twice.
  const root = path.join(HERE, '..');
  const writers = new Set(['vendor/drx-codec/drx-generator.js', 'server/tools/drx.mjs']);
  const offenders = [];
  for (const dir of ['server', 'server/tools', 'vendor/drx-codec', 'vendor/drx-parameters']) {
    for (const f of fs.readdirSync(path.join(root, dir))) {
      const rel = `${dir}/${f}`;
      if (!/\.(mjs|js)$/.test(f) || writers.has(rel) || f === 'parameter-units.js') continue;
      const lines = fs.readFileSync(path.join(root, rel), 'utf8').split('\n');
      lines.forEach((line, i) => {
        if (/(saturation|\bsat)\w*\s*[*/]\s*(50|100)\b/i.test(line) || /\bv\s*[*/]\s*(2500|50|25)\b/.test(line)) offenders.push(`${rel}:${i + 1}: ${line.trim()}`);
      });
    }
  }
  assert.deepEqual(offenders, []);
});
