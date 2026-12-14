/**
 * A grade goes into the version the clip is showing, and only a readable grade goes in.
 * Built on the bundled 19.1.3.7 export. Its clip is ungraded, so it borrows the version table the
 * same export stores for the timeline grade, which has the same shape.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const JSZip = require('jszip');
const { injectGrades } = require('../inject-grades');

const TEMPLATE = path.join(__dirname, '..', 'templates', 'media-clip-r19.drp');
const GRADE = '800a05080110c801'; // stored (0x80) protobuf
const SECOND = '11111111-2222-4333-8444-555555555555';
const drx = (body) => `<?xml version="1.0"?>\n<Gallery::GyStill DbId="x"><pClipFullVer><ListMgt::LmVersion DbId="y"><Body>${body}</Body></ListMgt::LmVersion></pClipFullVer></Gallery::GyStill>`;

async function project(t, edit = (clip) => clip) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'inject-active-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const zip = await JSZip.loadAsync(await fs.readFile(TEMPLATE));
  const entry = Object.keys(zip.files).find((n) => /^SeqContainer\/.+\.xml$/.test(n));
  let xml = await zip.file(entry).async('string');
  const bare = xml.match(/<Sm2TiVideoClip\b[\s\S]*?<\/Sm2TiVideoClip>/)[0];
  const table = (await zip.file('MediaPool/Master/MpFolder.xml').async('string')).match(/<pLmVerTable>[\s\S]*?<\/pLmVerTable>/)[0];
  const clip = bare.replace('</Sm2TiVideoClip>', () => `${table}</Sm2TiVideoClip>`);
  xml = xml.replace(bare, () => edit(clip));
  zip.file(entry, xml);
  const src = path.join(dir, 'src.drp');
  const out = path.join(dir, 'out.drp');
  await fs.writeFile(src, await zip.generateAsync({ type: 'nodebuffer' }));
  return { src, out, xml, clipId: clip.match(/DbId="([^"]+)"/)[1],
    read: async () => (await JSZip.loadAsync(await fs.readFile(out))).file(entry).async('string') };
}
const version = (xml, id) => xml.match(new RegExp(`<ListMgt::LmVersion DbId="${id}">[\\s\\S]*?</ListMgt::LmVersion>`))[0];
const firstId = (xml) => xml.match(/<Locals>[\s\S]*?<ListMgt::LmVersion DbId="([^"]+)"/)[1];

/** Add "Version 2" after the first version, and name `active` as the one in use. */
const twoVersions = (active) => (clip) => {
  const first = firstId(clip);
  const element = clip.match(/<Locals>\s*(<Element>[\s\S]*?<\/ListMgt::LmVersion>\s*<\/Element>)/)[1];
  const second = element.replace(first, SECOND).replace(/<Name>[^<]*<\/Name>/, '<Name>Version 2</Name>');
  return clip.replace(element, () => `${element}${second}`)
    .replace(/<pActive>[^<]*<\/pActive>/, () => `<pActive>${active === 'second' ? SECOND : active === 'first' ? first : active}</pActive>`);
};

test('the grade lands in the active version and the other version keeps its own', async (t) => {
  const p = await project(t, twoVersions('second'));
  const before = version(p.xml, firstId(p.xml));
  const res = await injectGrades(p.src, [{ clipId: p.clipId, drxContent: drx(GRADE) }], { outputPath: p.out });
  assert.equal(res.clipsInjected, 1);
  const after = await p.read();
  assert.match(version(after, SECOND), new RegExp(`<HasCorrection>true</HasCorrection>[\\s\\S]*<Body>${GRADE}</Body>`));
  assert.equal(version(after, firstId(p.xml)), before);
});

test('a first version that is active still takes the grade', async (t) => {
  const p = await project(t, twoVersions('first'));
  await injectGrades(p.src, [{ clipId: p.clipId, drxContent: drx(GRADE) }], { outputPath: p.out });
  const after = await p.read();
  assert.match(version(after, firstId(p.xml)), new RegExp(`<Body>${GRADE}</Body>`));
  assert.equal(version(after, SECOND), version(p.xml, SECOND));
});

test('a clip whose active grade is not one of its own versions is refused, and no file is written', async (t) => {
  const p = await project(t, twoVersions('99999999-0000-4000-8000-000000000000'));
  await assert.rejects(injectGrades(p.src, [{ clipId: p.clipId, drxContent: drx(GRADE) }], { outputPath: p.out }), /active version/);
  await assert.rejects(fs.stat(p.out));
});

test('a grade that cannot be read is refused before it can replace one', async (t) => {
  const p = await project(t);
  for (const bad of ['', 'zz', '80zz0a', '80aa1', '81cafebabe', '80aaaaaaaaaaaaaaaa', '0200']) {
    await assert.rejects(injectGrades(p.src, [{ clipId: p.clipId, drxContent: drx(bad) }], { outputPath: p.out }), /grade/i, bad);
  }
  await assert.rejects(fs.stat(p.out));
  const grade = p.xml.match(/<Body>(81[0-9a-f]+)<\/Body>/)[1]; // a real compressed body, wrapped as Resolve wraps it
  await injectGrades(p.src, [{ clipId: p.clipId, drxContent: drx(`\n  ${grade.slice(0, 40)}\n  ${grade.slice(40)}\n`) }], { outputPath: p.out });
  assert.match(await p.read(), new RegExp(`<Body>${grade}</Body>`));
});

test('every grade file in the repository passes the check', async () => {
  const { checkGradeBody } = require('../clip-grade');
  const { _internals } = require('../inject-grades');
  const root = path.join(__dirname, '..', '..', '..');
  let seen = 0;
  for (const dir of ['test/fixtures', 'vendor/drx-codec/__tests__/fixtures']) {
    for (const name of await fs.readdir(path.join(root, dir))) {
      if (!name.endsWith('.drx')) continue;
      checkGradeBody(_internals.extractDrxBodyHex(await fs.readFile(path.join(root, dir, name), 'utf8')));
      seen += 1;
    }
  }
  assert.ok(seen > 25, `${seen} grade files`);
});
