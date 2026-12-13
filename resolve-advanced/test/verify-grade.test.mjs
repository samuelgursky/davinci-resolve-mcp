/**
 * verify_grade (Phase-2a) — deterministic, no Resolve. Generates intended DRX grades and
 * synthesizes "applied" grades (identical / drifted / missing) to assert the verdict taxonomy.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { drxTool } from '../server/tools/drx.mjs';
import { verifyGrade } from '../server/verify-grade.mjs';
import { applyLut } from '../server/lut-apply.mjs';

async function gen(gradeParams) {
  // These fixtures assert raw DRX-internal deltas (e.g. offset.r 0.05), so pin to space:'drx'
  // (the tool default is 'ui', which would rescale wheels/offset).
  const g = await drxTool.handler({ action: 'generate', args: { gradeParams: { space: 'drx', ...gradeParams } } });
  const content = typeof g === 'string' ? g : g.content;
  return content;
}

test('identical grades → landed', async () => {
  const c = await gen({ gain: [1.1, 1.0, 0.95, 1.0] });
  const r = await verifyGrade({ intended: { content: c }, applied: { content: c } });
  assert.equal(r.verdict, 'landed');
  assert.equal(r.counts.drifted, 0);
});

test('a changed param → drifted with the delta listed', async () => {
  const intended = await gen({ gain: [1.1, 1.0, 0.95, 1.0] });
  const applied = await gen({ gain: [1.2, 1.0, 0.95, 1.0] }); // gain.r drifted 0.1
  const r = await verifyGrade({ intended: { content: intended }, applied: { content: applied } });
  assert.equal(r.verdict, 'drifted');
  const n0 = r.nodes.find((n) => n.index === 0);
  const d = n0.deltas.find((x) => x.param === 'gain.r');
  assert.ok(d && Math.abs(d.delta - 0.1) < 1e-3, JSON.stringify(n0.deltas));
});

test('an empty applied grade → missing', async () => {
  const intended = await gen({ gain: [1.1, 1.0, 0.95, 1.0] });
  const empty = await gen({}); // no correctors of substance
  // Force the missing path: applied with zero nodes.
  const r = await verifyGrade({ intended: { content: intended }, applied: { nodes: [] } });
  assert.equal(r.verdict, 'missing');
  assert.ok(r.warnings.some((w) => /missing/.test(w)));
  void empty;
});

test('within tolerance rounding → still landed', async () => {
  const intended = await gen({ gain: [1.1, 1.0, 0.95, 1.0] });
  const applied = await gen({ gain: [1.1000004, 1.0, 0.95, 1.0] });
  const r = await verifyGrade({ intended: { content: intended }, applied: { content: applied } }, { tol: 1e-3 });
  assert.equal(r.verdict, 'landed');
});

test('offset drift is detected against the additive default', async () => {
  const intended = await gen({ gain: [1.0, 1.0, 1.0, 1.0], offset: [0.05, 0, 0, 0] });
  const applied = await gen({ gain: [1.0, 1.0, 1.0, 1.0] }); // offset.r absent → defaults to 0
  const r = await verifyGrade({ intended: { content: intended }, applied: { content: applied } });
  assert.equal(r.verdict, 'drifted');
  const d = r.nodes[0].deltas.find((x) => x.param === 'offset.r');
  assert.ok(d && Math.abs(d.delta - 0.05) < 1e-3, JSON.stringify(r.nodes[0].deltas));
});

// ── what the check is allowed to conclude ────────────────────────────────────
const verifyParams = async (a, b, opts) => verifyGrade({ intended: { content: await gen(a) }, applied: { content: await gen(b) } }, opts);

test('nothing compared → unverifiable, never landed', async () => {
  const empty = await gen({});
  const r = await verifyGrade({ intended: { content: empty }, applied: { content: empty } });
  assert.equal(r.verdict, 'unverifiable');
  assert.equal(r.counts.landed, 0);
  assert.ok(r.warnings.some((w) => /cannot tell/.test(w)), String(r.warnings));
});

test('a node whose only content cannot be read is not landed', async () => {
  const opaque = { nodes: [{ enabled: true, correctors: [{ type: 1, enabled: true, parameters: [{ id: 1, name: 'trackingBlob.x', value: Buffer.from('a') }] }] }] };
  const other = { nodes: [{ enabled: true, correctors: [{ type: 1, enabled: true, parameters: [{ id: 1, name: 'trackingBlob.x', value: Buffer.from('b') }] }] }] };
  assert.equal((await verifyGrade({ intended: opaque, applied: other })).verdict, 'unverifiable');
  // Control: the same bytes on both sides are a comparison.
  assert.equal((await verifyGrade({ intended: opaque, applied: opaque })).verdict, 'landed');
});

test('a landed node beside one that cannot be judged does not make the grade landed', async () => {
  const c = await gen({ gain: { r: 1.1 } });
  const parsed = await drxTool.handler({ action: 'parse', args: { content: c } });
  const g = { nodes: [parsed.nodes[0], { ...parsed.nodes[0], keyframed: true }] };
  const r = await verifyGrade({ intended: g, applied: g });
  assert.equal(r.counts.landed, 1);
  assert.equal(r.verdict, 'unverifiable');
});

test('a parameter missing on one side is compared with its real neutral', async () => {
  // intended value, and whether an applied grade without it has drifted
  const cases = [
    [{ gamma: { r: 1 } }, 'gamma.r'], // gamma 1 is a strong move, not the neutral
    [{ saturation: 0 }, 'saturation.primary'], // black and white, not the neutral
    [{ lumMixSlider: 0 }, 'lumMixSlider.master'],
    [{ softClipHigh: 0 }, 'softClipHigh.r'],
    [{ contrastHighRange: 0 }, 'highRange.master'],
    [{ rgbMixer: { rr: 0 } }, 'rgbMixer.rr'],
  ];
  for (const [gp, param] of cases) {
    const r = await verifyParams(gp, {});
    assert.equal(r.verdict, 'drifted', param);
    assert.ok(r.nodes[0].deltas.some((d) => d.param === param), `${param}: ${JSON.stringify(r.nodes[0].deltas)}`);
  }
  // Control: a neutral written out on one side only is the same grade.
  const r = await verifyParams({ gain: { r: 1.1 }, rgbMixer: {} }, { gain: { r: 1.1 } });
  assert.equal(r.verdict, 'landed');
});

test('a missing window or qualifier is drift, not a difference from zero', async () => {
  const r = await verifyParams({ gain: { r: 1.1 }, window: { type: 1, pan: 50, size: 60 } }, { gain: { r: 1.1 } });
  assert.equal(r.verdict, 'drifted');
});

test('a disabled node has not landed', async () => {
  const c = await gen({ gain: { r: 1.1 } });
  const parsed = await drxTool.handler({ action: 'parse', args: { content: c } });
  const off = { nodes: [{ ...parsed.nodes[0], enabled: false }] };
  const r = await verifyGrade({ intended: { content: c }, applied: off });
  assert.equal(r.verdict, 'drifted');
  assert.ok(r.nodes[0].deltas.some((d) => d.param === 'node.enabled'));
  assert.equal((await verifyGrade({ intended: off, applied: off })).verdict, 'landed');
});

test('a different LUT has not landed', async () => {
  const base = await gen({ gain: { r: 1.1 } });
  const withLut = async (lutPath) => (await applyLut({ content: base }, { lutPath })).content;
  const a = await withLut('A.cube');
  assert.equal((await verifyGrade({ intended: { content: a }, applied: { content: a } })).verdict, 'landed');
  assert.equal((await verifyGrade({ intended: { content: a }, applied: { content: await withLut('B.cube') } })).verdict, 'drifted');
  assert.equal((await verifyGrade({ intended: { content: a }, applied: { content: base } })).verdict, 'drifted');
});

test('a value that is not a number never matches, and the tolerance must be a number', async () => {
  const node = (v) => ({ nodes: [{ enabled: true, correctors: [{ type: 1, enabled: true, parameters: [{ id: 1, name: 'gain.r', value: v }] }] }] });
  assert.notEqual((await verifyGrade({ intended: node(NaN), applied: node(NaN) })).verdict, 'landed');
  for (const tol of [NaN, -1, Infinity]) await assert.rejects(() => verifyGrade({ intended: node(1.1), applied: node(1.1) }, { tol }), /tol/);
});
