/**
 * A stored frame-QC verdict is evidence about two particular files compared with
 * particular settings. It may be reused only while all of that still holds.
 */

import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

import { ingestXml, getVerdict, getSnapshot, writeVerdict, rollbackPlan, openStore } from '../server/lineage-db.mjs';
import { classifyCut, qcSnapshot, propagateVerdicts, pickQcFrame } from '../server/qc-frame.mjs';
import { makeSamplers } from '../server/qc-sampler.mjs';

const require = createRequire(import.meta.url);
const { locateByContent } = require('../vendor/conform-qc/compare/locate.js');

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'qc-cache-'));
after(() => fs.rmSync(dir, { recursive: true, force: true }));
let n = 0;
const file = (name, text) => {
  const p = path.join(dir, `${n++}-${name}`);
  fs.writeFileSync(p, text, 'utf8');
  return p;
};

const W = 40;
const H = 30;
const picture = (fx, fy, level = 0.5, amp = 0.3) => {
  const d = new Float64Array(W * H);
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) d[y * W + x] = level + amp * Math.sin(x * fx) * Math.cos(y * fy);
  return d;
};
const A = picture(0.4, 0.3);
const B = picture(1.9, 1.1);

const TPF = 254016000000 / 24;
const urlOf = (p) => `file://localhost${p.split(path.sep).join('/').replace(/^(?!\/)/, '/')}`;
const clip = (id, src, start, inF, scale = 100) => `<clipitem id="${id}"><name>${id}</name><start>${start}</start><end>${start + 48}</end><in>${inF}</in><out>${inF + 48}</out><pproTicksIn>${inF * TPF}</pproTicksIn>
<file id="f-${id}"><name>${path.basename(src)}</name><pathurl>${urlOf(src)}</pathurl><media><video><samplecharacteristics><width>1920</width><height>1080</height></samplecharacteristics></video></media></file>
<filter><effect><parameter><parameterid>scale</parameterid><value>${scale}</value></parameter></effect></filter></clipitem>`;
const turnover = (...tracks) => file('t.xml', `<xmeml version="4"><sequence><name>s</name><rate><timebase>24</timebase></rate><media><video>
<format><samplecharacteristics><width>1920</width><height>1080</height></samplecharacteristics></format>
${tracks.map((t) => `<track>${t.join('')}</track>`).join('')}</video></media></sequence></xmeml>`);

/** One cut from `src`, with a reference file, and samplers that count their calls. */
function setup() {
  const src = file('A 0012.mov', 'original source');
  const reference = file('ref.mov', 'original reference');
  const db = path.join(dir, `${n++}.db`);
  const { snapshotId } = ingestXml(db, turnover([clip('a', src, 0, 10)]), { reel: 'R' });
  const picked = { conform: A, reference: A };
  const run = (extra = {}) => qcSnapshot(db, snapshotId, {
    referenceRef: 'ref', referencePath: reference, width: W, height: H,
    sampleConform: () => picked.conform, sampleReference: () => picked.reference, ...extra,
  });
  return { src, reference, db, snapshotId, picked, run };
}

test('unchanged files and settings reuse the verdict', async () => {
  const s = setup();
  assert.equal((await s.run()).scanned, 1);
  const again = await s.run();
  assert.deepEqual([again.scanned, again.cached], [0, 1]);
});

test('a replaced source file is looked at again', async () => {
  const s = setup();
  assert.equal((await s.run()).counts.MATCH, 1);
  fs.writeFileSync(s.src, 'a different source, same name', 'utf8');
  s.picked.conform = B;
  const r = await s.run();
  assert.equal(r.scanned, 1);
  assert.equal(r.stale, 1);
  assert.equal(r.counts.WRONG, 1);
});

test('a re-rendered reference under the same name is looked at again', async () => {
  const s = setup();
  await s.run();
  const t = fs.statSync(s.reference);
  fs.utimesSync(s.reference, t.atime, new Date(t.mtimeMs + 5000)); // same size, newer render
  assert.equal((await s.run()).scanned, 1);
});

test('every setting that can change the answer is part of the key', async () => {
  const s = setup();
  const mask = new Uint8Array(W * H).fill(1, 0, W);
  const variants = [
    {}, { maxShift: 4 }, { thresholds: { structure: 0.99 } }, { mask }, { refBlackLevel: 0.2 }, { refBlankFraction: 0.5 },
    { samplerSettings: { fps: 25 } }, { samplerSettings: { fps: 25, refOffset: 8 } },
    { mediaMap: { [path.basename(s.src)]: s.reference } }, { satisfiability: () => ({ sourceOnline: false }) },
  ];
  for (const v of variants) assert.equal((await s.run(v)).scanned, 1, JSON.stringify(Object.keys(v)));
  // The last settings are what is stored, so asking again with them is free.
  assert.equal((await s.run(variants.at(-1))).cached, 1);
});

test('the real samplers hand over every setting they used, defaults included', () => {
  const base = { seqW: 1920, seqH: 1080, hrW: 1920, hrH: 1080, tmpDir: dir, referenceMovie: '/r.mov' };
  const key = (o) => JSON.stringify(makeSamplers({ ...base, ...o }).settings);
  assert.equal(key({}), key({ fps: 24, refOffset: 0, decodeW: 1200, decodeH: 720 }));
  for (const o of [{ seqW: 1 }, { seqH: 1 }, { hrW: 1 }, { hrH: 1 }, { decodeW: 1 }, { decodeH: 1 }, { fps: 25 }, { refOffset: 1 }]) {
    assert.notEqual(key(o), key({}), JSON.stringify(o));
  }
});

test('a frame that could not be read is tried again, not remembered as a verdict', async () => {
  for (const missing of ['conform', 'reference']) {
    const s = setup();
    s.picked[missing] = null;
    const first = await s.run();
    assert.match(first.results[0].sample_note, /not stored|next run/);
    s.picked[missing] = A;
    const r = await s.run();
    assert.equal(r.scanned, 1, missing);
    assert.equal(r.counts.MATCH, 1, missing);
  }
});

test('verdicts stored without a reference name are found again and not duplicated', async () => {
  const s = setup();
  await s.run({ referenceRef: undefined });
  assert.equal((await s.run({ referenceRef: undefined })).cached, 1);
  writeVerdict(s.db, { snapshot_id: s.snapshotId, cut_index: 0, reference_ref: null, verdict: 'WRONG', category: 'conform' });
  const db = openStore(s.db);
  try {
    assert.equal(db.prepare('SELECT COUNT(*) n FROM qc_verdicts').get().n, 1);
  } finally {
    db.close();
  }
});

test('a store written before the key existed is read, and its verdicts are checked again', async () => {
  const s = setup();
  await s.run();
  const db = openStore(s.db);
  try {
    db.exec('ALTER TABLE qc_verdicts DROP COLUMN cache_key');
  } finally {
    db.close();
  }
  assert.equal(getVerdict(s.db, s.snapshotId, 0, 'ref').verdict, 'MATCH');
  assert.equal((await s.run()).scanned, 1);
  assert.equal((await s.run()).cached, 1);
});

test('two cuts at the same record frame keep their own verdicts across versions', async () => {
  const top = file('top.mov', 't');
  const bottom = file('bottom.mov', 'b');
  const db = path.join(dir, `${n++}.db`);
  const v1 = ingestXml(db, turnover([clip('a', bottom, 0, 10)], [clip('b', top, 0, 20)]), { label: 'v1' });
  const opts = { referenceRef: 'ref', width: W, height: H, sampleReference: () => A, sampleConform: (c) => (c.source_basename === path.basename(top) ? B : A) };
  await qcSnapshot(db, v1.snapshotId, opts);
  // v2 only changes the lower cut.
  const v2 = ingestXml(db, turnover([clip('a', bottom, 0, 11)], [clip('b', top, 0, 20)]), { label: 'v2' });
  const p = propagateVerdicts(db, v1.snapshotId, v2.snapshotId, 'ref');
  assert.equal(p.copied, 1);
  assert.equal(getVerdict(db, v2.snapshotId, 0, 'ref'), null);
  assert.equal(getVerdict(db, v2.snapshotId, 1, 'ref').verdict, 'WRONG');
  const r = await qcSnapshot(db, v2.snapshotId, opts);
  assert.deepEqual([r.cached, r.scanned], [1, 1]);
  // The way back names the lower cut's own values, not the upper one's.
  const plan = rollbackPlan(db, v2.snapshotId, v1.snapshotId);
  assert.equal(plan.changes.length, 1);
  assert.equal(plan.changes[0].source_basename, path.basename(bottom));
  assert.equal(plan.changes[0].target.oracle_source_frame, 10);
});

test('the same cut from a new place: the stored path follows, and the verdict is checked again', async () => {
  const s = setup();
  await s.run();
  const moved = path.join(fs.mkdtempSync(path.join(dir, 'moved-')), path.basename(s.src));
  fs.writeFileSync(moved, 'the full-size original', 'utf8');
  const again = ingestXml(s.db, turnover([clip('a', moved, 0, 10)]), { reel: 'R' });
  assert.equal(again.deduped, true);
  assert.equal(path.resolve(getSnapshot(s.db, s.snapshotId).cuts[0].source_path), path.resolve(moved));
  assert.equal((await s.run()).scanned, 1);
});

test('a freeze frame holds its source frame', () => {
  const win = { in: { start: 0, end: 24, junction: 0 }, out: null };
  const cut = { record_start: 0, record_end: 96, oracle_source_frame: 500, transition: win };
  assert.equal(pickQcFrame({ ...cut, speed: 0 }).sourceFrame, 500);
  assert.equal(pickQcFrame({ ...cut, speed: null, xml_in: 500, xml_out: 500 }).sourceFrame, 500);
  assert.equal(pickQcFrame({ ...cut, speed: 100 }).sourceFrame, 524);
});

test('two unrelated low-contrast pictures are a question for a person, not a MATCH', () => {
  const size = { width: W, height: H };
  for (const amp of [0.002, 0.005, 0.01]) {
    assert.equal(classifyCut(picture(0.4, 0.3, 0.5, amp), picture(1.9, 1.1, 0.5, amp), size).verdict, 'UNREADABLE', `amplitude ${amp}`);
  }
  // The same faint picture still matches, as does a dark grade of a bright one.
  assert.equal(classifyCut(picture(0.4, 0.3, 0.5, 0.01), picture(0.4, 0.3, 0.3, 0.008), size).verdict, 'MATCH');
  assert.equal(classifyCut(A, picture(0.4, 0.3, 0.06, 0.04), size).verdict, 'MATCH');
  assert.equal(classifyCut(A, B, size).verdict, 'WRONG');
});

test('finding a source frame by its picture never settles on a flat frame', async () => {
  const nearly = A.map((v, i) => 0.9 * v + 0.1 * B[i]);
  const at = async (f) => (f === 50 ? nearly : f < 40 ? new Float64Array(W * H).fill(0.2) : picture(0.4 + (f - 50) * 0.1, 0.3));
  const r = await locateByContent(A, at, 0, 80, { coarseStep: 1 });
  assert.equal(r.frame, 50);
  assert.equal(r.confidence, 'high');
});

test('a best frame at the edge of the search range is judged by its neighbours, not by itself', async () => {
  const at = async (f) => picture(0.4 + f * 0.05, 0.3);
  const r = await locateByContent(A, at, 0, 40, { coarseStep: 8 });
  assert.equal(r.frame, 0);
  assert.ok(r.margin > 0.04, `margin ${r.margin}`);
  assert.equal(r.confidence, 'high');
});
