/**
 * drp relink_media / repoint_media change only the clips the caller named.
 *
 * A clip is matched by its full stored path (or by its pool id when one is given). Its
 * media-identity record is decoded, changed and re-encoded; clips that share only a folder
 * or a file name, and every other clip, stay byte-identical. Anything that cannot be decoded
 * with certainty is refused and nothing is written.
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

const require = createRequire(import.meta.url);
const JSZip = require('jszip');
const { relinkMedia, repointMedia } = require('../vendor/drp-format/relink-media');
const { encodeKeyedDict, decodeKeyedDict } = require('../vendor/drp-format/keyed-dict');

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MASTER = 'MediaPool/Master/MpFolder.xml';
const SEQ = 'SeqContainer/00000000-0000-0000-0000-00000000aaaa.xml';

const varint = (n) => {
  const out = [];
  let v = n;
  while (v > 0x7f) { out.push((v % 128) | 0x80); v = Math.floor(v / 128); }
  out.push(v);
  return Buffer.from(out);
};
const str = (n, s) => { const b = Buffer.from(s); return Buffer.concat([varint((n << 3) | 2), varint(b.length), b]); };
const int = (n, v) => Buffer.concat([varint(n << 3), varint(v)]);
const identity = (dir, name) => Buffer.concat([
  str(1, dir), str(2, name), str(3, 'Sun Aug 17 15:01:38 2025'), str(5, 'avc1'), str(6, name),
  str(7, '11111111-2222-3333-4444-555555555555'), int(13, 1755442898000000), int(15, 2),
]);
const header = (len) => { const b = Buffer.alloc(8); b.writeUInt32BE(2, 0); b.writeUInt32BE(len, 4); return b; };
const frame = (payload) => Buffer.concat([header(payload.length), payload]).toString('hex');
const SHAPES = {
  zlib: (p) => frame(Buffer.concat([Buffer.from([0x81]), zlib.deflateSync(p)])),
  raw: (p) => frame(p),
};
if (typeof zlib.zstdCompressSync === 'function') {
  SHAPES.zstd = (p) => frame(Buffer.concat([Buffer.from([0x81]), zlib.zstdCompressSync(p, { pledgedSrcSize: p.length })]));
}

const geometry = (w, h) => encodeKeyedDict({ entries: [
  { key: 'UniqueId', type: 0x0a, value: '9b9b9b9b-0000-0000-0000-000000000001' },
  { key: 'Resolution', type: 0x0c, value: Buffer.from([0, 0, 0, 0, 0, 0, w >> 8, w & 255, 0, 0, 0, 0, 0, 0, h >> 8, h & 255]).toString('hex') },
  { key: 'FrameSize', type: 0x02, value: w },
  { key: 'DbType', type: 0x0a, value: 'BtGeometry' },
] }).toString('hex');
const rate = (fps) => { const b = Buffer.alloc(16); b.writeDoubleLE(fps, 0); return b.toString('hex'); };
const time = (frames, fps) => encodeKeyedDict({ entries: [
  { key: 'UniqueId', type: 0x0a, value: '9b9b9b9b-0000-0000-0000-000000000002' },
  { key: 'StartFrame', type: 0x02, value: 0 },
  { key: 'NumFrames', type: 0x02, value: frames },
  { key: 'FrameRate', type: 0x0c, value: rate(fps) },
  { key: 'DbType', type: 0x0a, value: 'BtVideoTime' },
] }).toString('hex');

const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

/** A pool media item with a video and an audio identity, and a timeline clip that uses it. */
function poolItem({ id, dir, name, shape = 'zlib' }) {
  const blob = SHAPES[shape](identity(dir, name));
  return `<Element><Sm2MpVideoClip DbId="${id}"><FieldsBlob/><Name>${esc(name)}</Name>`
    + `<UniqueMediaPoolItemId>u-${id}</UniqueMediaPoolItemId>`
    + `<Video><BtVideoInfo DbId="v-${id}"><FieldsBlob/><Clip>${blob}</Clip><Time>${time(240, 24)}</Time>`
    + `<Geometry>${geometry(1920, 1080)}</Geometry></BtVideoInfo></Video>`
    + `<EmbeddedAudioVec><Element><BtAudioInfo DbId="a-${id}"><Clip>${blob}</Clip></BtAudioInfo></Element></EmbeddedAudioVec>`
    + '</Sm2MpVideoClip></Element>';
}
function timelineClip({ id, dir, name }) {
  return `<Element><Sm2TiVideoClip DbId="t-${id}"><FieldsBlob/><Name>${esc(name)}</Name><MediaRef>${id}</MediaRef>`
    + `<MediaFilePath>${esc(`${dir}/${name}`)}</MediaFilePath></Sm2TiVideoClip></Element>`;
}
async function project(clips) {
  const zip = new JSZip();
  zip.file('project.xml', '<SM_Project><Name>t</Name></SM_Project>');
  zip.file(MASTER, `<Sm2MpFolder DbId="root"><Name>Master</Name><MediaVec>${clips.map(poolItem).join('')}</MediaVec></Sm2MpFolder>`);
  zip.file(SEQ, `<Sm2SequenceContainer DbId="s"><Items>${clips.map(timelineClip).join('')}</Items></Sm2SequenceContainer>`);
  return zip.generateAsync({ type: 'nodebuffer' });
}

function decodeIdentityHex(hex) {
  const raw = Buffer.from(hex, 'hex');
  let plain = raw.subarray(8);
  if (raw[8] === 0x81) {
    const p = raw.subarray(9);
    plain = p.readUInt32BE(0) === 0x28b52ffd ? zlib.zstdDecompressSync(p) : zlib.inflateSync(p);
  }
  const out = {};
  let o = 0;
  const rd = () => { let v = 0; let s = 1; for (;;) { const b = plain[o++]; v += (b & 0x7f) * s; if (!(b & 0x80)) return v; s *= 128; } };
  while (o < plain.length) {
    const tag = rd();
    if (tag % 8 === 2) { const l = rd(); out[Math.floor(tag / 8)] = plain.toString('utf8', o, o + l); o += l; } else rd();
  }
  return out;
}

/** Per pool item: its name, the decoded identities, the raw item text, and its timeline clip. */
async function readBack(buffer) {
  const zip = await JSZip.loadAsync(buffer);
  const mp = await zip.file(MASTER).async('string');
  const seq = await zip.file(SEQ).async('string');
  const items = {};
  for (const m of mp.matchAll(/<Sm2MpVideoClip DbId="([^"]+)">([\s\S]*?)<\/Sm2MpVideoClip>/g)) {
    const t = seq.match(new RegExp(`<Sm2TiVideoClip DbId="t-${m[1]}">([\\s\\S]*?)</Sm2TiVideoClip>`))[1];
    items[m[1]] = {
      text: m[0],
      timeline: t,
      name: m[2].match(/<Name>([^<]*)<\/Name>/)[1],
      ids: [...m[2].matchAll(/<Clip>([0-9a-f]+)<\/Clip>/g)].map((c) => decodeIdentityHex(c[1])),
      mediaFilePath: t.match(/<MediaFilePath>([^<]*)<\/MediaFilePath>/)[1],
      geometry: decodeKeyedDict(m[2].match(/<Geometry>([0-9a-f]+)<\/Geometry>/)[1]),
      time: decodeKeyedDict(m[2].match(/<Time>([0-9a-f]+)<\/Time>/)[1]),
    };
  }
  return items;
}

const A = { id: 'aaaa', dir: '/media/day1', name: 'A.mov' };
const B = { id: 'bbbb', dir: '/media/day1', name: 'B.mov' };
const C = { id: 'cccc', dir: '/media/day2', name: 'C.mov' };
const A2 = { id: 'a2a2', dir: '/media/day2', name: 'A.mov' };

for (const [label, fn] of [['relinkMedia', relinkMedia], ['repointMedia', repointMedia]]) {
  for (const shape of Object.keys(SHAPES)) {
    test(`${label} (${shape}): three clips, two in one folder, one mapping: only that clip changes`, async () => {
      const clips = [A, B, C].map((c) => ({ ...c, shape }));
      const input = await project(clips);
      const before = await readBack(input);
      const res = await fn(input, { mappings: [{ from: '/media/day1/A.mov', to: '/media/new/A2.mov' }] });
      const after = await readBack(res.buffer);
      assert.equal(after.bbbb.text, before.bbbb.text, 'B (same folder) is byte-identical');
      assert.equal(after.cccc.text, before.cccc.text, 'C is byte-identical');
      assert.equal(after.bbbb.timeline, before.bbbb.timeline);
      assert.equal(after.cccc.timeline, before.cccc.timeline);
      assert.equal(after.aaaa.ids.length, 2);
      for (const id of after.aaaa.ids) {
        assert.equal(id[1], '/media/new', 'identity folder');
        assert.equal(id[2], 'A2.mov', 'identity file name');
      }
      assert.equal(after.aaaa.ids[0][6], 'A2.mov', 'the second file-name field follows');
      assert.equal(after.aaaa.mediaFilePath, '/media/new/A2.mov');
      assert.equal(after.aaaa.name, 'A2.mov');
      assert.equal(res.relinked[0].blobsEdited, 2);
    });
  }

  test(`${label} control: two mappings change exactly those two clips, each to its own target`, async () => {
    const input = await project([A, B, C]);
    const before = await readBack(input);
    const res = await fn(input, { mappings: [
      { from: '/media/day1/A.mov', to: '/x/one.mov' },
      { from: '/media/day1/B.mov', to: '/y/two.mov' },
    ] });
    const after = await readBack(res.buffer);
    assert.deepEqual(after.aaaa.ids.map((i) => `${i[1]}/${i[2]}`), ['/x/one.mov', '/x/one.mov']);
    assert.deepEqual(after.bbbb.ids.map((i) => `${i[1]}/${i[2]}`), ['/y/two.mov', '/y/two.mov']);
    assert.equal(after.cccc.text, before.cccc.text);
    assert.equal(after.aaaa.mediaFilePath, '/x/one.mov');
    assert.equal(after.bbbb.mediaFilePath, '/y/two.mov');
  });

  test(`${label}: a clip with the same file name in another folder is left alone`, async () => {
    const input = await project([A, A2]);
    const before = await readBack(input);
    const after = await readBack((await fn(input, { mappings: [{ from: '/media/day1/A.mov', to: '/z/A.mov' }] })).buffer);
    assert.equal(after.a2a2.text, before.a2a2.text);
    assert.equal(after.a2a2.timeline, before.a2a2.timeline);
    assert.equal(after.aaaa.ids[0][1], '/z');
  });

  test(`${label}: a clip id narrows the match to one of two pool items for the same file`, async () => {
    const dup = { ...A, id: 'dddd' };
    const input = await project([A, dup]);
    const before = await readBack(input);
    const res = await fn(input, { mappings: [{ from: '/media/day1/A.mov', to: '/z/A.mov', clipId: 'dddd' }] });
    const after = await readBack(res.buffer);
    assert.equal(after.aaaa.text, before.aaaa.text);
    assert.equal(after.aaaa.timeline, before.aaaa.timeline);
    assert.equal(after.dddd.ids[0][1], '/z');
    assert.equal(after.dddd.mediaFilePath, '/z/A.mov');
  });

  test(`${label}: a clip id that is not in the project is refused`, async () => {
    const input = await project([A]);
    await assert.rejects(() => fn(input, { mappings: [{ from: '/media/day1/A.mov', to: '/z/A.mov', clipId: 'nope' }] }), /nope/);
  });

  test(`${label}: paths with XML special characters are matched and written escaped`, async () => {
    const amp = { id: 'eeee', dir: '/media/R&D', name: 'Tom & Jerry <1>.mov' };
    const input = await project([amp, B]);
    const before = await readBack(input);
    const res = await fn(input, { mappings: [{ from: '/media/R&D/Tom & Jerry <1>.mov', to: '/new/Q&A/x & y.mov' }] });
    const after = await readBack(res.buffer);
    assert.equal(after.eeee.mediaFilePath, '/new/Q&amp;A/x &amp; y.mov');
    assert.equal(after.eeee.name, 'x &amp; y.mov');
    assert.equal(after.eeee.ids[0][1], '/new/Q&A');
    assert.equal(after.eeee.ids[0][2], 'x & y.mov');
    assert.equal(after.bbbb.text, before.bbbb.text);
  });

  test(`${label} refuses when a media identity cannot be decoded, even in a one-clip project`, async () => {
    const zip = new JSZip();
    zip.file(MASTER, `<M><Sm2MpVideoClip DbId="x"><Name>X</Name><Clip>${'ff'.repeat(40)}</Clip></Sm2MpVideoClip></M>`);
    const input = await zip.generateAsync({ type: 'nodebuffer' });
    await assert.rejects(() => fn(input, { mappings: [{ from: '/a/X', to: '/b/X' }] }), /refused.*could not be read/s);
  });

  test(`${label} refuses a hostile identity quickly instead of looping or inflating it`, async () => {
    // A length field far past the end of the record, and a compressed record that inflates past any sane size.
    const overrun = SHAPES.zlib(Buffer.from([0x0a, 0xff, 0xff, 0xff, 0xff, 0x0f, 0x41]));
    const bomb = SHAPES.zlib(Buffer.concat([str(1, '/a'), str(2, 'X'), str(4, 'z'.repeat(8 << 20))]));
    for (const hex of [overrun, bomb]) {
      const zip = new JSZip();
      zip.file(MASTER, `<M>${poolItem(A)}<Sm2MpVideoClip DbId="h"><Name>X</Name><Clip>${hex}</Clip></Sm2MpVideoClip></M>`);
      const input = await zip.generateAsync({ type: 'nodebuffer' });
      await assert.rejects(() => fn(input, { mappings: [{ from: '/media/day1/A.mov', to: '/b/A.mov' }] }), /refused.*could not be read/s);
    }
  });

  test(`${label}: a mapping that matches nothing changes nothing`, async () => {
    const input = await project([A, B]);
    const before = await readBack(input);
    const res = await fn(input, { mappings: [{ from: '/never/here.mov', to: '/x/y.mov' }] });
    assert.equal(res.relinked[0].blobsEdited, 0);
    assert.deepEqual(await readBack(res.buffer), before);
  });

  test(`${label}: two mappings for the same clip are refused`, async () => {
    const input = await project([A]);
    await assert.rejects(() => fn(input, { mappings: [
      { from: '/media/day1/A.mov', to: '/x/1.mov' }, { from: '/media/day1/A.mov', to: '/x/2.mov' },
    ] }), /more than one mapping/);
  });
}

test('relinkMedia finds the named clip in a sub-bin and leaves the other bin alone', async () => {
  const SUB = 'MediaPool/Master/000_Day/MpFolder.xml';
  const zip = await JSZip.loadAsync(await project([A]));
  zip.file(SUB, `<Sm2MpFolder DbId="sub"><Name>Day</Name><MediaVec>${poolItem(B)}</MediaVec></Sm2MpFolder>`);
  const input = await zip.generateAsync({ type: 'nodebuffer' });
  const res = await relinkMedia(input, { mappings: [{ from: '/media/day1/B.mov', to: '/x/B.mov' }] });
  const out = await JSZip.loadAsync(res.buffer);
  assert.equal(await out.file(MASTER).async('string'), await zip.file(MASTER).async('string'));
  assert.match(await out.file(SUB).async('string'), /<Name>Day<\/Name>/);
  assert.deepEqual(res.relinked[0].clips, ['bbbb']);
  assert.equal(res.clipBlobsPatched, 2);
});

test('repointMedia patches the specs of the named clip only, by decoded field', async () => {
  const input = await project([A, B]);
  const before = await readBack(input);
  // Width 1 also occurs as the keyed-dict header: a byte search for it would corrupt the record.
  const res = await repointMedia(input, { mappings: [{
    from: '/media/day1/A.mov', to: '/x/A.mov',
    fromSpec: { width: 1920, height: 1080, frameCount: 240, fps: 24 },
    toSpec: { width: 3840, height: 2160, frameCount: 1, fps: 25 },
  }] });
  assert.deepEqual(res.specPatched, [{ to: '/x/A.mov', patched: true }]);
  const after = await readBack(res.buffer);
  const val = (d, k) => d.entries.find((e) => e.key === k).value;
  assert.equal(val(after.aaaa.geometry, 'Resolution'), '00000000' + '00000f00' + '00000000' + '00000870');
  assert.equal(val(after.aaaa.time, 'NumFrames'), 1);
  assert.equal(val(after.aaaa.time, 'FrameRate'), rate(25));
  assert.equal(after.aaaa.geometry.hdr, 1, 'record header untouched');
  assert.equal(val(after.aaaa.geometry, 'FrameSize'), 1920, 'unrelated field untouched');
  assert.equal(after.bbbb.text, before.bbbb.text);
});

test('repointMedia refuses when fromSpec does not describe the clip', async () => {
  const input = await project([A]);
  await assert.rejects(() => repointMedia(input, { mappings: [{
    from: '/media/day1/A.mov', to: '/x/A.mov', fromSpec: { width: 352 }, toSpec: { width: 3840 },
  }] }), /fromSpec/);
});

test('drp tool: writes the relinked project, reports the identities changed, and writes nothing on refusal', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'relink-named-'));
  try {
    const drpPath = path.join(dir, 'in.drp');
    fs.writeFileSync(drpPath, await project([A, B, C]));
    const mappings = [{ from: '/media/day1/A.mov', to: '/x/A.mov' }];
    for (const action of ['relink_media', 'repoint_media']) {
      const outputPath = path.join(dir, `${action}.drp`);
      const r = await drpTool.handler({ action, args: { drpPath, outputPath, mappings } });
      assert.equal(r.clipBlobsPatched, 2, action);
      assert.equal(r.readBackVerified, true, action);
      const after = await readBack(fs.readFileSync(outputPath));
      assert.equal(after.aaaa.ids[0][1], '/x');
      assert.equal(after.bbbb.ids[0][1], '/media/day1');
    }
    const typo = await drpTool.handler({ action: 'relink_media', args: { drpPath, outputPath: path.join(dir, 'typo.drp'), mappings: [mappings[0], { from: '/media/day1/a.MOV', to: '/x/a.MOV' }] } });
    assert.deepEqual(typo.unmatched, ['/media/day1/a.MOV']);
    assert.match(typo.warning, /nothing was changed for them/);
    const bad = path.join(dir, 'bad.drp');
    await assert.rejects(() => drpTool.handler({ action: 'relink_media', args: { drpPath, outputPath: bad, mappings: [{ ...mappings[0], clipId: 'nope' }] } }));
    assert.equal(fs.existsSync(bad), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('guard: only relink-media.js writes media-identity records, and it does so without byte or string search', () => {
  const roots = [path.join(HERE, '..', 'server'), path.join(HERE, '..', 'vendor'), path.join(HERE, '..', '..', 'src')];
  const writers = [];
  const walk = (d) => {
    for (const e of fs.readdirSync(d, { withFileTypes: true })) {
      const p = path.join(d, e.name);
      if (e.isDirectory()) { if (!['node_modules', '__tests__', '__pycache__'].includes(e.name)) walk(p); continue; }
      if (!/\.(m?js|cjs|py)$/.test(e.name)) continue;
      const s = fs.readFileSync(p, 'utf8');
      if (/<Clip>\$\{|['"]<Clip>['"]\s*\+|f['"]<Clip>\{/.test(s)) writers.push(path.relative(path.join(HERE, '..', '..'), p));
    }
  };
  roots.forEach(walk);
  assert.deepEqual(writers, ['resolve-advanced/vendor/drp-format/relink-media.js'].map((p) => p.split('/').join(path.sep)));
  const src = fs.readFileSync(path.join(HERE, '..', 'vendor', 'drp-format', 'relink-media.js'), 'utf8');
  assert.doesNotMatch(src, /\.split\(`<(MediaFilePath|Name)>/, 'global text replacement of a path or name');
  assert.doesNotMatch(src, /\.indexOf\((from|old)\w*/, 'byte search inside a record');
});
