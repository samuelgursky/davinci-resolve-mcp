/** An optional module counts as available when it runs, not when its folder is there. */

import test from 'node:test';
import assert from 'node:assert/strict';
import Module from 'node:module';
import { prefersBuiltinSqlite } from '../server/sqlite.mjs';
import { capabilities, hasBetterSqlite3, hasSharp, requireBetterSqlite3 } from '../server/capabilities.mjs';

// Both fail the way a build for another Node does: sharp while loading, better-sqlite3 only
// when a database is opened (its binding is loaded by the constructor, not by require).
const mismatch = () => { throw new Error('The module was compiled against a different Node.js version using NODE_MODULE_VERSION 1.'); };
const realLoad = Module._load;
Module._load = function load(name, ...rest) {
  if (name === 'sharp') return mismatch();
  if (name === 'better-sqlite3') return function Database() { mismatch(); };
  return realLoad.call(this, name, ...rest);
};
test.after(() => { Module._load = realLoad; });

const installed = (name) => { try { Module.createRequire(import.meta.url).resolve(name); return true; } catch { return false; } };

test('a native build that cannot load is not available', () => {
  assert.equal(hasSharp(), false);
  assert.equal(hasBetterSqlite3(), false);
});

test('the listing says installed but not loading, and how to rebuild', { skip: !installed('sharp') || !installed('better-sqlite3') }, () => {
  const { optional } = capabilities();
  // Node 24+ uses its built-in SQLite, so a broken better-sqlite3 build changes nothing there.
  if (prefersBuiltinSqlite()) assert.equal(optional['better-sqlite3'].available, true);
  for (const name of prefersBuiltinSqlite() ? ['sharp'] : ['sharp', 'better-sqlite3']) {
    assert.equal(optional[name].available, false);
    assert.match(optional[name].problem, /installed but does not load/);
    assert.match(optional[name].problem, new RegExp(`npm rebuild .*${name}`));
  }
});

test('the database loader names the rebuild instead of handing back a constructor that throws', { skip: !installed('better-sqlite3') }, () => {
  assert.throws(() => requireBetterSqlite3('Project.db access'), /DIFFERENT Node/);
});

test('control: a module that loads has no problem note', () => {
  const entry = capabilities().optional['js-yaml'];
  assert.equal(entry.available, installed('js-yaml'));
  assert.equal(entry.problem, undefined);
});
