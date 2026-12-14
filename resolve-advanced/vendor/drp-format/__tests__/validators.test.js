/**
 * A validator says yes to Resolve's own exports and to nothing else.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const JSZip = require('jszip');
const { validateDRP } = require('../drp-validator');
const { validateDRT } = require('../../drt-format');

const ROOT = path.join(__dirname, '..', '..', '..');
const REAL = [
  'vendor/drp-format/templates/empty-project.drp', 'vendor/drp-format/templates/empty-project-r19.drp',
  'vendor/drp-format/templates/media-clip-h264.drp', 'vendor/drp-format/templates/media-clip-r19.drp',
  'vendor/drp-format/__tests__/fixtures/compound-nav-r21.drp', 'test/fixtures/E127_resolve_nested_export.drt',
].map((f) => path.join(ROOT, f));
const zipOf = async (files) => {
  const zip = new JSZip();
  for (const [name, text] of Object.entries(files)) zip.file(name, text);
  return zip.generateAsync({ type: 'nodebuffer' });
};
/** A real export with one entry changed by `edit`, or dropped when it returns null. */
async function edited(re, edit, file = REAL[3]) {
  const zip = await JSZip.loadAsync(fs.readFileSync(file));
  const name = Object.keys(zip.files).find((n) => re.test(n));
  const text = edit(await zip.file(name).async('string'));
  if (text === null) zip.remove(name); else zip.file(name, text);
  return zip.generateAsync({ type: 'nodebuffer' });
}
const messages = (r) => r.errors.map((e) => e.message).join(' | ');

test('every real export is valid under both readers, with no warning', async () => {
  for (const file of REAL) {
    const drp = validateDRP(file);
    assert.deepEqual([drp.errors, drp.warnings], [[], []], path.basename(file));
    const drt = await validateDRT(file);
    assert.deepEqual(drt.errors, [], path.basename(file));
    assert.equal(drt.importable, true, path.basename(file));
  }
});

test('an archive that only looks like a project is invalid', async () => {
  for (const [what, files] of Object.entries({
    hello: { 'project.xml': '<hello/>' },
    'no media pool': { 'project.xml': '<SM_Project DbId="p"/>' },
    'broken xml': { 'project.xml': '<SM_Project DbId="p"><Name>x</SM_Project>', 'MediaPool/Master/MpFolder.xml': '<Sm2MpFolder DbId="m"/>' },
    'wrong pool root': { 'project.xml': '<SM_Project DbId="p"/>', 'MediaPool/Master/MpFolder.xml': '<hello/>' },
    'wrong container root': { 'project.xml': '<SM_Project DbId="p"/>', 'MediaPool/Master/MpFolder.xml': '<Sm2MpFolder DbId="m"/>', 'SeqContainer/x.xml': '<hello/>' },
  })) {
    const r = validateDRP(await zipOf(files));
    assert.equal(r.valid, false, what);
  }
});

test('a project with bins and no timeline is valid', async () => {
  const r = validateDRP(await zipOf({ 'project.xml': '<SM_Project DbId="p"/>', 'MediaPool/Master/MpFolder.xml': '<Sm2MpFolder DbId="m"/>' }));
  assert.equal(r.valid, true, messages(r));
});

test('a container whose timeline is not in the media pool is an error', async () => {
  const r = validateDRP(await edited(/^SeqContainer\//, (x) => x.replace(/<Sequence>[^<]+/g, '<Sequence>00000000-0000-4000-8000-000000000000')));
  assert.match(messages(r), /media pool/);
});

test('audio clips count when media references are checked, and an empty pool does not hide them', async () => {
  const r = validateDRP(await edited(/^SeqContainer\//, (x) => x.replace(/(<Sm2TiAudioClip[\s\S]*?<MediaRef>)[^<]+/, '$1dead')));
  assert.equal(r.warnings.filter((w) => /missing media pool/.test(w.message)).length, 1);
  const none = validateDRP(await edited(/Master\/MpFolder\.xml$/, (x) => x.replace(/<Sm2MpVideoClip[\s\S]*<\/Sm2MpVideoClip>/, '')));
  assert.equal(none.warnings.filter((w) => /missing media pool/.test(w.message)).length, 1);
});

test('damaged values are reported: rate, map, dictionary, grade, position', async () => {
  const seq = (re, to) => edited(/^SeqContainer\//, (x) => { const y = x.replace(re, to); assert.notEqual(x, y, String(re)); return y; });
  const nan = Buffer.alloc(16); nan.writeDoubleLE(NaN, 0);
  assert.match(messages(validateDRP(await seq(/<MediaFrameRate>[^<]+/, `<MediaFrameRate>${nan.toString('hex')}`))), /MediaFrameRate/);
  assert.match(messages(validateDRP(await seq(/<Start>\d+/, '<Start>12.5'))), /Start/);
  assert.match(messages(validateDRP(await seq(/<Duration>\d+/, '<Duration>12abc'))), /Duration/);
  assert.equal(validateDRP(await seq(/(<Sm2TiAudioClip[\s\S]*?<Duration>)\d+/, '$13664|00808fc2f528dc3f')).valid, true);
  const map = validateDRP(await seq(/<MediaTimemapBA>02/, '<MediaTimemapBA>07'));
  assert.match(map.warnings.map((w) => w.message).join(), /MediaTimemapBA/);
  const pool = (re, to) => edited(/Master\/MpFolder\.xml$/, (x) => { const y = x.replace(re, to); assert.notEqual(x, y); return y; });
  assert.match(messages(validateDRP(await pool(/<Body>[0-9a-f]+/, '<Body>80'))), /Body/);
  const dict = validateDRP(await pool(/(<Sm2Sequence DbId="[^"]+">\s*<FieldsBlob>00000001000000)08/, '$109'));
  assert.match(dict.warnings.map((w) => w.message).join(), /FieldsBlob/);
});

test('a retimed clip is not described as having no retime', async () => {
  const keyed = fs.readFileSync(path.join(__dirname, 'fixtures', 'retimed-timemap-50pct.hex'), 'utf8').trim();
  const r = validateDRP(await edited(/^SeqContainer\//, (x) => x.replace(/<MediaTimemapBA>[^<]+/, `<MediaTimemapBA>${keyed}`)), { verbose: true });
  assert.ok(r.info.some((i) => /MediaTimemapBA: retimed/.test(i.message)));
});

test('a timeline file built without a project is marked as not importable', async () => {
  const { buildDRT } = require('../../drt-format');
  const r = await validateDRT(await buildDRT({ timelines: [{ name: 'V', frameRate: 24, videoTracks: [], audioTracks: [] }] }));
  assert.equal(r.valid, true, JSON.stringify(r.errors));
  assert.equal(r.importable, false);
  const bad = await validateDRT(await zipOf({ 'project.xml': '<hello/>', 'SeqContainer/a.xml': '<Sm2SequenceContainer/>' }));
  assert.equal(bad.valid, false);
});
