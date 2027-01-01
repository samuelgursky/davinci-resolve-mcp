/**
 * Interchange readers and writers must keep every cut where it was, and say what they left out.
 * Round trips compare event count, record range and source range. Offline; every file is made here.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import { parsePrprojDoc } from '../server/prproj.mjs';
import { eventsToOTIO, eventsToEDL, eventsToDrtSpec, eventsToAssembleSpec, authorInterchange, verifyRoundtrip } from '../server/author-interchange.mjs';
import { parseOTIO, parseEDL, parseXMEMLEvents, diffChangelist, timingGuards, conformManifest, listTransitions } from '../server/editorial.mjs';
import { pickSequence } from '../server/interchange-common.mjs';
import { setAafProbeCommandForTests } from '../server/aaf.mjs';
import { editorialTool } from '../server/tools/editorial.mjs';
import { drtTool } from '../server/tools/drt.mjs';

const TMP = fs.mkdtempSync(path.join(os.tmpdir(), 'interchange-'));
test.after(() => fs.rmSync(TMP, { recursive: true, force: true }));
const file = (name, text) => { const p = path.join(TMP, name); fs.writeFileSync(p, text); return p; };
const call = (action, args) => editorialTool.handler({ action, args });

const ev = (track, source, recIn, recOut, srcIn = 0, extra = {}) => ({
  track, source, srcIn, srcOut: srcIn + (recOut - recIn), recIn, recOut, speed: 100, reverse: false, transition: null, fps: 24, ...extra,
});
const ranges = (events) => events.map((e) => `${e.track} ${e.source} rec ${e.recIn}-${e.recOut} src ${e.srcIn}-${e.srcOut}`);

// ── Premiere ───────────────────────────────────────────────────────────

const TICK = 254016000000 / 24;
const tag = (name, frames) => (frames == null ? '' : `<${name}>${frames * TICK}</${name}>`);
let nextId = 1000;
/** One Premiere sequence: items are {rec:[in,out], src:[in,out], media | nest, extra}. */
const sequence = (id, name, items, { markers = '', fps = 24, items2 = '' } = {}) => {
  let out = '';
  const refs = items.map((it) => {
    const n = (nextId += 10);
    if (it.missing) return `<TrackItem ObjectRef="${n}"/>`;
    const source = it.nest
      ? `<VideoSequenceSource ObjectID="${n + 3}"><SequenceSource><Sequence ObjectURef="${it.nest}"/></SequenceSource></VideoSequenceSource>`
      : `<VideoMediaSource ObjectID="${n + 3}"><MediaSource><Media ObjectRef="${n + 4}"/></MediaSource></VideoMediaSource><Media ObjectID="${n + 4}"><FilePath>/m/${it.media}</FilePath></Media>`;
    const [inPt, outPt] = it.src || [];
    out += `<VideoClipTrackItem ObjectID="${n}"><ClipTrackItem><TrackItem>${tag('Start', it.rec[0])}${tag('End', it.rec[1])}</TrackItem><SubClip ObjectRef="${n + 1}"/></ClipTrackItem></VideoClipTrackItem>`
      + `<SubClip ObjectID="${n + 1}"><Clip ObjectRef="${n + 2}"/><Name>x</Name></SubClip>`
      + `<VideoClip ObjectID="${n + 2}"><Clip><Source ObjectRef="${n + 3}"/>${tag('InPoint', inPt)}${tag('OutPoint', outPt)}${it.extra || ''}</Clip></VideoClip>${source}`;
    return `<TrackItem ObjectRef="${n}"/>`;
  }).join('');
  const t = (nextId += 10);
  return `<Sequence ObjectUID="${id}"><Node><Properties><Name>${name}</Name><FrameRate>${fps}</FrameRate></Properties></Node><VideoTracks><Track ObjectRef="${t}"/></VideoTracks>${markers}</Sequence>`
    + `<VideoTrack ObjectID="${t}"><TrackItems>${refs}${items2}</TrackItems></VideoTrack>${out}`;
};
const project = (...parts) => `<PremiereData Version="3">${parts.join('')}</PremiereData>`;
const REEL1 = [{ rec: [0, 48], src: [10, 58], media: 'a.mov' }, { rec: [48, 96], src: [0, 48], media: 'b.mov' }];
const REEL2 = [{ rec: [0, 24], src: [5, 29], media: 'c.mov' }];

test('a Premiere project with several sequences asks which one, everywhere it is read', async () => {
  const p = file('two.prproj', project(sequence('s1', 'REEL 1', REEL1), sequence('s2', 'REEL 2', REEL2)));
  const ask = /2 sequences with events.*sequenceName or sequenceIndex.*0:REEL 1, 1:REEL 2/;
  await assert.rejects(() => call('parse_interchange', { format: 'prproj', content: p }), ask);
  await assert.rejects(() => call('convert_to_interchange', { sourcePath: p, target: 'otio' }), ask);
  const one = await call('parse_interchange', { format: 'prproj', content: p, sequenceName: 'REEL 2' });
  assert.deepEqual([one.sequence, ranges(one.events)], ['REEL 2', ['V c.mov rec 0-24 src 5-29']]);
  const out = await call('convert_to_interchange', { sourcePath: p, target: 'otio', sequenceIndex: 0 });
  assert.deepEqual([out.sequence, ranges(parseOTIO(out.content))], ['REEL 1', ['V a.mov rec 0-48 src 10-58', 'V b.mov rec 48-96 src 0-48']]);
  await assert.rejects(() => call('parse_interchange', { format: 'prproj', content: p, sequenceIndex: 2 }), /out of range/);
});

test('control: a Premiere project with one used sequence needs no new parameter', async () => {
  const p = file('one.prproj', project(sequence('s1', 'REEL 1', REEL1), sequence('s9', 'EMPTY', [])));
  const r = await call('parse_interchange', { format: 'prproj', content: p });
  assert.deepEqual([r.sequence, r.count, r.droppedCount, r.dropped], ['REEL 1', 2, 0, []]);
});

test('two Premiere sequences of one name are told apart by index', async () => {
  const p = file('same.prproj', project(sequence('s1', 'CUT', REEL1), sequence('s2', 'CUT', REEL2)));
  await assert.rejects(() => call('parse_interchange', { format: 'prproj', content: p, sequenceName: 'CUT' }), /2 sequences are named "CUT".*sequenceIndex \(0 or 1\)/);
  assert.equal((await call('parse_interchange', { format: 'prproj', content: p, sequenceIndex: 1 })).count, 1);
});

const nestedEvents = (inner, use, opts) => parsePrprojDoc(Buffer.from(project(sequence('p', 'PARENT', [{ nest: 'n', ...use }]), sequence('n', 'INNER', inner, opts))))
  .sequences.find((s) => s.name === 'PARENT').events;

test('a nested Premiere sequence keeps the speed, direction and ticks of the clip that uses it', () => {
  const inner = [{ rec: [0, 40], src: [100, 140], media: 'a.mov' }, { rec: [40, 100], src: [0, 60], media: 'b.mov' }];
  const fast = nestedEvents(inner, { rec: [10, 50], src: [0, 80] });
  assert.deepEqual(ranges(fast), ['V a.mov rec 10-30 src 100-140', 'V b.mov rec 30-50 src 0-40']);
  assert.deepEqual(fast.map((e) => e.speed), [200, 200]);
  assert.equal(fast[1].srcOutTicks, 40 * TICK);
  const back = nestedEvents(inner, { rec: [0, 100], src: [100, 0] });
  assert.deepEqual(ranges(back), ['V b.mov rec 0-60 src 0-60', 'V a.mov rec 60-100 src 100-140']);
  assert.ok(back.every((e) => e.reverse && e.speed === 100));
  // control: at full speed only the window is cut
  const plain = nestedEvents(inner, { rec: [10, 50], src: [20, 60] });
  assert.deepEqual(ranges(plain), ['V a.mov rec 10-30 src 120-140', 'V b.mov rec 30-50 src 0-20']);
  assert.deepEqual([plain[0].srcInTicks, plain[1].srcOutTicks], [120 * TICK, 20 * TICK]);
});

test('a nested Premiere sequence at another rate lands in the parent\'s frames', () => {
  const events = nestedEvents([{ rec: [0, 24], src: [0, 24], media: 'a.mov' }, { rec: [24, 48], src: [24, 48], media: 'b.mov' }], { rec: [0, 48], src: [0, 48] }, { fps: 48 });
  assert.deepEqual(ranges(events), ['V a.mov rec 0-24 src 0-24', 'V b.mov rec 24-48 src 24-48']);
  assert.ok(events.every((e) => e.fps === 24));
});

test('a Premiere clip with no in or out point is not a freeze frame, and a marker with no position is not at zero', async () => {
  const markers = '<MarkerOwner><Markers ObjectRef="7"/></MarkerOwner>';
  const p = file('bare.prproj', project(sequence('s1', 'R', [...REEL2, { rec: [24, 48], media: 'bare.mov' }], { markers }),
    '<Markers ObjectID="7"><Markers><Marker><Second ObjectRef="8"/></Marker><Marker><Second ObjectRef="9"/></Marker></Markers></Markers>',
    `<Marker ObjectID="8"><Name>lost</Name></Marker><Marker ObjectID="9"><Name>kept</Name><Position>${12 * TICK}</Position></Marker>`));
  const r = await call('parse_interchange', { format: 'prproj', content: p });
  const bare = r.events[1];
  assert.deepEqual([bare.speed, bare.srcIn, bare.srcOut, bare.sourceRangeUnknown], [100, null, null, true]);
  assert.deepEqual(r.markers.map((m) => [m.name, m.frame]), [['kept', 12]]);
  assert.ok(r.dropped.some((d) => d.kind === 'marker' && d.name === 'lost'));
  const out = await call('convert_to_interchange', { sourcePath: p, target: 'otio' });
  assert.deepEqual(ranges(parseOTIO(out.content)), ['V c.mov rec 0-24 src 5-29']);
  assert.match(out.dropped.find((d) => d.name === 'bare.mov').reason, /no source in or out point/);
});

test('a Premiere track item that cannot be read is named, not skipped in silence', async () => {
  const odd = '<TrackItem ObjectRef="5"/><TrackItem ObjectRef="6"/>';
  const p = file('odd.prproj', project(sequence('s1', 'R', [...REEL2, { missing: true }], { items2: odd }),
    '<CaptionTrackItem ObjectID="5"/>', `<VideoTransitionTrackItem ObjectID="6"><Start>${500 * TICK}</Start><End>${510 * TICK}</End></VideoTransitionTrackItem>`));
  const r = await call('parse_interchange', { format: 'prproj', content: p });
  assert.equal(r.count, 1);
  assert.deepEqual(r.dropped.map((d) => d.kind).sort(), ['track item', 'track item', 'transition']);
});

test('a backwards Premiere clip of unknown length is left out of every file that would place it', async () => {
  const events = [ev('V', 'a.mov', 0, 24), ev('V', 'rev.mov', 24, 48, 100, { reverse: true, reverseOriginUnknown: true }), ev('V', 'b.mov', 48, 72)];
  for (const target of ['otio', 'edl', 'drt']) {
    const r = await authorInterchange(events, target);
    assert.deepEqual(r.dropped.map((d) => d.name), ['rev.mov'], target);
    assert.ok(!JSON.stringify(r.content ?? r.spec).includes('rev'), target);
  }
  const spec = { width: 64, height: 36, frameCount: 480, fps: 24 };
  const sourceMap = Object.fromEntries(['a.mov', 'b.mov', 'rev.mov'].map((s) => [s, { mediaFilePath: `/m/${s}`, spec }]));
  const { spec: built, report } = eventsToAssembleSpec(events, { sourceMap });
  assert.deepEqual(built.media.map((m) => m.mediaFilePath), ['/m/a.mov', '/m/b.mov']);
  assert.deepEqual(report.unplaceableEvents.map((d) => d.name), ['rev.mov']);
});

// ── writers ────────────────────────────────────────────────────────────

const AAF_DISSOLVE = [ev('V', 'a.mov', 0, 100, 10), ev('V', 'b.mov', 88, 160, 20, { transition: { type: 'dissolve', duration: 12, alignment: 'start' } }), ev('V', 'c.mov', 160, 200, 30)];

test('an AAF dissolve, which overlaps its neighbours, does not move the cuts after it', async () => {
  const r = await authorInterchange(AAF_DISSOLVE, 'otio');
  const want = ['V a.mov rec 0-88 src 10-98', 'V b.mov rec 88-160 src 20-92', 'V c.mov rec 160-200 src 30-70'];
  const back = parseOTIO(r.doc);
  assert.deepEqual(ranges(back), want);
  assert.deepEqual([back[1].transition.duration, back[1].transition.inOffset, r.dropped], [12, 0, []]);
  assert.equal(verifyRoundtrip(AAF_DISSOLVE, back).pass, true);
  const clips = eventsToDrtSpec(AAF_DISSOLVE).timelines[0].videoTracks[0].clips;
  assert.deepEqual(clips.map((c) => [c.start, c.duration]), [[0, 88], [88, 72], [160, 40]]);
  const edl = parseEDL(eventsToEDL(AAF_DISSOLVE)).filter((e) => e.recOut > e.recIn);
  assert.deepEqual(edl.map((e) => [e.recIn, e.recOut]), [[0, 88], [88, 160], [160, 200]]);
});

test('two events at one position on one track: the first stays, the second is named', async () => {
  const events = [ev('V', 'a.mov', 0, 100), ev('V', 'matte.mov', 0, 100), ev('V', 'b.mov', 100, 148), ev('A', 'a.mov', 0, 100)];
  for (const target of ['otio', 'drt']) {
    const r = await authorInterchange(events, target);
    const back = r.doc ? parseOTIO(r.doc).map((e) => [e.track, e.source, e.recIn]) : null;
    if (back) assert.deepEqual(back, [['V', 'a.mov', 0], ['V', 'b.mov', 100], ['A', 'a.mov', 0]]);
    assert.deepEqual(r.dropped.map((d) => [d.name, d.recIn, d.recOut]), [['matte.mov', 0, 100]], target);
    assert.match(r.dropped[0].reason, /same track/);
  }
});

test('a fade\'s zero-length black leg does not restart the record count', () => {
  const events = [ev('V', 'a.mov', 0, 48, 0, { transition: { type: 'd', duration: 12, recStart: 0 } }), ev('V', 'BL', 0, 0), ev('V', 'b.mov', 60, 80)];
  const back = parseOTIO(eventsToOTIO(events)).filter((e) => e.recOut > e.recIn);
  assert.deepEqual(back.map((e) => [e.source, e.recIn, e.recOut]), [['a.mov', 0, 48], ['b.mov', 60, 80]]);
});

test('a marker is never written as a clip', async () => {
  const marker = { track: 'MARKER', source: '', recIn: 30, recOut: null, name: 'check', color: 'RED', fps: 24 };
  const events = [ev('V', 'a.mov', 0, 48), marker, ev('V', 'b.mov', 48, 96)];
  for (const target of ['otio', 'edl', 'drt']) {
    const r = await authorInterchange(events, target);
    assert.deepEqual(r.dropped.map((d) => [d.kind, d.name, d.recIn]), [['marker', 'check', 30]], target);
  }
  assert.equal(parseOTIO(eventsToOTIO(events)).length, 2);
  assert.equal(parseEDL(eventsToEDL(events)).length, 2);
  assert.equal(eventsToDrtSpec(events).timelines[0].videoTracks[0].clips.length, 2);
});

test('an EDL names each source once, and says which clips one picture track cannot hold', async () => {
  const events = [ev('V', '/m/INTERVIEW_A.mov', 0, 24), ev('V', '/m/INTERVIEW_B.mov', 24, 48), ev('V', '/m/INTERVIEW_A.mov', 48, 72),
    ev('V', '/m/BL.mov', 72, 96), ev('V2', '/m/over.mov', 10, 20), ev('V2', '/m/tail.mov', 96, 120), ev('A', '/m/mix.wav', 0, 96)];
  const r = await authorInterchange(events, 'edl');
  const back = parseEDL(r.content);
  assert.equal(back.length, 5);
  assert.equal(new Set(back.map((e) => e.source)).size, 4);
  assert.equal(back[0].source, back[2].source);
  assert.deepEqual(back.map((e) => r.reels[e.source]), ['/m/INTERVIEW_A.mov', '/m/INTERVIEW_B.mov', '/m/INTERVIEW_A.mov', '/m/BL.mov', '/m/tail.mov']);
  assert.ok(back.every((e) => e.source.length <= 8 && e.source !== 'BL'));
  assert.deepEqual(r.dropped.map((d) => d.name).sort(), ['/m/mix.wav', '/m/over.mov']);
});

test('a Windows path gives an OTIO clip its file name', () => {
  const clip = eventsToOTIO([ev('V', 'D:\\footage\\a.mov', 0, 24)]).tracks.children[0].children[0];
  assert.deepEqual([clip.name, clip.media_references.DEFAULT_MEDIA.name, clip.media_references.DEFAULT_MEDIA.target_url], ['a.mov', 'a.mov', 'D:\\footage\\a.mov']);
});

test('OTIO source timecode counted at another rate is converted, not mixed', () => {
  const at = (extra) => eventsToOTIO([ev('V', 'a.mov', 0, 48, 24, extra)]).tracks.children[0].children[0].source_range.start_time.value;
  assert.equal(at({ srcTcFrame: 108030, srcTcFps: 30 }), 86424);
  assert.equal(at({ srcTcFrame: 86424, srcTcFps: 24 }), 86424);
});

test('every reader and writer keeps event count, record range and source range', async () => {
  const events = [ev('V', 'A001', 0, 48, 10), ev('V', 'B002', 60, 108, 200), ev('V', 'A001', 108, 120, 400)];
  const want = ranges(events);
  assert.deepEqual(ranges(parseOTIO((await authorInterchange(events, 'otio')).content)), want);
  assert.deepEqual(ranges(parseEDL((await authorInterchange(events, 'edl')).content)), want);
  const drt = file('trip.drt', (await authorInterchange(events, 'drt')).buffer);
  const { parseDRT } = (await import('../server/libs.mjs')).drt();
  const clips = (await parseDRT(drt)).timelines[0].videoTracks[0].clips;
  assert.deepEqual(clips.map((c) => [c.mediaFilePath, c.start, c.duration, c.in]), events.map((e) => [e.source, e.recIn, e.recOut - e.recIn, e.srcIn]));
});

// ── frame rates ────────────────────────────────────────────────────────

test('convert_to_interchange reads an EDL at the rate it was given', async () => {
  const p = file('pal.edl', 'TITLE: X\n001  A001 V     C        00:00:01:00 00:00:03:00 00:00:10:00 00:00:12:00\n');
  const r = await call('convert_to_interchange', { sourcePath: p, target: 'otio', fps: 25 });
  const [e] = parseOTIO(r.content);
  assert.deepEqual([e.srcIn, e.recIn, e.recOut, e.fps], [25, 250, 300, 25]);
  assert.equal(r.fpsAssumed, undefined);
  const assumed = await call('parse_interchange', { format: 'edl', content: fs.readFileSync(p, 'utf8') });
  assert.equal(assumed.fpsAssumed, 24);
});

const xmeml = (rate, body, wrap = (s) => s) => `<?xml version="1.0"?><!DOCTYPE xmeml><xmeml version="4">${wrap(`<sequence><name>S</name>${rate}<media><video><track>${body}</track></video></media></sequence>`)}</xmeml>`;
const item = (name, start, end, inF, extra = '') => `<clipitem><name>${name}</name><start>${start}</start><end>${end}</end><in>${inF}</in><out>${inF + end - start}</out><file><pathurl>file://localhost/m/${name}</pathurl></file>${extra}</clipitem>`;
const RATE = (t, ntsc) => `<rate><timebase>${t}</timebase><ntsc>${ntsc}</ntsc></rate>`;

test('an FCP7 XML is read at its own rate', () => {
  const fps = (t, ntsc, opts) => parseXMEMLEvents(xmeml(RATE(t, ntsc), item('a.mov', 0, 24, 0)), opts)[0].fps;
  assert.deepEqual([fps(25, 'FALSE'), fps(24, 'TRUE'), fps(30, 'TRUE'), fps(24, 'FALSE')], [25, 23.976, 29.97, 24]);
  assert.equal(fps(25, 'FALSE', { fps: 50 }), 50, 'a rate the caller gives still wins');
});

test('one rate written two ways is not a frame-rate slip; 23.976 against 24 is', () => {
  const g = (a, b) => timingGuards([ev('V', 'a', 0, 24, 0, { fps: a })], [ev('V', 'a', 0, 24, 0, { fps: b })]).flags.map((f) => f.kind);
  assert.deepEqual([g(23.976, 23.976024), g(29.97, 30000 / 1001), g(23.98, 23.976)], [[], [], []]);
  assert.deepEqual([g(24, 23.976), g(24, 25)], [['framerate_slip'], ['framerate_slip']]);
});

const RT = (value, rate) => ({ OTIO_SCHEMA: 'RationalTime.1', value, rate });
const otioClip = (name, start, dur, rate, extra = {}) => ({ OTIO_SCHEMA: 'Clip.1', name, source_range: { start_time: RT(start, rate), duration: RT(dur, rate) }, media_reference: { name }, ...extra });
const otioDoc = (children, extra = {}) => ({ OTIO_SCHEMA: 'Timeline.1', global_start_time: RT(0, 24), tracks: { children: [{ OTIO_SCHEMA: 'Track.1', kind: 'Video', children }] }, ...extra });

test('OTIO clips at another rate are placed in the timeline\'s frames', () => {
  const events = parseOTIO(otioDoc([otioClip('a', 0, 24, 24), otioClip('b', 60, 60, 60), otioClip('c', 0, 24, 24)]));
  assert.deepEqual(ranges(events), ['V a rec 0-24 src 0-24', 'V b rec 24-48 src 24-48', 'V c rec 48-72 src 0-24']);
  assert.deepEqual(events[1].nativeSource, { srcIn: 60, srcOut: 120, fps: 60 });
  assert.ok(events.every((e) => e.fps === 24));
  // control: 24 and 23.976 count the same frames
  assert.deepEqual(ranges(parseOTIO(otioDoc([otioClip('a', 7, 24000, 23.976), otioClip('b', 0, 24, 24)]))), ['V a rec 0-24000 src 7-24007', 'V b rec 24000-24024 src 0-24']);
});

test('an OTIO child no reader knows still takes its time, and is named', async () => {
  const r = await call('parse_interchange', { format: 'otio', content: otioDoc([otioClip('a', 0, 24, 24), { OTIO_SCHEMA: 'Mystery.1', name: 'title', source_range: { start_time: RT(0, 24), duration: RT(10, 24) } }, otioClip('b', 0, 24, 24)]) });
  assert.deepEqual(r.events.map((e) => [e.source, e.recIn]), [['a', 0], ['b', 34]]);
  assert.deepEqual(r.dropped.map((d) => [d.kind, d.name, d.recIn]), [['Mystery', 'title', 24]]);
});

test('a compound trimmed around a reversed clip keeps the frames that play', () => {
  const inner = { OTIO_SCHEMA: 'Track.1', kind: 'Video', children: [otioClip('a', 100, 50, 24, { effects: [{ OTIO_SCHEMA: 'LinearTimeWarp.1', time_scalar: -1 }] })] };
  const doc = (start, dur) => otioDoc([{ OTIO_SCHEMA: 'Stack.1', name: 'C', source_range: { start_time: RT(start, 24), duration: RT(dur, 24) }, children: [inner] }]);
  const range = (s, d) => { const [e] = parseOTIO(doc(s, d)); return [e.recIn, e.recOut, e.srcIn, e.srcOut]; };
  assert.deepEqual(range(10, 40), [0, 40, 100, 140]);
  assert.deepEqual(range(0, 40), [0, 40, 110, 150]);
  assert.deepEqual(range(0, 50), [0, 50, 100, 150]);
});

// ── switched off in the edit ───────────────────────────────────────────

const OFF = { enabled: false };
const otioTracks = (...tracks) => ({ ...otioDoc([]), tracks: { OTIO_SCHEMA: 'Stack.1', children: tracks.map(([children, extra]) => ({ OTIO_SCHEMA: 'Track.1', kind: 'Video', children, ...extra })) } });
const otioDissolve = { OTIO_SCHEMA: 'Transition.1', transition_type: 'SMPTE_Dissolve', in_offset: RT(6, 24), out_offset: RT(6, 24) };
const readOtio = (content) => call('parse_interchange', { format: 'otio', content });
const live = (r) => r.events.map((e) => [e.track, e.source, e.recIn, e.recOut]);
const lost = (r) => r.dropped.map((d) => [d.kind, d.name, d.track, d.recIn ?? null, d.recOut ?? null]);

test('a disabled OTIO clip is left out and named, and the cuts after it stay where they were', async () => {
  const doc = otioTracks([[otioClip('a', 0, 24, 24), otioClip('take2', 0, 24, 24, OFF), otioClip('b', 0, 24, 24)]], [[otioClip('over', 0, 48, 24, OFF)]]);
  const r = await readOtio(doc);
  assert.deepEqual(live(r), [['V', 'a', 0, 24], ['V', 'b', 48, 72]]);
  assert.deepEqual(lost(r), [['clip', 'take2', 'V', 24, 48], ['clip', 'over', 'V2', 0, 48]]);
  assert.ok(r.dropped.every((d) => /disabled/.test(d.reason)));
  const source = file('off.otio', JSON.stringify(doc));
  for (const target of ['otio', 'edl', 'drt']) {
    const out = await call('convert_to_interchange', { sourcePath: source, target });
    assert.deepEqual([out.eventCount, out.droppedCount], [2, 2], target);
    assert.doesNotMatch(JSON.stringify(out.content ?? out.spec), /take2|over/i, target);
  }
  assert.equal((await call('list_sequences', { path: source })).sequences[0].eventCount, 2);
});

test('a disabled OTIO track is left out with its clip count, and the track above keeps its number', async () => {
  const r = await readOtio(otioTracks([[otioClip('a', 0, 24, 24)]], [[otioClip('x', 0, 24, 24), otioDissolve, otioClip('y', 0, 24, 24)], { name: 'ALTS', ...OFF }], [[otioClip('top', 0, 24, 24)]]));
  assert.deepEqual(live(r), [['V', 'a', 0, 24], ['V3', 'top', 0, 24]]);
  assert.deepEqual(r.dropped.map((d) => [d.kind, d.name, d.track, d.count]), [['track', 'ALTS', 'V2', 2]]);
  assert.equal(r.droppedCount, 2);
});

test('a disabled compound, and a disabled clip or track inside one, are left out', async () => {
  const stack = (children, extra) => ({ OTIO_SCHEMA: 'Stack.1', name: 'C', source_range: { start_time: RT(0, 24), duration: RT(24, 24) }, children, ...extra });
  const track = (children, extra) => ({ OTIO_SCHEMA: 'Track.1', kind: 'Video', children, ...extra });
  const whole = await readOtio(otioDoc([stack([track([otioClip('in', 0, 24, 24)])], OFF), otioClip('b', 0, 24, 24)]));
  assert.deepEqual([live(whole), lost(whole)], [[['V', 'b', 24, 48]], [['compound', 'C', 'V', 0, 24]]]);
  const parts = await readOtio(otioDoc([stack([track([otioClip('in', 0, 12, 24), otioClip('alt', 0, 12, 24, OFF)]), track([otioClip('x', 0, 24, 24)], OFF), track([otioClip('top', 0, 24, 24)])])]));
  assert.deepEqual(live(parts), [['V', 'in', 0, 12], ['V3', 'top', 0, 24]]);
  assert.deepEqual(parts.dropped.map((d) => [d.kind, d.track, d.inSequence]), [['clip', 'V', 'C'], ['track', 'V2', 'C']]);
});

test('a dissolve beside a disabled OTIO clip becomes a fade; between two of them it goes too', async () => {
  const fades = (...children) => readOtio(otioDoc(children)).then((r) => [listTransitions(r.events).map((t) => [t.outgoing, t.incoming, t.start, t.end]), r.dropped.map((d) => d.kind)]);
  const a = otioClip('a', 0, 24, 24), off = otioClip('off', 0, 24, 24, OFF);
  assert.deepEqual(await fades(a, otioDissolve, off, otioDissolve, a), [[['a', 'BL', 18, 30], ['BL', 'a', 42, 54]], ['clip']]);
  assert.deepEqual(await fades(a, off, otioDissolve, off, a), [[], ['clip', 'transition', 'clip']]);
  assert.deepEqual(await fades(otioDissolve, off, a), [[], ['transition', 'clip']]);
  assert.deepEqual(await fades(a, off, otioDissolve), [[], ['clip', 'transition']]);
});

test('switching a clip off is a change in the changelist, in OTIO and in FCP7 XML', async () => {
  const otio = (extra) => otioDoc([otioClip('a', 0, 24, 24), otioClip('b', 0, 24, 24, extra)]);
  const xml = (flag) => xmeml(RATE(24, 'FALSE'), item('a', 0, 24, 0) + item('b', 24, 48, 0).replace('<start>', `<enabled>${flag}</enabled><start>`));
  for (const [on, off] of [[parseOTIO(otio({})), parseOTIO(otio(OFF))], [parseXMEMLEvents(xml('TRUE')), parseXMEMLEvents(xml('FALSE'))]]) {
    const r = await call('turnover_changelist', { old: on, new: off });
    assert.deepEqual(r.changes.map((c) => [c.kind, c.source]), [['gone', 'b']]);
  }
  assert.deepEqual(parseOTIO(otio({ enabled: true })), parseOTIO(otio({})));
});

test('a disabled FCP7 XML clip, generator or track is left out and named, and the rest stays', async () => {
  const off = (text) => text.replace('<start>', '<enabled>FALSE</enabled><start>');
  const matte = '<generatoritem><name>Solid Color</name><start>24</start><end>48</end><in>0</in><out>24</out></generatoritem>';
  const cross = (at) => `<transitionitem><start>${at - 6}</start><end>${at + 6}</end><alignment>center</alignment></transitionitem>`;
  const read = (body, wrap) => call('parse_interchange', { format: 'xml', content: xmeml(RATE(24, 'FALSE'), body, wrap) });
  const one = await read(item('a', 0, 24, 0) + off(item('alt', 24, 48, 0)) + item('b', 48, 72, 0) + '<enabled>TRUE</enabled>');
  assert.deepEqual([live(one), lost(one)], [[['V', 'a', 0, 24], ['V', 'b', 48, 72]], [['clip', 'alt', 'V', 24, 48]]]);
  const black = await read(item('a', 0, 24, 0) + off(matte));
  assert.deepEqual([live(black), lost(black)], [[['V', 'a', 0, 24]], [['generator', 'Solid Color', 'V', 24, 48]]]);
  const faded = await read(item('a', 0, 24, 0) + off(item('alt', 24, 48, 0)) + item('b', 48, 72, 0) + cross(24) + cross(48));
  assert.deepEqual(listTransitions(faded.events).map((t) => [t.outgoing, t.incoming, t.start]), [['BL', 'b', 42], ['a', 'BL', 18]]);
  // the second of three tracks is off
  const track = (body) => `<track>${body}</track>`;
  const three = await read(item('a', 0, 24, 0), (s) => s.replace('</track>', `</track>${track(`${item('x', 0, 24, 0)}${item('y', 24, 48, 0)}<enabled>FALSE</enabled>`)}${track(item('top', 0, 24, 0))}`));
  assert.deepEqual(live(three), [['V', 'a', 0, 24], ['V3', 'top', 0, 24]]);
  assert.deepEqual(three.dropped.map((d) => [d.kind, d.track, d.count]), [['track', 'V2', 2]]);
});

// ── FCP7 XML and EDL ───────────────────────────────────────────────────

test('an XML with its sequence inside a project is read; one with none, or FCPXML, is refused', async () => {
  const body = item('a.mov', 0, 24, 0);
  const inProject = xmeml(RATE(24, 'FALSE'), body, (s) => `<project><name>P</name><children><bin><children>${s}</children></bin></children></project>`);
  assert.equal(parseXMEMLEvents(inProject).length, 1);
  assert.throws(() => parseXMEMLEvents('<xmeml version="4"><clip/></xmeml>'), /no <sequence>/);
  assert.throws(() => parseXMEMLEvents('<fcpxml version="1.9"><resources/></fcpxml>'), /FCPXML.*FCP7 XML/);
  const fcpx = file('x.fcpxml', '<?xml version="1.0"?><fcpxml version="1.9"><resources/></fcpxml>');
  await assert.rejects(() => call('list_sequences', { path: fcpx }), /FCPXML/);
  const two = file('two.xml', xmeml(RATE(24, 'FALSE'), body, (s) => s + s.replace('<name>S<', '<name>T<')));
  assert.deepEqual((await call('list_sequences', { path: two })).sequences.map((s) => [s.name, s.eventCount, s.index]), [['S', 1, 0], ['T', 1, 1]]);
  await assert.rejects(() => call('convert_to_interchange', { sourcePath: two, target: 'otio' }), /0:S, 1:T/);
  assert.equal((await call('convert_to_interchange', { sourcePath: two, target: 'otio', sequenceName: 'T' })).eventCount, 1);
});

test('an empty sequence is empty, not an error', () => {
  assert.deepEqual(parseXMEMLEvents(xmeml(RATE(24, 'FALSE'), '')), []);
});

test('what an FCP7 XML reader cannot place is named', async () => {
  const gen = '<generatoritem><name>Text</name><start>24</start><end>48</end><in>0</in><out>24</out></generatoritem>';
  const lost = '<clipitem><name>adrift.mov</name><start>-1</start><end>-1</end><in>0</in><out>10</out></clipitem>';
  const trans = '<transitionitem><start>900</start><end>910</end><alignment>center</alignment></transitionitem>';
  const nest = '<clipitem><name>INNER</name><start>48</start><end>72</end><in>0</in><out>24</out><sequence><name>INNER</name></sequence></clipitem>';
  const r = await call('parse_interchange', { format: 'xml', content: xmeml(RATE(24, 'FALSE'), item('a.mov', 0, 24, 0) + gen + lost + trans + nest) });
  assert.deepEqual(r.events.map((e) => [e.source, e.compound ?? null]), [['a.mov', null], ['INNER', 'INNER']]);
  assert.deepEqual(r.dropped.map((d) => [d.kind, d.name]).sort(), [['clip', 'adrift.mov'], ['generator', 'Text'], ['transition', 'Cross Dissolve']]);
});

test('an EDL speed change written after the clip name lands on its own clip', async () => {
  const edl = (after) => ['TITLE: T',
    '001  AX V     C        00:00:01:00 00:00:02:00 00:00:00:00 00:00:01:00', '* FROM CLIP NAME: one.mov',
    '002  AX V     C        00:00:05:00 00:00:06:00 00:00:01:00 00:00:02:00', '* FROM CLIP NAME: two.mov', after].join('\n');
  const speeds = (text) => parseEDL(text).map((e) => [e.source, e.speed, e.reverse]);
  assert.deepEqual(speeds(edl('M2   AX       012.0                00:00:05:00')), [['one.mov', 100, false], ['two.mov', 50, false]]);
  assert.deepEqual(speeds(edl('M2   AX       -24.0                00:00:05:00')), [['one.mov', 100, false], ['two.mov', 100, true]]);
  const r = await call('parse_interchange', { format: 'edl', fps: 24, content: edl('M2   OTHER    012.0   00:00:05:00\n003  B003 V     C        00:00:05:00 00:00:06:00\n004  B004 AA/V  C        00:00:05:00 00:00:06:00 00:00:02:00 00:00:03:00') });
  assert.equal(r.count, 3);
  assert.deepEqual(r.dropped.map((d) => d.kind), ['speed change', 'event', 'audio']);
});

test('in a dissolve pair the speed change goes to the leg whose source timecode it names', () => {
  const edl = (tc) => ['001  AX V     C        00:00:01:00 00:00:02:00 00:00:00:00 00:00:01:00',
    '002  AX V     C        00:00:02:00 00:00:02:00 00:00:01:00 00:00:01:00',
    '002  AX V     D    012 00:00:05:00 00:00:06:00 00:00:01:00 00:00:02:00',
    '* FROM CLIP NAME: one.mov', '* TO CLIP NAME: two.mov', `M2   AX       012.0                ${tc}`].join('\n');
  const slow = (tc) => parseEDL(edl(tc)).filter((e) => e.speed === 50).map((e) => e.srcIn);
  assert.deepEqual(slow('00:00:05:00'), [120]);
  assert.deepEqual(slow('00:00:02:00'), [48]);
});

// ── AAF answers ────────────────────────────────────────────────────────

const aafOf = async (sequences, run) => {
  const stub = file('probe.mjs', `process.stdout.write(${JSON.stringify(JSON.stringify({ ok: true, sequences }))});`);
  setAafProbeCommandForTests(process.execPath, [stub]);
  try { return await run(file('x.aaf', 'x')); } finally { setAafProbeCommandForTests(null); }
};
const PARENT = { id: 'p', name: 'REEL', eventCount: 1, startTimecode: '00:59:50:00', startFrame: 86160, startTimecodeFps: 24, startTimecodeDrop: false, nests: ['INNER'], nestedIn: [],
  unhandled: { EssenceGroup: 2 }, effectsWithoutEvents: { SubCap: 3 }, sourcePositionCoverage: { events: 1, withSourcePosition: 0, withSourceTimecode: 1 },
  events: [ev('V', 'a.mov', 0, 24, 5, { fromCompound: 'INNER' })] };
const CHILD = { id: 'c', name: 'INNER', eventCount: 1, nests: [], nestedIn: ['REEL'], events: [ev('V', 'a.mov', 0, 24, 5)] };

test('an AAF reads its one top-level sequence, whose nested one is not counted twice, and asks when there are two', async () => {
  await aafOf([PARENT, { ...PARENT, id: 'q', name: 'REEL 2', nests: [] }, CHILD], async (p) => {
    await assert.rejects(() => call('parse_interchange', { format: 'aaf', content: p }), /0:REEL, 1:REEL 2, 2:INNER \(nested in REEL\)/);
  });
  await aafOf([PARENT, CHILD], async (p) => {
    const r = await call('parse_interchange', { format: 'aaf', content: p });
    assert.deepEqual([r.sequence, r.count, r.sequences.length], ['REEL', 1, 2]);
    assert.equal((await call('convert_to_interchange', { sourcePath: p, target: 'edl', sequenceIndex: 0 })).eventCount, 1);
  });
});

test('what the AAF reader could not turn into events reaches the caller', async () => {
  await aafOf([PARENT], async (p) => {
    const [s] = (await call('list_sequences', { path: p })).sequences;
    assert.deepEqual([s.effectsWithoutEvents, s.nests, s.sourcePositionCoverage.withSourceTimecode], [{ SubCap: 3 }, ['INNER'], 1]);
    const r = await call('parse_interchange', { format: 'aaf', content: p });
    assert.equal(r.droppedCount, 5);
    assert.deepEqual(r.dropped.map((d) => [d.kind, d.name, d.count]), [['component', 'EssenceGroup', 2], ['effect', 'SubCap', 3]]);
  });
});

test('an AAF path that is not a file is refused before Python starts', async () => {
  await assert.rejects(() => call('list_sequences', { path: TMP, format: 'aaf' }), /not a file/);
});

const SPEC = { width: 64, height: 36, frameCount: 480, fps: 24 };
const mapOf = (...names) => Object.fromEntries(names.map((n) => [n, { mediaFilePath: `/m/${n}`, spec: SPEC }]));

test('an assembled AAF keeps the start the AAF states', async () => {
  await aafOf([{ ...PARENT, events: [ev('V', 'a.mov', 0, 24, 5)] }], async (p) => {
    const build = async (extra) => (await drtTool.handler({ action: 'assemble_from_interchange', args: {
      format: 'aaf', path: p, outputPath: path.join(TMP, 'aaf.drt'), overwrite: true, targetAppVersion: '19.1', sourceMap: mapOf('a.mov'), ...extra } })).conform.origin;
    assert.equal(await build({ preserveStartTimecode: true }), 86160);
    assert.equal(await build({}), 86400);
  });
});

// ── assembling ─────────────────────────────────────────────────────────

const assemble = (events, map = mapOf('a', 'b'), opts = {}) => eventsToAssembleSpec(events, { sourceMap: map, ...opts });
const cutsOf = (built, name) => built.spec.media.find((m) => m.mediaFilePath === `/m/${name}`).cuts;

test('consolidated AAF media is placed by source timecode once the media start is known', () => {
  const e = ev('V', 'a', 0, 24, 42, { srcPos: 1242, srcTcFrame: 87642, srcTcFps: 24 });
  const start = (entry) => assemble([e], { a: { mediaFilePath: '/m/a', spec: { ...SPEC, frameCount: 5000 }, ...entry } });
  assert.equal(cutsOf(start({ mediaStartTcFrame: 86400 }), 'a')[0].srcIn, 1242);
  const blind = start({});
  assert.equal(cutsOf(blind, 'a')[0].srcIn, 42);
  assert.deepEqual(blind.report.sourcePositionUnconfirmed.map((u) => [u.source, u.cuts]), [['a', 1]]);
  assert.throws(() => start({ mediaStartTcFrame: 90000 }), /before the media starts/);
  assert.deepEqual(assemble([ev('V', 'a', 0, 24, 42)]).report.sourcePositionUnconfirmed, []);
});

const dissolve = { type: 'Cross Dissolve', duration: 12, alignment: 'start' };
test('a dissolve beside a retimed clip moves its source by the clip\'s own speed', () => {
  const b = (extra) => cutsOf(assemble([ev('V', 'a', 0, 48), ev('V', 'b', 48, 96, 100, { transition: dissolve, ...extra })]), 'b')[0];
  assert.deepEqual([b({}).startFrame - 86400, b({}).srcIn], [54, 106]);
  assert.equal(b({ speed: 200 }).srcIn, 112);
  assert.equal(b({ speed: 50 }).srcIn, 103);
  assert.equal(b({ reverse: true }).srcIn, 100, 'a reversed clip gives up its high end at the head');
  assert.equal(b({ speed: 0 }).srcIn, 100, 'a freeze holds its frame');
});

test('handles are counted at the clip\'s own speed, direction and frame rate', () => {
  const count = (aExtra, frameCount, fps = 24) => assemble([ev('V', 'a', 0, 48, 0, aExtra), ev('V', 'b', 48, 96, 100, { transition: dissolve })],
    { ...mapOf('b'), a: { mediaFilePath: '/m/a', spec: { ...SPEC, frameCount, fps } } }).report.authoredTransitions.length;
  assert.deepEqual([count({}, 60), count({}, 59)], [1, 0]);
  assert.deepEqual([count({ speed: 200 }, 120), count({ speed: 200 }, 110)], [1, 0]);
  assert.deepEqual([count({ reverse: true, srcIn: 12 }, 60), count({ reverse: true, srcIn: 11 }, 480)], [1, 0]);
  assert.deepEqual([count({}, 120, 48), count({}, 100, 48)], [1, 0]);
});

test('a reversed outgoing clip is extended at the low end of its source', () => {
  const built = assemble([ev('V', 'a', 0, 48, 100, { reverse: true }), ev('V', 'b', 48, 96, 100, { transition: dissolve })]);
  assert.deepEqual([cutsOf(built, 'a')[0].durationFrames, cutsOf(built, 'a')[0].srcIn], [54, 94]);
});

test('an audio cross-fade longer than a clip is left out, not authored with nothing left', () => {
  const run = (len) => assemble([ev('V', 'a', 0, 200), ev('A', 'a', 0, 48), ev('A', 'b', 48, 48 + len, 100, { transition: { ...dissolve, duration: 40 } })]);
  const short = run(16);
  assert.ok(cutsOf(short, 'b').every((c) => c.durationFrames === 16));
  assert.match(short.report.droppedTransitions[0].reason, /shorter than the 20f/);
  assert.equal(run(60).report.droppedTransitions.length, 0);
});

const black = (recIn, extra) => ev('V', 'BL', recIn, recIn, 0, extra);
test('a fade that cannot be authored leaves no stray black clip', () => {
  const starved = assemble([black(48), ev('V', 'a', 48, 96, 3, { transition: { type: 'd', duration: 24, inOffset: 12 } })]);
  assert.deepEqual([starved.spec.elements, starved.report.droppedTransitions.length], [undefined, 1]);
  // black before the first frame of the timeline, and black over the neighbouring clip
  const early = assemble([black(0), ev('V', 'a', 0, 48, 100, { transition: { type: 'd', duration: 24, inOffset: 12 } })]);
  assert.ok((early.spec.elements || []).every((el) => el.startFrame >= 86400), JSON.stringify(early.spec.elements));
  const over = assemble([ev('V', 'a', 0, 48), black(48, { transition: { type: 'd', duration: 24, inOffset: 12 } }), ev('V', 'b', 50, 96)]);
  const end = Math.max(0, ...(over.spec.elements || []).map((el) => el.startFrame + el.durationFrames - 86400));
  assert.ok(end <= 50, `black runs to ${end}`);
  assert.match(over.report.droppedTransitions[0].reason, /no room/);
  // control: with room on both sides the fade is authored
  const fine = assemble([ev('V', 'a', 24, 96), black(100), ev('V', 'b', 124, 180, 100, { transition: { type: 'd', duration: 24, inOffset: 12 } }), black(124)]);
  assert.equal(fine.report.authoredTransitions.length, 1);
  assert.equal(fine.spec.elements[0].startFrame, 86400 + 88);
});

test('a source named like a built-in object property is an ordinary name', () => {
  const events = [ev('V', 'constructor', 0, 24)];
  assert.throws(() => assemble(events), /unmapped source reel\(s\): constructor/);
  const r = verifyRoundtrip([ev('V', 'constructor', 0, 24), ev('V', 'toString', 24, 48)], [ev('V', 'constructor', 0, 24, 7), ev('V', 'toString', 24, 48, 9)]);
  assert.deepEqual([r.pass, r.srcOffsets.constructor, r.srcOffsets.tostring], [true, 7, 9]);
  assert.equal(conformManifest(events, {}).pass, false);
});

// ── checks ─────────────────────────────────────────────────────────────

test('verify_roundtrip fails when a transition did not come back', () => {
  const input = [ev('V', 'a', 0, 48), ev('V', 'b', 48, 96, 10, { transition: { type: 'Cross Dissolve', duration: 12, inOffset: 6 } }), ev('V', 'c', 96, 144, 10, { transition: { type: 'Cross Dissolve', duration: 12, inOffset: 6 } })];
  const kinds = (exported) => verifyRoundtrip(input, exported).mismatches.map((m) => m.kind);
  assert.deepEqual(kinds(input), []);
  assert.deepEqual(kinds(input.map((e, i) => (i === 2 ? { ...e, transition: null } : e))), ['transition']);
  assert.deepEqual(kinds(input.map((e, i) => (i === 2 ? { ...e, transition: { ...e.transition, duration: 30 } } : e))), ['transition']);
});

test('a dissolve on one track does not excuse a moved cut on another', () => {
  const base = [ev('V', 'a', 0, 48), ev('V', 'b', 48, 96, 10, { transition: { type: 'd', duration: 12, inOffset: 6 } })];
  const r = verifyRoundtrip([...base, ev('V2', 'c', 44, 90)], [...base, ev('V2', 'c', 50, 90, 6)]);
  assert.deepEqual(r.mismatches.map((m) => m.kind), ['record']);
});

test('a collapsed compound only answers for the cuts it covers', () => {
  const inner = [ev('V', 'a', 0, 24, 0, { fromCompound: 'C' }), ev('V', 'b', 24, 48, 0, { fromCompound: 'C' })];
  const tail = ev('V', 'z', 48, 72);
  const compound = (recIn, recOut) => ev('V', 'C', recIn, recOut, 0, { compound: 'C' });
  assert.equal(verifyRoundtrip([...inner, tail], [compound(0, 48), tail]).pass, true);
  const short = verifyRoundtrip([...inner, tail], [compound(0, 30), tail]);
  assert.deepEqual(short.mismatches.map((m) => [m.kind, m.source]).filter(([k]) => k === 'missing'), [['missing', 'b']]);
});

test('losing every audio clip fails when the export format carries audio', () => {
  const input = [ev('V', 'a', 0, 48), ev('A', 'a', 0, 48)];
  const run = (exportedFormat) => verifyRoundtrip(input, [input[0]], { exportedFormat });
  assert.deepEqual([run('otio').pass, run('xml').pass, run('edl').pass], [false, false, true]);
  assert.equal(run('edl').audioNotInExport, true);
  assert.equal(run(undefined).audioNotInExport, true);
});

test('a replaced shot is not mistaken for a renamed one', () => {
  const kinds = (o, n) => diffChangelist(o, n).counts;
  // two different shots dropped into the windows of one old source
  const old = [ev('V', 'A001C003.mov', 0, 48, 100), ev('V', 'A001C003.mov', 48, 96, 700)];
  assert.deepEqual(kinds(old, [ev('V', 'PICKUP_B.mov', 0, 48, 900), ev('V', 'PICKUP_B.mov', 48, 96, 20)]), { replaced: 2 });
  // the next clip of the same card: almost the same name, another shot
  assert.deepEqual(kinds([old[0]], [ev('V', 'A001C007.mov', 0, 48, 100)]), { replaced: 1 });
  assert.deepEqual(kinds([old[0]], [ev('V', 'A001C007.mov', 4, 52, 100)]), { gone: 1, new: 1 });
  // control: the same cuts of the same frames under another name is a rename
  assert.deepEqual(kinds(old, [ev('V', 'MASTER_77.mov', 0, 48, 5100), ev('V', 'MASTER_77.mov', 48, 96, 5700)]), {});
  assert.deepEqual(kinds([old[0]], [ev('V', 'A001C003_graded.mov', 0, 48, 100)]), {});
});

test('the changelist sees a changed duration and a flattened ramp', () => {
  const a = ev('V', 'a', 0, 48, 10);
  const longer = diffChangelist([a], [{ ...a, recOut: 60 }]);
  assert.deepEqual([longer.counts, longer.changes[0].deltas.duration], [{ trimmed: 1 }, { old: 48, new: 60 }]);
  for (const flag of ['variableSpeed', 'speedVarying']) {
    const ramp = { ...a, [flag]: true };
    assert.deepEqual(diffChangelist([ramp], [a]).counts, { retimed: 1 }, flag);
    assert.deepEqual(timingGuards([ramp], [a]).flags.map((f) => f.kind), ['flattened_retime'], flag);
    assert.equal(diffChangelist([ramp], [{ ...ramp }]).shape, 'identical');
  }
});

test('conform_manifest checks the outgoing clip\'s tail and the incoming clip\'s head', () => {
  const events = (t) => [ev('V', 'a', 0, 48), ev('V', 'b', 48, 96, 0, { transition: { type: 'd', duration: 12, ...t } })];
  const pass = (t, a, b) => conformManifest(events(t), { a: { path: '/a', ...a }, b: { path: '/b', ...b } }).pass;
  const none = { handleIn: 0, handleOut: 0 };
  assert.equal(pass({ inOffset: 6 }, { handleIn: 0, handleOut: 6 }, { handleIn: 6, handleOut: 0 }), true);
  assert.equal(pass({ inOffset: 6 }, none, { handleIn: 6, handleOut: 6 }), false, 'nothing left after the outgoing clip');
  assert.equal(pass({ inOffset: 6 }, { handleIn: 9, handleOut: 9 }, { handleIn: 0, handleOut: 9 }), false, 'nothing before the incoming clip');
  assert.equal(pass({ alignment: 'start' }, { handleIn: 0, handleOut: 12 }, none), true);
  assert.equal(pass({ alignment: 'start' }, { handleIn: 0, handleOut: 6 }, none), false);
  // an AAF overlap already holds the tail inside the outgoing clip
  assert.equal(conformManifest([ev('V', 'a', 0, 60), ev('V', 'b', 48, 96, 0, { transition: dissolve })], { a: { path: '/a' }, b: { path: '/b' } }).pass, true);
});

test('tools read a turnover through the one shared reader, which picks the sequence and names what it dropped', () => {
  const direct = /\b(?:parsePrprojDoc|parsePrproj|parseAafDocument|parseAAF|parseInterchange|parseEDL|parseOTIO|parseXMEMLEvents)\s*\(/;
  const folder = new URL('../server/tools/', import.meta.url);
  const names = fs.readdirSync(folder).filter((name) => name.endsWith('.mjs'));
  assert.ok(names.length > 5);
  const offenders = names.filter((name) => fs.readFileSync(new URL(name, folder), 'utf8')
    .split('\n').some((line) => direct.test(line.replace(/\/\/.*$/, '').replace(/'(?:[^'\\]|\\.)*'/g, "''"))));
  assert.deepEqual(offenders, []);
  assert.ok(direct.test('const doc = parsePrprojDoc(path);'), 'the pattern still finds a direct call');
});

test('one top-level sequence is read without asking; two, or only nested ones, need a choice', () => {
  const seq = (name, nestedIn = []) => ({ name, nestedIn, events: [{}] });
  assert.equal(pickSequence([seq('INNER', ['REEL']), seq('REEL')]).name, 'REEL');
  assert.equal(pickSequence([seq('INNER', ['REEL']), seq('REEL')], { sequenceName: 'INNER' }).name, 'INNER');
  assert.throws(() => pickSequence([seq('A'), seq('B'), seq('C', ['A'])]), /sequenceName or sequenceIndex/);
  assert.throws(() => pickSequence([seq('A', ['B']), seq('B', ['A'])]), /sequenceName or sequenceIndex/);
});
