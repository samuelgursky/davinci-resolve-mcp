/**
 * Writes that would change more than the caller named are refused, not performed.
 *
 *  - drp relink_media / repoint_media on a project where another clip shares the folder or file name
 *  - drx lut_apply on a node that already carries corrections
 *
 * Each refusal has a control: the single-clip and LUT-only cases still work.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import zlib from 'node:zlib';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import { drpTool } from '../server/tools/drp.mjs';
import { drxTool } from '../server/tools/drx.mjs';

const require = createRequire(import.meta.url);
const JSZip = require('jszip');
const { relinkMedia, repointMedia } = require('../vendor/drp-format/relink-media');

const HERE = path.dirname(fileURLToPath(import.meta.url));
const field = (n, s) => Buffer.concat([Buffer.from([(n << 3) | 2, Buffer.byteLength(s)]), Buffer.from(s)]);
const identity = (dir, name) => Buffer.concat([field(1, dir), field(2, name), field(6, name), field(7, '0'.repeat(36))]);
const header = (len) => {
  const b = Buffer.alloc(8);
  b.writeUInt32BE(1, 0);
  b.writeUInt32BE(len, 4);
  return b;
};
const compressedBlob = (dir, name) => {
  const c = zlib.deflateSync(identity(dir, name));
  return Buffer.concat([header(1 + c.length), Buffer.from([0x81]), c]).toString('hex');
};
const rawBlob = (dir, name) => {
  const p = identity(dir, name);
  return Buffer.concat([header(p.length), p]).toString('hex');
};

const item = ([dir, name], blob) => `<Sm2MpVideoClip><Name>${name}</Name><Clip>${blob(dir, name)}</Clip></Sm2MpVideoClip>`;

/** bins: { '<zip path>': [[dir, name], ...] } */
async function pool(bins, blob = compressedBlob) {
  const zip = new JSZip();
  for (const [name, clips] of Object.entries(bins)) zip.file(name, `<M>${clips.map((c) => item(c, blob)).join('')}</M>`);
  return zip.generateAsync({ type: 'nodebuffer' });
}
const MASTER = 'MediaPool/Master/MpFolder.xml';
const A = ['/media/day1', 'A.mov'];
const B = ['/media/day1', 'B.mov'];
const mapA = [{ from: '/media/day1/A.mov', to: '/media/new/A.mov' }];

for (const [label, fn] of [['relinkMedia', relinkMedia], ['repointMedia', repointMedia]]) {
  for (const [shape, blob] of [['compressed', compressedBlob], ['raw', rawBlob]]) {
    test(`${label} refuses when another clip shares the folder (${shape} identity)`, async () => {
      const drp = await pool({ [MASTER]: [A, B] }, blob);
      await assert.rejects(() => fn(drp, { mappings: mapA }), /refused.*B\.mov/s);
    });
  }

  test(`${label} sees the other clip in a sub-bin`, async () => {
    const drp = await pool({ [MASTER]: [A], 'MediaPool/Master/000_Day/MpFolder.xml': [B] });
    await assert.rejects(() => fn(drp, { mappings: mapA }), /refused.*B\.mov/s);
  });

  test(`${label} refuses when another clip has the same file name in another folder`, async () => {
    const drp = await pool({ [MASTER]: [A, ['/media/day2', 'A.mov']] });
    await assert.rejects(() => fn(drp, { mappings: mapA }), /refused.*day2/s);
  });

  test(`${label} refuses when one of several media identities cannot be read`, async () => {
    const zip = new JSZip();
    zip.file(MASTER, `<M>${item(A, compressedBlob)}<Sm2MpVideoClip><Name>X</Name><Clip>${'ff'.repeat(40)}</Clip></Sm2MpVideoClip></M>`);
    const drp = await zip.generateAsync({ type: 'nodebuffer' });
    await assert.rejects(() => fn(drp, { mappings: mapA }), /refused.*could not be read/s);
  });
}

test('relinkMedia control: a clip in an unrelated folder does not block the relink', async () => {
  const drp = await pool({ [MASTER]: [A, ['/media/day2', 'C.mov']] }, rawBlob);
  const { buffer, relinked } = await relinkMedia(drp, { mappings: mapA });
  assert.equal(relinked[0].blobsEdited, 1);
  const xml = await (await JSZip.loadAsync(buffer)).file(MASTER).async('string');
  assert.ok(xml.includes(rawBlob('/media/new', 'A.mov')), 'the named clip moved');
  assert.ok(xml.includes(rawBlob('/media/day2', 'C.mov')), 'the unrelated clip is byte-identical');
});

test('repointMedia control: a project with one media file still works, video and audio identity', async () => {
  const zip = new JSZip();
  const blob = compressedBlob(...A);
  zip.file(MASTER, `<M><Sm2MpVideoClip><Name>A.mov</Name><Clip>${blob}</Clip><Clip>${blob}</Clip></Sm2MpVideoClip></M>`);
  const res = await repointMedia(await zip.generateAsync({ type: 'nodebuffer' }), { mappings: mapA });
  assert.equal(res.clipBlobsPatched, 2);
});

test('repointMedia refuses any project with a second media file, even an unrelated one', async () => {
  const drp = await pool({ [MASTER]: [A, ['/media/day2', 'C.mov']] });
  await assert.rejects(() => repointMedia(drp, { mappings: mapA }), /refused.*C\.mov/s);
});

test('repointMedia refuses when the only clip is not the one named', async () => {
  const drp = await pool({ [MASTER]: [['/media/day2', 'C.mov']] });
  await assert.rejects(() => repointMedia(drp, { mappings: mapA }), /refused.*C\.mov/s);
});

test('the drp tool writes nothing when it refuses', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'relink-refuse-'));
  try {
    const drpPath = path.join(dir, 'in.drp');
    fs.writeFileSync(drpPath, await pool({ [MASTER]: [A, B] }));
    for (const action of ['relink_media', 'repoint_media']) {
      const outputPath = path.join(dir, `${action}.drp`);
      await assert.rejects(() => drpTool.handler({ action, args: { drpPath, outputPath, mappings: mapA } }), /refused/);
      assert.equal(fs.existsSync(outputPath), false, `${action} left a file`);
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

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
