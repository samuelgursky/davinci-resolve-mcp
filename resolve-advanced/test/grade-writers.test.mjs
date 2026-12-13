/**
 * What a grade writer is asked for reaches the .drx, or the caller is told. Offline, no Resolve.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { drxTool } from '../server/tools/drx.mjs';
import { galleryLineage } from '../server/provenance-audit.mjs';

const require = createRequire(import.meta.url);
const codec = { ...require('../vendor/drx-codec'), ...require('../vendor/drx-codec/drx-generator.js') };
const call = (action, args) => drxTool.handler({ action, args });
const paramsOf = async (content, node = 0) =>
  Object.fromEntries((await call('parse', { content })).nodes[node].correctors.flatMap((c) => c.parameters).map((p) => [p.name, p.value]));
const textOf = (out) => out.content ?? out.buffer.toString('utf8');
const fromRequest = async (request) => paramsOf(textOf(await call('generate_from_request', { request })));
const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-5, `${a} !~ ${b}`);

test('generate_from_request writes outputPath and returns text otherwise', async () => {
  const outputPath = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'req-')), 'a.drx');
  const request = { request: '', adjustments: { saturation: 0.2 } };
  const out = await call('generate_from_request', { request, outputPath });
  assert.equal(out.outputPath, outputPath);
  near((await paramsOf(fs.readFileSync(outputPath, 'utf8')))['saturation.primary'], 1.2);
  assert.equal(typeof (await call('generate_from_request', { request })).content, 'string');
});

test('HDR zones and soft clips of a request reach the grade', async () => {
  const zones = ['Black', 'Dark', 'Shadow', 'Light', 'Highlight', 'Specular', 'Global'];
  const p = await fromRequest({ adjustments: { ...Object.fromEntries(zones.map((z) => [`hdr${z}`, { exposure: 0.5 }])), highlightCompression: 0.5 } });
  for (const z of zones) near(p[`hdrZone.${z.toLowerCase()}.exposure`] ?? NaN, 0.5);
  near(p['softClipHigh.r'], 0.85);
});

test('smart saturation uses Color Boost once, in both directions', async () => {
  near((await fromRequest({ request: 'skin_safe', adjustments: { saturation: 0.4 } }))['colorBoost.master'] ?? NaN, 20);
  near((await fromRequest({ request: 'skin_safe', adjustments: { saturation: -0.4 } }))['colorBoost.master'] ?? NaN, -20);
});

test('every tool an intent names exists', () => {
  const r = codec.toolResolver ?? require('../vendor/drx-codec/tool-resolver.js');
  const tools = { contrast: r.CONTRAST_TOOLS, exposure: r.EXPOSURE_TOOLS, temperature: r.TEMPERATURE_TOOLS, saturation: r.SATURATION_TOOLS };
  const missing = [];
  for (const [kind, intents] of Object.entries(r.INTENT_TO_TOOL)) {
    for (const [intent, tool] of Object.entries(intents)) if (!tools[kind][tool]) missing.push(`${kind}.${intent} -> ${tool}`);
  }
  assert.deepEqual(missing, []);
});

test("one request's preferences do not change the next request", async () => {
  const plain = { adjustments: { saturation: 0.4 } };
  const before = await fromRequest(plain);
  const boosted = await fromRequest({ ...plain, userPreferences: { defaultTools: { saturation: 'colorBoost' } } });
  assert.ok('colorBoost.master' in boosted);
  assert.deepEqual(Object.keys(await fromRequest(plain)), Object.keys(before));
});

test('a pre-wrapped hue cage is refused with canonicalization off too', async () => {
  const wrapped = { hueVsHue: [{ x: -0.2, y: 0.5 }, { x: 0.5, y: 0.7 }, { x: 1.2, y: 0.5 }] };
  await assert.rejects(() => call('generate', { gradeParams: { hslCurves: wrapped, hslCanonicalize: false } }), /pre-wrapped/);
  // Controls: the explicit opt-in still passes it through, and plain points need none.
  await call('generate', { gradeParams: { hslCurves: wrapped, hslCanonicalize: false, allowWrappedHueCage: true } });
  await call('generate', { gradeParams: { hslCurves: { hueVsHue: [{ x: 0.5, y: 0.7 }] }, hslCanonicalize: false } });
});

test('metadata is text in the .drx, not markup', async () => {
  const label = 'A & B </Label><Body>00</Body>';
  const metadata = { label, sourceTimeline: '<x>' };
  const one = (await call('generate', { gradeParams: { saturation: 60 }, metadata })).content;
  const many = await codec.generateMultiNodeDRX([{ label: 'n', params: { saturation: 60 } }], [], metadata);
  for (const [xml, bodies] of [[one, 1], [many, 2]]) { // the multi-node form also carries a track version
    assert.equal((xml.match(/<Body>/g) || []).length, bodies);
    assert.ok(xml.includes('<Label>A &amp; B &lt;/Label&gt;'), xml.match(/<Label>.*/)[0]);
    near((await paramsOf(xml))['saturation.primary'], 1.2);
  }
  await assert.rejects(() => call('generate', { gradeParams: {}, metadata: { width: '1920</Width><Z/>' } }), /whole number/);
  const named = (await call('generate', { gradeParams: {}, metadata: { label: 'Tom & Ann' } })).content;
  assert.equal((await call('parse', { content: named })).nodes[0].label, 'Tom & Ann');
});

test('merge never edits the timeline grade when the clip grade has no body', async () => {
  const xml = (await call('generate', { gradeParams: { saturation: 60 }, target: 'timeline' })).content;
  const noClip = xml.replace(/<Body>[^<]*<\/Body>/, '<Body/>');
  await assert.rejects(() => call('merge', { baseContent: noClip, newNodes: [{ params: { saturation: 70 } }] }), /clip grade/);
});

test('a neutral helper node is neutral', async () => {
  const xml = await codec.generateMultiNodeDRX([{ label: 'n', params: codec.createNeutralNodeParams() }], [], {});
  assert.equal((await paramsOf(xml))['saturation.primary'], undefined);
});

test('a stills album may have any name', () => {
  const r = galleryLineage([{ id: 1, album: 'constructor' }, { id: 2, album: '__proto__' }]);
  assert.deepEqual(r.albums.constructor, [1]);
  assert.deepEqual(Object.keys(r.albums), ['constructor', '__proto__']);
});

test('the qualifier mode is read from the file', async () => {
  for (const [gp, mode] of [[{ qualifier: { hueCenter: 10 } }, 0], [{ rgbQualifier: { rLow: 1 } }, 2], [{ lumaQualifier: { lumLow: 1 } }, 4]]) {
    const { nodes } = await call('parse', { content: (await call('generate', { gradeParams: gp })).content });
    assert.equal(nodes[0].qualifier.mode, mode);
  }
});

const windowOf = async (window, extra = {}) => {
  const { content } = await call('generate', { gradeParams: { window }, ...extra });
  return (await call('parse', { content })).nodes[0].powerWindow;
};

test('a linear window reads back with its Soft 1 in both window forms', async () => {
  for (const resolveVersion of [19, 21]) {
    for (const soft of [{ soft1: 5 }, { soft1: 5, soft2: 3 }]) {
      const w = await windowOf({ type: 2, size: 60, ...soft }, { resolveVersion });
      assert.deepEqual([w.type, w.soft1, w.soft2], [2, 5, soft.soft2], `Resolve ${resolveVersion}`);
    }
    // Control: a circle keeps its type and softness.
    const c = await windowOf({ type: 1, size: 60, soft1: 5 }, { resolveVersion });
    assert.deepEqual([c.type, c.soft1], [1, 5], `Resolve ${resolveVersion}`);
  }
});

test('a default gradient is a window, and sat-vs-sat is not', async () => {
  assert.deepEqual(await windowOf({ type: 5 }), { type: 5 });
  const { extractPowerWindow } = require('../vendor/drx-codec/extract-power-window.js');
  const { GRADIENT_WINDOW } = require('../vendor/drx-parameters');
  assert.equal(extractPowerWindow([{ id: GRADIENT_WINDOW.ROTATION, value: 0.5, name: 'satVsSat.param2' }]), null);
});

test('a generated OFX node is keyed to its own clip version', async () => {
  for (const target of ['clip', 'timeline']) {
    const xml = (await call('generate', { gradeParams: { ofx: { pluginId: 'com.blackmagicdesign.resolvefx.filmgrain', params: { a: 1 } } }, target })).content;
    const at = xml.indexOf(target === 'clip' ? '<pClipFullVer>' : '<pTrackVer>');
    const [, versionId] = /<ListMgt::LmVersion DbId="([^"]+)"/.exec(xml.slice(at));
    const [, hex] = /<Body>([^<]+)<\/Body>/.exec(xml.slice(at));
    const { decompressBody } = await import('../server/grade-body-patch.mjs');
    assert.ok(decompressBody(hex).includes(`_${versionId}_1`), target);
  }
});
