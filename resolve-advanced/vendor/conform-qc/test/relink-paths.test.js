'use strict';

/** Rewriting a turnover's paths: any file name, any system's paths, and nothing
 *  but the elements that name the relinked file. */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const { MediaIndex } = require('../repair/media-index');
const { surgicalRelink, encodePathUrl, basenameOfPathUrl } = require('../packaging/surgical-relink');
const { resolvePathurls } = require('../packaging/relink');
const { pathToUrl } = require('../packaging/emit-fcp7');

const SEQ = { sequenceWidth: 3840, sequenceHeight: 2160 };
const fileDef = (id, name, url, width = 1920) =>
  `<file id="${id}"><name>${name}</name><pathurl>${url}</pathurl><media><video><samplecharacteristics><width>${width}</width><height>1080</height></samplecharacteristics></video></media></file>`;
const clip = (id, name, file) => `<clipitem id="${id}"><name>${name}</name><in>0</in><out>24</out>${file}</clipitem>`;
const turnover = (...items) => `<xmeml version="4"><sequence><name>s</name><media><video><track>${items.join('')}</track></video></media></sequence></xmeml>`;
const index = (p, basename) => new MediaIndex([{ path: p, basename }]);

test('a drive-letter and a network path become real file URLs', () => {
  for (const toUrl of [encodePathUrl, pathToUrl]) {
    assert.equal(toUrl('C:\\Media\\Day 1\\A#1.mov'), 'file://localhost/C%3A/Media/Day%201/A%231.mov');
    assert.equal(toUrl('\\\\server\\share\\A 1.mov'), 'file://server/share/A%201.mov');
    assert.equal(toUrl('/Volumes/a\\b/50%.mov'), 'file://localhost/Volumes/a%5Cb/50%25.mov');
  }
});

test('the file name in a URL is found whichever system wrote it', () => {
  assert.equal(basenameOfPathUrl('file://localhost/C%3A/Media/A%20%231.mov'), 'A #1.mov');
  assert.equal(basenameOfPathUrl('file://localhost/C%3a%5cMedia%5cA.mov'), 'A.mov');
  assert.equal(basenameOfPathUrl('file://localhost/v/a%5Cb.mov'), 'a\\b.mov');
  assert.equal(basenameOfPathUrl('file://localhost/v/50%25%20done%.mov'), '50% done%.mov');
});

test('a Windows original is linked by its own name', () => {
  const xml = turnover(clip('c', 'A 1.mp4', fileDef('f', 'A 1.mp4', 'file://localhost/C%3A/px/A%201.mp4')));
  const r = surgicalRelink(xml, index('D:\\hr\\A 1.mov', 'A 1.mov'), SEQ);
  assert.ok(r.xml.includes('<pathurl>file://localhost/D%3A/hr/A%201.mov</pathurl>'), r.xml);
  assert.equal(r.xml.split('<name>A 1.mov</name>').length - 1, 2);
});

test('only the elements that name the relinked file change', () => {
  const xml = turnover(
    clip('c1', 'Shot 01.mp4', fileDef('f1', 'Shot 01.mp4', 'file://localhost/px/Shot%2001.mp4')),
    clip('c2', 'Shot 01.mp4', '<file id="f1"/>'),
    // A title that happens to carry the same name, and a longer path that starts the same.
    '<generatoritem id="g"><name>Shot 01.mp4</name></generatoritem>',
    clip('c3', 'Other', fileDef('f2', 'Other', 'file://localhost/px/Shot%2001.mp4.bak', 3840)),
  );
  const r = surgicalRelink(xml, index('/hr/Shot 01.mov', 'Shot 01.mov'), SEQ);
  assert.equal(r.xml.split('<name>Shot 01.mov</name>').length - 1, 3);
  assert.ok(r.xml.includes('<generatoritem id="g"><name>Shot 01.mp4</name>'));
  assert.ok(r.xml.includes('<pathurl>file://localhost/px/Shot%2001.mp4.bak</pathurl>'));
});

test('a name with an ampersand is found, and the XML stays well formed', () => {
  const xml = turnover(clip('c', 'Q&amp;A 01.mp4', fileDef('f', 'Q&amp;A 01.mp4', 'file://localhost/px/Q&amp;A%2001.mp4')));
  const r = surgicalRelink(xml, index('/hr/Q&A 01.mov', 'Q&A 01.mov'), SEQ);
  assert.equal(r.relink.resolved.length, 1);
  assert.equal(r.xml.split('<name>Q&amp;A 01.mov</name>').length - 1, 2);
  assert.ok(r.xml.includes('/hr/Q%26A%2001.mov'));
});

test('a full-size file is left alone, and the file it could have used is named', () => {
  const xml = turnover(clip('c', 'A 1.mp4', fileDef('f', 'A 1.mp4', 'file://localhost/px/A%201.mp4', 3840)));
  const r = surgicalRelink(xml, index('/hr/A 1.mov', 'A 1.mov'), SEQ);
  assert.equal(r.xml, xml);
  assert.equal(r.relink.skipped[0].availableMatch, '/hr/A 1.mov');
  // Already pointing at the indexed file: nothing to report.
  const same = surgicalRelink(xml, index('/px/A 1.mp4', 'A 1.mp4'), SEQ);
  assert.equal(same.relink.skipped[0].availableMatch, undefined);
});

test('the pathurl-only relinker escapes # and ? and finds a proxy spelling', () => {
  const xml = turnover(clip('c', 'x', fileDef('f', 'x', 'file://localhost/px/Roll%234%3F.mp4')));
  const r = resolvePathurls(xml, index('/hr/Roll#4?.mov', 'Roll#4?.mov'));
  assert.ok(r.xml.includes('<pathurl>file://localhost/hr/Roll%234%3F.mov</pathurl>'), r.xml);
});

test('paths become URLs in one place only', () => {
  const root = path.join(__dirname, '..');
  const offenders = [];
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, e.name);
      if (e.isDirectory()) { if (!['test', 'node_modules', 'synthetic'].includes(e.name)) walk(full); }
      else if (e.name.endsWith('.js') && e.name !== 'path-url.js' && /encodeURI\(|decodeURI|file:\/\/localhost\$\{/.test(fs.readFileSync(full, 'utf8'))) offenders.push(path.relative(root, full));
    }
  };
  walk(root);
  assert.deepEqual(offenders, []);
});
