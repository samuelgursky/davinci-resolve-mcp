/** Every optional dependency names the exact command that installs it for this server. */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  OPTIONAL_DEPS, PACKAGE_ROOT, capabilities, installCommand, installAllCommand, optionalDepMessage,
} from '../server/capabilities.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const pkg = JSON.parse(fs.readFileSync(path.join(here, '..', 'package.json'), 'utf8'));

test('the table covers exactly the optional dependencies package.json declares', () => {
  assert.deepEqual(Object.keys(OPTIONAL_DEPS).sort(), Object.keys(pkg.optionalDependencies).sort());
});

test('PACKAGE_ROOT is the directory holding package.json', () => {
  assert.equal(PACKAGE_ROOT, path.resolve(here, '..'));
});

test('each install command targets this package at the declared range', () => {
  for (const [name, range] of Object.entries(pkg.optionalDependencies)) {
    const cmd = installCommand(name);
    assert.ok(cmd.startsWith('npm install --no-save '), cmd);
    assert.ok(cmd.includes(`--prefix "${PACKAGE_ROOT}"`), cmd);
    assert.ok(cmd.endsWith(`"${name}@${range}"`), cmd);
  }
  assert.ok(installAllCommand().includes('--include=optional'));
  assert.ok(installAllCommand().includes(`--prefix "${PACKAGE_ROOT}"`));
});

test('capabilities lists all four with availability, what they enable and the command', () => {
  const c = capabilities();
  for (const name of Object.keys(pkg.optionalDependencies)) {
    assert.equal(typeof c.optional[name].available, 'boolean', name);
    assert.ok(c.optional[name].enables, name);
    assert.equal(c.optional[name].install, installCommand(name));
  }
  assert.equal(c.install_all_optional, installAllCommand());
  assert.ok(c.optional.ffmpeg.install.includes('brew install ffmpeg'));
});

test('a refusal carries the exact command', () => {
  const msg = optionalDepMessage('sharp', 'shot-match');
  assert.ok(msg.startsWith("shot-match needs the optional dependency 'sharp'"), msg);
  assert.ok(msg.endsWith(installCommand('sharp')), msg);
});

test('no feature still tells the caller to run a bare `npm i <dep>`', () => {
  const offenders = [];
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (/\.(mjs|js)$/.test(entry.name)) {
        const text = fs.readFileSync(full, 'utf8');
        for (const name of Object.keys(pkg.optionalDependencies)) {
          if (text.includes(`npm i ${name}`)) offenders.push(`${path.relative(PACKAGE_ROOT, full)}: npm i ${name}`);
        }
      }
    }
  };
  walk(path.join(PACKAGE_ROOT, 'server'));
  assert.deepEqual(offenders, []);
});
