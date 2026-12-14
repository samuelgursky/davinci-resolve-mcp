'use strict';

/**
 * Two names that differ only in a number are two different clips. A near match
 * may be offered as a suggestion; it must never be returned as the match.
 */

const test = require('node:test');
const assert = require('node:assert/strict');

const { MediaIndex, normalizedKey } = require('../repair/media-index');
const { surgicalRelink } = require('../packaging/surgical-relink');
const { resolvePathurls } = require('../packaging/relink');
const { buildConformPackage } = require('../ops/conform-core');

const index = (...paths) => new MediaIndex(paths.map((p) => ({ path: p, basename: p.split('/').pop() })));
const anyMatch = (idx, name) => idx.byBasename(name) || idx.byNormalized(name) || (idx.findTrueSource(name, { minScore: 0.5 }) || {}).path || null;

const DIFFERENT_CLIPS = [
  ['IMG_0012.mov', 'IMG_0045.mov'],
  ['IMG_0012.mov', 'IMG.mov'],
  ['Shot 4K 0508 #1.mov', 'Shot 4K 0508 #2.mov'],
  ['Shot 4K 0508.mov', 'Shot 4K 0508 #2.mov'],
  ['A001_C002_0101AB.mov', 'A001_C003_0101AB.mov'],
  ['Scene 1 Take 2.mov', 'Scene 2 Take 1.mov'],
  ['Interview A.mov', 'Interview B.mov'],
  ['Interview North 01.mov', 'Interview South 01.mov'],
  ['東京 01.mov', '大阪 01.mov'],
];

test('names that differ in a number, a letter or a word never match each other', () => {
  const wrong = [];
  for (const [wanted, onDisk] of DIFFERENT_CLIPS) {
    for (const [a, b] of [[wanted, onDisk], [onDisk, wanted]]) {
      const padded = index(`/hr/${b}`, '/hr/Unrelated Slate Z9.mov');
      for (const idx of [index(`/hr/${b}`), padded]) {
        if (anyMatch(idx, a)) wrong.push(`${a} -> ${b}`);
      }
    }
  }
  assert.deepEqual(wrong, []);
});

test('a trailing number is part of the key', () => {
  assert.notEqual(normalizedKey('IMG_0012.mov'), normalizedKey('IMG_0045.mov'));
});

test('a proxy still finds its original (extension, case, resolution marker, proxy word, separators)', () => {
  const idx = index('/hr/IMG_0012.mov', '/hr/IMG_0045.mov', '/hr/Shot A 4K 0508 #1.mov', '/hr/Shot A 4K 0508 #2.mov', '/hr/Čapek 03.mov');
  assert.equal(anyMatch(idx, 'IMG_0012.mov'), '/hr/IMG_0012.mov');
  assert.equal(anyMatch(idx, 'img_0045.mp4'), '/hr/IMG_0045.mov');
  assert.equal(anyMatch(idx, 'IMG_0045_proxy.mp4'), '/hr/IMG_0045.mov');
  assert.equal(anyMatch(idx, 'Shot_A_4K-2K_0508_2.mp4'), '/hr/Shot A 4K 0508 #2.mov');
  assert.equal(anyMatch(idx, 'Čapek 03.mov'.normalize('NFD')), '/hr/Čapek 03.mov');
});

test('two files that answer equally well are a question, not a match', () => {
  const idx = index('/day1/IMG_0012.mov', '/day2/IMG_0012.mov');
  assert.equal(anyMatch(idx, 'IMG_0012.mov'), null);
  assert.deepEqual(idx.suggest('IMG_0012.mov').map((s) => s.path).sort(), ['/day1/IMG_0012.mov', '/day2/IMG_0012.mov']);
  // The same file listed twice is one file.
  assert.equal(anyMatch(index('/day1/IMG_0012.mov', '/day1/IMG_0012.mov'), 'IMG_0012.mov'), '/day1/IMG_0012.mov');
});

test('near matches are offered as suggestions, best first', () => {
  const idx = index('/hr/Roll 0303a.mov', '/hr/Roll 0404a.mov', '/hr/Something Else.mov');
  assert.equal(anyMatch(idx, 'Roll 0303a_1.mov'), null);
  assert.equal(idx.suggest('Roll 0303a_1.mov')[0].path, '/hr/Roll 0303a.mov');
  assert.deepEqual(idx.suggest('Nothing Alike 77.mov'), []);
});

test('reel + timecode: two files on the same reel are ambiguous without a timecode', () => {
  const idx = new MediaIndex([
    { path: '/a/1.mov', basename: '1.mov', reel: 'A001', startTc: '01:00:00:00' },
    { path: '/a/2.mov', basename: '2.mov', reel: 'A001', startTc: '02:00:00:00' },
  ]);
  assert.equal(idx.byReelTc('A001'), null);
  assert.equal(idx.byReelTc('A001', '02:00:00:00'), '/a/2.mov');
});

const XML = `<xmeml version="4"><sequence><name>s</name><rate><timebase>24</timebase></rate><media><video>
<format><samplecharacteristics><width>3840</width><height>2160</height></samplecharacteristics></format><track>
<clipitem id="c1"><name>IMG_0012.mov</name><start>0</start><end>24</end><in>0</in><out>24</out><pproTicksIn>0</pproTicksIn>
<file id="f1"><name>IMG_0012.mov</name><pathurl>file://localhost/px/IMG_0012.mov</pathurl>
<media><video><samplecharacteristics><width>1920</width><height>1080</height></samplecharacteristics></video></media></file><filter><effect><parameter><parameterid>scale</parameterid><value>200</value></parameter></effect></filter></clipitem>
</track></video></media></sequence></xmeml>`;

test('every relink path leaves the clip unresolved and names the near match', async () => {
  const idx = index('/hr/IMG_0045.mov');
  const s = surgicalRelink(XML, idx, { sequenceWidth: 3840, sequenceHeight: 2160 });
  assert.equal(s.relink.resolved.length, 0);
  assert.ok(s.xml.includes('/px/IMG_0012.mov'));
  assert.equal(s.relink.unresolved[0].suggestions[0].path, '/hr/IMG_0045.mov');

  const r = resolvePathurls(XML, idx);
  assert.deepEqual(r.resolved, []);
  assert.deepEqual(r.unresolved, ['IMG_0012.mov']);

  const fs = require('node:fs');
  const os = require('node:os');
  const path = require('node:path');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'numbers-'));
  try {
    const xmlPath = path.join(dir, 't.xml');
    fs.writeFileSync(xmlPath, XML, 'utf8');
    const c = await buildConformPackage({ xmlPath, media: [{ path: '/hr/IMG_0045.mov', basename: 'IMG_0045.mov' }] });
    assert.deepEqual(c.relink.unresolved, ['IMG_0012.mov']);
    assert.match(c.v2Flags[0].note, /IMG_0045\.mov/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
