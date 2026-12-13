/**
 * Browsing a lineage sidecar or a pipeline database never changes or creates a file, and a
 * write refuses a SQLite file that belongs to something else, a Resolve Project.db included.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import childProcess from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadSqlite } from '../server/db-patch.mjs';
import { conformTool } from '../server/tools/conform.mjs';
import { pipelineTool } from '../server/tools/pipeline.mjs';
import { getVerdict, ingestXml, listVerdicts, writeVerdict } from '../server/lineage-db.mjs';
import { OUTPUT_ROOT_ENV } from '../server/output-root.mjs';

const Database = loadSqlite();
const FIXTURE = fileURLToPath(new URL('./fixtures/E107_resolve_fades.xml', import.meta.url));
const BRIDGE = fileURLToPath(new URL('../scripts/panel-bridge.mjs', import.meta.url));
const sha = (file) => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const snapshot = (args) => conformTool.handler({ action: 'snapshot', args });

function tmpDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lineage-ro-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}
function projectDb(dir) {
  const file = path.join(dir, 'Project.db');
  const db = new Database(file);
  db.exec("CREATE TABLE Sm2Timeline (Sm2Timeline_id TEXT, Name TEXT); INSERT INTO Sm2Timeline VALUES ('t1','T');");
  db.close();
  return file;
}
const READS = {
  list: {}, show: { snapshotId: 'x' }, diff: { aId: 'x', bId: 'y' }, rollback_plan: { currentId: 'x', targetId: 'y' },
};

test('lineage reads refuse another SQLite file and leave it, and its folder, unchanged', async (t) => {
  const dir = tmpDir(t);
  const file = projectDb(dir);
  const before = sha(file);
  for (const [op, args] of Object.entries(READS)) {
    await assert.rejects(snapshot({ op, lineageDb: file, ...args }), /not a lineage database/, op);
  }
  assert.throws(() => listVerdicts(file, 'x'), /not a lineage database/);
  assert.throws(() => getVerdict(file, 'x', 0, 'r'), /not a lineage database/);
  assert.equal(sha(file), before);
  assert.deepEqual(fs.readdirSync(dir), ['Project.db']);
});

test('lineage reads of a path with no file refuse and create nothing', async (t) => {
  const dir = tmpDir(t);
  for (const [op, args] of Object.entries(READS)) {
    await assert.rejects(snapshot({ op, lineageDb: path.join(dir, 'none.db'), ...args }), /not found/, op);
  }
  assert.deepEqual(fs.readdirSync(dir), []);
});

test('lineage writes refuse another SQLite file unchanged', async (t) => {
  const dir = tmpDir(t);
  const file = projectDb(dir);
  const before = sha(file);
  await assert.rejects(snapshot({ op: 'ingest_xml', lineageDb: file, xmlPath: FIXTURE }), /not a lineage database/);
  assert.throws(() => writeVerdict(file, { snapshot_id: 'x', cut_index: 0, reference_ref: 'r', verdict: 'MATCH', category: 'c' }), /not a lineage database/);
  assert.equal(sha(file), before);
});

test('a sidecar is still created by ingest, then listed, shown and diffed without changing it', async (t) => {
  const dir = tmpDir(t);
  const file = path.join(dir, 'lineage.db');
  const { snapshotId } = ingestXml(file, FIXTURE, { reel: 'R1', now: 't' });
  writeVerdict(file, { snapshot_id: snapshotId, cut_index: 0, reference_ref: 'r', verdict: 'MATCH', category: 'c' });
  const before = sha(file);
  assert.equal((await snapshot({ op: 'list', lineageDb: file })).snapshots.length, 1);
  assert.equal((await snapshot({ op: 'show', lineageDb: file, snapshotId })).cuts.length, 2);
  assert.equal((await snapshot({ op: 'diff', lineageDb: file, aId: snapshotId, bId: snapshotId })).identical, true);
  assert.equal(listVerdicts(file, snapshotId).length, 1);
  assert.equal(getVerdict(file, snapshotId, 0, 'r').verdict, 'MATCH');
  assert.equal(sha(file), before);
});

test('a sidecar older than cuts.speed can be browsed without being migrated', async (t) => {
  const file = path.join(tmpDir(t), 'old.db');
  const { snapshotId } = ingestXml(file, FIXTURE, { reel: 'R1', now: 't' });
  const db = new Database(file);
  db.exec('ALTER TABLE cuts DROP COLUMN speed; ALTER TABLE cuts DROP COLUMN is_compound;');
  db.close();
  const before = sha(file);
  assert.equal((await snapshot({ op: 'show', lineageDb: file, snapshotId })).cuts.length, 2);
  assert.equal(sha(file), before);
});

test('the panel bridge lists a sidecar, and refuses a Project.db without touching it', (t) => {
  const dir = tmpDir(t);
  const file = projectDb(dir);
  const before = sha(file);
  const list = (lineageDb) => JSON.parse(childProcess.spawnSync(process.execPath, [BRIDGE, 'lineage', 'list', JSON.stringify({ lineageDb })], { encoding: 'utf8' }).stdout);
  assert.equal(list(file).success, false);
  assert.equal(sha(file), before);
  const sidecar = path.join(dir, 'lineage.db');
  ingestXml(sidecar, FIXTURE, { reel: 'R1', now: 't' });
  assert.equal(list(sidecar).result.snapshots.length, 1);
});

test('pipeline reads create and change nothing; compile creates the database they then read', async (t) => {
  const dir = tmpDir(t);
  const saved = process.env[OUTPUT_ROOT_ENV];
  process.env[OUTPUT_ROOT_ENV] = dir;
  t.after(() => { if (saved === undefined) delete process.env[OUTPUT_ROOT_ENV]; else process.env[OUTPUT_ROOT_ENV] = saved; });
  const dbPath = path.join(dir, 'pipeline.db');
  const reads = {
    list_entities: {}, get_entity: { slug: 's' }, ancestry: { slug: 's' }, drift: {}, get_run: { runId: 'r' },
    list_runs: { episodeSlug: 'e' }, provenance: { episodeSlug: 'e' },
  };
  for (const [action, args] of Object.entries(reads)) {
    await assert.rejects(pipelineTool.handler({ action, args: { dbPath, ...args } }), /no pipeline DB/, action);
  }
  assert.deepEqual(fs.readdirSync(dir), []);
  await pipelineTool.handler({ action: 'compile', args: { dbPath, specs: [] } });
  const before = sha(dbPath);
  for (const [action, args] of Object.entries(reads)) await pipelineTool.handler({ action, args: { dbPath, ...args } });
  assert.equal(sha(dbPath), before);
});
