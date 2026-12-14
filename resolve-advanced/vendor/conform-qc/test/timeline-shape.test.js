'use strict';

/** What a conform writes must keep the shape of the cut it read: gaps, tracks,
 *  frame rate and the record position of every clip. */

const test = require('node:test');
const assert = require('node:assert/strict');

const { parseGeometry } = require('../parse');
const { toOtio, readOtioSourceFrames } = require('../packaging/otio');
const { toFcp7Xml } = require('../packaging/emit-fcp7');
const { applyGatedAutoApply } = require('../packaging');
const { buildConformPackage } = require('../ops/conform-core');
const { verify } = require('../ops/verify');

const TICKS = 254016000000;
const clip = (seqstart, seqend, extra = {}) => ({ cutId: `seq${seqstart}`, seqstart, seqend, sourceFrame: 100 + seqstart, sampleFrame: 100 + seqstart, scale: 100, source_basename: `c${seqstart}.mov`, path: `/m/c${seqstart}.mov`, ...extra });
const conformed = (clips, fps = 24) => ({ sequence: { name: 's', width: 1920, height: 1080, fps }, clips });

/** Where each clip of an OTIO track plays, worked out the way any OTIO reader does. */
function recordPositions(track) {
  let at = 0;
  const out = {};
  for (const child of track.children) {
    if (child.OTIO_SCHEMA.startsWith('Clip')) out[child.name] = at;
    at += child.source_range.duration.value;
  }
  return out;
}

test('OTIO: a gap in the cut is a gap in the file', () => {
  const otio = toOtio(conformed([clip(48, 72), clip(100, 110), clip(110, 120)]));
  assert.deepEqual(recordPositions(otio.tracks.children[0]), { 'c48.mov': 48, 'c100.mov': 100, 'c110.mov': 110 });
  assert.equal(otio.tracks.children.length, 1);
  // Reading back skips the gaps.
  assert.deepEqual(readOtioSourceFrames(otio).map((c) => c.sourceFrame), [148, 200, 210]);
});

test('OTIO: clips that overlap in record time are on separate tracks, in place', () => {
  const clips = [clip(0, 100, { track: 1 }), clip(100, 200, { track: 1 }), clip(50, 60, { track: 2 })];
  const otio = toOtio(conformed(clips));
  assert.equal(otio.tracks.children.length, 2);
  assert.deepEqual(recordPositions(otio.tracks.children[1]), { 'c50.mov': 50 });
  assert.deepEqual(readOtioSourceFrames(otio).map((c) => c.seqstart), [0, 100, 50]);
  // Without track numbers the overlap still cannot be flattened into one track.
  const bare = toOtio(conformed(clips.map(({ track, ...c }) => c)));
  assert.deepEqual(Object.assign({}, ...bare.tracks.children.map(recordPositions)), { 'c0.mov': 0, 'c100.mov': 100, 'c50.mov': 50 });
});

test('OTIO control: a plain back-to-back cut stays one track with no gaps', () => {
  const otio = toOtio(conformed([clip(0, 10), clip(10, 30)]));
  assert.deepEqual(otio.tracks.children[0].children.map((c) => c.OTIO_SCHEMA), ['Clip.1', 'Clip.1']);
});

const turnover = ({ rate = '<rate><timebase>24</timebase><ntsc>TRUE</ntsc></rate>', items, width = 1920 } = {}) => `<xmeml version="4"><sequence><name>s</name>${rate}<media><video>
<format><samplecharacteristics><width>3840</width><height>1600</height></samplecharacteristics></format>${items || `
<track><clipitem id="a"><name>a</name><start>0</start><end>48</end><in>10</in><out>58</out><pproTicksIn>${(10 * TICKS * 1001) / 24000}</pproTicksIn>
<file id="f1"><name>A 01.mov</name><pathurl>file://localhost/px/A%2001.mov</pathurl><media><video><samplecharacteristics><width>${width}</width><height>1080</height></samplecharacteristics></video></media></file>
<filter><effect><parameter><parameterid>scale</parameterid><value>100</value></parameter></effect></filter></clipitem></track>
<track><clipitem id="b"><name>b</name><start>10</start><end>20</end><in>0</in><out>10</out><pproTicksIn>0</pproTicksIn><file id="f1"/><filter><effect><parameter><parameterid>scale</parameterid><value>100</value></parameter></effect></filter></clipitem></track>`}
</video></media></sequence></xmeml>`;

test('parse: the sequence rate is the real one, NTSC included', () => {
  assert.ok(Math.abs(parseGeometry(turnover()).sequence.fps - 24000 / 1001) < 1e-9);
  assert.equal(parseGeometry(turnover({ rate: '<rate><timebase>25</timebase><ntsc>FALSE</ntsc></rate>' })).sequence.fps, 25);
  // Only the format says it.
  const inFormat = turnover({ rate: '' }).replace('<format><samplecharacteristics>', '<format><samplecharacteristics><rate><timebase>30</timebase><ntsc>TRUE</ntsc></rate>');
  assert.ok(Math.abs(parseGeometry(inFormat).sequence.fps - 30000 / 1001) < 1e-9);
});

test('parse: a clip knows its track and the path it came from', () => {
  const { clips } = parseGeometry(turnover());
  assert.deepEqual(clips.map((c) => c.track), [1, 2]);
  assert.deepEqual(clips.map((c) => c.source_path), ['/px/A 01.mov', '/px/A 01.mov']);
});

test('parse: an edge moved to a transition moves the tick position with it', () => {
  const items = `<track><transitionitem><start>0</start><end>24</end><alignment>center</alignment></transitionitem>
<clipitem id="a"><name>a</name><start>-1</start><end>60</end><in>100</in><out>148</out><pproTicksIn>${(100 * TICKS) / 24}</pproTicksIn>
<file id="f"><pathurl>file://localhost/a.mov</pathurl></file></clipitem></track>`;
  const [c] = parseGeometry(turnover({ rate: '<rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>', items })).clips;
  assert.equal(c.xml_in, 112);
  assert.equal(c.pproTicksIn / (TICKS / 24), 112);
});

test('conform: a narrow source is scaled by the height it is fitted to', async () => {
  const model = { ...parseGeometry(turnover()), ticksPerFrame: (TICKS * 1001) / 24000 };
  const { conformed: out, report } = await buildConformPackage({ model, media: [] });
  // 1920x1080 in 3840x1600 fits by height: 100 * 1080 / 1600.
  assert.equal(out.clips[0].scale, 67.5);
  assert.equal(report.perCut[0].scale ?? (await verify(model)).perCut[0].scale, 67.5);
  assert.deepEqual(out.clips.map((c) => c.track), [1, 2]);
});

test('FCP7: tracks, rate and ticks survive a round trip at 23.976', () => {
  const xml = toFcp7Xml(conformed([clip(0, 100, { track: 1 }), clip(50, 60, { track: 2 })], 24000 / 1001));
  const back = parseGeometry(xml);
  assert.ok(Math.abs(back.sequence.fps - 24000 / 1001) < 1e-9);
  assert.deepEqual(back.clips.map((c) => [c.track, c.seqstart, c.xml_in]), [[1, 0, 100], [2, 50, 150]]);
  assert.equal(back.clips[0].pproTicksIn, (100 * TICKS * 1001) / 24000);
  assert.ok(!xml.includes('<timebase>23'), 'a timebase is a whole number');
});

test('FCP7: ";" in a start timecode means drop-frame', () => {
  const xml = toFcp7Xml(conformed([clip(0, 10, { startTc: '01:00:00;00', startTcFps: 30000 / 1001 })], 30000 / 1001));
  assert.match(xml, /<string>01:00:00;00<\/string><frame>107892<\/frame><displayformat>DF</);
});

test('auto-apply: the record of what changed names the clip', () => {
  const { cutId, ...unnamed } = clip(48, 72);
  const r = applyGatedAutoApply(conformed([unnamed]), [{ cutId: 'seq48', repair: { mode: 'auto-apply', strategy: 'x', proposal: { fix: { scale: 50 } } } }]);
  assert.equal(r.applied[0].cutId, 'seq48');
  assert.deepEqual(r.undo, [{ cutId: 'seq48', before: { scale: 100 } }]);
});
