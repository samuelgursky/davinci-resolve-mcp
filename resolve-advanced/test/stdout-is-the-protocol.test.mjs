/** stdout carries the JSON-RPC messages, so nothing a library logs may reach it. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const index = new URL('../server/index.mjs', import.meta.url).href;

test('a value without a toString is logged to stderr, like any other', () => {
  const code = `
    await import(${JSON.stringify(index)});
    console.log('plain words');
    console.log(Object.create(null));
    console.info('info', { toString() { throw new Error('no'); } });
    process.exit(0);`;
  const run = spawnSync(process.execPath, ['--input-type=module', '-e', code], {
    cwd: fileURLToPath(new URL('..', import.meta.url)), encoding: 'utf8', input: '',
  });
  assert.equal(run.status, 0, run.stderr);
  assert.equal(run.stdout, '');
  assert.match(run.stderr, /plain words/);
  assert.match(run.stderr, /\[object Object\]/);
});
