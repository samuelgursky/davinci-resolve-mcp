/**
 * ASC CDL <-> .drx: each number converted once, in the units measured in Resolve.
 *   slope = gain · power = 1/(1 + stored gamma) · saturation = stored saturation
 *   offset = stored offset x 0.2 (normalized output shift; see wire-semantics.test.mjs)
 * Offline, no Resolve.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { drxTool } from '../server/tools/drx.mjs';
import { drxCdl } from '../server/libs.mjs';
import { cdlExport, cdlDiff } from '../server/provenance-audit.mjs';

const call = (action, args) => drxTool.handler({ action, args });
const gen = async (gradeParams) => (await call('generate', { gradeParams })).content;
const exportOf = async (gradeParams, extra = {}) => call('export_cdl', { content: await gen(gradeParams), ...extra });
const near = (a, b, tol = 1e-5) => assert.ok(Math.abs(a - b) <= tol, `${a} !~ ${b}`);
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'cdlu-'));

const cdlXml = ({ slope = '1 1 1', offset = '0 0 0', power = '1 1 1', sat = '1' }, id = 'x') =>
  `<ColorCorrectionCollection xmlns="urn:ASC:CDL:v1.2"><ColorCorrection id="${id}"><SOPNode><Slope>${slope}</Slope><Offset>${offset}</Offset><Power>${power}</Power></SOPNode><SatNode><Saturation>${sat}</Saturation></SatNode></ColorCorrection></ColorCorrectionCollection>`;
async function importOne(values) {
  const r = await call('cdl_io', { content: cdlXml(values), outDir: tmp() });
  const content = fs.readFileSync(r.grades[0].drxPath, 'utf8');
  const { nodes } = await call('parse', { content });
  return { r, content, stored: Object.fromEntries(nodes[0].correctors.flatMap((c) => c.parameters).map((p) => [p.name, p.value])) };
}

test('panel saturation exports as the CDL multiplier', async () => {
  for (const [panel, want] of [[60, 1.2], [50, 1], [25, 0.5], [0, 0], [100, 2]]) near((await exportOf({ saturation: panel })).cdl.saturation, want);
});

test('offset exports as the normalized shift Resolve renders', async () => {
  // panel delta +2.5 = stored 0.1 = 0.02 of full scale
  const { cdl } = await exportOf({ offset: { r: 2.5, b: -2.5 } });
  near(cdl.offset.r, 0.02);
  near(cdl.offset.g, 0);
  near(cdl.offset.b, -0.02);
});

test('gamma exports as power over its whole range', async () => {
  const { cdl } = await exportOf({ gamma: { r: 0.25, g: -0.05 } }); // stored 1.0, -0.2
  near(cdl.power.r, 0.5);
  near(cdl.power.g, 1.25);
  near(cdl.power.b, 1);
});

test('CDL -> .drx -> CDL keeps every number', async () => {
  const { content } = await importOne({ slope: '1.2 1 0.9', offset: '0.02 0 -0.15', power: '0.9 1 1.1', sat: '1.2' });
  const { cdl } = await call('export_cdl', { content });
  const want = { slope: { r: 1.2, g: 1, b: 0.9 }, offset: { r: 0.02, g: 0, b: -0.15 }, power: { r: 0.9, g: 1, b: 1.1 }, saturation: 1.2 };
  assert.deepEqual(cdlDiff(cdl, want, { tol: 1e-5 }).deltas, []);
});

test('an imported CDL is stored the way Resolve stores SetCDL', async () => {
  const { stored } = await importOne({ slope: '1.2 1 0.9', offset: '0.02 0 -0.02', sat: '1.2' });
  near(stored['gain.r'], 1.2);
  near(stored['offset.r'], 0.1); // x5: SetCDL offset 0.02 must move the picture by 0.02
  near(stored['saturation.primary'], 1.2);
  assert.equal(stored['lumMixSlider.master'], 0); // per channel, as in r21-setcdl-slope-body.hex
});

test('control: an identity CDL stays an empty grade', async () => {
  const { r, stored } = await importOne({});
  assert.equal(r.grades[0].identity, true);
  assert.deepEqual(Object.keys(stored).filter((n) => n !== 'qualifier.mode'), []);
});

test('an imported CDL that does not fit is flagged, with the value that was written', async () => {
  for (const [values, param] of [[{ slope: '6 1 1' }, 'slope.r'], [{ offset: '0 0.5 0' }, 'offset.g'], [{ power: '1 1 0.3' }, 'power.b'], [{ sat: '5' }, 'saturation']]) {
    const { r } = await importOne(values);
    assert.ok(r.warnings.some((w) => w.includes(param)), `${param}: ${JSON.stringify(r.warnings)}`);
  }
  await assert.rejects(() => importOne({ power: '0 1 1' }), /power/);
  // Control: a CDL that fits carries only the standing note.
  assert.equal((await importOne({ slope: '1.1 1 1' })).r.warnings.length, 1);
});

test('a CDL number that is not a number is refused, not read as neutral', async () => {
  await assert.rejects(() => importOne({ slope: 'abc 1 1' }), /Slope/);
  await assert.rejects(() => importOne({ sat: 'x' }), /Saturation/);
});

test('a missing CDL value means neutral, null included', () => {
  for (const v of [null, undefined]) {
    const back = drxCdl().drxToCDL({ gain: { r: v }, gamma: { g: v }, offset: { b: v }, lift: v, saturation: v });
    assert.deepEqual(back, { slope: { r: 1, g: 1, b: 1 }, offset: { r: 0, g: 0, b: 0 }, power: { r: 1, g: 1, b: 1 }, saturation: 1 });
  }
});

test('cdl and ccc return the file text as well as the numbers', async () => {
  for (const [format, root] of [['cdl', 'ColorDecisionList'], ['ccc', 'ColorCorrectionCollection']]) {
    const out = await exportOf({ saturation: 60 }, { format });
    near(out.cdl.saturation, 1.2);
    assert.match(out.xml, new RegExp(`<${root}[\\s\\S]*<Saturation>1\\.200000</Saturation>`));
  }
});

test('export_cdl params obey the same units as generate', async () => {
  const ui = await call('export_cdl', { params: { saturation: 60, offset: { r: 2.5 } } });
  near(ui.cdl.saturation, 1.2);
  near(ui.cdl.offset.r, 0.02);
  near((await call('export_cdl', { params: { space: 'drx', saturation: 1.2 } })).cdl.saturation, 1.2);
});

test('what a CDL cannot carry is named', async () => {
  const names = async (gp) => (await exportOf(gp)).warnings.join('\n');
  assert.match(await names({ contrast: 1.2 }), /contrast/);
  assert.match(await names({ lift: { r: 0.05 } }), /lift/i);
  assert.match(await names({ gain: { r: 1.2 } }), /Lum Mix/);
  const two = await call('merge', { baseContent: await gen({ saturation: 60 }), newNodes: [{ params: { saturation: 70 } }] });
  const out = await call('export_cdl', { content: two.content });
  near(out.cdl.saturation, 1.2);
  assert.match(out.warnings.join('\n'), /2 nodes/);
  // Control: a grade that is a CDL needs no warning.
  assert.deepEqual((await exportOf({ gain: { r: 1.2 }, lumMixSlider: 0, saturation: 60 })).warnings, []);
});

test('cdl_export is verified on all ten numbers of the exported node', async () => {
  const good = await cdlExport({ content: await gen({ saturation: 60, gain: { r: 1.2 }, lumMixSlider: 0 }) });
  assert.equal(good.verified, true);
  near(good.cdl.saturation, 1.2);
  // A second node is outside the CDL: its gain must not decide the check.
  const two = await call('merge', { baseContent: await gen({ saturation: 60 }), newNodes: [{ params: { gain: { r: 1.5 } } }] });
  assert.equal((await cdlExport({ content: two.content })).verified, true);
});

test("Resolve's own SetCDL body exports as the CDL that was set", async () => {
  const here = path.dirname(fileURLToPath(import.meta.url));
  const hex = fs.readFileSync(path.join(here, 'fixtures', 'r21-setcdl-slope-body.hex'), 'utf8').trim();
  const { cdl } = await call('export_cdl', { content: `<X><Body>${hex}</Body></X>` });
  near(cdl.slope.r, 1.6);
  near(cdl.saturation, 1);
});
