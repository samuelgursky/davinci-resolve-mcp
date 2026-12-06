/**
 * Each tool's `actions` list is what the server advertises in the tool's schema and what it
 * names when an unknown action is asked for. It is written by hand beside the dispatch it
 * describes, so these tests hold the two together: a new `if (action === 'x')` with no entry in
 * the list is an action no client is told about, and an entry with no dispatch is one that is
 * advertised and fails.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { z } from 'zod';
import { TOOLS, callTool, toolActions, toolInputSchema, unknownActionMessage } from '../server/index.mjs';
import { subtitleSchemas } from '../server/subtitle-db.mjs';
import { retimeSchemas } from '../server/retime-db.mjs';

/** Action names the tool's own file dispatches on, read from its source. */
function dispatched(tool) {
  const file = fileURLToPath(new URL(`../server/tools/${tool.name}.mjs`, import.meta.url));
  const source = fs.readFileSync(file, 'utf8');
  const body = source.slice(source.indexOf(`  name: '${tool.name}',`));
  const found = new Set();
  for (const m of body.matchAll(/action === '([a-z_0-9]+)'/g)) found.add(m[1]);
  for (const m of body.matchAll(/^\s*case '([a-z_0-9]+)':/gm)) found.add(m[1]);
  // project_db also hands any action named in these two tables to their own dispatchers.
  if (tool.name === 'project_db') {
    for (const name of [...Object.keys(subtitleSchemas), ...Object.keys(retimeSchemas)]) found.add(name);
  }
  return found;
}

test('every tool but capabilities declares its actions', () => {
  const without = TOOLS.filter((tool) => !toolActions(tool)).map((tool) => tool.name);
  // capabilities ignores `action` entirely, so it has nothing to list.
  assert.deepEqual(without, ['capabilities']);
});

test('each declared list equals what the tool dispatches', () => {
  for (const tool of TOOLS) {
    const declared = toolActions(tool);
    if (!declared) continue;
    const real = dispatched(tool);
    assert.ok(real.size > 0, `${tool.name}: found no dispatch to compare with; the pattern needs updating`);
    assert.deepEqual(
      [...declared].sort(),
      [...real].sort(),
      `${tool.name}: its actions list and its dispatch disagree`,
    );
    assert.equal(new Set(declared).size, declared.length, `${tool.name}: an action is listed twice`);
  }
});

test('the schema advertises the actions and still accepts any string', () => {
  const tool = TOOLS.find((t) => t.name === 'fairlight');
  const schema = z.object(toolInputSchema(tool));
  // Listed: what a client reads.
  const json = z.toJSONSchema(schema);
  const branches = json.properties.action.anyOf;
  assert.deepEqual(branches.find((b) => b.enum).enum, tool.actions);
  // Not enforced: a wrong name has to reach the server to get the helpful answer below.
  assert.equal(schema.safeParse({ action: 'not_an_action' }).success, true);
  assert.equal(schema.safeParse({ action: 'backup', args: { x: 1 } }).success, true);
  assert.equal(schema.safeParse({ action: 7 }).success, false);
});

test('a real tools/list carries each tool\'s actions, and a real call gets the helpful refusal', () => {
  // The schema test above converts with zod directly. This is what a client receives: the server
  // started over stdio, the SDK's own conversion, and the refusal coming back through tools/call.
  const bin = fileURLToPath(new URL('../../bin/davinci-resolve-advanced-mcp.mjs', import.meta.url));
  const send = (message) => JSON.stringify({ jsonrpc: '2.0', ...message });
  const input = [
    send({ id: 1, method: 'initialize', params: { protocolVersion: '2024-11-05', capabilities: {}, clientInfo: { name: 't', version: '1' } } }),
    send({ method: 'notifications/initialized' }),
    send({ id: 2, method: 'tools/list' }),
    send({ id: 3, method: 'tools/call', params: { name: 'fairlight', arguments: { action: 'expand_bus' } } }),
  ].join('\n') + '\n';
  const run = spawnSync(process.execPath, [bin], { input, encoding: 'utf8', timeout: 60000 });
  const replies = new Map();
  for (const line of run.stdout.split('\n')) {
    if (!line.trim()) continue;
    const message = JSON.parse(line); // stdout is the protocol: every line has to parse
    if (message.id !== undefined) replies.set(message.id, message);
  }
  const listed = replies.get(2)?.result?.tools;
  assert.ok(Array.isArray(listed), `no tools/list reply (stderr: ${run.stderr.slice(-300)})`);
  assert.equal(listed.length, TOOLS.length);
  for (const tool of TOOLS) {
    const property = listed.find((t) => t.name === tool.name).inputSchema.properties.action;
    const declared = toolActions(tool);
    if (!declared) {
      assert.equal(property.type, 'string', `${tool.name} should take a plain string`);
      continue;
    }
    const advertised = property.anyOf?.find((branch) => Array.isArray(branch.enum))?.enum;
    assert.deepEqual(advertised, declared, `${tool.name}: tools/list does not advertise its actions`);
    assert.ok(property.anyOf.some((branch) => branch.type === 'string' && !branch.enum),
      `${tool.name}: the schema would reject a name outside the list before the server could answer`);
  }
  const refusal = replies.get(3).result;
  assert.equal(refusal.isError, true);
  assert.match(refusal.content[0].text, /Unknown fairlight action 'expand_bus'\. Did you mean: expand_buses\?/);
});

test('a tool with no list keeps a plain string action', () => {
  const tool = TOOLS.find((t) => t.name === 'capabilities');
  const json = z.toJSONSchema(z.object(toolInputSchema(tool)));
  assert.equal(json.properties.action.type, 'string');
  assert.equal(unknownActionMessage(tool, 'anything'), null);
});

test('an unknown action is answered with the closest names and the full list', async () => {
  const tool = TOOLS.find((t) => t.name === 'fairlight');
  assert.equal(unknownActionMessage(tool, 'backup'), null);

  const message = unknownActionMessage(tool, 'expand_bus');
  assert.match(message, /^Unknown fairlight action 'expand_bus'\. Did you mean: expand_buses/);
  for (const name of tool.actions) assert.ok(message.includes(name), `the list is missing ${name}`);

  // Nothing close: no guess is offered, the list still is.
  const far = unknownActionMessage(tool, 'zzzzzzzzzzzz');
  assert.ok(!far.includes('Did you mean'));
  assert.ok(far.includes('Valid actions: read_buses_from_blob'));

  // Through the one path every request takes, and before the handler runs.
  let ran = false;
  const probe = { name: 'probe', actions: ['real'], handler: async () => { ran = true; return {}; } };
  const refused = await callTool(probe, { action: 'reel', args: {} });
  assert.equal(refused.isError, true);
  assert.match(refused.content[0].text, /Did you mean: real/);
  assert.equal(ran, false);
  const allowed = await callTool(probe, { action: 'real', args: {} });
  assert.notEqual(allowed.isError, true);
  assert.equal(ran, true);
});

test('a missing action is answered the same way, not with a crash', () => {
  const tool = TOOLS.find((t) => t.name === 'drx');
  assert.match(unknownActionMessage(tool, undefined), /^Unknown drx action ''\. Valid actions: /);
});
