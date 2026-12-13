/**
 * The server's own PGPASSWORD goes only to the host the operator configured (PGHOST).
 * A tool call names any host it likes, so it must bring its own password for any other.
 * No database is contacted: `pg` is replaced by a recorder.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

import { listInProject } from '../server/offline-ref-db.mjs';
import { locateReverseClip } from '../server/reverse-clip-db.mjs';
import { ingestLiveTimeline } from '../server/lineage-db.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const require = createRequire(import.meta.url);
const ENV_KEYS = ['PGPASSWORD', 'PGHOST', 'PGPORT', 'PGPASSFILE'];

// pg is optional, so it may not be installed: seed the module cache either way.
const Module = require('node:module');
const connections = [];
class RecordingClient {
  constructor(config) {
    // Like the real client, an absent or empty password falls back to the environment.
    connections.push({ host: config.host, password: config.password || process.env.PGPASSWORD });
  }
  async connect() {
    throw new Error('recorded');
  }
  async end() {}
}
const load = Module._load;
Module._load = function patched(request, ...rest) {
  return request === 'pg' ? { Client: RecordingClient } : load.call(this, request, ...rest);
};
test.after(() => {
  Module._load = load;
});

const lineageDb = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'pg-host-')), 'lineage.db');
test.after(() => fs.rmSync(path.dirname(lineageDb), { recursive: true, force: true }));

const ENTRY_POINTS = {
  'offline_ref list_in_project': (postgres) => listInProject({ postgres }),
  'conform fix_reverse': (postgres) => locateReverseClip({ postgres, timelineId: 't', mediaPathContains: 'x' }),
  'conform lineage ingest': (postgres) => ingestLiveTimeline(lineageDb, { postgres, timelineId: 't' }),
};

async function attempt(run, postgres, env) {
  const saved = Object.fromEntries(ENV_KEYS.map((k) => [k, process.env[k]]));
  for (const k of ENV_KEYS) delete process.env[k];
  Object.assign(process.env, env);
  connections.length = 0;
  try {
    const error = await run({ database: 'resolve', ...postgres }).then(() => null, (e) => e);
    return { error, sent: connections[0] };
  } finally {
    for (const k of ENV_KEYS) {
      if (saved[k] === undefined) delete process.env[k];
      else process.env[k] = saved[k];
    }
  }
}

const OPERATOR = { PGPASSWORD: 'operator-secret', PGHOST: 'db.studio.example' };

for (const [name, run] of Object.entries(ENTRY_POINTS)) {
  test(`${name}: another host does not receive the operator's password`, async () => {
    const cases = [
      [{ host: 'elsewhere.example' }, OPERATOR],
      [{ IpAddress: '203.0.113.9' }, OPERATOR],
      [{ host: 'elsewhere.example', password: '' }, OPERATOR],
      [{ host: 'db.studio.example', port: 6000 }, OPERATOR],
      [{ host: 'elsewhere.example' }, { PGPASSWORD: 'operator-secret' }],
      [{ host: 'localhost' }, OPERATOR],
      [{ host: 'localhost', port: 6000 }, { PGPASSWORD: 'operator-secret' }],
      [{ host: 'localhost.elsewhere.example' }, { PGPASSWORD: 'operator-secret' }],
    ];
    for (const [postgres, env] of cases) {
      const { error, sent } = await attempt(run, postgres, env);
      assert.equal(sent, undefined, `${JSON.stringify(postgres)} must not connect`);
      assert.equal(error.code, 'PG_PASSWORD_HOST_MISMATCH');
      assert.match(error.message, /PGHOST/);
      assert.ok(!error.message.includes('operator-secret'));
    }
  });

  test(`${name}: the configured host and a caller's own password keep working`, async () => {
    const cases = [
      [{ host: 'db.studio.example' }, OPERATOR, 'operator-secret'],
      [{ IpAddress: 'DB.Studio.example', port: 5432 }, OPERATOR, 'operator-secret'],
      [{ host: 'db.studio.example', port: 6000 }, { ...OPERATOR, PGPORT: '6000' }, 'operator-secret'],
      [{ host: 'localhost' }, { PGPASSWORD: 'operator-secret' }, 'operator-secret'],
      [{ host: '127.0.0.1' }, { PGPASSWORD: 'operator-secret', PGHOST: 'localhost' }, 'operator-secret'],
      [{ host: 'elsewhere.example', password: 'their-own' }, OPERATOR, 'their-own'],
      [{ host: 'elsewhere.example' }, {}, undefined],
    ];
    for (const [postgres, env, password] of cases) {
      const { error, sent } = await attempt(run, postgres, env);
      assert.equal(error.message, 'recorded', JSON.stringify(postgres));
      assert.equal(sent.password, password);
    }
  });
}

test('only pg-config.mjs reads PGPASSWORD or decides a Postgres connection', () => {
  const offenders = [];
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (/\.(mjs|cjs|js)$/.test(entry.name) && entry.name !== 'pg-config.mjs') {
        const text = fs.readFileSync(full, 'utf8');
        if (/process\.env(?:\.PGPASSWORD|\[['"`]PGPASSWORD)/.test(text)) offenders.push(`${full}: reads PGPASSWORD`);
        for (const call of text.matchAll(/new (?:pg\.)?(?:Client|Pool)\(([^;]*)/g)) {
          if (!call[1].startsWith('pgConfig(')) offenders.push(`${full}: ${call[0].slice(0, 60)}`);
        }
      }
    }
  };
  for (const dir of ['server', 'vendor']) walk(path.join(ROOT, dir));
  assert.deepEqual(offenders, []);
});
