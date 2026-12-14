/**
 * Shared safety framework for LIVE Project.db patches — the "beyond-the-API" tier.
 *
 * ⚠️ Unsanctioned territory (Blackmagic doesn't support direct DB edits). Every write
 * goes through: project-CLOSED gate → auto-backup → schema-version guard → read-back
 * verify. The schema map is Resolve 21 / ProjectVersion 17 (the design notes design notes);
 * the column guard refuses rather than corrupting if the schema differs.
 *
 * Uses optional better-sqlite3 or node:sqlite (lazy, compatible adapter).
 */

import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import childProcess from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
import { requireBetterSqlite3 } from './capabilities.mjs';

export const DISK_DB_ROOT = path.join(os.homedir(), 'Library/Application Support/Blackmagic Design/DaVinci Resolve/Resolve Disk Database/Resolve Projects');

/**
 * The other Studio layout. A stock modern Studio install on macOS keeps its
 * local library under "Resolve Project Library", not "Resolve Disk Database"
 * (issue #169, confirmed on Studio 21.0.4.5: every local project sits at
 * Resolve Project Library/Resolve Projects/Users/<dbuser>/Projects/<name>/).
 * The recursive walk already spans the Users/<dbuser>/Projects segment, so
 * listing the root is all that is needed. Which root exists depends on how
 * and when the library was created — search both, dedupe, never guess.
 */
export const PROJECT_LIBRARY_ROOT = path.join(os.homedir(), 'Library/Application Support/Blackmagic Design/DaVinci Resolve/Resolve Project Library/Resolve Projects');

/**
 * The FREE edition ships from the App Store and runs SANDBOXED, so its project
 * library is not under Application Support at all — it lives inside the app's
 * container, under a differently-named root ("Resolve Project Library", not
 * "Resolve Disk Database"). Confirmed on free 21.0.3.7, macOS.
 *
 * Without this, `project_db` resolved by projectName could never find a
 * free-edition project: it searched only the Studio root and reported "no
 * Project.db found", sending exactly the users the in-app bridge exists to serve
 * hunting for a path they have no reason to know.
 *
 * macOS-only: the sandbox container is an Apple construct. Windows/Linux
 * use the platform roots returned by projectLibraryRoots below.
 */
export const LITE_DB_ROOT = path.join(
  os.homedir(),
  'Library/Containers/com.blackmagic-design.DaVinciResolveLite/Data/Library/Application Support/Resolve Project Library/Resolve Projects',
);

/** Every root searched when resolving a project by name, Studio first. */
export function projectLibraryRoots(platform = process.platform, home = os.homedir(), env = process.env) {
  const join = platform === 'win32' ? path.win32.join : path.posix.join;
  const libraries = (base) => ['Resolve Project Library', 'Resolve Disk Database']
    .map((name) => join(base, name, 'Resolve Projects'));
  if (platform === 'win32') return libraries(join(env.APPDATA || join(home, 'AppData', 'Roaming'),
    'Blackmagic Design', 'DaVinci Resolve', 'Support'));
  if (platform === 'linux') return libraries(join(home, '.local', 'share', 'DaVinciResolve'));
  return [DISK_DB_ROOT, PROJECT_LIBRARY_ROOT, LITE_DB_ROOT];
}
export const DB_ROOTS = projectLibraryRoots();

/**
 * Filter roots to the ones that answer a readdir within `deadlineMs`.
 *
 * macOS can render a path UNRESPONSIVE at the filesystem level — measured
 * live 2026-08-30: `ls` on the Lite sandbox container hung indefinitely
 * (File-Provider/container materialization), which made every projectName
 * lookup and the test suite hang with it. A hung readdir cannot be
 * cancelled; the race abandons it (one leaked threadpool op) and reports the
 * root as skipped so the caller can say WHERE it could not look.
 * Returns { roots, skipped: [{root, reason}] }.
 */
export async function responsiveRoots(roots = DB_ROOTS, deadlineMs = 3000) {
  const fsp = require('node:fs/promises');
  const results = await Promise.all(
    roots.map(async (root) => {
      try {
        const answer = fsp
          .readdir(root)
          .then(() => 'ok', (err) => (err && err.code === 'ENOENT' ? 'absent' : 'error'));
        const timer = new Promise((resolve) => {
          const t = setTimeout(() => resolve('timeout'), deadlineMs);
          if (t.unref) t.unref();
        });
        const outcome = await Promise.race([answer, timer]);
        return { root, outcome };
      } catch {
        return { root, outcome: 'error' };
      }
    }),
  );
  return {
    roots: results.filter((r) => r.outcome === 'ok' || r.outcome === 'absent').map((r) => r.root),
    skipped: results
      .filter((r) => r.outcome === 'timeout')
      .map((r) => ({ root: r.root, reason: `unresponsive after ${deadlineMs}ms (hung filesystem path — skipped)` })),
  };
}

export function loadSqlite() {
  // A successful require alone doesn't detect a native ABI mismatch: the
  // bindings are loaded by the constructor. Probe before selecting a backend.
  try {
    const Database = requireBetterSqlite3('Project.db patching');
    const probe = new Database(':memory:');
    probe.close();
    return Database;
  } catch (nativeError) {
    // DatabaseSync shipped in 22.13, but snapshotBackup needs sqlite.backup(),
    // added in 22.16 (23.8 on the 23 line). Without it a write would fail only
    // after opening the database, with "backup is not a function".
    let builtin;
    try { builtin = require('node:sqlite'); } catch { builtin = null; }
    if (typeof builtin?.backup !== 'function') {
      throw new Error(`${nativeError.message} Alternatively use Node 22.16+ (or 23.8+), whose node:sqlite provides backup().`);
    }
    return BuiltinSqlite;
  }
}

// Small better-sqlite3-compatible surface used by Project.db consumers. Keep
// rows as ordinary objects and blobs as Buffers on either backend.
export class BuiltinSqlite {
  constructor(filename, { readonly = false } = {}) {
    const { DatabaseSync } = require('node:sqlite');
    this.db = new DatabaseSync(filename, { readOnly: readonly, enableForeignKeyConstraints: false });
    this.name = filename; // better-sqlite3 exposes the path as .name; the Fairlight patcher reads it
  }
  exec(sql) { this.db.exec(sql); return this; }
  close() { this.db.close(); }
  prepare(sql) {
    const stmt = this.db.prepare(sql);
    const row = (r) => r && Object.fromEntries(Object.entries(r)
      .map(([k, v]) => [k, v instanceof Uint8Array ? Buffer.from(v) : v]));
    return { get: (...args) => row(stmt.get(...args)),
      all: (...args) => stmt.all(...args).map(row), run: (...args) => stmt.run(...args) };
  }
  transaction(fn) {
    return (...args) => {
      this.exec('BEGIN IMMEDIATE');
      try { const result = fn(...args); this.exec('COMMIT'); return result; }
      catch (error) { this.exec('ROLLBACK'); throw error; }
    };
  }
  backup(filename) { return require('node:sqlite').backup(this.db, filename); }
}

/** Verify the process is gone; a caller assertion alone is not sufficient. */
export function requireResolveQuit(opts) {
  requireClosed(opts);
  if (resolveRunning()) throw new Error('Fully QUIT Resolve before writing to its project database (Resolve is running).');
}

function resolveRunning() {
  const win = process.platform === 'win32';
  // Filter on Windows: an unfiltered tasklist took >5 s on a busy laptop (measured
  // 2026-10-19, ~230 processes) and timed out, refusing every write; filtered: ~1 s.
  const result = childProcess.spawnSync(win ? 'tasklist.exe' : 'ps',
    win ? ['/FI', 'IMAGENAME eq Resolve.exe', '/FO', 'CSV', '/NH'] : ['-A', '-o', 'comm='],
    { encoding: 'utf8', timeout: 20000, windowsHide: true });
  if (result.error || result.status !== 0) throw new Error('Cannot verify Resolve is quit; refusing database write.');
  return result.stdout.split(/\r?\n/).some((line) => win
    ? /^"Resolve\.exe",/i.test(line.trim())
    : /(^|\/)resolve(?:\.exe)?$/i.test(line.trim()));
}

/**
 * SQLite snapshot includes committed WAL pages; never overwrite an older backup.
 * `label` names the writer in the file name; it is a server constant, never caller input.
 */
export async function snapshotBackup(dbPath, label = 'subtitle') {
  if (!/^[a-z][a-z0-9_-]*$/.test(label)) throw new Error(`invalid snapshot label: ${label}`);
  const filename = `${dbPath}.${label}-${Date.now()}-${randomUUID()}.bak`;
  const db = openGuarded(dbPath);
  try { await db.backup(filename); } finally { db.close(); }
  return filename;
}

/**
 * Recursively locate <projectName>/Project.db under a project-library root.
 * Called once per root by resolveDbPath; pass `root` to search just one.
 */
export function findProjectDb(projectName, root = DISK_DB_ROOT) {
  const hits = [];
  const walk = (dir, depth) => {
    if (depth > 8) return;
    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const e of entries) {
      if (!e.isDirectory()) continue;
      const full = path.join(dir, e.name);
      if (e.name === projectName && fs.existsSync(path.join(full, 'Project.db'))) hits.push(path.join(full, 'Project.db'));
      walk(full, depth + 1);
    }
  };
  if (fs.existsSync(root)) walk(root, 0);
  return hits;
}

export function resolveDbPath({ projectDb, projectName, roots, skippedRoots = [] }) {
  if (projectDb) return projectDb;
  if (!projectName) throw new Error('provide projectDb (path) or projectName');
  const searchRoots = roots || DB_ROOTS;
  // Deduplicate: a project present under both roots must not read as ambiguous
  // just because the same file was found twice.
  const hits = [...new Set(searchRoots.flatMap((root) => findProjectDb(projectName, root)))];
  if (!hits.length) {
    throw new Error(
      `no Project.db found for project "${projectName}". Searched: ` +
      `${searchRoots.join(', ')}. ` +
      (skippedRoots.length
        ? `SKIPPED unresponsive root(s): ${skippedRoots.map((r) => r.root).join(', ')} — ` +
          'a hung filesystem path (File Provider / sandbox container); its projects ' +
          'are invisible until macOS unwedges it. '
        : '') +
      'If Resolve keeps its projects elsewhere — a relocated library, a network/Postgres ' +
      'database — pass projectDb with the full local SQLite path (Postgres is not a Project.db file).',
    );
  }
  if (hits.length > 1) {
    throw new Error(
      `multiple Project.db match "${projectName}" (${hits.join(', ')}): pass projectDb explicitly`,
    );
  }
  return hits[0];
}

/**
 * `resolveDbPath` for a tool: a lookup by name searches only the library folders that answer
 * in time. The search itself is synchronous, so one hung folder would freeze the whole server.
 */
export async function resolveResponsiveDbPath(p) {
  if (p.projectDb || !p.projectName) return resolveDbPath(p);
  const { roots, skipped } = await responsiveRoots();
  return resolveDbPath({ ...p, roots, skippedRoots: skipped });
}

/** Open a Project.db, refusing if a required (table, column) guard is absent (version safety). */
export function openGuarded(dbPath, { writable = false, table, column } = {}) {
  const Database = loadSqlite();
  if (!fs.existsSync(dbPath)) throw new Error(`Project.db not found: ${dbPath}`);
  const db = new Database(dbPath, { readonly: !writable });
  try {
    if (table && column) {
      // Quote identifiers: Resolve table names can contain "::".
      const cols = db
        .prepare(`PRAGMA table_info("${String(table).replace(/"/g, '""')}")`)
        .all()
        .map((c) => c.name);
      if (!cols.includes(column)) {
        throw new Error(`${table}.${column} not found — unsupported Project.db schema/version; refusing to patch.`);
      }
    }
    return db;
  } catch (error) {
    db.close();
    throw error;
  }
}

// One Project.db write at a time in this process: a second one waiting for SQLite's lock would
// block the event loop that the first needs to finish.
let lastWrite = Promise.resolve();

/**
 * The one way to write a Resolve Project.db. All or nothing:
 *
 * 1. The caller confirms the project is closed and the Resolve process is gone
 *    (Resolve caches a loaded project and writes it back over a patch).
 * 2. The file must exist and carry `guard.table`.`guard.column`, checked on a read-only
 *    open, so a file that is not a Resolve Project.db is refused before anything is written.
 * 3. One transaction takes the write lock, so no other writer gets in from here on.
 * 4. A snapshot with a unique name is taken through SQLite's backup API, so it includes
 *    committed WAL pages and never replaces an older snapshot.
 * 5. The process check runs again, since Resolve may have started during the snapshot.
 * 6. `fn(db, backup)` finds its exact target, writes, and reads back. It may be async.
 *
 * An error, a kill, or a result with `verified: false` leaves the database as it was.
 * Returns the result of `fn` with `backup` added.
 */
export function withProjectDbWrite(dbPath, opts, guard, fn) {
  const write = lastWrite.then(() => writeInTransaction(dbPath, opts || {}, guard || {}, fn));
  lastWrite = write.catch(() => {});
  return write;
}

async function writeInTransaction(dbPath, opts, { table, column, label }, fn) {
  if (!table || !column || !label) throw new Error('withProjectDbWrite needs a guard { table, column, label }');
  requireResolveQuit(opts);
  openGuarded(dbPath, { table, column }).close();
  const db = openGuarded(dbPath, { writable: true, table, column });
  try {
    db.exec('BEGIN IMMEDIATE');
    try {
      const backup = await snapshotBackup(dbPath, label);
      requireResolveQuit(opts);
      const result = await fn(db, backup);
      if (result?.verified === false) throw new Error('the read-back did not match what was written; nothing was changed');
      db.exec('COMMIT');
      return { ...result, backup };
    } catch (error) {
      // SQLite rolls back by itself on some errors (a full disk); keep the first error.
      try { db.exec('ROLLBACK'); } catch { /* already rolled back */ }
      throw error;
    }
  } finally {
    db.close();
  }
}

/** Run an UPDATE that must change exactly one row. */
export function updateOne(db, sql, ...args) {
  const { changes } = db.prepare(sql).run(...args);
  if (Number(changes) !== 1) throw new Error(`expected to update one row, matched ${changes}; nothing was changed`);
}

/** One timeline by id, or by a name that only one timeline has. */
export function selectTimeline(db, { timelineId, timelineName }) {
  if (!timelineId && !timelineName) throw new Error('provide timelineId or timelineName');
  const rows = db.prepare(`SELECT Sm2Timeline_id AS id, Name FROM Sm2Timeline WHERE ${timelineId ? 'Sm2Timeline_id' : 'Name'} = ?`)
    .all(timelineId || timelineName);
  if (!rows.length) throw new Error(timelineId ? `no timeline with id ${timelineId}` : `no timeline named "${timelineName}"`);
  if (rows.length > 1) {
    throw new Error(`multiple timelines named "${timelineName}" (${rows.map((r) => r.id).join(', ')}): pass an id, or rename one in Resolve`);
  }
  return rows[0];
}

/**
 * Resolve's own track order, {trackId: index}, from its track vector associations; null when
 * the database has none. Row order is only the order the tracks were created in.
 */
export function trackVectorOrder(db, property) {
  const links = ['Sm2Sequence_Sm2TiTrack', 'Sm2SequenceContainer_Sm2TiTrack'].flatMap((name) => {
    const columns = db.prepare(`PRAGMA table_info(${name})`).all().map((c) => c.name);
    if (!['DbAssociate', 'DbPropertyName', 'DbIndex'].every((c) => columns.includes(c))) return [];
    return db.prepare(`SELECT DbAssociate id, DbIndex i FROM ${name} WHERE DbPropertyName = ?`).all(property);
  });
  // A track listed twice has no single position.
  const order = new Map(links.filter((l) => links.filter((o) => o.id === l.id).length === 1).map((l) => [l.id, l.i]));
  return order.size ? order : null;
}

/** Gate every write: the project must be closed (Resolve oversaves an open project). */
export function requireClosed(opts) {
  if (!opts.iConfirmProjectClosed) {
    throw new Error('Refusing to write: close the project in Resolve first (it oversaves on save), then pass iConfirmProjectClosed: true.');
  }
}
