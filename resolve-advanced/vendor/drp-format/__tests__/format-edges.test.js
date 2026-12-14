/** Small readers and writers that used to lose or invent data without saying so. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const JSZip = require('jszip');

const drp = require('..');
const drt = require('../../drt-format');
const audio = require('../../audio-fairlight');
const { parseSrt } = require('../place-subtitles');
const { setTimelineFrameRate } = require('../set-framerate');
const { encodeCaption, decodeCaption, field } = require('../subtitle-captions');
const { wrapEffectFilters } = require('../subtitle-style');
const { buildMediaPoolFromLineItems, buildMpFolderFile } = require('../mp-folder-builder');
const { addSubfolders, readSubfolders } = require('../subfolder-registry');
const { collectCapabilities, checkCapabilities } = require('../../drt-format/capabilities');
const { resolveVersion, retargetDRT } = require('../../drt-format/resolve-versions');
const { loadPoolSequenceNames } = require('../../drt-format/drt-parser');

const R19 = path.join(__dirname, '..', 'templates', 'media-clip-r19.drp');
const TEMPLATES = path.join(__dirname, '..', 'templates');

async function variant(file, entryRe, edit) {
  const zip = await JSZip.loadAsync(await fs.readFile(file));
  for (const name of Object.keys(zip.files)) {
    if (!zip.files[name].dir && entryRe.test(name)) zip.file(name, edit(await zip.file(name).async('string')));
  }
  return zip.generateAsync({ type: 'nodebuffer' });
}

test('diff reports a trim, a slip, a source swap and a track move', async () => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'drp-diff-'));
  try {
    const spec = (clip, track = 0) => {
      const c = { dbId: 'clip-1', start: 0, duration: 24, in: 0, mediaFilePath: '/m/a.mov', ...clip };
      return { projectName: 'P', timelines: [{ name: 'T', frameRate: 24, startTimecode: '01:00:00:00', resolution: '1920x1080',
        videoTracks: [{ clips: track === 0 ? [c] : [] }, { clips: track === 1 ? [c] : [] }], audioTracks: [] }] };
    };
    const ID = 'DbId="11111111-2222-3333-4444-555555555555"';
    const write = async (name, s) => {
      const zip = await JSZip.loadAsync(await drp.buildDRP(s));
      for (const n of Object.keys(zip.files)) {
        if (!/SeqContainer/.test(n) || zip.files[n].dir) continue;
        const xml = await zip.file(n).async('string');
        zip.file(n, xml.replace(/(<Sm2TiVideoClip\b[^>]*?)DbId="[^"]+"/, `$1${ID}`).replace(/<MediaRef>[^<]*/, '<MediaRef>ref'));
      }
      const p = path.join(dir, name);
      await fs.writeFile(p, await zip.generateAsync({ type: 'nodebuffer' }));
      return p;
    };
    const base = await write('a.drp', spec({}));
    const same = await drp.diff(base, await write('same.drp', spec({})));
    assert.equal(same.editedClips.length + same.movedClips.length, 0);
    for (const [change, key] of [[{ duration: 20 }, 'duration'], [{ in: 5 }, 'in'], [{ mediaFilePath: '/m/b.mov' }, 'mediaFilePath']]) {
      const d = await drp.diff(base, await write(`${key}.drp`, spec(change)));
      assert.deepEqual(d.editedClips.map((c) => c.changed), [[key]], key);
      assert.equal(d.summary.hasAnyChange, true);
    }
    const moved = await drp.diff(base, await write('track.drp', spec({}, 1)));
    assert.deepEqual([moved.movedClips[0].before.track, moved.movedClips[0].after.track], [1, 2]);
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
});

test('a native container with its own encoded frame rate reads as a rate, not hex', async () => {
  const hex = Buffer.alloc(16); hex.writeDoubleLE(30000 / 1001, 0);
  const buf = await variant(R19, /SeqContainer\/.+\.xml$/, (x) => x.replace(/(<Sm2SequenceContainer [^>]*>)/, `$1<FrameRate>${hex.toString('hex')}</FrameRate>`));
  const { timelines } = await drt.parseDRT(buf);
  assert.equal(timelines[0].frameRate, 30000 / 1001);
});

test('names and paths come out of a parse without XML escapes', async () => {
  const buf = await variant(R19, /SeqContainer\/.+\.xml$/, (x) => x.replace(/<MediaFilePath>[^<]*/, '<MediaFilePath>/m/a &amp; b.mov'));
  const { timelines } = await drt.parseDRT(buf);
  assert.equal(timelines[0].videoTracks[0].clips[0].mediaFilePath, '/m/a & b.mov');
  const pool = await loadPoolSequenceNames(await JSZip.loadAsync(await variant(R19, /Master\/MpFolder\.xml$/, (x) =>
    x.replace(/(<Sm2MpTimelineClip [\s\S]*?<Name>)[^<]*/, '$1A &lt;B&gt;'))));
  assert.ok([...pool.values()].some((v) => v.name === 'A <B>'));
});

test('version names that are not versions are refused', () => {
  for (const bad of ['constructor', '__proto__', 'toString.1', '21"x', '']) assert.throws(() => resolveVersion(bad), /no registry entry/, bad);
  assert.equal(resolveVersion('19.1.3').dbPrjVer, '14');
});

test('a step down to an older Resolve checks every timeline and names what it has not seen there', async () => {
  const newest = path.join(TEMPLATES, 'media-clip-h264.drp');
  await retargetDRT(await fs.readFile(newest), 19); // ordinary content goes through
  const zip = await JSZip.loadAsync(await fs.readFile(newest));
  const first = Object.keys(zip.files).find((n) => /SeqContainer\/.+\.xml$/.test(n));
  const xml = await zip.file(first).async('string');
  zip.file('SeqContainer/ffffffff-0000-0000-0000-000000000000.xml', xml.replace('</Items>', '<Element><Sm2TiBrandNewThing DbId="x"/></Element></Items>'));
  const buf = await zip.generateAsync({ type: 'nodebuffer' });
  await assert.rejects(retargetDRT(buf, 19), /Sm2TiBrandNewThing/);
  await retargetDRT(buf, 19, { force: true });
  await assert.rejects(retargetDRT(await variant(newest, /SeqContainer\/.+\.xml$/, (x) => x.replace(/DbPrjVer="[^"]*"/, 'DbPrjVer="abc"')), 19), /not a number/);
});

test('everything the Resolve 19 templates hold is known to the step-down check', async () => {
  for (const f of (await fs.readdir(TEMPLATES)).filter((n) => /r19\.(xml|drp)$/.test(n))) {
    const p = path.join(TEMPLATES, f);
    const texts = [];
    if (f.endsWith('.xml')) texts.push(await fs.readFile(p, 'utf8'));
    else {
      const zip = await JSZip.loadAsync(await fs.readFile(p));
      for (const n of Object.keys(zip.files)) if (/SeqContainer\/.+\.xml$/.test(n)) texts.push(await zip.file(n).async('string'));
    }
    for (const t of texts) {
      const { used, unknownElements } = collectCapabilities(t);
      assert.equal(checkCapabilities(used, unknownElements, 14).ok, true, `${f}: ${unknownElements}`);
    }
  }
});

test('a bin added to a folder leaves the bins already listed there', async () => {
  const zip = await JSZip.loadAsync(await fs.readFile(R19));
  const before = await zip.file('MediaPool/Master/MpFolder.xml').async('string');
  const blob = (x) => x.match(/<Sm2MpFolder DbId="[^"]+">\s*<FieldsBlob>([0-9a-f]+)/)[1];
  const old = readSubfolders(blob(before));
  assert.equal(old.length, 1);
  const id = 'aaaaaaaa-0000-0000-0000-000000000000';
  assert.deepEqual(readSubfolders(blob(addSubfolders(before, [id]))), [...old, id]);
  assert.throws(() => addSubfolders(before.replace(blob(before), '00000009000000018000'), [id]), /not known/);
});

test('subtitles: blank lines, arrows in text and loose times', () => {
  const srt = '\uFEFF1\r\n00:00:01,000 --> 00:00:02,000\r\nfirst\r\n \r\nstill first --> yes\r\n\r\n2\r\n0:00:03.5 --> 0:00:04.000\r\nsecond\r\n\r\nnot --> a time\r\n';
  assert.deepEqual(parseSrt(srt, 24), [
    { startFrame: 24, durationFrames: 24, text: 'first\nstill first --> yes' },
    { startFrame: 84, durationFrames: 12, text: 'second\nnot --> a time' },
  ]);
  assert.deepEqual(parseSrt('1\n00:00:00,000 --> 00:00:01,000\na\n\n2\n00:00:01,000 --> 00:00:02,000\nb\n', 24).map((c) => c.text), ['a', 'b']);
});

test('moving a caption keeps its original words on the caption', () => {
  const inner = Buffer.concat([field(14, Buffer.from(' hi')), field(15, 600), field(16, 660), field(18, Buffer.from(' hey')), field(19, 600), field(20, 660), field(21, 300)]);
  const blob = wrapEffectFilters(field(1, inner));
  const before = decodeCaption(blob, { start: 300, end: 330, fps: 30 });
  const moved = encodeCaption(blob, { start: 400, words: [{ text: 'hi', start: 400, end: 430 }] }, 30);
  const after = decodeCaption(moved, { start: 400, end: 430, fps: 30 });
  assert.equal(before.originalWords[0].start, 300);
  assert.equal(after.originalWords[0].start, 400);
});

test('a frame-rate relabel keeps the timeline start on the same frame and stores the exact NTSC rate', async () => {
  const start = async (buf) => {
    const pool = [...(await loadPoolSequenceNames(await JSZip.loadAsync(buf))).values()][0];
    return { rate: pool.frameRate, frame: Math.round(pool.startSeconds * pool.frameRate) };
  };
  const original = await fs.readFile(R19);
  const from = await start(original);
  const to = await start((await setTimelineFrameRate(original, 23.976)).buffer);
  assert.equal(to.rate, 24000 / 1001);
  assert.equal(to.frame, from.frame);
});

test('a list in a text field cannot add markup to an authored file', () => {
  assert.throws(() => buildMpFolderFile({ clips: [{ name: ['<Injected/>'], filePath: '/m/a.mov' }] }), /must be text/);
  assert.match(buildMpFolderFile({ clips: [{ name: 'A <B>', filePath: '/m/a.mov' }] }), /A &lt;B&gt;/);
});

test('media pool grouping reads Windows paths and honours grouping by reel', () => {
  const items = [{ sourceFile: 'D:\\shoot\\A001\\clip.mov', reelName: 'A001R1' }];
  const byFolder = buildMediaPoolFromLineItems(items);
  assert.deepEqual([byFolder.folders[0].name, byFolder.folders[0].clips[0].name], ['A001', 'clip.mov']);
  assert.equal(buildMediaPoolFromLineItems(items, { groupByReel: true }).folders[0].name, 'A001R1');
});

test('audio coverage reads the documented clip fields and does not invent gaps', () => {
  const r = audio.analyzeAudioCoverage([
    { track: 1, start: 0, duration: 100 }, { track: 1, start: 10, duration: 10 }, { track: 1, start: 50, duration: 10 },
    { track: '__proto__', start: 0, duration: 50, hasAudio: false },
  ]);
  assert.deepEqual([r.tracks['Track 1'].gaps.length, r.tracks['Track 1'].overlaps.length, r.tracks['Track 1'].coveragePercent], [0, 2, 100]);
  assert.equal(r.summary.trackCount, 2);
  const outside = audio.analyzeAudioCoverage([{ trackIndex: 1, startTime: 0, endTime: 5 }], { timelineStart: 10, timelineEnd: 20 });
  assert.equal(outside.tracks['Track 1'].coveragePercent, 0);
  assert.throws(() => audio.analyzeAudioCoverage([{ track: 1, begin: 0 }]), /needs a track/);
});

test('loudness reads the documented names, so a clipping peak fails', () => {
  assert.equal(audio.checkLoudness({ integratedLUFS: -23, truePeak: 3 }, -23).pass, false);
  assert.equal(audio.checkLoudness({ integratedLUFS: -23, truePeak: -2 }, -23).pass, true);
  assert.throws(() => audio.checkLoudness({ truePeak: -2 }, -23), /integratedLUFS/);
});

test('LUT paths come out unescaped and from the top project.xml', async () => {
  const zip = await JSZip.loadAsync(await drp.buildDRP({ projectName: 'p', projectSettings: { timelineLUT: '/l/a & b.cube' }, timelines: [] }));
  const entry = Object.keys(zip.files).find((n) => /project\.xml$/.test(n));
  zip.file(`${'zz/'.repeat(entry.split('/').length)}project.xml`, '<P><TimelineLUT>/wrong.cube</TimelineLUT></P>');
  const refs = await drp.extractProjectLUTRefs(await zip.generateAsync({ type: 'nodebuffer' }));
  assert.deepEqual(refs.map((r) => r.path), ['/l/a & b.cube']);
});

test('a zero is written as a zero, and odd envelopes are named for what they are', () => {
  const { buildXmlElement } = require('../xml-builder');
  const { encodeKeyedDict, classifyBlob } = require('../keyed-dict');
  assert.equal(buildXmlElement('Flags', {}, 0), '<Flags>0</Flags>');
  assert.equal(buildXmlElement('Flags', {}, ''), '<Flags></Flags>');
  assert.equal(classifyBlob(encodeKeyedDict({ hdr: 1, entries: [{ key: 'B', type: 0x0c, subType: 0, value: '0028b52ffd00' }] })), 'keyed-dict');
  assert.equal(classifyBlob('00000002000000058128b52ffd'), 'zstd');
});
