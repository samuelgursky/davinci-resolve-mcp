/**
 * Every Node writer of a Resolve Project.db goes through one guarded path
 * (db-patch.mjs withProjectDbWrite):
 *   project closed + Resolve process gone → schema guard on a read-only open →
 *   unique snapshot through SQLite's backup API (WAL included) → recheck → write.
 * Before, project_db and offline_ref took the caller's word that the project was closed
 * and copied the file to a fixed <db>.bak that the next patch overwrote; the fairlight
 * tool opened the database writable with no gate at all.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import childProcess from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { projectDbTool } from '../server/tools/project_db.mjs';
import { fairlightTool } from '../server/tools/fairlight.mjs';
import { linkInProject } from '../server/offline-ref-db.mjs';
import { loadSqlite } from '../server/db-patch.mjs';

const require = createRequire(import.meta.url);
const Database = loadSqlite();
const sha = (file) => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const RUNNING = process.platform === 'win32' ? '"Resolve.exe","123"\n' : '/opt/resolve/bin/resolve\n';
const quit = (t) => t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: '' }));
const running = (t) => t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: RUNNING }));
const snapshots = (dir) => fs.readdirSync(dir).filter((n) => n.endsWith('.bak')).sort();
const flBlob = Buffer.from(fs.readFileSync(new URL('./fixtures-r19-flmodel-seq-blob.hex', import.meta.url), 'utf8').trim(), 'hex');

function tmpDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pdb-guard-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function folderDb(dir) {
  const p = path.join(dir, 'Project.db');
  const db = new Database(p);
  db.exec('CREATE TABLE Sm2MpFolder (Name TEXT, ColorTag TEXT); INSERT INTO Sm2MpFolder VALUES (\'Master\', NULL), (\'Old\', NULL);');
  db.close();
  return p;
}

function fairlightDb(dir) {
  const p = path.join(dir, 'Project.db');
  const db = new Database(p);
  db.exec('CREATE TABLE Sm2Timeline (Sm2Timeline_id TEXT, Name TEXT); CREATE TABLE Sm2Sequence (Sm2Sequence_id TEXT, Sm2Timeline_id TEXT, FieldsBlob BLOB);');
  db.prepare('INSERT INTO Sm2Timeline VALUES (?,?), (?,?)').run('t1', 'Src', 't2', 'Dst');
  db.prepare('INSERT INTO Sm2Sequence VALUES (?,?,?), (?,?,?)').run('s1', 't1', flBlob, 's2', 't2', flBlob);
  db.close();
  return p;
}

const expandArgs = (dbPath, extra = {}) => ({
  dbPath, sourceTimeline: 'Src', targetTimeline: 'Dst',
  targetBuses: [{ name: 'Main 1', format: 'stereo', channels: 2 }, { name: 'Main 2', format: '5.1', channels: 6 }],
  ...extra,
});

test('fairlight expand_buses refuses while Resolve is running and writes nothing', async (t) => {
  const dir = tmpDir(t);
  const dbPath = fairlightDb(dir);
  const before = sha(dbPath);
  running(t);
  await assert.rejects(
    fairlightTool.handler({ action: 'expand_buses', args: expandArgs(dbPath, { iConfirmProjectClosed: true }) }),
    /QUIT Resolve/,
  );
  assert.equal(sha(dbPath), before);
  assert.equal(fs.existsSync(path.join(dir, '.fairlight-backup')), false);
  assert.deepEqual(snapshots(dir), []);
});

test('fairlight expand_buses needs iConfirmProjectClosed', async (t) => {
  const dir = tmpDir(t);
  const dbPath = fairlightDb(dir);
  const before = sha(dbPath);
  quit(t);
  await assert.rejects(fairlightTool.handler({ action: 'expand_buses', args: expandArgs(dbPath) }), /iConfirmProjectClosed/);
  assert.equal(sha(dbPath), before);
});

test('fairlight expand_buses with Resolve quit snapshots first, then writes', async (t) => {
  const dir = tmpDir(t);
  const dbPath = fairlightDb(dir);
  quit(t);
  const r = await fairlightTool.handler({ action: 'expand_buses', args: expandArgs(dbPath, { iConfirmProjectClosed: true }) });
  assert.equal(r.success, true);
  assert.ok(r.backup && fs.existsSync(r.backup), 'a whole-database snapshot is returned');
  const snap = new Database(r.backup, { readonly: true });
  const old = snap.prepare('SELECT FieldsBlob FROM Sm2Sequence WHERE Sm2Sequence_id = ?').get('s2');
  snap.close();
  assert.ok(Buffer.from(old.FieldsBlob).equals(flBlob), 'the snapshot holds the pre-write blob');
});

test('fairlight restore reads only a blob in the database folder\'s .fairlight-backup', async (t) => {
  const dir = tmpDir(t);
  const dbPath = fairlightDb(dir);
  const stray = path.join(dir, 'stray.blob');
  fs.writeFileSync(stray, Buffer.from('not a backup'));
  const before = sha(dbPath);
  quit(t);
  await assert.rejects(
    fairlightTool.handler({ action: 'restore', args: { dbPath, backupPath: stray, timeline: 'Dst', iConfirmProjectClosed: true } }),
    /backupPath refused/,
  );
  assert.equal(sha(dbPath), before);
});

test('two rename_folder calls leave two snapshots; the first holds the original', async (t) => {
  const dir = tmpDir(t);
  const dbPath = folderDb(dir);
  quit(t);
  const first = await projectDbTool.handler({ action: 'rename_folder', args: { projectDb: dbPath, folder: 'Old', newName: 'Mid', iConfirmProjectClosed: true } });
  const second = await projectDbTool.handler({ action: 'rename_folder', args: { projectDb: dbPath, folder: 'Mid', newName: 'New', iConfirmProjectClosed: true } });
  assert.equal(first.verified, true);
  assert.equal(second.verified, true);
  assert.notEqual(first.backup, second.backup);
  assert.equal(snapshots(dir).length, 2);
  const names = (file) => {
    const db = new Database(file, { readonly: true });
    try { return db.prepare('SELECT Name FROM Sm2MpFolder ORDER BY rowid').all().map((r) => r.Name); } finally { db.close(); }
  };
  assert.deepEqual(names(first.backup), ['Master', 'Old']);
  assert.deepEqual(names(second.backup), ['Master', 'Mid']);
});

test('rename_folder refuses while Resolve is running, even with the project-closed flag', async (t) => {
  const dir = tmpDir(t);
  const dbPath = folderDb(dir);
  const before = sha(dbPath);
  running(t);
  await assert.rejects(
    projectDbTool.handler({ action: 'rename_folder', args: { projectDb: dbPath, folder: 'Old', newName: 'X', iConfirmProjectClosed: true } }),
    /QUIT Resolve/,
  );
  assert.equal(sha(dbPath), before);
  assert.deepEqual(snapshots(dir), []);
});

test('a SQLite file that is not a Resolve Project.db is refused before any snapshot', async (t) => {
  const dir = tmpDir(t);
  const dbPath = path.join(dir, 'other.db');
  const db = new Database(dbPath);
  db.exec('CREATE TABLE notes (body TEXT)');
  db.close();
  const before = sha(dbPath);
  quit(t);
  await assert.rejects(
    projectDbTool.handler({ action: 'set_folder_color', args: { projectDb: dbPath, folder: 'Old', color: 'Blue', iConfirmProjectClosed: true } }),
    /refusing to patch/,
  );
  await assert.rejects(
    fairlightTool.handler({ action: 'import_template', args: { dbPath, template: {}, iConfirmProjectClosed: true } }),
    /refusing to patch/,
  );
  assert.equal(sha(dbPath), before);
  assert.deepEqual(snapshots(dir), []);
});

test('offline_ref link on a disk DB refuses while Resolve is running', async (t) => {
  const dir = tmpDir(t);
  const dbPath = path.join(dir, 'Project.db');
  const db = new Database(dbPath);
  db.exec('CREATE TABLE Sm2Timeline (Sm2Timeline_id TEXT, Name TEXT, OfflineClip TEXT, OfflineFrameOffset INTEGER); INSERT INTO Sm2Timeline VALUES (\'t1\', \'T\', NULL, 0);');
  db.close();
  const before = sha(dbPath);
  running(t);
  await assert.rejects(
    linkInProject({ projectDb: dbPath, timelineName: 'T', referenceDbId: 'ref-1', iConfirmProjectClosed: true }),
    /QUIT Resolve/,
  );
  assert.equal(sha(dbPath), before);
  assert.deepEqual(snapshots(dir), []);
});
