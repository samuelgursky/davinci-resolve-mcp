/**
 * Writes that would change more than the caller named are refused, not performed.
 *
 *  - drx lut_apply on a node that already carries corrections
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

test('lut_apply refuses a node that already has corrections, and writes nothing', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lut-refuse-'));
  try {
    const outPath = path.join(dir, 'out.drx');
    await assert.rejects(
      () => drxTool.handler({ action: 'lut_apply', args: { drxPath: path.join(HERE, 'fixtures', 'log-wheels-grid.drx'), lutPath: 'Show.cube', outPath } }),
      /refused.*corrections/s,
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
