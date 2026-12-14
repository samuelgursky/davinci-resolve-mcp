/** color_trace hands a grade over only for a unique match, from the version that is
 * active, and never reads a retimed clip's in-point as a plain source frame. Databases
 * are built here; no Resolve, no library on this machine is read. */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { colorTraceTool, matchClips } from '../server/tools/color_trace.mjs';
import { readTimelineClips } from '../server/tools/project_read.mjs';
import { parseSeqContainerClips } from '../server/drp-timeline-clips.mjs';
import { describeRetime } from '../server/retime-window.mjs';
import { loadSqlite } from '../server/db-patch.mjs';

const require = createRequire(import.meta.url);
const { buildConstantSpeedTimemapKeyed, buildTimemap, identityTimemap } = require('../vendor/drp-format/media-timemap.js');

const P = '/media/A001C003.mov';
const clip = (o) => ({ itemId: o.itemId || `${o.name}|${o.start}`, trackType: 0, name: 'M', start: 0, duration: 100, sourceIn: 0, reel: '', mediaPath: P, poolId: null, gradeBody: 'g', ...o });
const constant = (speed, id = 'u1') => buildConstantSpeedTimemapKeyed({ speed, sourceFrames: 20000, fps: 24, uniqueId: id });

function makeDb(file, rows, versions = []) {
  const db = new (loadSqlite())(file);
  db.exec(`CREATE TABLE Sm2Timeline (Sm2Timeline_id TEXT, Name TEXT);
    CREATE TABLE Sm2Sequence (Sm2Sequence_id TEXT, Sm2Timeline_id TEXT);
    CREATE TABLE Sm2TiTrack (Sm2TiTrack_id TEXT, Sequence TEXT, Type INTEGER);
    CREATE TABLE Sm2MpMedia (Sm2MpMedia_id TEXT, UniqueMediaPoolItemId TEXT);
    CREATE TABLE Sm2TiItem (Sm2TiItem_id TEXT, Name TEXT, Start TEXT, Duration TEXT, MediaReelNumber TEXT, MediaStartTime TEXT,
      "In" TEXT, MediaFilePath TEXT, MediaRef TEXT, Sm2TiTrack_id TEXT, pLmVerTable TEXT, MediaTimemapBA BLOB);
    CREATE TABLE "ListMgt::LmVersionTable" ("ListMgt::LmVersionTable_id" TEXT, pActive TEXT);
    CREATE TABLE "ListMgt::LmVersion" ("ListMgt::LmVersion_id" TEXT, "ListMgt::LmVersionTable_id" TEXT, Name TEXT, HasCorrection TEXT, Body BLOB);
    INSERT INTO Sm2Timeline VALUES ('tl','CUT'); INSERT INTO Sm2Sequence VALUES ('sq','tl'); INSERT INTO Sm2TiTrack VALUES ('v1','sq',0);`);
  const item = db.prepare('INSERT INTO Sm2TiItem VALUES (?,?,?,?,?,?,?,?,?,?,?,?)');
  for (const r of rows) item.run(r.id, r.name || r.id, String(r.start ?? 0), String(r.duration ?? 48), '', '0', String(r.in ?? 0), r.path || P, null, 'v1', r.id, r.timemap || null);
  const table = db.prepare('INSERT INTO "ListMgt::LmVersionTable" VALUES (?,?)');
  for (const r of rows) table.run(r.id, r.active === undefined ? null : r.active);
  const version = db.prepare('INSERT INTO "ListMgt::LmVersion" VALUES (?,?,?,?,?)');
  for (const v of versions) version.run(v.id, v.item, v.name || v.id, v.corrected === false ? '0' : '1', Buffer.from(v.body || 'aa', 'hex'));
  db.close();
  return file;
}

function scratch(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'trace-safety-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}
const plan = (source, target, extra = {}) =>
  colorTraceTool.handler({ action: 'plan', args: { sourceProjectDb: source, sourceTimeline: 'CUT', targetProjectDb: target, targetTimeline: 'CUT', ...extra } });

test('a tie between two grades gets no .drx and is not ready', async (t) => {
  const dir = scratch(t);
  const src = makeDb(path.join(dir, 's.db'), [{ id: 'a', active: 'va' }, { id: 'b', start: 900, active: 'vb' }], [{ id: 'va', item: 'a', body: 'aa' }, { id: 'vb', item: 'b', body: 'bb' }]);
  const tgt = makeDb(path.join(dir, 't.db'), [{ id: 'x', start: 880 }]);
  const emitDir = path.join(dir, 'out');
  const r = await plan(src, tgt, { emitDir });
  assert.equal(r.matches[0].gradeApply.status, 'ambiguous');
  assert.equal(r.matches[0].ambiguous, true);
  assert.equal(r.summary.gradesReady, 0);
  assert.deepEqual(fs.readdirSync(emitDir), ['plan.json']);
});

test('control: a unique match is ready and its .drx is written', async (t) => {
  const dir = scratch(t);
  const src = makeDb(path.join(dir, 's.db'), [{ id: 'a', active: 'va' }, { id: 'b', in: 500, active: 'vb' }], [{ id: 'va', item: 'a' }, { id: 'vb', item: 'b', body: 'bb' }]);
  const tgt = makeDb(path.join(dir, 't.db'), [{ id: 'x', start: 880 }]);
  const r = await plan(src, tgt, { emitDir: path.join(dir, 'out') });
  assert.equal(r.matches[0].gradeApply.status, 'ready');
  assert.match(fs.readFileSync(r.matches[0].gradeApply.drxPath, 'utf8'), /<Body>aa<\/Body>/);
});

test('control: candidates that tie but carry the same grade are not ambiguous', () => {
  const [m] = matchClips([clip({ itemId: '1' }), clip({ itemId: '2', start: 900 })], [clip({ start: 880 })]);
  assert.equal(m.ambiguous, false);
});

test('two grades that both cover the target are ambiguous even when one covers a frame more', () => {
  const src = [clip({ itemId: '1', sourceIn: 0, gradeBody: 'a' }), clip({ itemId: '2', sourceIn: 11, gradeBody: 'b' })];
  const [m] = matchClips(src, [clip({ sourceIn: 10, duration: 80 })]);
  assert.equal(m.src.itemId, '1');
  assert.equal(m.ambiguous, true);
});

test('one shared frame is not the same shot', async (t) => {
  const dir = scratch(t);
  const src = makeDb(path.join(dir, 's.db'), [{ id: 'a', duration: 100, active: 'va' }], [{ id: 'va', item: 'a' }]);
  const tgt = makeDb(path.join(dir, 't.db'), [{ id: 'x', in: 99, duration: 100 }]);
  const r = await plan(src, tgt);
  assert.equal(r.matches[0].sourceOverlap.frames, 1);
  assert.equal(r.matches[0].gradeApply.status, 'partial-overlap');
});

test('control: a target extended past a short source shot is the same shot', async (t) => {
  const dir = scratch(t);
  const src = makeDb(path.join(dir, 's.db'), [{ id: 'a', in: 40, duration: 60, active: 'va' }], [{ id: 'va', item: 'a' }]);
  const tgt = makeDb(path.join(dir, 't.db'), [{ id: 'x', in: 0, duration: 200 }]);
  assert.equal((await plan(src, tgt)).matches[0].gradeApply.status, 'ready');
});

test('a grade on a version that is not active is never handed over', async (t) => {
  const dir = scratch(t);
  const tgt = makeDb(path.join(dir, 't.db'), [{ id: 'x' }]);
  const cases = [
    ['v2', [{ id: 'v1', item: 'a' }, { id: 'v2', item: 'a', corrected: false }], 'inactive-source-grade'],
    ['elsewhere', [{ id: 'v1', item: 'a' }], 'inactive-source-grade'],
    [undefined, [{ id: 'v1', item: 'a' }, { id: 'v2', item: 'a' }], 'active-version-unknown'],
    ['v2', [{ id: 'v1', item: 'a' }, { id: 'v2', item: 'a' }], 'ready'],
    [undefined, [{ id: 'v1', item: 'a' }], 'ready'], // its only version
  ];
  for (const [i, [active, versions, status]] of cases.entries()) {
    const src = makeDb(path.join(dir, `s${i}.db`), [{ id: 'a', active }], versions);
    assert.equal((await plan(src, tgt)).matches[0].gradeApply.status, status, `case ${i}`);
  }
});

test('the .drp reader applies the same rule', () => {
  const version = (id, ok) => `<Element><ListMgt::LmVersion DbId="${id}"><Name>${id}</Name><HasCorrection>${ok}</HasCorrection><Body>aa</Body></ListMgt::LmVersion></Element>`;
  const xml = (active, versions) => `<Sm2TiTrack DbId="t"><Type>0</Type><Sequence>s</Sequence><Items><Element><Sm2TiVideoClip DbId="c"><Name>n</Name><Start>0</Start><Duration>9</Duration><In>0</In>
    <MediaTimemapBA>${constant(0.5).toString('hex')}</MediaTimemapBA><pLmVerTable>${active ? `<pActive>${active}</pActive>` : ''}${versions}</pLmVerTable></Sm2TiVideoClip></Element></Items></Sm2TiTrack>`;
  const read = (active, versions) => parseSeqContainerClips(xml(active, versions), 's', { includeGrade: true })[0];
  assert.equal(read('v2', version('v1', 'true') + version('v2', 'false')).gradeActive, false);
  assert.equal(read('v1', version('v1', 'true') + version('v2', 'false')).gradeActive, true);
  assert.equal(read(null, version('v1', 'true') + version('v2', 'true')).gradeActive, null);
  assert.equal(read('v1', version('v1', 'true')).retime.speed, 0.5);
});

test('a retimed in-point is converted before it is compared with a plain one', () => {
  // At 50% speed a record in-point of 2000 shows source frame 1000.
  const half = describeRetime(constant(0.5));
  const retimed = [clip({ itemId: 'r', sourceIn: 2000, duration: 100, retime: half })];
  const wrong = matchClips(retimed, [clip({ sourceIn: 2000, name: 'other' })])[0];
  assert.notEqual(wrong.method, 'media-exact');
  assert.notEqual(wrong.method, 'media-overlap');
  const right = matchClips(retimed, [clip({ sourceIn: 1000, duration: 50, name: 'other' })])[0];
  assert.equal(right.method, 'media-overlap');
  assert.deepEqual(right.sourceOverlap, { frames: 50, fraction: 1 });
});

test('a speed ramp against a plain clip has no readable source range', () => {
  const ramp = describeRetime(buildTimemap({ keyframes: [{ recordSec: 2, sourceSec: 1 }, { recordSec: 4, sourceSec: 5 }], sourceDurationSec: 5, uniqueId: 'u' }));
  assert.equal(ramp.speed, null);
  const [m] = matchClips([clip({ itemId: 'r', retime: ramp })], [clip({ name: 'other' })]);
  assert.equal(m.method, 'media-only');
});

test('control: the same retime on both sides still matches exactly', () => {
  const [m] = matchClips([clip({ sourceIn: 2000, retime: describeRetime(constant(0.5, 'one')) })], [clip({ sourceIn: 2000, start: 7, retime: describeRetime(constant(0.5, 'two')) })]);
  assert.equal(m.method, 'media-exact');
});

test('an unretimed map is no retime; an unreadable one matches only itself', () => {
  assert.equal(describeRetime(null), null);
  assert.equal(describeRetime(identityTimemap(100, 24)), null);
  const junk = describeRetime(Buffer.from('00000001ff', 'hex'));
  assert.equal(junk.speed, null);
  assert.notEqual(junk.signature, describeRetime(Buffer.from('00000001fe', 'hex')).signature);
});

test('timeline clips carry the retime and no raw blob', (t) => {
  const dir = scratch(t);
  const db = makeDb(path.join(dir, 's.db'), [{ id: 'a', timemap: constant(0.5) }, { id: 'b', start: 9 }]);
  const [a, b] = readTimelineClips(db, 'CUT', 'video');
  assert.equal(a.retime.speed, 0.5);
  assert.equal(b.retime, null);
  assert.equal('timemap' in a, false);
});

test('a library folder that never answers does not hang a lookup by project name', async (t) => {
  const fsp = require('node:fs/promises');
  t.mock.method(fsp, 'readdir', () => new Promise(() => {}));
  const walked = t.mock.method(fs, 'readdirSync', () => []);
  const alive = setInterval(() => {}, 1000); // the deadline timer does not keep Node running
  try {
    await assert.rejects(
      () => colorTraceTool.handler({ action: 'plan', args: { sourceProjectName: 'No Such Show', sourceTimeline: 'A', targetProjectDb: '/x', targetTimeline: 'B' } }),
      /SKIPPED unresponsive root/,
    );
    assert.equal(walked.mock.callCount(), 0, 'no synchronous read of a folder that did not answer');
  } finally {
    clearInterval(alive);
  }
});

test('no tool looks a project up by name without the deadline', () => {
  const server = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'server');
  const offenders = [];
  for (const file of fs.readdirSync(server, { recursive: true }).map(String).filter((f) => f.endsWith('.mjs') && path.basename(f) !== 'db-patch.mjs')) {
    const text = fs.readFileSync(path.join(server, file), 'utf8');
    if (/import\s*\{[^}]*(?<!as )\bresolveDbPath\b[^}]*\}\s*from\s*'[^']*db-patch\.mjs'/.test(text)) offenders.push(file);
    if (/\b(DISK_DB_ROOT|PROJECT_LIBRARY_ROOT)\)/.test(text)) offenders.push(`${file} walks a library root itself`);
  }
  assert.deepEqual(offenders, [], 'use resolveResponsiveDbPath from db-patch.mjs');
});
