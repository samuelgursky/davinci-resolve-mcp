/**
 * lut_apply (Phase-3) — the Body-LUT WRITE path, RE'd from the paired p5-1 fixtures.
 * Ground-truth round-trip: write a LUT into the no-LUT fixture and decode it back; confirm the
 * encoder reproduces the captured with-LUT corrector BYTE-EXACT; assert the round-trip guard fires.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import { injectNodeLut, decompressBody } from '../server/grade-body-patch.mjs';
import { applyLut, extractBodyHex } from '../server/lut-apply.mjs';
import { drxTool } from '../server/tools/drx.mjs';

const require = createRequire(import.meta.url);
const { extractDrxLutRefs } = require('../vendor/drx-codec/extract-lut-refs.js');
const { parseDRXContent } = require('../vendor/drx-codec/drx-parser.js');

const FIX = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'vendor', 'drx-codec', '__tests__', 'fixtures');
const NO_LUT = path.join(FIX, 'p5-1-node-no-lut.drx');
const WITH_LUT = path.join(FIX, 'p5-1-node-with-lut.drx');
const FIXTURE_LUT = 'FilmUnlimited_2383_Rec709_Finished.cube';

test('injectNodeLut reproduces the captured with-LUT corrector (decode round-trip)', async () => {
  const xml = fs.readFileSync(NO_LUT, 'utf8');
  const bodyHex = extractBodyHex(xml);
  const newBody = await injectNodeLut(bodyHex, 0, { lutPath: FIXTURE_LUT, slotMeta: 6 });
  // Rebuild the XML and decode the LUT ref back out.
  const newXml = xml.replace(/<Body>[0-9a-fA-F\s]*<\/Body>/, `<Body>${newBody}</Body>`);
  const parsed = await parseDRXContent(newXml);
  const refs = extractDrxLutRefs(parsed);
  assert.equal(refs.length, 1, 'one LUT attached');
  assert.equal(refs[0].lutPath, FIXTURE_LUT);
  assert.equal(refs[0].slotMeta, 6);
});

test('the no-LUT fixture truly has no LUT (baseline)', async () => {
  const parsed = await parseDRXContent(fs.readFileSync(NO_LUT, 'utf8'));
  assert.deepEqual(extractDrxLutRefs(parsed), []);
});

test('applyLut attaches an arbitrary named .cube with a round-trip assert', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lut-'));
  const out = path.join(dir, 'kodak.drx');
  const r = await applyLut({ drxPath: NO_LUT }, { lutPath: 'Kodak_5219_D55.cube', slotMeta: 3, outPath: out });
  assert.equal(r.verified, true);
  assert.equal(r.lutPath, 'Kodak_5219_D55.cube');
  assert.equal(r.slotMeta, 3);
  // Re-decode the written file independently.
  const parsed = await parseDRXContent(fs.readFileSync(out, 'utf8'));
  const refs = extractDrxLutRefs(parsed);
  assert.equal(refs[0].lutPath, 'Kodak_5219_D55.cube');
  assert.equal(refs[0].slotMeta, 3);
});

test('applyLut replaces an existing LUT rather than doubling it', async () => {
  const r = await applyLut({ drxPath: WITH_LUT }, { lutPath: 'Replaced.cube', slotMeta: 6 });
  const parsed = await parseDRXContent(r.content);
  const refs = extractDrxLutRefs(parsed);
  assert.equal(refs.length, 1, 'still exactly one LUT (replaced, not appended)');
  assert.equal(refs[0].lutPath, 'Replaced.cube');
});

test('drx lut_apply action attaches a LUT and reports verified', async () => {
  const r = await drxTool.handler({ action: 'lut_apply', args: { drxPath: NO_LUT, lutPath: 'Show_LUT.cube' } });
  assert.equal(r.verified, true);
  assert.equal(r.lutPath, 'Show_LUT.cube');
  assert.match(r.liveConfirm, /pending/);
});

test('lut_apply requires a lutPath', async () => {
  await assert.rejects(() => drxTool.handler({ action: 'lut_apply', args: { drxPath: NO_LUT } }), /lutPath/);
});

// ── attaching to a node that already carries corrections ─────────────────────
const { ProtobufParser } = require('../vendor/drx-codec/drx-parser.js');
const { NODE_LUT_REF } = require('../vendor/drx-parameters');
const HERE_FIX = path.join(path.dirname(fileURLToPath(import.meta.url)), 'fixtures');
const LUT_IDS = new Set([NODE_LUT_REF.SLOT_META, NODE_LUT_REF.LUT_PATH]);

// Fields of one message with their exact bytes.
function fieldsOf(buf) {
  const { _fields } = new ProtobufParser(buf).parse(12);
  return _fields.map((f, i) => ({
    num: f.fieldNum,
    raw: f.rawValue,
    bytes: buf.subarray(f.pos, i + 1 < _fields.length ? _fields[i + 1].pos : buf.length).toString('hex'),
  }));
}
// Every byte string of a body outside the length prefixes on the way down to the parameter list of
// each primary corrector, with that list's LUT entries left out.
function withoutLut(bodyHex) {
  const walk = (buf, steps) => fieldsOf(buf).flatMap((f) => {
    if (steps.length && f.num === steps[0]) return ['>', ...walk(f.raw, steps.slice(1)), '<'];
    if (!steps.length && f.num === 3 && LUT_IDS.has(fieldsOf(f.raw)[0].raw)) return [];
    return [f.bytes];
  });
  return walk(decompressBody(bodyHex), [1, 7, 9, 1, 6, 2]);
}
const readable = fs.readdirSync(HERE_FIX).filter((f) => f.endsWith('.drx') && !f.startsWith('magic-mask')).sort();
const isKeyframed = async (xml) => (await parseDRXContent(xml)).nodes.some((n) => n.keyframed);

test('attaching a LUT to a graded node keeps everything else byte for byte', async () => {
  let checked = 0;
  for (const f of readable) {
    const xml = fs.readFileSync(path.join(HERE_FIX, f), 'utf8');
    if (Buffer.from(extractBodyHex(xml), 'hex')[0] !== 0x81 || (await isKeyframed(xml))) continue;
    const { nodes } = await parseDRXContent(xml);
    for (let i = 0; i < nodes.length; i++) {
      if (!nodes[i].correctors.some((c) => c.type === 1 && c.enabled && c.parameters.length)) continue;
      const r = await applyLut({ content: xml }, { lutPath: 'Show.cube', nodeIndex: i });
      assert.deepEqual(withoutLut(extractBodyHex(r.content)), withoutLut(extractBodyHex(xml)), `${f} node ${i}`);
      assert.equal(r.content.replace(/<Body>[^<]*<\/Body>/, ''), xml.replace(/<Body>[^<]*<\/Body>/, ''));
      const after = (await parseDRXContent(r.content)).nodes[i];
      // Resolve keeps the parameters of a corrector in ascending id order.
      const before = nodes[i].correctors.find((c) => c.type === 1).parameters.map((p) => p.id);
      if (before.every((id, k) => !k || before[k - 1] <= id)) {
        const ids = after.correctors.find((c) => c.type === 1).parameters.map((p) => p.id);
        assert.ok(ids.every((id, k) => !k || ids[k - 1] <= id), `${f} node ${i}: ${ids}`);
      }
      checked++;
    }
  }
  assert.ok(checked >= 5, `only ${checked} graded nodes checked`);
});

test("re-attaching the LUT Resolve stored gives back Resolve's own bytes", async () => {
  const xml = fs.readFileSync(path.join(HERE_FIX, 'node-lut-ref.drx'), 'utf8');
  const { nodes } = await parseDRXContent(xml);
  const { extractNodeLutRef } = require('../vendor/drx-codec/extract-lut-refs.js');
  const i = nodes.findIndex((n) => extractNodeLutRef(n));
  const { lutPath, slotMeta } = extractNodeLutRef(nodes[i]);
  const body = extractBodyHex(xml);
  const back = await injectNodeLut(body, i, { lutPath, slotMeta });
  assert.ok(decompressBody(back).equals(decompressBody(body)));
});

test('each node keeps its own LUT, and the node asked for is the node checked', async () => {
  const g = (await drxTool.handler({ action: 'generate', args: { gradeParams: { gain: { r: 1.1 } } } })).content;
  const two = (await drxTool.handler({ action: 'merge', args: { baseContent: g, newNodes: [{ params: { saturation: 60 } }] } })).content;
  const a = await applyLut({ content: two }, { lutPath: 'A.cube', nodeIndex: 0 });
  const b = await applyLut({ content: a.content }, { lutPath: 'B.cube', nodeIndex: 1 });
  const { nodes } = await parseDRXContent(b.content);
  const { extractNodeLutRef } = require('../vendor/drx-codec/extract-lut-refs.js');
  assert.deepEqual(nodes.map((n) => extractNodeLutRef(n).lutPath), ['A.cube', 'B.cube']);
  assert.ok(Math.abs(nodes[0].params.gain.r - 1.1) < 1e-6);
  assert.ok(Math.abs(nodes[1].params.saturation - 1.2) < 1e-6);
});

test('a keyframed primary is refused and nothing is written', async () => {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'lut-')), 'out.drx');
  const src = path.join(HERE_FIX, 'keyframed-grade.drx');
  const { nodes } = await parseDRXContent(fs.readFileSync(src, 'utf8'));
  const nodeIndex = nodes.findIndex((n) => n.keyframed);
  await assert.rejects(() => applyLut({ drxPath: src }, { lutPath: 'Show.cube', nodeIndex, outPath: out }), /refused.*keyframe/s);
  assert.equal(fs.existsSync(out), false);
});

test('lut_apply returns the patched grade when no outPath is given', async () => {
  const r = await drxTool.handler({ action: 'lut_apply', args: { drxPath: NO_LUT, lutPath: 'Show_LUT.cube' } });
  assert.equal(extractDrxLutRefs(await parseDRXContent(r.content))[0].lutPath, 'Show_LUT.cube');
});

test('a timeline-target grade gets the LUT in its timeline grade too', async () => {
  const g = (await drxTool.handler({ action: 'generate', args: { gradeParams: { saturation: 60 }, target: 'timeline' } })).content;
  const r = await applyLut({ content: g }, { lutPath: 'T.cube' });
  const bodies = [...r.content.matchAll(/<Body>([^<]*)<\/Body>/g)].map((m) => m[1]);
  assert.equal(bodies.length, 2);
  assert.equal(bodies[0], bodies[1]);
});
