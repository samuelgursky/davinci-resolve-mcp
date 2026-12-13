/** node-meta-db — DB-write path for node label/color, tested against a temp Project.db (no live Resolve).
 * Builds the minimal timeline→clip→LmVersion join with a REAL grade Body blob, then exercises the full
 * writer: project-closed gate → schema guard → join → surgical patch → UPDATE → read-back verify. This is
 * the offline proof of step 2's mechanism; the live close→patch→reopen on calibration is separate. */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import childProcess from 'node:child_process';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { setNodeLabelColorInProject, loadSqlite } from '../server/node-meta-db.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const HEX = fs.readFileSync(path.join(here, 'fixtures', 'color-warper.drx'), 'utf8').match(/<Body>([0-9a-f]+)<\/Body>/)[1];
let Database;
try {
  Database = loadSqlite();
} catch {
  /* better-sqlite3 absent */
}

function buildDb(p, extra) {
  const db = new Database(p);
  db.exec(`
 CREATE TABLE Sm2Timeline (Sm2Timeline_id INTEGER, Name TEXT);
 CREATE TABLE Sm2Sequence (Sm2Sequence_id INTEGER, Sm2Timeline_id INTEGER);
 CREATE TABLE Sm2TiTrack (Sm2TiTrack_id INTEGER, Sequence INTEGER, Type INTEGER);
 CREATE TABLE Sm2TiItem (Sm2TiItem_id TEXT, Name TEXT, Sm2TiTrack_id INTEGER, Start INTEGER, pLmVerTable INTEGER);
 CREATE TABLE "ListMgt::LmVersionTable" ("ListMgt::LmVersionTable_id" INTEGER, pActive TEXT);
 CREATE TABLE "ListMgt::LmVersion" ("ListMgt::LmVersion_id" TEXT, "ListMgt::LmVersionTable_id" INTEGER, HasCorrection TEXT, Body BLOB);
 INSERT INTO Sm2Timeline VALUES (1,'T');
 INSERT INTO Sm2Sequence VALUES (10,1);
 INSERT INTO Sm2TiTrack VALUES (100,10,0);
 INSERT INTO Sm2TiItem VALUES ('a','Clip A',100,0,500);
 INSERT INTO "ListMgt::LmVersionTable" VALUES (500,'v1');
 INSERT INTO "ListMgt::LmVersion" VALUES ('v1',500,'1', X'${HEX}');
 `);
  if (extra) db.exec(extra);
  db.close();
}

test('DB write: set label+color → read-back verifies', { skip: !Database && 'no better-sqlite3' }, async (t) => {
  // The write path checks that Resolve is quit; stub the process probe so the test
  // does not depend on whether Resolve happens to be running on this machine.
  t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: '' }));
  const p = path.join(os.tmpdir(), `nmdb-set-${Date.now()}.db`);
  buildDb(p);
  const r = await setNodeLabelColorInProject({ projectDb: p, timeline: 'T', label: 'Balance', color: 'Blue', iConfirmProjectClosed: true });
  assert.equal(r.verified, true);
  assert.equal(r.after.label, 'Balance');
  assert.equal(r.after.color, 'Blue');
  assert.equal(r.clip, 'Clip A');
  fs.rmSync(p, { force: true });
});

test('DB write: clear removes label+color', { skip: !Database && 'no better-sqlite3' }, async (t) => {
  // The write path checks that Resolve is quit; stub the process probe so the test
  // does not depend on whether Resolve happens to be running on this machine.
  t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: '' }));
  const p = path.join(os.tmpdir(), `nmdb-clr-${Date.now()}.db`);
  buildDb(p);
  await setNodeLabelColorInProject({ projectDb: p, timeline: 'T', label: 'X', color: 'Blue', iConfirmProjectClosed: true });
  const r = await setNodeLabelColorInProject({ projectDb: p, timeline: 'T', label: null, color: null, iConfirmProjectClosed: true });
  assert.equal(r.verified, true);
  assert.equal(r.after.color, null);
  assert.ok(!r.after.label);
  fs.rmSync(p, { force: true });
});

test('DB write: refuses when project-closed not confirmed', { skip: !Database && 'no better-sqlite3' }, async () => {
  const p = path.join(os.tmpdir(), `nmdb-gate-${Date.now()}.db`);
  buildDb(p);
  await assert.rejects(() => setNodeLabelColorInProject({ projectDb: p, timeline: 'T', color: 'Blue' }), /close the project/i);
  fs.rmSync(p, { force: true });
});

const SECOND_CLIP = `INSERT INTO Sm2TiItem VALUES ('b','Clip B',100,50,501);
 INSERT INTO "ListMgt::LmVersionTable" VALUES (501,'v2');
 INSERT INTO "ListMgt::LmVersion" VALUES ('v2',501,'1', X'${HEX}');`;

test('DB write: several graded clips need a clip; the named one alone is edited', { skip: !Database && 'no better-sqlite3' }, async (t) => {
  t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: '' }));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'nmdb-pick-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const p = path.join(dir, 'Project.db');
  buildDb(p, SECOND_CLIP);
  const bodies = () => {
    const db = new Database(p, { readonly: true });
    try { return db.prepare('SELECT lower(hex(Body)) b FROM "ListMgt::LmVersion" ORDER BY rowid').all().map((r) => r.b); } finally { db.close(); }
  };
  const before = bodies();
  const set = (extra) => setNodeLabelColorInProject({ projectDb: p, timeline: 'T', label: 'X', iConfirmProjectClosed: true, ...extra });
  await assert.rejects(set({}), /2 graded clips on timeline "T" — pass itemId: a \(Clip A\), b \(Clip B\)/);
  await assert.rejects(set({ itemId: 'zz' }), /no graded clip.*zz/);
  assert.deepEqual(bodies(), before);
  assert.equal((await set({ itemId: 'b' })).clip, 'Clip B');
  assert.equal(bodies()[0], before[0]);
  assert.notEqual(bodies()[1], before[1]);
  assert.equal((await set({ clip: 'Clip A' })).itemId, 'a');
});

test('DB write: a clip with several graded versions gets its active one edited', { skip: !Database && 'no better-sqlite3' }, async (t) => {
  t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: '' }));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'nmdb-ver-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const p = path.join(dir, 'Project.db');
  buildDb(p, `INSERT INTO "ListMgt::LmVersion" VALUES ('v9',500,'1', X'${HEX}'); UPDATE "ListMgt::LmVersionTable" SET pActive = 'v9';`);
  const r = await setNodeLabelColorInProject({ projectDb: p, timeline: 'T', label: 'X', iConfirmProjectClosed: true });
  assert.equal(r.version, 2);
});
