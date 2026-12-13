/**
 * Writes that would change more than the caller named are refused, not performed.
 *
 *  - drx lut_apply keeps the corrections a node already carries, and refuses where it cannot
 *
 * The refusal has a control: the LUT-only case still works.
 * drp relink_media / repoint_media now change only the named clips: see relink-only-named.test.mjs.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { drxTool } from '../server/tools/drx.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DRX_FIX = path.join(HERE, '..', 'vendor', 'drx-codec', '__tests__', 'fixtures');

test('lut_apply on a node that already has corrections keeps them', async () => {
  const drxPath = path.join(HERE, 'fixtures', 'log-wheels-grid.drx');
  const named = async (args) => {
    const { nodes } = await drxTool.handler({ action: 'parse', args });
    return nodes[0].correctors.flatMap((c) => c.parameters).filter((p) => !p.name.startsWith('nodeLut')).map((p) => [p.id, p.value]);
  };
  const before = await named({ drxPath });
  assert.ok(before.length > 1);
  const { content } = await drxTool.handler({ action: 'lut_apply', args: { drxPath, lutPath: 'Show.cube' } });
  assert.deepEqual(await named({ content }), before);
});

test('lut_apply refuses a node whose corrections are keyframed, and writes nothing', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lut-refuse-'));
  try {
    const outPath = path.join(dir, 'out.drx');
    await assert.rejects(
      () => drxTool.handler({ action: 'lut_apply', args: { drxPath: path.join(HERE, 'fixtures', 'keyframed-grade.drx'), lutPath: 'Show.cube', outPath } }),
      /refused.*keyframe/s,
    );
    assert.equal(fs.existsSync(outPath), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('lut_apply control: an empty node and a LUT-only node still take a LUT', async () => {
  for (const f of ['p5-1-node-no-lut.drx', 'p5-1-node-with-lut.drx']) {
    const r = await drxTool.handler({ action: 'lut_apply', args: { drxPath: path.join(DRX_FIX, f), lutPath: 'Show.cube' } });
    assert.equal(r.verified, true, f);
  }
});
