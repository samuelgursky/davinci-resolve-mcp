/** Conform QC reads an FCP7 XML's names as written: "0012" and "12" are two different files. */

import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const { parseGeometry } = createRequire(import.meta.url)('../vendor/conform-qc/parse/xmeml-geometry.js');

const xml = (name) => `<xmeml version="4"><sequence><name>${name}</name><rate><timebase>24</timebase><ntsc>TRUE</ntsc></rate>
  <media><video><track><clipitem><start>10</start><end>34</end><in>5</in><out>29</out>
    <file id="f1"><name>${name}</name><media><video><samplecharacteristics><width>1920</width><height>1080</height></samplecharacteristics></video></media></file>
    <filter><effect><parameter><parameterid>speed</parameterid><value>-50.5</value></parameter>
      <parameter><parameterid>reverse</parameterid><value>TRUE</value></parameter></effect></filter>
  </clipitem></track></video></media></sequence></xmeml>`;

for (const [written, read] of [['0012', '0012'], ['12.10', '12.10'], ['1e5', '1e5'], ['true', 'true'], ['Caf&#233; &amp; Bar', 'Café & Bar']]) {
  test(`a file and a sequence named ${read} keep that name, and numbers stay numbers`, () => {
    const { sequence, clips: [clip] } = parseGeometry(xml(written));
    assert.equal(sequence.name, read);
    assert.equal(clip.source_basename, read);
    assert.equal(sequence.fps, 24000 / 1001);
    assert.deepEqual([clip.seqstart, clip.seqend, clip.xml_in, clip.xml_out, clip.srcW, clip.srcH, clip.speed, clip.reverse], [10, 34, 5, 29, 1920, 1080, -50.5, true]);
  });
}
