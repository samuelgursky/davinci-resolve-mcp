'use strict';

/**
 * The test suite must not connect to the Resolve the user has open.
 *
 * resolve-readback.test.js used to call `ping()` while loading, and then import into and
 * export from a project in that Resolve, whenever the private fixtures were present. Here a
 * stand-in for Python records every call, so a connection attempt is seen without Resolve.
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { HeadlessResolveDriver } = require('../adapters/resolve-headless-driver');

const POSIX = process.platform === 'win32' ? 'the stand-in is a shell script' : false;

function standIn(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'no-resolve-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const log = path.join(dir, 'calls.log');
  const python = path.join(dir, 'python3');
  fs.writeFileSync(python, `#!/bin/sh\necho "$@" >> "${log}"\necho '{"ok": true, "product": "stand-in", "clips": []}'\n`, { mode: 0o755 });
  return { python, calls: () => (fs.existsSync(log) ? fs.readFileSync(log, 'utf8').trim().split('\n').length : 0) };
}

function withEnv(t, name, value) {
  const before = process.env[name];
  if (value === undefined) delete process.env[name]; else process.env[name] = value;
  t.after(() => { if (before === undefined) delete process.env[name]; else process.env[name] = before; });
}

test('under the test runner the driver starts nothing', { skip: POSIX }, async (t) => {
  withEnv(t, 'RESOLVE_VERIFY', undefined);
  const { python, calls } = standIn(t);
  const driver = new HeadlessResolveDriver({ python });
  assert.equal(driver.ping(), null);
  await assert.rejects(() => driver.clipWhere('/tmp/turnover.xml'), /RESOLVE_VERIFY=1/);
  await assert.rejects(() => driver.authorDrp('/tmp/turnover.xml', '/tmp/out.drp'), /RESOLVE_VERIFY=1/);
  assert.equal(calls(), 0);
});

test('a value that is not a yes does not open the gate', { skip: POSIX }, (t) => {
  const { python, calls } = standIn(t);
  for (const value of ['', '0', 'false', 'no']) {
    withEnv(t, 'RESOLVE_VERIFY', value);
    assert.equal(new HeadlessResolveDriver({ python }).ping(), null, JSON.stringify(value));
  }
  assert.equal(calls(), 0);
});

test('RESOLVE_VERIFY=1 lets a test connect', { skip: POSIX }, (t) => {
  withEnv(t, 'RESOLVE_VERIFY', '1');
  const { python, calls } = standIn(t);
  assert.equal(new HeadlessResolveDriver({ python }).ping().product, 'stand-in');
  assert.equal(calls(), 1);
});

test('outside the test runner the driver works as before', { skip: POSIX }, (t) => {
  withEnv(t, 'RESOLVE_VERIFY', undefined);
  withEnv(t, 'NODE_TEST_CONTEXT', undefined);
  const { python, calls } = standIn(t);
  assert.equal(new HeadlessResolveDriver({ python }).ping().product, 'stand-in');
  assert.equal(calls(), 1);
});
