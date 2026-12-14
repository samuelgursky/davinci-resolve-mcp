/**
 * A clip edit changes the clip that was named, moves everything that has to move with it, and
 * leaves the rest alone, or it is refused.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const JSZip = require('jszip');
const { moveClip, deleteClip, trimClip, trimClipHead, splitClip, rippleTimeline } = require('../splice-clips');
const { placeTransition } = require('../place-transition');
const { assertOnlyEdited } = require('../edit-guard');

const item = (tag, id, start, dur, extra = '') =>
  `<Element><${tag} DbId="${id}"><FieldsBlob/><Name>${id}</Name><Start>${start}</Start><Duration>${dur}</Duration><In/>${extra}</${tag}></Element>`;
const track = (id, type, items) =>
  `<Element><Sm2TiTrack DbId="${id}"><FieldsBlob/><Type>${type}</Type><Sequence>s1</Sequence><Items>${items}</Items><LayersVec/></Sm2TiTrack></Element>`;
const container = (id, { v = '', a = '', s = '' }) =>
  `<?xml version="1.0"?>\n<Sm2SequenceContainer DbId="${id}"><FieldsBlob/><VideoTrackVec>${v}</VideoTrackVec><AudioTrackVec>${a}</AudioTrackVec><SubtitleTrackVec>${s}</SubtitleTrackVec></Sm2SequenceContainer>`;

async function drp(entries) {
  const zip = new JSZip();
  zip.file('project.xml', '<SM_Project DbId="p"/>');
  for (const [name, xml] of Object.entries(entries)) zip.file(name, xml);
  return zip.generateAsync({ type: 'nodebuffer' });
}
/** V1: c0 0-100, dissolve over 100, c1 100-200, generator 200-300, c2 300-400; V2: a title generator; A1; one subtitle. */
const full = () => drp({ 'SeqContainer/one.xml': container('one', {
  v: track('v1', 0, item('Sm2TiVideoClip', 'c0', 0, 100) + item('Sm2TiTransition', 'x1', 88, 24) + item('Sm2TiVideoClip', 'c1', 100, 100)
    + item('Sm2TiGenerator', 'g1', 200, 100) + item('Sm2TiVideoClip', 'c2', 300, 100))
    + track('v2', 0, item('Sm2TiGenerator', 'g2', 210, 20)),
  a: track('a1', 1, item('Sm2TiAudioClip', 'a0', 0, 100) + item('Sm2TiAudioClip', 'a1c', 200, 200)),
  s: track('s1', 2, item('Sm2TiGenerator', 'sub', 220, 30)),
}) });
async function positions(buf, entry = 'SeqContainer/one.xml') {
  const xml = await (await JSZip.loadAsync(buf)).file(entry).async('string');
  return Object.fromEntries([...xml.matchAll(/<Sm2Ti(?!Track)\w+ DbId="([^"]+)">[\s\S]*?<Start>(\d+)<\/Start><Duration>(\d+)/g)].map((m) => [m[1], `${m[2]}+${m[3]}`]));
}

test('a ripple moves generators, transitions and subtitles with the clips', async () => {
  const buf = await full();
  const res = await rippleTimeline(buf, { at: 200, delta: 50 });
  assert.deepEqual(await positions(res.buffer), { c0: '0+100', x1: '88+24', c1: '100+100', g1: '250+100', c2: '350+100', g2: '260+20', a0: '0+100', a1c: '250+200', sub: '270+30' });
  assert.equal(res.shifted, 5);
});

test('a ripple that would pull a transition apart is refused', async () => {
  const buf = await full();
  await assert.rejects(rippleTimeline(buf, { at: 100, delta: 50 }), /transition x1/);
  await assert.rejects(rippleTimeline(buf, { at: 200, delta: -500 }), /before frame 0/);
});

test('deleting a clip with ripple moves the generator after it and takes its transition along', async () => {
  const res = await deleteClip(await full(), { fromTrack: 1, clipDbId: 'c1', ripple: true });
  assert.deepEqual(res.removedTransitions, ['x1']);
  const at = await positions(res.buffer);
  assert.deepEqual([at.c0, at.x1, at.c1, at.g1, at.c2], ['0+100', undefined, undefined, '100+100', '200+100']);
  assert.deepEqual([at.g2, at.sub], ['210+20', '220+30'], 'other tracks are not part of a track ripple');
});

test('trims keep a transition on its cut, or are refused', async () => {
  const buf = await full();
  const shorter = await positions((await trimClip(buf, { track: 1, clipDbId: 'c0', newDuration: 80, ripple: true })).buffer);
  assert.deepEqual([shorter.c0, shorter.x1, shorter.c1, shorter.g1, shorter.c2], ['0+80', '68+24', '80+100', '180+100', '280+100']);
  await assert.rejects(trimClip(buf, { track: 1, clipDbId: 'c0', newDuration: 80 }), /transition x1/);
  await assert.rejects(trimClipHead(buf, { track: 1, clipDbId: 'c1', frames: 10 }), /transition x1/);
  const head = await positions((await trimClipHead(buf, { track: 1, clipDbId: 'c1', frames: 10, ripple: true })).buffer);
  assert.deepEqual([head.x1, head.c1, head.g1, head.c2], ['88+24', '100+90', '190+100', '290+100']);
  await assert.rejects(moveClip(buf, { fromTrack: 1, toTrack: 2, clipDbId: 'c1' }), /transition x1/);
  await assert.rejects(splitClip(buf, { track: 1, at: 105 }), /transition x1/);
  assert.equal((await trimClip(buf, { track: 1, clipDbId: 'c2', newDuration: 50 })).newDuration, 50);
});

test('an item whose position cannot be read stops a ripple instead of being left behind', async () => {
  const buf = await drp({ 'SeqContainer/one.xml': container('one', { v: track('v1', 0, item('Sm2TiVideoClip', 'c0', 0, 100) + item('Sm2TiFutureThing', 'f', 'later', 5)) }) });
  await assert.rejects(rippleTimeline(buf, { at: 100, delta: 10 }), /Sm2TiFutureThing f/);
});

test('the right half of a split keeps its own grade version active', async () => {
  const versions = '<pLmVerTable><ListMgt::LmVersionTable DbId="aa01"><pActive>aa03</pActive><Locals>'
    + '<Element><ListMgt::LmVersion DbId="aa02"><Body>80</Body></ListMgt::LmVersion></Element>'
    + '<Element><ListMgt::LmVersion DbId="aa03"><Body>81</Body></ListMgt::LmVersion></Element></Locals></ListMgt::LmVersionTable></pLmVerTable>';
  const buf = await drp({ 'SeqContainer/one.xml': container('one', { v: track('v1', 0, item('Sm2TiVideoClip', 'c0', 0, 100, versions)) }) });
  const res = await splitClip(buf, { track: 1, at: 40 });
  const xml = await (await JSZip.loadAsync(res.buffer)).file('SeqContainer/one.xml').async('string');
  const [left, right] = xml.match(/<Sm2TiVideoClip[\s\S]*?<\/Sm2TiVideoClip>/g);
  const active = (c) => [c.match(/<pActive>([^<]+)/)[1], c.match(/LmVersion DbId="([^"]+)"><Body>81/)[1]];
  assert.deepEqual(active(left), ['aa03', 'aa03']);
  const [pointer, own] = active(right);
  assert.equal(pointer, own);
  assert.notEqual(pointer, 'aa03');
});

test('an audio clip moves between existing tracks, and a new audio track is refused', async () => {
  const buf = await drp({ 'SeqContainer/one.xml': container('one', { v: track('v1', 0, ''), a: track('a1', 1, item('Sm2TiAudioClip', 'a0', 0, 100)) + track('a2', 1, '') }) });
  assert.equal((await moveClip(buf, { trackType: 'audio', fromTrack: 1, toTrack: 2, clipDbId: 'a0' })).createdTracks, 0);
  await assert.rejects(moveClip(buf, { trackType: 'audio', fromTrack: 1, toTrack: 3, clipDbId: 'a0' }), /audio track 3 does not exist/);
  assert.equal((await moveClip(await full(), { fromTrack: 1, toTrack: 4, clipDbId: 'c2' })).createdTracks, 2, 'video tracks still grow');
});

test('a name that fits two clips, and a project with two timelines, ask for an id', async () => {
  const clips = item('Sm2TiVideoClip', 'c0', 0, 100) + item('Sm2TiVideoClip', 'c00', 100, 100);
  const one = await drp({ 'SeqContainer/one.xml': container('one', { v: track('v1', 0, clips) }) });
  await assert.rejects(trimClip(one, { track: 1, nameContains: 'c0', newDuration: 9 }), /c0, c00/);
  assert.equal((await trimClip(one, { track: 1, nameContains: 'c00', newDuration: 9 })).trimmedClipDbId, 'c00');
  const two = await drp({
    'SeqContainer/one.xml': container('one', { v: track('v1', 0, clips) }),
    'SeqContainer/two.xml': container('two', { v: track('v9', 0, clips) }),
  });
  await assert.rejects(trimClip(two, { track: 1, clipDbId: 'c0', newDuration: 9 }), /timelineUuid[\s\S]*one[\s\S]*two/);
  assert.equal((await trimClip(two, { track: 1, clipDbId: 'c0', newDuration: 9, timelineUuid: 'two' })).timelineUuid, 'two');
});

test('an edit that changes anything it did not declare is caught', async () => {
  const before = await full();
  const entry = 'SeqContainer/one.xml';
  const change = async (name, edit) => {
    const zip = await JSZip.loadAsync(before);
    zip.file(name, edit(await zip.file(name).async('string')));
    return zip.generateAsync({ type: 'nodebuffer' });
  };
  const allowed = { entry, changed: ['c0'] };
  const trimmed = await change(entry, (x) => x.replace('<Start>0</Start><Duration>100', '<Start>0</Start><Duration>90'));
  await assertOnlyEdited(before, trimmed, allowed);
  await assert.rejects(assertOnlyEdited(before, trimmed, { entry }), /c0/);
  await assert.rejects(assertOnlyEdited(before, await change(entry, (x) => x.replace('<Name>g2</Name>', '<Name>no</Name>')), allowed), /g2/);
  await assert.rejects(assertOnlyEdited(before, await change(entry, (x) => x.replace('<Type>2</Type>', '<Type>7</Type>')), allowed), /outside its items/);
  await assert.rejects(assertOnlyEdited(before, await change('project.xml', () => '<SM_Project DbId="q"/>'), allowed), /project\.xml/);
});

test('the tool refuses a selector it does not know instead of editing the first clip', async (t) => {
  const { drpTool } = await import('../../../server/tools/drp.mjs');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'splice-safety-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const drpPath = path.join(dir, 'in.drp');
  fs.writeFileSync(drpPath, await full());
  const args = { drpPath, outputPath: path.join(dir, 'out.drp'), fromTrack: 1 };
  await assert.rejects(drpTool.handler({ action: 'delete_clip', args: { ...args, clipId: 'c2' } }), /clipId/);
  assert.equal(fs.existsSync(args.outputPath), false);
  const ok = await drpTool.handler({ action: 'delete_clip', args: { ...args, clipDbId: 'c2', overwrite: true } });
  assert.equal(ok.deletedClipDbId, 'c2');
});

test('a transition can still be placed and then rippled past', async () => {
  const placed = await placeTransition(await full(), { track: 1, atFrame: 200, durationFrames: 10 });
  const res = await rippleTimeline(placed.buffer, { at: 300, delta: 5 });
  assert.equal((await positions(res.buffer)).c2, '305+100');
});

test('a lone timeline next to compounds needs no id, and answers to any id the pool knows', async () => {
  const { assembleTimeline } = require('../assemble-timeline');
  const { placeGenerator } = require('../place-generator');
  const { buffer } = await assembleTimeline({ timelineName: 'Cut & Run', templateVersion: 19, compounds: [{ name: 'CMP', startFrame: 86400, durationFrames: 48 }] });
  const placed = await placeGenerator(buffer, { startFrame: 86500, durationFrames: 10 });
  const pool = await (await JSZip.loadAsync(buffer)).file('MediaPool/Master/MpFolder.xml').async('string');
  const timeline = pool.match(/<Sm2Timeline DbId="([^"]+)"/)[1];
  assert.equal((await placeGenerator(buffer, { startFrame: 86500, timelineUuid: timeline })).timelineUuid, placed.timelineUuid);
});
