/**
 * pipeline dbPath is confined: it must sit inside an output root, and an existing file is
 * opened for writing only if it already carries the pipeline schema. openProjectDb switches a
 * file to WAL and adds its tables, so before this any SQLite file (a Resolve Project.db
 * included) named as dbPath was quietly changed.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { pipelineTool } from '../server/tools/pipeline.mjs';
import { OUTPUT_ROOT_ENV } from '../server/output-root.mjs';
import { loadSqlite } from '../server/db-patch.mjs';

const require = createRequire(import.meta.url);
const Database = loadSqlite();
const call = (action, args) => pipelineTool.handler({ action, args });
const sha = (file) => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');

function withRoot(fn) {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'pdb-root-')));
  const outside = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'pdb-outside-')));
  const saved = process.env[OUTPUT_ROOT_ENV];
  process.env[OUTPUT_ROOT_ENV] = root;
  return Promise.resolve()
    .then(() => fn({ root, outside }))
    .finally(() => {
      if (saved === undefined) delete process.env[OUTPUT_ROOT_ENV];
      else process.env[OUTPUT_ROOT_ENV] = saved;
      fs.rmSync(root, { recursive: true, force: true });
      fs.rmSync(outside, { recursive: true, force: true });
    });
}

function foreignSqlite(file) {
  // Stands in for a Resolve Project.db: a SQLite file with its own tables and no pipeline schema.
  const db = new Database(file);
  db.exec('CREATE TABLE SM_Project (id INTEGER PRIMARY KEY, name TEXT); INSERT INTO SM_Project (name) VALUES (\'p\');');
  db.close();
}

test('pipeline dbPath outside the output root is refused and nothing is created', () =>
  withRoot(async ({ outside }) => {
    const dbPath = path.join(outside, 'project.db');
    await assert.rejects(call('list_entities', { dbPath }), /outside the output root/);
    assert.equal(fs.existsSync(dbPath), false);
  }));

test('pipeline dbPath must be absolute', () =>
  withRoot(async () => {
    await assert.rejects(call('list_entities', { dbPath: 'project.db' }), /absolute/);
  }));

test('pipeline dbPath naming another SQLite file is refused and the file is unchanged', () =>
  withRoot(async ({ root }) => {
    const dbPath = path.join(root, 'Project.db');
    foreignSqlite(dbPath);
    const before = sha(dbPath);
    await assert.rejects(call('compile', { dbPath, specs: [] }), /without the pipeline schema/);
    assert.equal(sha(dbPath), before);
    assert.equal(fs.existsSync(`${dbPath}-wal`), false);
    const db = new Database(dbPath, { readonly: true });
    const tables = db.prepare("SELECT name FROM sqlite_master WHERE type = 'table'").all().map((r) => r.name);
    db.close();
    assert.deepEqual(tables, ['SM_Project']);
  }));

test('pipeline dbPath naming a file that is not SQLite is refused and the file is unchanged', () =>
  withRoot(async ({ root }) => {
    const dbPath = path.join(root, 'notes.txt');
    fs.writeFileSync(dbPath, 'not a database\n');
    const before = sha(dbPath);
    await assert.rejects(call('list_entities', { dbPath }), /refused/);
    assert.equal(sha(dbPath), before);
  }));

test('pipeline dbPath that is a symlink is refused', () =>
  withRoot(async ({ root, outside }) => {
    const victim = path.join(outside, 'Project.db');
    foreignSqlite(victim);
    const link = path.join(root, 'link.db');
    fs.symlinkSync(victim, link);
    await assert.rejects(call('list_entities', { dbPath: link }), /symbolic link/);
  }));

test('a new pipeline DB inside the root is created by compile, then reopened', () =>
  withRoot(async ({ root }) => {
    const dbPath = path.join(root, 'sub', 'project.db');
    fs.mkdirSync(path.dirname(dbPath));
    assert.equal((await call('compile', { dbPath, specs: [] })).count, 0);
    const again = await call('list_entities', { dbPath });
    assert.deepEqual(again.entities, []);
  }));
