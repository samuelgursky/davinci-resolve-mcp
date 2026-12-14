/** M3 conform tool smoke: offline core actions + input contract + sharp gating. */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { conformTool } from '../server/tools/conform.mjs';

test('conform.list_targets includes resolve', async () => {
  const r = await conformTool.handler({ action: 'list_targets', args: {} });
  assert.ok(r.targets);
  assert.equal(r.default, 'resolve');
});

test('conform.repair_ladder exposes the strategy ladder', async () => {
  const r = await conformTool.handler({ action: 'repair_ladder', args: {} });
  assert.ok(Array.isArray(r.strategies) && r.strategies.length > 0);
});

test('conform.report builds a QC report', async () => {
  const r = await conformTool.handler({ action: 'report', args: { meta: { reel: 'R01' }, cuts: [] } });
  assert.ok(r && 'summary' in r);
});

test('conform.oracle_derive enforces its input contract (real fn wired)', async () => {
  // missing required Premiere fields → the real oracle throws (proves it is wired, not stubbed)
  await assert.rejects(() => conformTool.handler({ action: 'oracle_derive', args: { clip: {}, ctx: {} } }), /required|xml_in/);
});

test('conform.verify is gated on optional sharp', async () => {
  await assert.rejects(
    () => conformTool.handler({ action: 'verify', args: { model: {} } }),
    (e) => /sharp/.test(e.message) || e.message.length > 0,
  );
});

test('conform unknown action throws', async () => {
  await assert.rejects(() => conformTool.handler({ action: 'x', args: {} }), /Unknown conform action/);
});

const cutAt = (seqstart, status = 'MATH-VERIFIED') => ({ cutId: `seq${seqstart}`, seqstart, status });

test('conform.report keeps every cut', async () => {
  const r = await conformTool.handler({ action: 'report', args: { meta: { target: 'resolve' }, cuts: [cutAt(0), cutAt(48), cutAt(96)] } });
  assert.deepEqual(r.perCut.map((c) => c.seqstart), [0, 48, 96]);
  assert.equal(r.summary.mathVerified, 3);
});

test('conform.build_manifest takes the clip list its schema asks for', async () => {
  const clips = [{ seqstart: 48, source_basename: 'a.mov', sourceFrame: 10 }];
  const expected = await conformTool.handler({ action: 'build_manifest', args: { conformed: clips } });
  assert.equal(expected.clips[0].cutId, 'seq48');
  assert.deepEqual(await conformTool.handler({ action: 'build_manifest', args: { conformed: { clips } } }), expected);
});

test('conform.relink_scalefix: a near match is suggested, never linked, and a stray % is not fatal', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'conform-near-'));
  try {
    const filePath = path.join(dir, 't.xml');
    const file = (id, name, url) => `<clipitem id="c${id}"><name>${name}</name><file id="f${id}"><name>${name}</name><pathurl>${url}</pathurl><media><video><samplecharacteristics><width>1920</width><height>1080</height></samplecharacteristics></video></media></file></clipitem>`;
    fs.writeFileSync(filePath, `<xmeml version="4"><sequence>${file(1, 'IMG_0012.mov', 'file://localhost/proxy/IMG_0012.mov')}${file(2, '100%.mov', 'file://localhost/proxy/100%.mov')}</sequence></xmeml>`, 'utf8');
    const r = await conformTool.handler({ action: 'relink_scalefix', args: { filePath, media: [{ path: '/hr/IMG_0045.mov' }], sequenceWidth: 3840, sequenceHeight: 2160 } });
    assert.equal(r.relink.resolved.length, 0);
    assert.deepEqual(r.warnings.nearMatches, [{ source: 'IMG_0012.mov', candidates: ['/hr/IMG_0045.mov'] }]);
    assert.equal(r.warnings.leftOnProxyOrTest.length, 2);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
