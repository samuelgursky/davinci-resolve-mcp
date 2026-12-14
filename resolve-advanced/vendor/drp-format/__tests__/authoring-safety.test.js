/**
 * Placing, titling and assembling: what would be dropped, mislabelled or malformed in Resolve is
 * refused while the file is still being written.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const JSZip = require('jszip');

// Read once at load: point the template cache at a folder of this test's own.
const CACHE = fs.mkdtempSync(path.join(os.tmpdir(), 'authoring-cache-'));
process.env.DRP_MEDIA_TEMPLATE_DIR = CACHE;
test.after(() => fs.rmSync(CACHE, { recursive: true, force: true }));

const drp = require('..');
const { assembleTimeline } = require('../assemble-timeline');
const { cutSourceIntoClips } = require('../cut-media');
const { normalizeColor } = require('../place-generator');
const { setTitleInputs, decodeTitleInputs } = require('../composition-text');
const { cachePathFor, loadMediaTemplate } = require('../media-template-cache');
const { validateDRP } = require('../drp-validator');

const FIX = path.join(__dirname, 'fixtures', 'compound-nav-r21.drp');
const ABS = process.platform === 'win32' ? 'C:\\media\\' : '/media/';
const MEDIA = { width: 1920, height: 1080, frameCount: 240, fps: 24 };
const entryText = async (buf, re) => {
  const zip = await JSZip.loadAsync(buf);
  return zip.file(Object.keys(zip.files).find((n) => re.test(n))).async('string');
};
const container = (buf) => entryText(buf, /^SeqContainer\//);
const pool = (buf) => entryText(buf, /Master\/MpFolder\.xml$/);

test('an element before the timeline starts is refused; one on the first frame is placed', async () => {
  const { buffer } = await drp.createEmptyProject();
  for (const place of [drp.placeGenerator, drp.placeFusionTitle]) {
    await assert.rejects(place(buffer, { startFrame: 86399, trackIndex: 1 }), /before the timeline starts \(86400\)/);
    assert.equal((await place(buffer, { startFrame: 86400, trackIndex: 1 })).trackIndex, 1);
  }
  await assert.rejects(assembleTimeline({ elements: [{ type: 'generator', track: 1, startFrame: 0 }] }), /86400/);
  await assert.rejects(assembleTimeline({ startFrame: 1000, elements: [{ type: 'generator', track: 1, startFrame: 999 }] }), /1000/);
  await assembleTimeline({ startFrame: 1000, elements: [{ type: 'generator', track: 1, startFrame: 1000 }] });
  const placed = await drp.placeGenerator(buffer, { startFrame: 86400, trackIndex: 1 });
  const title = await drp.placeFusionTitle(buffer, { startFrame: 86500, trackIndex: 1 });
  assert.ok(placed.buffer.length);
  await assert.rejects(drp.moveClip(title.buffer, { fromTrack: 1, toTrack: 1, toStart: 5 }), /before the timeline starts/);
});

test('a length or a name that is not one cannot write its own XML', async () => {
  const { buffer } = await drp.createEmptyProject();
  for (const place of [drp.placeGenerator, drp.placeFusionTitle]) {
    for (const durationFrames of ['10</Duration><Evil/><Duration>1', 0, -4, 2.5]) {
      await assert.rejects(place(buffer, { startFrame: 86400, durationFrames }), /durationFrames/);
    }
  }
  await assert.rejects(drp.placeGenerator(buffer, { startFrame: 86400, generatorName: ['<Evil/>'] }), /generatorName/);
  await assert.rejects(drp.placeFusionTitle(buffer, { startFrame: 86400, name: ['<Evil/>'] }), /name/);
  const named = await drp.placeFusionTitle(buffer, { startFrame: 86400, name: 'A & <B>' });
  assert.equal(validateDRP(named.buffer).valid, true);
});

test('a 0..1 alpha beside 0..255 colours stays opaque', () => {
  assert.deepEqual(normalizeColor({ r: 255, g: 0, b: 0, a: 1 }), { r: 1, g: 0, b: 0, a: 1 });
  assert.equal(normalizeColor({ r: 255, g: 0, b: 0, a: 0.5 }).a, 0.5);
  assert.equal(normalizeColor({ r: 255, g: 0, b: 0, a: 255 }).a, 1);
  assert.equal(normalizeColor({ r: 1, g: 1, b: 1, a: 1 }).a, 1);
});

test('a dotted version picks its own generation, and a word is refused', async () => {
  const empty = (v) => drp.createEmptyProject({ templateVersion: v }).then((r) => pool(r.buffer));
  assert.match(await empty('19.1.3'), /DbAppVer="19\./);
  assert.match(await empty(19), /DbAppVer="19\./);
  assert.match(await empty('21.0.4'), /DbAppVer="21\./);
  assert.match(await empty(undefined), /DbAppVer="21\./);
  await assert.rejects(empty('latest'), /version/);
  const { buffer } = await drp.createEmptyProject();
  await assert.rejects(drp.placeGenerator(buffer, { startFrame: 86400, templateVersion: 'latest' }), /version/);
});

test('a media file name with an ampersand makes a well-formed project', async () => {
  const { buffer } = await drp.addMediaClip({ mediaFile: `${ABS}Night & Day <1>.mov`, spec: MEDIA, timelineName: 'R&D' });
  const r = validateDRP(buffer);
  assert.equal(r.valid, true, JSON.stringify(r.errors));
});

test('media without cuts leaves no clip on the timeline', async () => {
  const media = { mediaFilePath: `${ABS}a.mov`, spec: MEDIA, cuts: [] };
  assert.doesNotMatch(await container((await assembleTimeline({ media })).buffer), /<Sm2Ti(Video|Audio)Clip/);
  const one = await container((await assembleTimeline({ media: { ...media, cuts: [{ startFrame: 86400, durationFrames: 24 }] } })).buffer);
  assert.equal(one.match(/<Sm2TiVideoClip /g).length, 1);
});

test('explicit audio placements are never dropped in silence', async () => {
  const { buffer } = await drp.createEmptyProject({ templateVersion: 19 });
  const video = (await container((await drp.addMediaClip({ mediaFile: `${ABS}a.mov`, spec: MEDIA, templateVersion: 19 })).buffer))
    .match(/<Element>\s*<Sm2TiVideoClip[\s\S]*?<\/Sm2TiVideoClip>\s*<\/Element>/)[0];
  const picture = { startFrame: 86400, durationFrames: 24, donorClipVideo: video };
  assert.equal((await cutSourceIntoClips(buffer, { cuts: [picture] })).cutCount, 1);
  await assert.rejects(cutSourceIntoClips(buffer, { cuts: [picture, { startFrame: 86400, durationFrames: 24, audioOnly: true }] }), /audio/);
});

test('a captured media template is refused once the file has changed', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'authoring-media-'));
  try {
    const media = path.join(dir, 'a.mov');
    fs.writeFileSync(media, 'one');
    const stat = fs.statSync(media);
    const cache = { poolElement: '<Element/>', mediaRef: 'x', sizeBytes: stat.size, mtimeMs: stat.mtimeMs };
    const put = (data) => fs.writeFileSync(cachePathFor(media), JSON.stringify(data));
    put(cache);
    assert.equal(loadMediaTemplate(media).mediaRef, 'x');
    fs.writeFileSync(media, 'another length');
    assert.throws(() => loadMediaTemplate(media), /changed since/);
    put({ poolElement: '<Element/>', mediaRef: 'x' });
    assert.equal(loadMediaTemplate(media).mediaRef, 'x', 'an old capture without a size still loads');
    put(cache);
    fs.rmSync(media);
    assert.equal(loadMediaTemplate(media).mediaRef, 'x', 'media on another machine cannot be checked');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('an inserted media element belongs to the project it is put in, also when that has no media', async () => {
  const { insertMediaElement } = require('../media-template-cache');
  const mp = await pool((await drp.createEmptyProject()).buffer);
  const own = mp.match(/<Sm2MpFolder DbId="([^"]+)"/)[1];
  const out = insertMediaElement(mp, '<Element><Sm2MpVideoClip DbId="new"><MpFolder>99999999-9999-4999-8999-999999999999</MpFolder></Sm2MpVideoClip></Element>');
  assert.match(out, new RegExp(`DbId="new"><MpFolder>${own}<`));
});

test('a second source captured before its timeline clip was stored is refused', async () => {
  const element = (id) => `<Element><Sm2MpVideoClip DbId="${id}"><MpFolder>99999999-9999-4999-8999-999999999999</MpFolder></Sm2MpVideoClip></Element>`;
  const ids = ['aaaaaaaa-0000-4000-8000-000000000001', 'aaaaaaaa-0000-4000-8000-000000000002'];
  const media = ids.map((id, i) => {
    const mediaFilePath = `${ABS}legacy-${i}.mov`;
    fs.writeFileSync(cachePathFor(mediaFilePath), JSON.stringify({ poolElement: element(id), mediaRef: id }));
    return { mediaFilePath, spec: MEDIA, cuts: [{ startFrame: 86400 + i * 24, durationFrames: 24 }] };
  });
  await assert.rejects(assembleTimeline({ media, templateVersion: 19 }), /legacy-1\.mov[\s\S]*capture_media_template/);
  await assembleTimeline({ media: media[0], templateVersion: 19 });
});

test('a custom start counts compounds, subtitles and default lengths in the timeline length', async () => {
  const length = async (spec) => {
    const hex = (await pool((await assembleTimeline({ startFrame: 2400, templateVersion: 19, ...spec })).buffer)).match(/<Sm2MpTimelineClip[\s\S]*?<MediaExtents>([0-9a-f]+)/)[1];
    return Buffer.from(hex, 'hex').readDoubleLE(8) * 24;
  };
  assert.equal(await length({ elements: [{ type: 'generator', track: 1, startFrame: 2400 }] }), 120);
  assert.equal(await length({ compounds: [{ name: 'C', startFrame: 2400, durationFrames: 72 }] }), 72);
  assert.equal(await length({ subtitles: [{ startFrame: 2448, durationFrames: 48, text: 'x' }] }), 96);
});

test('two cuts in one place cannot swap their markers', async () => {
  const cut = { startFrame: 86400, durationFrames: 24, markers: [{ frame: 1, color: 'Blue', name: 'a' }] };
  const media = (cuts) => ({ media: { mediaFilePath: `${ABS}a.mov`, spec: MEDIA, cuts }, templateVersion: 19 });
  await assert.rejects(assembleTimeline(media([cut, { ...cut, markers: undefined }])), /same place/);
  await assembleTimeline(media([cut, { ...cut, startFrame: 86424 }]));
});

test('caption text that looks like an input is left alone, and a partial colour keeps the rest', async () => {
  const blob = fs.readFileSync(path.join(__dirname, '..', 'templates', 'fusion-title.xml'), 'utf8').match(/<CompositionBA>([0-9a-f]+)/)[1];
  const tricky = 'Size = Input { Value = 9, } and Red1 = Input { Value = 0.5, }';
  let hex = setTitleInputs(blob, { text: tricky });
  assert.equal(decodeTitleInputs(hex).text, tricky);
  assert.equal(decodeTitleInputs(hex).color, undefined);
  assert.equal(decodeTitleInputs(hex).size, decodeTitleInputs(blob).size);
  hex = setTitleInputs(hex, { size: 0.2, color: { r: 0.1, g: 0.2, b: 0.3 } });
  assert.deepEqual([decodeTitleInputs(hex).text, decodeTitleInputs(hex).size, decodeTitleInputs(hex).color], [tricky, 0.2, { r: 0.1, g: 0.2, b: 0.3 }]);
  assert.deepEqual(decodeTitleInputs(setTitleInputs(hex, { color: { r: 0.9 } })).color, { r: 0.9, g: 0.2, b: 0.3 });
});

/** The nested fixture with one entry edited. */
async function nested(edit) {
  const zip = await JSZip.loadAsync(fs.readFileSync(FIX));
  await edit(zip);
  return zip.generateAsync({ type: 'nodebuffer' });
}
const MASTER = 'MediaPool/Master/MpFolder.xml';

test('nested sequences are found in every bin and by their plain-text names', async () => {
  const list = await drp.listNestedSequences(FIX);
  const buf = await nested(async (zip) => {
    let mp = await zip.file(MASTER).async('string');
    const hit = list.find((n) => n.kind === 'compound');
    const el = mp.match(new RegExp(`<Element>\\s*<Sm2MpCompoundClip\\b(?:(?!</Sm2MpCompoundClip>)[\\s\\S])*?${hit.sequenceDbId}[\\s\\S]*?</Sm2MpCompoundClip>\\s*</Element>`))[0];
    mp = mp.replace(el, '');
    zip.file(MASTER, mp);
    zip.file('MediaPool/Master/000_Sub/MpFolder.xml', `<Sm2MpFolder DbId="sub"><MediaVec>${el.replace(`<Name>${hit.name}</Name>`, '<Name>R &amp; D</Name>')}</MediaVec></Sm2MpFolder>`);
  });
  const found = await drp.listNestedSequences(buf);
  assert.equal(found.length, list.length);
  assert.ok((await drp.readNestedSequence(buf, { name: 'R & D' })).tracks.length);
});

test('a nested name used twice asks for the sequence id', async () => {
  const [a, b] = (await drp.listNestedSequences(FIX)).filter((n) => n.kind === 'compound');
  const buf = await nested(async (zip) => zip.file(MASTER, (await zip.file(MASTER).async('string')).replaceAll(`<Name>${b.name}</Name>`, `<Name>${a.name}</Name>`)));
  for (const call of [drp.readNestedSequence, drp.readNestedTitles, drp.setNestedTitleText]) {
    await assert.rejects(call(buf, { name: a.name, text: 'x' }), new RegExp(`${a.sequenceDbId}[\\s\\S]*${b.sequenceDbId}|${b.sequenceDbId}[\\s\\S]*${a.sequenceDbId}`));
  }
  assert.equal((await drp.readNestedSequence(buf, { sequenceDbId: b.sequenceDbId })).entry, b.entry);
});

test('title text changed in an older project comes with a warning', async () => {
  const withTitle = [];
  for (const n of await drp.listNestedSequences(FIX)) if (n.entry && (await drp.readNestedTitles(FIX, { sequenceDbId: n.sequenceDbId })).length) withTitle.push(n);
  const target = { sequenceDbId: withTitle[0].sequenceDbId, text: 'New' };
  const now = await drp.setNestedTitleText(FIX, target);
  assert.equal(now.after.text, 'New');
  assert.equal(now.warning, undefined);
  const old = await nested(async (zip) => zip.file('project.xml', (await zip.file('project.xml').async('string')).replace(/DbAppVer="21/, 'DbAppVer="19')));
  assert.match((await drp.setNestedTitleText(old, target)).warning, /black/);
});
