/** Node 24+ opens databases with its built-in SQLite and never loads better-sqlite3 (issue #482). */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { spawnSync } from 'node:child_process';
import { BuiltinSqlite, builtinSqlite, prefersBuiltinSqlite } from '../server/sqlite.mjs';

const require = createRequire(import.meta.url);
const major = Number(process.versions.node.split('.')[0]);
const noBuiltin = !builtinSqlite() && 'this Node has no usable node:sqlite';
let Native = null;
// Loaded only below Node 24: there it is the backend, and the two are compared.
if (major < 24) { try { Native = require('better-sqlite3'); new Native(':memory:').close(); } catch { Native = null; } }
const backends = [...(noBuiltin ? [] : [['built-in', BuiltinSqlite]]), ...(Native ? [['better-sqlite3', Native]] : [])];

test('the built-in SQLite is chosen from Node 24 on, and only there', () => {
  assert.equal(prefersBuiltinSqlite(), major >= 24);
});

test('on Node 24+ opening every kind of database loads no native module', { skip: major < 24 && 'Node 24+ only' }, () => {
  const url = (f) => JSON.stringify(new URL(`../server/${f}`, import.meta.url).href);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sqlite-backend-'));
  const code = `
    import Module from 'node:module';
    const load = Module._load;
    Module._load = function (name, ...rest) { if (name === 'better-sqlite3') { console.log('LOADED better-sqlite3'); process.exit(3); } return load.call(this, name, ...rest); };
    const dir = process.argv[1];
    const { openStore } = await import(${url('lineage-db.mjs')});
    const { openProjectDb } = await import(${url('project-db.mjs')});
    const { loadSqlite } = await import(${url('db-patch.mjs')});
    const { capabilities, logCapabilities } = await import(${url('capabilities.mjs')});
    const { fairlightTool } = await import(${url('tools/fairlight.mjs')});
    openStore(dir + '/lineage.db').close();
    openProjectDb(dir + '/pipeline.db').close();
    new (loadSqlite())(':memory:').close();
    logCapabilities();
    await fairlightTool.handler({ action: 'read_buses_from_db', args: { dbPath: dir + '/lineage.db' } }).catch(() => {});
    console.log(JSON.stringify(capabilities().optional['better-sqlite3']));`;
  try {
    const r = spawnSync(process.execPath, ['--input-type=module', '-e', code, dir], { encoding: 'utf8' });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const entry = JSON.parse(r.stdout.trim().split('\n').at(-1));
    assert.equal(entry.available, true);
    assert.match(entry.provided_by, /node:sqlite/);
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
});

test('only capabilities.mjs loads better-sqlite3 directly', () => {
  const root = new URL('../server/', import.meta.url);
  const hits = fs.readdirSync(root, { recursive: true }).map(String).filter((f) => f.endsWith('.mjs'))
    .filter((f) => /(?:require|import)\(\s*['"]better-sqlite3|from ['"]better-sqlite3/.test(fs.readFileSync(new URL(f.split(path.sep).join('/'), root), 'utf8')));
  assert.deepEqual(hits, ['capabilities.mjs']);
});

for (const [name, Database] of backends) {
  const open = (t, file = ':memory:') => { const db = new Database(file); t.after(() => db.close()); return db; };

  test(`${name}: values come back the same way`, (t) => {
    const db = open(t);
    const one = (sql, ...args) => db.prepare(sql).get(...args);
    assert.deepEqual(one('SELECT 9223372036854775807 AS a'), { a: 2 ** 63 });
    assert.deepEqual(one('SELECT 7 AS a, 1.5 AS b, NULL AS c'), { a: 7, b: 1.5, c: null });
    assert.deepEqual(one('SELECT @a AS a', { a: 1, unused: 2 }), { a: 1 });
    assert.deepEqual(one('SELECT ? AS a, ? AS b', [1, 'x']), { a: 1, b: 'x' });
    assert.deepEqual(one('SELECT ? AS a', undefined), { a: null });
    assert.deepEqual(one("SELECT x'' AS a"), { a: Buffer.alloc(0) });
    assert.ok(Buffer.isBuffer(one('SELECT ? AS a', Buffer.from([0, 1, 255])).a));
    assert.deepEqual([...db.prepare('SELECT ? AS a UNION ALL SELECT 2').iterate(1)], [{ a: 1 }, { a: 2 }]);
    assert.equal(one('SELECT 1 AS a WHERE 0'), undefined);
    db.exec('CREATE TABLE t (a)');
    assert.equal(db.prepare('INSERT INTO t VALUES (?)').run(1).changes, 1);
    assert.equal(db.pragma('busy_timeout')[0].timeout, 5000);
    assert.equal(Object.getPrototypeOf(one('SELECT 1 AS a')), Object.prototype);
  });

  test(`${name}: deleting a row deletes the rows that depend on it, as in a Resolve Project.db`, (t) => {
    const db = open(t);
    db.exec(`CREATE TABLE p (id PRIMARY KEY);
      CREATE TABLE c (id, p REFERENCES p(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED);
      INSERT INTO p VALUES ('a'); INSERT INTO c VALUES ('x', 'a')`);
    db.prepare('DELETE FROM p WHERE id = ?').run('a');
    assert.deepEqual(db.prepare('SELECT * FROM c').all(), []);
    assert.throws(() => db.transaction(() => db.exec("INSERT INTO c VALUES ('y', 'gone')"))(), /FOREIGN KEY/);
    assert.deepEqual(db.prepare('SELECT * FROM c').all(), []);
    db.transaction(() => db.exec("INSERT INTO p VALUES ('b')"))();
    assert.equal(db.prepare('SELECT count(*) n FROM p').get().n, 1);
  });

  test(`${name}: a failed inner transaction undoes only its own rows`, (t) => {
    const db = open(t);
    db.exec('CREATE TABLE t (a)');
    const add = db.prepare('INSERT INTO t VALUES (?)');
    db.transaction(() => {
      add.run('outer');
      db.transaction(() => { add.run('kept'); db.transaction(() => add.run('deep'))(); })();
      assert.throws(() => db.transaction(() => { add.run('lost'); throw new Error('inner'); })(), /inner/);
      add.run('after');
    })();
    const kept = ['outer', 'kept', 'deep', 'after'];
    assert.deepEqual(db.prepare('SELECT a FROM t').all().map((r) => r.a), kept);
    assert.throws(() => db.transaction(() => { db.transaction(() => add.run('gone'))(); throw new Error('outer'); })(), /outer/);
    assert.deepEqual(db.prepare('SELECT a FROM t').all().map((r) => r.a), kept);
  });
}
