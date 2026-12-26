/**
 * A Project.db write is all or nothing, and it edits the row that was asked for.
 *
 * Each writer runs in withProjectDbWrite's one transaction, so a process killed between two
 * UPDATEs leaves the database as it was; Resolve is checked again after the snapshot; and a
 * name that fits several rows is refused instead of settling on the first.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import childProcess from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { loadSqlite, withProjectDbWrite } from '../server/db-patch.mjs';
import { drxTool } from '../server/tools/drx.mjs';
import { projectDbTool } from '../server/tools/project_db.mjs';
import { conformTool } from '../server/tools/conform.mjs';
import { fairlightTool } from '../server/tools/fairlight.mjs';
import { linkInProject, unlinkInProject } from '../server/offline-ref-db.mjs';
import { locateReverseClip, writeReverseClip } from '../server/reverse-clip-db.mjs';

// A machine can carry its own database password (GitHub's Windows machines do); none of these tests use it.
delete process.env.PGPASSWORD;

const require = createRequire(import.meta.url);
const { identityTimemap } = require('../vendor/drp-format/media-timemap.js');
const Database = loadSqlite();
const SERVER = fileURLToPath(new URL('../server/', import.meta.url));
const RUNNING = process.platform === 'win32' ? '"Resolve.exe","123"\n' : '/opt/resolve/bin/resolve\n';
const quit = (t) => t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: '' }));
const CLOSED = { iConfirmProjectClosed: true };
const projectDb = (action, args) => projectDbTool.handler({ action, args });

function makeDb(t, build) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pdb-atomic-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'Project.db');
  const db = new Database(file);
  try { build(db); } finally { db.close(); }
  return file;
}
function rows(file, sql) {
  const db = new Database(file, { readonly: true });
  try { return db.prepare(sql).all(); } finally { db.close(); }
}
const snapshots = (file) => fs.readdirSync(path.dirname(file)).filter((n) => n.endsWith('.bak'));

// ── killed between two updates ─────────────────────────────────────────────

/** Run one tool call in its own process, killed as its second UPDATE is about to run. */
function killAtSecondUpdate(tool, call) {
  const url = (p) => JSON.stringify(pathToFileURL(path.join(SERVER, p)).href);
  const script = `
    import cp from 'node:child_process';
    cp.spawnSync = () => ({ status: 0, stdout: '' });
    const { loadSqlite } = await import(${url('db-patch.mjs')});
    const proto = loadSqlite().prototype;
    const prepare = proto.prepare;
    let updates = 0;
    proto.prepare = function (sql) {
      const stmt = prepare.call(this, sql);
      if (!/^\\s*UPDATE/i.test(sql)) return stmt;
      return { run: (...args) => {
        if (++updates === 2) process.kill(process.pid, 'SIGKILL');
        return stmt.run(...args);
      } };
    };
    const mod = await import(${url(`tools/${tool}.mjs`)});
    const call = JSON.parse(process.argv.at(-1));
    await Object.values(mod).find((v) => v && v.handler).handler(call);
    console.log('finished');`;
  const r = childProcess.spawnSync(process.execPath, ['--input-type=module', '-e', script, JSON.stringify(call)], { encoding: 'utf8' });
  assert.equal(r.stdout.includes('finished'), false, 'the call must not survive its second UPDATE');
  assert.doesNotMatch(r.stderr, /Error/, 'the child must die by the kill, not by an error');
}

const REVERSE_ROWS = 'SELECT Sm2TiItem_id id, "In" inv, hex(MediaTimemapBA) blob FROM Sm2TiItem ORDER BY id';
const reverseDb = (t, extra = () => {}) => makeDb(t, (db) => {
  db.exec(`CREATE TABLE Sm2Timeline (Sm2Timeline_id TEXT, Name TEXT, Sequence TEXT);
    CREATE TABLE Sm2TiTrack (Sm2TiTrack_id TEXT, Sequence TEXT);
    CREATE TABLE Sm2TiItem (Sm2TiItem_id TEXT, "In" TEXT, Start TEXT, MediaTimemapBA BLOB, Sm2TiTrack_id TEXT, MediaFilePath TEXT);
    INSERT INTO Sm2Timeline VALUES ('tl1','REEL','sqA');
    INSERT INTO Sm2TiTrack VALUES ('tr1','sqA');`);
  const ins = db.prepare('INSERT INTO Sm2TiItem VALUES (?,?,?,?,?,?)');
  ins.run('item1', '35414', '0', Buffer.alloc(9), 'tr1', '/m/A01.mov');
  ins.run('item2', '35427', '0', Buffer.alloc(660, 7), 'trX', '/m/A01.mov');
  extra(db);
});
const fixArgs = (file, extra = {}) => ({
  projectDb: file, timelineId: 'tl1', mediaPathContains: 'A01', mode: 'fix', itemId: 'item1', targetFrame: 100, ...CLOSED, ...extra,
});

test('fix_reverse_clip killed between its two updates leaves the database unchanged', (t) => {
  const file = reverseDb(t);
  const before = rows(file, REVERSE_ROWS);
  killAtSecondUpdate('conform', { action: 'fix_reverse_clip', args: fixArgs(file) });
  assert.deepEqual(rows(file, REVERSE_ROWS), before);
});

async function scatteredBody() {
  const call = (action, args) => drxTool.handler({ action, args });
  const merged = await call('merge', {
    baseContent: (await call('generate', { gradeParams: { saturation: 60, label: 'A' } })).content,
    newNodes: [{ label: 'B', params: { contrast: 1.2 } }],
  });
  const moved = await call('relayout', { content: merged.content || merged.drxContent, positions: [[500, 300], [770, 40]] });
  return Buffer.from(moved.content.match(/<Body>([0-9a-fA-F]+)<\/Body>/)[1], 'hex');
}
const VERSION_ROWS = 'SELECT "ListMgt::LmVersion_id" id, hex(Body) body FROM "ListMgt::LmVersion" ORDER BY id';
const relayoutDb = async (t) => {
  const body = await scatteredBody();
  return makeDb(t, (db) => {
    db.exec('CREATE TABLE "ListMgt::LmVersion" ("ListMgt::LmVersion_id" TEXT PRIMARY KEY, HasCorrection INTEGER, Body BLOB)');
    for (const id of ['v1', 'v2', 'v3']) db.prepare('INSERT INTO "ListMgt::LmVersion" VALUES (?,1,?)').run(id, body);
  });
};

test('relayout_node_graphs killed between two rows leaves every row unchanged', async (t) => {
  const file = await relayoutDb(t);
  const before = rows(file, VERSION_ROWS);
  killAtSecondUpdate('project_db', { action: 'relayout_node_graphs', args: { projectDb: file, ...CLOSED } });
  assert.deepEqual(rows(file, VERSION_ROWS), before);
});

test('relayout_node_graphs: an error on a later row rolls the earlier rows back; without it all are written', async (t) => {
  quit(t);
  const file = await relayoutDb(t);
  const before = rows(file, VERSION_ROWS);
  const alter = (sql) => { const db = new Database(file); db.exec(sql); db.close(); };
  alter(`CREATE TRIGGER stop BEFORE UPDATE ON "ListMgt::LmVersion" WHEN NEW."ListMgt::LmVersion_id" = 'v3' BEGIN SELECT RAISE(ABORT, 'disk trouble'); END;`);
  await assert.rejects(projectDb('relayout_node_graphs', { projectDb: file, ...CLOSED }), /disk trouble/);
  assert.deepEqual(rows(file, VERSION_ROWS), before);
  alter('DROP TRIGGER stop');
  const r = await projectDb('relayout_node_graphs', { projectDb: file, ...CLOSED });
  assert.equal(r.relaidOut, 3);
  assert.ok(rows(file, VERSION_ROWS).every((row, i) => row.body !== before[i].body));
});

// ── the shared write path ──────────────────────────────────────────────────

const noteDb = (t) => makeDb(t, (db) => db.exec("CREATE TABLE Sm2T (id TEXT, v TEXT); INSERT INTO Sm2T VALUES ('a','old')"));
const NOTE_GUARD = { table: 'Sm2T', column: 'v', label: 'note' };
const setNote = (value, verified = true) => async (db) => {
  db.prepare('UPDATE Sm2T SET v = ?').run(value);
  await new Promise((resolve) => { setTimeout(resolve, 20); });
  return { seen: value, verified };
};

test('a write whose read-back does not verify is rolled back and reported', async (t) => {
  quit(t);
  const file = noteDb(t);
  await assert.rejects(withProjectDbWrite(file, CLOSED, NOTE_GUARD, setNote('new', false)), /read-back/);
  assert.equal(rows(file, 'SELECT v FROM Sm2T')[0].v, 'old');
  const ok = await withProjectDbWrite(file, CLOSED, NOTE_GUARD, setNote('new'));
  assert.equal(ok.verified, true);
  assert.equal(rows(file, 'SELECT v FROM Sm2T')[0].v, 'new');
});

test('two writes at once both land, and the second snapshot holds the first write', async (t) => {
  quit(t);
  const file = noteDb(t);
  const [first, second] = await Promise.all(['one', 'two'].map((v) => withProjectDbWrite(file, CLOSED, NOTE_GUARD, setNote(v))));
  assert.equal(rows(first.backup, 'SELECT v FROM Sm2T')[0].v, 'old');
  assert.equal(rows(second.backup, 'SELECT v FROM Sm2T')[0].v, 'one');
  assert.equal(rows(file, 'SELECT v FROM Sm2T')[0].v, 'two');
});

test('another program holding the database refuses the write; the next one works', async (t) => {
  quit(t);
  const file = noteDb(t);
  const other = new Database(file);
  other.exec('BEGIN IMMEDIATE');
  await assert.rejects(withProjectDbWrite(file, CLOSED, NOTE_GUARD, setNote('new')), /locked/);
  other.exec('ROLLBACK');
  other.close();
  assert.equal((await withProjectDbWrite(file, CLOSED, NOTE_GUARD, setNote('new'))).seen, 'new');
});

// ── fix_reverse_clip ───────────────────────────────────────────────────────

test('fix_reverse_clip refuses while Resolve runs, or when that cannot be told', async (t) => {
  const file = reverseDb(t);
  const before = rows(file, REVERSE_ROWS);
  const probe = t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: RUNNING }));
  await assert.rejects(conformTool.handler({ action: 'fix_reverse_clip', args: fixArgs(file) }), /QUIT Resolve/);
  probe.mock.mockImplementation(() => ({ error: new Error('no ps') }));
  await assert.rejects(conformTool.handler({ action: 'fix_reverse_clip', args: fixArgs(file) }), /Cannot verify/);
  assert.deepEqual(rows(file, REVERSE_ROWS), before);
});

test('fix_reverse_clip refuses a blob source that is not there instead of erasing the retime', async (t) => {
  quit(t);
  const file = reverseDb(t);
  const before = rows(file, REVERSE_ROWS);
  await assert.rejects(writeReverseClip({ projectDb: file, itemId: 'item1', setIn: 5, restoreBlobFromItemId: 'gone', ...CLOSED }), /gone/);
  assert.deepEqual(rows(file, REVERSE_ROWS), before);
});

test('locating a reversed clip needs one exact timeline', async (t) => {
  const file = reverseDb(t, (db) => db.exec("INSERT INTO Sm2Timeline VALUES ('tl2','REEL','sqB'),('tl3','Other','sqC')"));
  await assert.rejects(locateReverseClip({ projectDb: file, timelineName: 'REEL', mediaPathContains: 'A01' }), /multiple timelines named "REEL"/);
  await assert.rejects(locateReverseClip({ projectDb: file, mediaPathContains: 'A01' }), /timelineId or timelineName/);
  const r = await locateReverseClip({ projectDb: file, timelineId: 'tl1', mediaPathContains: 'A01' });
  assert.deepEqual(r.candidates.map((c) => c.id), ['item1']);
});

// ── set_speed_ramp ─────────────────────────────────────────────────────────

const FPS = 30;
function rampDb(t, { timelines = [['tl1', 'One'], ['tl2', 'Two']], tracks, vector = null } = {}) {
  return makeDb(t, (db) => {
    const fps = Buffer.alloc(8); fps.writeDoubleLE(FPS, 0);
    db.exec(`CREATE TABLE Sm2TiItem (Sm2TiItem_id TEXT, Name TEXT, Start TEXT, Duration TEXT, MediaTimemapBA BLOB, "In" TEXT, Sm2TiTrack_id TEXT);
      CREATE TABLE Sm2TiTrack (Sm2TiTrack_id TEXT, Sequence TEXT, Type INTEGER);
      CREATE TABLE Sm2Sequence (Sm2Sequence_id TEXT, Sm2Timeline_id TEXT, FrameRate BLOB);
      CREATE TABLE Sm2Timeline (Sm2Timeline_id TEXT, Name TEXT);`);
    for (const [id, name] of timelines) {
      db.prepare('INSERT INTO Sm2Timeline VALUES (?,?)').run(id, name);
      db.prepare('INSERT INTO Sm2Sequence VALUES (?,?,?)').run(`sq-${id}`, id, fps);
      for (const track of tracks || [`v-${id}`]) {
        db.prepare('INSERT INTO Sm2TiTrack VALUES (?,?,0)').run(track, `sq-${id}`);
        db.prepare('INSERT INTO Sm2TiItem VALUES (?,?,?,?,?,?,?)').run(`clip-${track}`, `clip-${track}`, '0', '300', identityTimemap(300, FPS), '0', track);
      }
    }
    if (vector) {
      db.exec('CREATE TABLE Sm2SequenceContainer_Sm2TiTrack (DbOwner TEXT, DbAssociate TEXT, DbPropertyName TEXT, DbIndex INTEGER)');
      vector.forEach((track, i) => db.prepare("INSERT INTO Sm2SequenceContainer_Sm2TiTrack VALUES ('c',?,'VideoTrackVec',?)").run(track, i));
    }
  });
}
const segments = [{ durationFrames: 30, speed: 1 }, { durationFrames: 60, speed: 0.5 }];
const ramp = (file, args) => projectDb('set_speed_ramp', { projectDb: file, segments, ...args });
const DURATIONS = 'SELECT Sm2TiItem_id id, Duration d FROM Sm2TiItem ORDER BY id';

test('set_speed_ramp needs an item id or one exact timeline', async (t) => {
  const file = rampDb(t);
  await assert.rejects(ramp(file, { dryRun: true }), /itemId.*timeline/);
  const same = rampDb(t, { timelines: [['tl1', 'One'], ['tl2', 'One']] });
  await assert.rejects(ramp(same, { timeline: 'One', dryRun: true }), /multiple timelines named "One"/);
  assert.equal((await ramp(file, { timeline: 'Two', dryRun: true })).item.id, 'clip-v-tl2');
  assert.equal((await ramp(same, { itemId: 'clip-v-tl2', dryRun: true })).item.id, 'clip-v-tl2');
  await assert.rejects(ramp(file, { itemId: 'clip-v-tl2', timeline: 'One', dryRun: true }), /is on timeline "Two"/);
});

test('set_speed_ramp counts V1 in Resolve\'s track order, and refuses when the order is unknown', async (t) => {
  const timelines = [['tl1', 'One']];
  const ordered = rampDb(t, { timelines, tracks: ['b', 'a'], vector: ['a', 'b'] });
  assert.equal((await ramp(ordered, { timeline: 'One', track: 1, dryRun: true })).item.id, 'clip-a');
  const emptyV1 = rampDb(t, { timelines, tracks: ['a', 'b'], vector: ['a', 'b'] });
  const db = new Database(emptyV1);
  db.exec("DELETE FROM Sm2TiItem WHERE Sm2TiTrack_id = 'a'");
  db.close();
  await assert.rejects(ramp(emptyV1, { timeline: 'One', track: 1, dryRun: true }), /no video item 0 on V1/);
  assert.equal((await ramp(emptyV1, { timeline: 'One', track: 2, dryRun: true })).item.id, 'clip-b');
  const unknown = rampDb(t, { timelines, tracks: ['b', 'a'] });
  await assert.rejects(ramp(unknown, { timeline: 'One', track: 1, dryRun: true }), /track order.*itemId/);
  assert.equal((await ramp(unknown, { itemId: 'clip-a', dryRun: true })).item.id, 'clip-a');
});

test('set_speed_ramp refuses when Resolve starts during the snapshot; with Resolve quit it writes one clip', async (t) => {
  const file = rampDb(t);
  const before = rows(file, DURATIONS);
  let checks = 0;
  const probe = t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: ++checks === 1 ? '' : RUNNING }));
  await assert.rejects(ramp(file, { itemId: 'clip-v-tl1', ...CLOSED }), /QUIT Resolve/);
  assert.deepEqual(rows(file, DURATIONS), before);
  probe.mock.mockImplementation(() => ({ status: 0, stdout: '' }));
  const r = await ramp(file, { itemId: 'clip-v-tl1', ...CLOSED });
  assert.equal(r.backupPath, r.backup);
  assert.deepEqual(rows(r.backup, DURATIONS), before);
  assert.deepEqual(rows(file, DURATIONS), [{ id: 'clip-v-tl1', d: '90' }, { id: 'clip-v-tl2', d: '300' }]);
});

// ── offline_ref on a disk database ─────────────────────────────────────────

test('offline_ref links only a reference clip that exists and is the only one of its name', async (t) => {
  quit(t);
  const file = makeDb(t, (db) => db.exec(`
    CREATE TABLE Sm2Timeline (Sm2Timeline_id TEXT, Name TEXT, OfflineClip TEXT, OfflineFrameOffset INTEGER);
    CREATE TABLE Sm2MpMedia (Sm2MpMedia_id TEXT, Name TEXT);
    INSERT INTO Sm2Timeline VALUES ('t1','T',NULL,0);
    INSERT INTO Sm2MpMedia VALUES ('m1','ref.mov'),('m2','twice.mov'),('m3','twice.mov');`));
  const link = (ref) => linkInProject({ projectDb: file, timelineName: 'T', ...ref, ...CLOSED });
  const linked = () => rows(file, 'SELECT OfflineClip c FROM Sm2Timeline')[0].c;
  await assert.rejects(link({ referenceDbId: 'nope' }), /nope/);
  await assert.rejects(link({ referenceName: 'twice.mov' }), /multiple.*twice\.mov.*m2, m3/);
  assert.equal(linked(), null);
  assert.equal((await link({ referenceName: '/elsewhere/ref.mov' })).verified, true);
  assert.equal(linked(), 'm1');
  assert.equal((await link({ referenceDbId: 'm2' })).linkedTo, 'm2');
  assert.equal((await unlinkInProject({ projectDb: file, timelineId: 't1', ...CLOSED })).verified, true);
  assert.equal(linked(), null);
});

// ── Fairlight ──────────────────────────────────────────────────────────────

test('Fairlight writers refuse a timeline name that fits two timelines', async (t) => {
  quit(t);
  const blob = Buffer.from(fs.readFileSync(new URL('./fixtures-r19-flmodel-seq-blob.hex', import.meta.url), 'utf8').trim(), 'hex');
  const file = makeDb(t, (db) => {
    db.exec('CREATE TABLE Sm2Timeline (Sm2Timeline_id TEXT, Name TEXT); CREATE TABLE Sm2Sequence (Sm2Sequence_id TEXT, Sm2Timeline_id TEXT, FieldsBlob BLOB);');
    [['t1', 'Src'], ['t2', 'Dup'], ['t3', 'Dup']].forEach(([id, name]) => {
      db.prepare('INSERT INTO Sm2Timeline VALUES (?,?)').run(id, name);
      db.prepare('INSERT INTO Sm2Sequence VALUES (?,?,?)').run(`s-${id}`, id, blob);
    });
  });
  const BLOBS = 'SELECT Sm2Sequence_id id, hex(FieldsBlob) b FROM Sm2Sequence ORDER BY id';
  const before = rows(file, BLOBS);
  const fairlight = (action, args) => fairlightTool.handler({ action, args: { dbPath: file, ...args } });
  const targetBuses = [{ name: 'Main 1', format: 'stereo', channels: 2 }];
  await assert.rejects(fairlight('expand_buses', { sourceTimeline: 'Src', targetTimeline: 'Dup', targetBuses, ...CLOSED }), /2 timelines.*"Dup"/);
  await assert.rejects(fairlight('expand_buses', { sourceTimeline: 'Dup', targetTimeline: 'Src', targetBuses, ...CLOSED }), /2 timelines.*"Dup"/);
  await assert.rejects(fairlight('backup', { timeline: 'Dup' }), /2 timelines.*"Dup"/);
  const { backupPath } = await fairlight('backup', { timeline: 'Src' });
  await assert.rejects(fairlight('restore', { backupPath, timeline: 'Dup', ...CLOSED }), /2 timelines.*"Dup"/);
  assert.deepEqual(rows(file, BLOBS), before);
  assert.equal((await fairlight('restore', { backupPath, timeline: 'Src', ...CLOSED })).success, true);
});

// ── pg_dump ────────────────────────────────────────────────────────────────

function pgUnlink(database) {
  const client = {
    updates: 0,
    async query(sql) {
      if (sql.startsWith('UPDATE')) this.updates += 1;
      if (sql.includes('information_schema')) return { rows: [{ ok: 1 }] };
      if (sql.startsWith('SELECT "Sm2Timeline_id" AS id')) return { rows: [{ id: 't1', Name: 'T' }] };
      return { rows: [{ OfflineClip: null }] };
    },
  };
  return { client, run: () => unlinkInProject({ timelineId: 't1', postgres: { host: 'db.example', database, __client: client }, ...CLOSED }) };
}

test('pg_dump gets a plain database name, never a connection string, and cannot hang', async (t) => {
  const dump = t.mock.method(childProcess, 'spawnSync', () => ({ status: 0, stdout: '', stderr: '' }));
  for (const name of ['host=elsewhere dbname=x', 'postgresql://elsewhere/x', 'postgres://elsewhere/x']) {
    const { client, run } = pgUnlink(name);
    await assert.rejects(run(), /connection string/);
    assert.equal(client.updates, 0);
  }
  assert.equal(dump.mock.callCount(), 0);

  await pgUnlink('studio library').run();
  const [, argv, options] = dump.mock.calls[0].arguments;
  assert.equal(argv[argv.indexOf('-d') + 1], 'studio library');
  assert.equal(argv[argv.indexOf('-h') + 1], 'db.example');
  assert.ok(options.timeout > 0, 'pg_dump has a timeout');

  dump.mock.mockImplementation(() => ({ status: null, stderr: 'waiting', error: Object.assign(new Error('spawnSync pg_dump ETIMEDOUT'), { code: 'ETIMEDOUT' }) }));
  const { client, run } = pgUnlink('studio');
  await assert.rejects(run(), /refusing to write without a backup.*ETIMEDOUT/);
  assert.equal(client.updates, 0);
});

// ── new offenders ──────────────────────────────────────────────────────────

/** Every place that opens SQLite for writing, or drives its own transaction or snapshot. */
test('only the shared write path opens a Resolve database for writing', () => {
  const OPEN = /new (?:Database|DatabaseSync|BuiltinSqlite|\(loadSqlite\(\)\))\(([^;]*)\)/g;
  const OTHER = /writable: (?!false)|\bBEGIN (?:IMMEDIATE|EXCLUSIVE|TRANSACTION)|\bsnapshotBackup\(|\.transaction\(/;
  const ALLOWED = {
    'db-patch.mjs': 'the shared write path',
    'lineage-db.mjs': 'openStore: its own sidecar, checked first',
    'project-db.mjs': 'openProjectDb: its own pipeline database, checked first',
    'sqlite.mjs': 'the built-in backend the three above open through',
  };
  const found = new Set();
  const opens = [];
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) { if (!['node_modules', '__tests__', 'test'].includes(entry.name)) walk(full); continue; }
      if (!/\.(mjs|js|cjs)$/.test(entry.name)) continue;
      const code = fs.readFileSync(full, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
      for (const m of code.matchAll(OPEN)) {
        opens.push(entry.name);
        if (!/readonly: true/.test(m[1])) found.add(entry.name);
      }
      if (OTHER.test(code)) found.add(entry.name);
    }
  };
  for (const dir of ['server', 'scripts', 'vendor']) walk(fileURLToPath(new URL(`../${dir}`, import.meta.url)));
  assert.ok(opens.length >= 5, `the scan found too few opens (${opens}); its pattern is broken`);
  assert.deepEqual([...found].sort(), Object.keys(ALLOWED).sort(),
    'write a Resolve database through withProjectDbWrite, and open it with openGuarded to read');
});
