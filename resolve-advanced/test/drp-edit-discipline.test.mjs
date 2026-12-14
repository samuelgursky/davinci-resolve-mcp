/** A .drp editor must go through the shared edit check, and its tool schema must refuse keys it does not know. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import { drpTool } from '../server/lib.mjs';

const VENDOR = new URL('../vendor/drp-format/', import.meta.url);
const TOOL = new URL('../server/tools/drp.mjs', import.meta.url);

// Files that put XML into an archive themselves, and why the shared check does not apply.
const OWN_WRITES = {
  'edit-guard.js': 1, // the shared check
  'assemble-timeline.js': 3, // builds a new archive from a template
  'author-project.js': 2, // builds a new archive from a template
  'drp-packager.js': 4, // builds a new archive from a spec
  'cut-media.js': 1, // builds the template's clips
  'place-compound.js': 3, // adds containers and pool clips, which the check does not cover
  'relink-media.js': 1, // changes media paths, and compares both archives itself
  'set-framerate.js': 1, // changes the sequence settings, never an item
  'inject-grades.js': 1, // changes grade bodies, checked by version id
};

const countWrites = (source) => (source.match(/\bzip\.file\((?:[^()'"`,]|\([^()]*\)|`[^`]*`|'[^']*')+,/g) || []).length;

test('an editor that writes an archive entry past the shared check is noticed', async () => {
  const found = {};
  for (const name of (await fs.readdir(VENDOR)).filter((n) => n.endsWith('.js'))) {
    const n = countWrites(await fs.readFile(new URL(name, VENDOR), 'utf8'));
    if (n) found[name] = n;
  }
  for (const [name, n] of Object.entries(found)) {
    assert.ok(n <= (OWN_WRITES[name] || 0), `${name} writes ${n} archive entr${n === 1 ? 'y' : 'ies'} itself; end the edit with finishEdit() from edit-guard.js`);
  }
  assert.equal(countWrites("zip.file(entry, xml); zip.file(`a/${b}.xml`, x); await zip.file(entry).async('string')"), 2);
});

const looseSchemas = (source) => [...source.matchAll(/^ {2}(\w+): (z\.object\([\s\S]*?|edit\([\s\S]*?)(?=^ {2}\w+: |^\};)/gm)]
  .filter(([, , body]) => /\.\.\.io\b|outputPath/.test(body) && !body.startsWith('edit(') && !/\.strict\(\)/.test(body))
  .map(([, name]) => name);

test('every schema that edits a .drp refuses a key it does not know', async () => {
  const source = await fs.readFile(TOOL, 'utf8');
  assert.deepEqual(looseSchemas(source), []);
  assert.deepEqual(looseSchemas('const S = {\n  a: z.object({ ...io, x: 1 }),\n  b: edit({ y: 1 }),\n};\n'), ['a']);
  await assert.rejects(drpTool.handler({ action: 'delete_clip', args: { drpPath: '/x.drp', outputPath: '/y.drp', fromTrack: 1, clip_id: 'abc' } }), /clip_id/);
});

test('a direct transition request can name the track type, the style and the first frame', async () => {
  const bad = (args) => assert.rejects(drpTool.handler({ action: 'place_transition', args: { drpPath: '/x.drp', outputPath: '/y.drp', atFrame: 1, ...args } }), /Invalid|invalid/);
  await bad({ trackType: 'subtitle' });
  await bad({ type: 'sparkle' });
  await bad({ spanStart: 'a' });
});
