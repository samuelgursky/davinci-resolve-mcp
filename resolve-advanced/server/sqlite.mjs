/**
 * Which SQLite the server opens databases with.
 *
 * Node 24+ has SQLite built in, so the optional native `better-sqlite3` is not
 * loaded there: its 11.x build was seen to abort the whole process on Node 24
 * (issue #482), and a native abort cannot be caught. Node 20 and 22 keep using
 * better-sqlite3. (On Node 22 the built-in one cuts text at a NUL character,
 * so there it is only the fallback; see loadSqlite in db-patch.mjs.)
 */
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);

/** node:sqlite when it can do everything a Project.db write needs, else null. */
export function builtinSqlite() {
  // DatabaseSync shipped in 22.13, but snapshotBackup needs sqlite.backup(),
  // added in 22.16 (23.8 on the 23 line). Without it a write would fail only
  // after opening the database, with "backup is not a function".
  try {
    const sqlite = require('node:sqlite');
    return typeof sqlite.backup === 'function' ? sqlite : null;
  } catch {
    return null;
  }
}

export const prefersBuiltinSqlite = () => Number(process.versions.node.split('.')[0]) >= 24 && builtinSqlite() !== null;

const fromSqlite = (v) => {
  if (v instanceof Uint8Array) return Buffer.from(v);
  return typeof v === 'bigint' ? Number(v) : v;
};
const plain = (o) => o && Object.fromEntries(Object.entries(o).map(([k, v]) => [k, fromSqlite(v)]));
const isNamed = (a) => a !== null && typeof a === 'object' && !ArrayBuffer.isView(a);
const orNull = (v) => (v === undefined ? null : v);
const bindable = (args) => (args.length === 1 && Array.isArray(args[0]) ? args[0] : args)
  .map((a) => (isNamed(a) ? Object.fromEntries(Object.entries(a).map(([k, v]) => [k, orNull(v)])) : orNull(a)));

/**
 * The part of better-sqlite3 this server uses, with the same results: ordinary
 * rows, Buffers for blobs, a 5 s wait on a locked file, foreign keys enforced
 * (a Resolve Project.db deletes dependent rows through them), unused named
 * values ignored, undefined stored as NULL, and nested transactions.
 */
export class BuiltinSqlite {
  constructor(filename, { readonly = false } = {}) {
    const { DatabaseSync } = require('node:sqlite');
    this.db = new DatabaseSync(filename, { readOnly: readonly, enableForeignKeyConstraints: true });
    this.db.exec('PRAGMA busy_timeout = 5000');
    this.name = filename; // better-sqlite3 exposes the path as .name; the Fairlight patcher reads it
    this.depth = 0;
  }
  exec(sql) { this.db.exec(sql); return this; }
  pragma(source) { return this.prepare(`PRAGMA ${source}`).all(); }
  close() { this.db.close(); }
  prepare(sql) {
    const stmt = this.db.prepare(sql);
    // An integer past 2^53 would otherwise throw on read; better-sqlite3 rounds it.
    stmt.setReadBigInts(true);
    stmt.setAllowUnknownNamedParameters?.(true);
    return {
      get: (...args) => plain(stmt.get(...bindable(args))),
      all: (...args) => stmt.all(...bindable(args)).map(plain),
      run: (...args) => plain(stmt.run(...bindable(args))),
      * iterate(...args) { for (const r of stmt.iterate(...bindable(args))) yield plain(r); },
    };
  }
  transaction(fn) {
    return (...args) => {
      const nested = this.depth > 0;
      this.exec(nested ? `SAVEPOINT nested_${this.depth}` : 'BEGIN IMMEDIATE');
      const name = `nested_${this.depth}`;
      this.depth += 1;
      try {
        const result = fn(...args);
        this.exec(nested ? `RELEASE ${name}` : 'COMMIT');
        return result;
      } catch (error) {
        // SQLite may have rolled back already (disk full, for one); keep the first error.
        try { this.exec(nested ? `ROLLBACK TO ${name}; RELEASE ${name}` : 'ROLLBACK'); } catch { /* already rolled back */ }
        throw error;
      } finally {
        this.depth -= 1;
      }
    };
  }
  backup(filename) { return require('node:sqlite').backup(this.db, filename); }
}
