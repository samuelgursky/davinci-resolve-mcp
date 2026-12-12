// #429: merge rebuilt the grade from decoded primaries and dropped everything else. It must
// now append on the wire: every original byte of the graph stays, except the output marker.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import { drxTool } from '../server/tools/drx.mjs';

const require = createRequire(import.meta.url);
const { decodeProtobuf } = require('../vendor/drp-format/protobuf-wire');
const { decodeBody } = require('../vendor/drx-codec/grade-body-wire');
const { compressBody, generateMultiNodeDRX } = require('../vendor/drx-codec/drx-generator');
const { appendNodes } = require('../vendor/drx-codec/drx-merger');
const { decodeTopology } = require('../vendor/drx-codec/node-layout');

const DIRS = [new URL('./fixtures/', import.meta.url), new URL('../vendor/drx-codec/__tests__/fixtures/', import.meta.url)];
const FIXTURES = DIRS.flatMap((d) =>
  fs
    .readdirSync(d)
    .filter((f) => f.endsWith('.drx'))
    .map((f) => new URL(f, d)),
);

const drx = (action, args) => drxTool.handler({ action, args });
const merge = async (args) => (await drx('merge', args)).content;
const bodies = (xml) => [...xml.matchAll(/<Body>([^<]+)<\/Body>/g)].map((m) => m[1]);
const num = (fields, n) => Number(fields.find((f) => f.field === n && f.wire === 0)?.value);
const graphOf = (raw) => decodeProtobuf(decodeProtobuf(raw).find((f) => f.field === 1).value);
const key = (f) => `${f.field}:${f.wire}:${Buffer.isBuffer(f.value) ? f.value.toString('hex') : f.value}`;
const outputOf = (raw) => {
  const marker = decodeProtobuf(graphOf(raw).find((f) => f.field === 10).value);
  return num(decodeProtobuf(marker.find((f) => f.field === 3).value), 4);
};
const linksOf = (raw) =>
  graphOf(raw)
    .filter((f) => f.field === 8)
    .map((f) => decodeProtobuf(f.value))
    .map((l) => [num(l, 1), num(l, 3)]);

for (const url of FIXTURES) {
  test(`merge keeps every original byte of ${url.pathname.split('/').pop()}`, async () => {
    const base = fs.readFileSync(url, 'utf8');
    const merged = await merge({ baseContent: base, newNodes: [{ label: 'TRIM' }] });
    const before = decodeBody(bodies(base)[0]);
    const after = decodeBody(bodies(merged)[0]);

    const kept = graphOf(after).map(key);
    for (const f of graphOf(before)) if (f.field !== 10) assert.ok(kept.includes(key(f)), `graph field F${f.field} changed`);
    const rootRest = (raw) =>
      decodeProtobuf(raw)
        .filter((f) => f.field !== 1)
        .map(key);
    assert.deepEqual(rootRest(after), rootRest(before));

    const count = (raw, n) => graphOf(raw).filter((f) => f.field === n).length;
    assert.equal(count(after, 7), count(before, 7) + 1);
    assert.equal(count(after, 8), count(before, 8) + 1);
    assert.deepEqual(linksOf(after).at(-1), [outputOf(before), outputOf(after)]);
    const ids = graphOf(after)
      .filter((f) => f.field === 7)
      .map((f) => num(decodeProtobuf(f.value), 1));
    assert.equal(new Set(ids).size, ids.length, 'node ids stay unique');

    // Outside the grade Body, the file is the same file.
    // The clip version's HasCorrection may go false -> true (an ungraded clip gained a node).
    const shell = (xml) => xml.replace(/<Body>[^<]+<\/Body>/, '<Body/>').replace(/(<pClipFullVer>[\s\S]*?<HasCorrection>)\w+/, '$1-');
    assert.ok(shell(merged) === shell(base), 'the XML around the grade Body changed');
  });
}

async function threeNodes(links, output) {
  const nodes = [1, 2, 3].map((id) => ({ id, label: `N${id}`, xPos: 190 + id * 270, yPos: 180, params: { saturation: 1.1 } }));
  const xml = await generateMultiNodeDRX(
    nodes,
    links.map(([from, to]) => ({ from, to })),
    {
      preserveNodeIds: true,
      baseNodeId: 0,
      firstNodeId: 1,
      lastNodeId: output,
    },
  );
  return decodeBody(bodies(xml)[0]);
}

test('branches stay as they were and the new node follows the one feeding the output', async () => {
  // Node 3 is a dangling branch off node 1; the output is fed by node 2.
  const raw = await threeNodes(
    [
      [1, 2],
      [1, 3],
    ],
    2,
  );
  const out = appendNodes(raw, [{ label: 'A' }, { label: 'B' }]);
  assert.deepEqual(linksOf(out), [
    [1, 2],
    [1, 3],
    [2, 4],
    [4, 5],
  ]);
  assert.equal(outputOf(out), 5);
  assert.equal(decodeTopology(out).first, 1);
});

test('link ids are not reused', async () => {
  const out = appendNodes(
    await threeNodes(
      [
        [1, 2],
        [2, 3],
      ],
      3,
    ),
    [{}, {}],
  );
  const ids = graphOf(out)
    .filter((f) => f.field === 8)
    .map((f) => num(decodeProtobuf(f.value), 7));
  assert.equal(new Set(ids).size, 4);
});

test('a grade with nothing connected to the output is refused', async () => {
  const raw = await threeNodes(
    [
      [1, 2],
      [2, 3],
    ],
    99,
  );
  assert.throws(() => appendNodes(raw, [{}]), /no node is connected to the output/);
});

test('a stored (uncompressed) Body merges too', async () => {
  const base = fs.readFileSync(FIXTURES[0], 'utf8');
  const raw = decodeBody(bodies(base)[0]);
  const stored = base.replace(bodies(base)[0], () => Buffer.concat([Buffer.from([0x80]), raw]).toString('hex'));
  const a = decodeBody(bodies(await merge({ baseContent: stored, newNodes: [{ label: 'X' }] }))[0]);
  assert.equal(graphOf(a).filter((f) => f.field === 7).length, graphOf(raw).filter((f) => f.field === 7).length + 1);
  assert.deepEqual(decodeBody((await compressBody(raw)).toString('hex')), raw);
});

test('a track grade in the same file is untouched, and appended params are written', async () => {
  const base = fs.readFileSync(
    FIXTURES.find((u) => u.pathname.endsWith('p5-1-node-no-lut.drx')),
    'utf8',
  );
  assert.equal(bodies(base).length, 2);
  const merged = await merge({ baseContent: base, newNodes: [{ label: 'SAT', params: { space: 'drx', saturation: 1.2 } }] });
  assert.equal(bodies(merged)[1], bodies(base)[1]);
  const parsed = await drx('parse', { content: merged });
  assert.equal(parsed.nodes.at(-1).label, 'SAT');
  assert.ok(Math.abs(parsed.nodes.at(-1).params.saturation - 1.2) < 1e-6);
});

test('metadata overrides are escaped, and one the file cannot carry is refused', async () => {
  const base = fs.readFileSync(new URL('./fixtures/curve-window.drx', import.meta.url), 'utf8');
  assert.match(await merge({ baseContent: base, newNodes: [{}], metadata: { label: 'A & <B> $&' } }), /<Label>A &amp; &lt;B&gt; \$&amp;<\/Label>/);
  await assert.rejects(merge({ baseContent: base, newNodes: [{}], metadata: { sourceTimeline: 'T' } }), /no <SrcHint> element/);
});

test('an ungraded clip version is marked as corrected, the track version is not', async () => {
  const base = fs.readFileSync(
    FIXTURES.find((u) => u.pathname.endsWith('p5-1-node-no-lut.drx')),
    'utf8',
  );
  const flags = (xml) => [...xml.matchAll(/<HasCorrection>(\w+)</g)].map((m) => m[1]);
  assert.deepEqual(flags(base), ['false', 'false']);
  assert.deepEqual(flags(await merge({ baseContent: base, newNodes: [{}] })), ['true', 'false']);
});
