/**
 * Host-path basenames. A path that names a file on this machine is split the way this OS splits it
 * (#403/#404): on Windows `\` and `/` both separate folders, on macOS and Linux only `/` does and a
 * backslash stays part of the name.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { hostBasename } from '../server/host-path.mjs';

const BS = String.fromCharCode(92);
const win = (...parts) => parts.join(BS);
const SERVER = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'server');

test('hostBasename splits a Windows path on both separators and keeps a POSIX backslash name', () => {
  assert.equal(hostBasename(win('D:', 'Footage', 'A001.mov'), 'win32'), 'A001.mov');
  assert.equal(hostBasename(win('', '', 'nas', 'share', 'A001.mov'), 'win32'), 'A001.mov');
  assert.equal(hostBasename('D:/Footage/' + win('Day1', 'A001.mov'), 'win32'), 'A001.mov');
  assert.equal(hostBasename('A001.mov', 'win32'), 'A001.mov');
  assert.equal(hostBasename('/Volumes/Footage/A001.mov', 'darwin'), 'A001.mov');
  assert.equal(hostBasename('/footage/A' + BS + '001.mov', 'linux'), 'A' + BS + '001.mov');
  assert.equal(hostBasename(win('C:', 'Footage', 'A001.mov'), 'linux'), win('C:', 'Footage', 'A001.mov'));
});

test("no server module takes a host file name with split('/').pop()", () => {
  // author-interchange.mjs reads paths out of EDL/XML/OTIO/AAF files, which may come from another OS,
  // so it keeps its own split; host-path.mjs is the helper itself.
  const allowed = new Set(['host-path.mjs', 'author-interchange.mjs']);
  const offenders = [];
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const p = path.join(dir, e.name);
      if (e.isDirectory()) walk(p);
      else if (e.name.endsWith('.mjs') && !allowed.has(e.name)) {
        fs.readFileSync(p, 'utf8').split('\n').forEach((line, i) => {
          if (/\.split\(\s*['"]\/['"]\s*\)\s*\.pop\(\)/.test(line)) offenders.push(`${path.relative(SERVER, p)}:${i + 1}`);
        });
      }
    }
  };
  walk(SERVER);
  assert.deepEqual(offenders, [], `use hostBasename() from server/host-path.mjs: ${offenders.join(', ')}`);
});
