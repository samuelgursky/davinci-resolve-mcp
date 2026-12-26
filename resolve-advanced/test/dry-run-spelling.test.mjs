/**
 * `dryRun` has one meaning at the dispatch boundary, whichever way it is spelled, and a
 * Project.db writer never drops a key it does not know.
 *
 * Three project_db writers had no dryRun in their schema, and zod strips unknown keys, so
 * `dryRun: true` vanished and the write went ahead. The same stripping turns any misspelled
 * safety flag into silence. Writers now refuse unknown keys; dispatch folds `dry_run` into
 * `dryRun` and refuses values that disagree or are not clearly true or false.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import childProcess from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { TOOLS, callTool } from '../server/index.mjs';
import { normaliseDryRun } from '../server/dry-run.mjs';
import { subtitleSchemas } from '../server/subtitle-db.mjs';
import { retimeSchemas } from '../server/retime-db.mjs';
import { loadSqlite } from '../server/db-patch.mjs';

const require = createRequire(import.meta.url);
const Database = loadSqlite();
const tool = (name) => TOOLS.find((t) => t.name === name);
const sha = (file) => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const quit = (t) => t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: '' }));
const snapshots = (dir) => fs.readdirSync(dir).filter((n) => n.endsWith('.bak'));
const body = (res) => JSON.parse(res.content[0].text);

function projectDb(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dry-run-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const p = path.join(dir, 'Project.db');
  const db = new Database(p);
  db.exec(`CREATE TABLE Sm2MpFolder (Name TEXT, ColorTag TEXT);
    INSERT INTO Sm2MpFolder VALUES ('Master', NULL), ('Old', 'FOLDER_COLOR_NONE');
    CREATE TABLE Sm2MpMedia (Name TEXT, MarkIn INTEGER, MarkOut INTEGER);
    INSERT INTO Sm2MpMedia VALUES ('A001', 10, 20);`);
  db.close();
  return { dir, dbPath: p };
}

const WRITES = {
  rename_folder: { folder: 'Old', newName: 'New' },
  set_folder_color: { folder: 'Old', color: 'FOLDER_COLOR_BLUE' },
  set_clip_marks: { clip: 'A001', markIn: 1, markOut: 2 },
};

for (const [action, extra] of Object.entries(WRITES)) {
  for (const spelling of ['dryRun', 'dry_run']) {
    for (const value of [true, 'true', 1]) {
      test(`project_db ${action} with ${spelling}=${JSON.stringify(value)} writes nothing`, async (t) => {
        const { dir, dbPath } = projectDb(t);
        quit(t);
        const before = sha(dbPath);
        const res = await callTool(tool('project_db'), {
          action,
          args: { projectDb: dbPath, iConfirmProjectClosed: true, ...extra, [spelling]: value },
        });
        assert.equal(res.isError, undefined, res.content[0].text);
        assert.equal(body(res).dryRun, true);
        assert.equal(sha(dbPath), before);
        assert.deepEqual(snapshots(dir), []);
      });
    }
  }
}

test('project_db dry runs report what would change', async (t) => {
  const { dbPath } = projectDb(t);
  const run = async (action, args) => body(await callTool(tool('project_db'), { action, args: { projectDb: dbPath, dryRun: true, ...args } }));
  assert.deepEqual(
    (({ from, to }) => ({ from, to }))(await run('rename_folder', WRITES.rename_folder)),
    { from: 'Old', to: 'New' },
  );
  const color = await run('set_folder_color', WRITES.set_folder_color);
  assert.equal(color.before, 'FOLDER_COLOR_NONE');
  assert.equal(color.color, 'FOLDER_COLOR_BLUE');
  const marks = await run('set_clip_marks', WRITES.set_clip_marks);
  assert.deepEqual(marks.before, { markIn: 10, markOut: 20 });
  assert.deepEqual(marks.after, { markIn: 1, markOut: 2 });
});

test('control: dryRun false with the closed-project confirmation still writes', async (t) => {
  const { dir, dbPath } = projectDb(t);
  quit(t);
  for (const spelling of ['dryRun', 'dry_run']) {
    const res = await callTool(tool('project_db'), {
      action: 'set_folder_color',
      args: { projectDb: dbPath, iConfirmProjectClosed: true, folder: 'Old', color: `C_${spelling}`, [spelling]: 'false' },
    });
    assert.equal(res.isError, undefined, res.content[0].text);
    assert.equal(body(res).verified, true);
  }
  const db = new Database(dbPath, { readonly: true });
  assert.equal(db.prepare("SELECT ColorTag FROM Sm2MpFolder WHERE Name = 'Old'").get().ColorTag, 'C_dry_run');
  db.close();
  assert.equal(snapshots(dir).length, 2);
});

test('spellings that disagree, or values that are not true or false, are refused before anything runs', async (t) => {
  const { dir, dbPath } = projectDb(t);
  quit(t);
  const before = sha(dbPath);
  for (const flags of [
    { dryRun: false, dry_run: true },
    { dryRun: 'true', dry_run: 'false' },
    { dryRun: 'maybe' },
    { dry_run: 2 },
    { dryRun: '' },
    { dry_run: {} },
  ]) {
    const res = await callTool(tool('project_db'), {
      action: 'rename_folder',
      args: { projectDb: dbPath, iConfirmProjectClosed: true, ...WRITES.rename_folder, ...flags },
    });
    assert.equal(res.isError, true, JSON.stringify(flags));
    assert.match(res.content[0].text, /dry_?run/i);
  }
  assert.equal(sha(dbPath), before);
  assert.deepEqual(snapshots(dir), []);
});

test('normaliseDryRun folds the spellings and leaves other calls alone', () => {
  const plain = { a: 1 };
  assert.equal(normaliseDryRun(plain), plain);
  assert.deepEqual(normaliseDryRun({ a: 1, dry_run: 'yes' }), { a: 1, dryRun: true });
  assert.deepEqual(normaliseDryRun({ dryRun: 0, dry_run: 'off' }), { dryRun: false });
  assert.deepEqual(normaliseDryRun({ dryRun: null }), {});
});

/**
 * Every action that writes a Project.db, read from source by its call shape: a branch that
 * reaches one of the guarded write entry points, or a subtitle/retime table entry that takes
 * the closed-project confirmation. A new writer joins this list on its own.
 */
const WRITE_CALLS = /\b(withProjectDbWrite|requireClosed|requireResolveQuit|linkInProject|unlinkInProject)\(/;

function projectDbWriters() {
  const found = new Set();
  for (const t of TOOLS) {
    const file = fileURLToPath(new URL(`../server/tools/${t.name}.mjs`, import.meta.url));
    const source = fs.readFileSync(file, 'utf8');
    const parts = source.split(/if \(action === '/).slice(1);
    for (const part of parts) {
      const action = part.slice(0, part.indexOf("'"));
      if (WRITE_CALLS.test(part.split(/\n {4}\}\n/)[0])) found.add(`${t.name}.${action}`);
    }
  }
  for (const [action, schema] of Object.entries({ ...subtitleSchemas, ...retimeSchemas })) {
    if ('iConfirmProjectClosed' in schema.shape) found.add(`project_db.${action}`);
  }
  return [...found].sort();
}

test('the writer scan finds the known Project.db writers', () => {
  const writers = projectDbWriters();
  for (const known of ['project_db.rename_folder', 'project_db.set_subtitle_style', 'project_db.write_captions',
    'project_db.set_speed_ramp', 'fairlight.expand_buses', 'offline_ref.link_in_project']) {
    assert.ok(writers.includes(known), `${known} not found; the scan needs updating`);
  }
});

test('every Project.db writer refuses an unknown key instead of dropping it', async () => {
  for (const name of projectDbWriters()) {
    const [toolName, action] = name.split('.');
    const res = await callTool(tool(toolName), {
      action,
      args: { projectDb: '/nonexistent/Project.db', dbPath: '/nonexistent/Project.db', zzNotAKey: 1 },
    });
    assert.equal(res.isError, true, `${name} accepted an unknown key`);
    assert.match(res.content[0].text, /zzNotAKey/, `${name} did not name the unknown key: ${res.content[0].text}`);
  }
});

test('a writer with no dry-run path refuses dryRun rather than writing', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dry-run-fl-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  quit(t);
  const res = await callTool(tool('fairlight'), {
    action: 'restore',
    args: { dbPath: path.join(dir, 'Project.db'), backupPath: path.join(dir, 'x.blob'), timeline: 'T', iConfirmProjectClosed: true, dry_run: true },
  });
  assert.equal(res.isError, true);
  assert.match(res.content[0].text, /dryRun/);
});
