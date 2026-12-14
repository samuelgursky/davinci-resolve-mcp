/** drt actions that used to report success on a file that had lost, mixed or misplaced a timeline. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import JSZip from 'jszip';
import { drtTool } from '../server/lib.mjs';

const require = createRequire(import.meta.url);
const { readSubfolders } = require('../vendor/drp-format/subfolder-registry.js');
const { buildDRT } = require('../vendor/drt-format');

const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'drt-safety-'));
test.after(() => fs.rm(dir, { recursive: true, force: true }));
let n = 0;
const at = (ext) => path.join(dir, `f${(n += 1)}${ext}`);
const drt = (action, args) => drtTool.handler({ action, args });
const open = async (p) => JSZip.loadAsync(await fs.readFile(p));
const save = async (zip, ext = '.drp') => {
  const p = at(ext);
  await fs.writeFile(p, await zip.generateAsync({ type: 'nodebuffer' }));
  return p;
};
const reel = (timelineName, file = '/m/a.mp4', extra = {}) => ({
  timelineName, ...extra,
  media: [{ mediaFilePath: file, spec: { width: 640, height: 360, frameCount: 480, fps: 24 }, cuts: [{ startFrame: 86400, durationFrames: 48, srcIn: 0 }] }],
});
const plain = { timelines: [{ name: 'T', frameRate: 24, startTimecode: '01:00:00:00', resolution: '1920x1080', videoTracks: [{ clips: [{ start: 0, duration: 24, in: 0, mediaFilePath: '/m/c.mov' }] }], audioTracks: [] }] };

test('inject_into_drp takes the next free number and refuses a timeline it cannot register', async () => {
  const source = at('.drt');
  await fs.writeFile(source, await buildDRT(plain));
  const target = new JSZip();
  target.file('project.xml', '<P/>');
  target.file('Primary1/SeqContainer1.xml', '<one/>');
  target.file('Primary1/SeqContainer3.xml', '<three/>');
  const out = at('.drp');
  const r = await drt('inject_into_drp', { drtPath: source, drpPath: await save(target), outputPath: out });
  assert.equal(r.seqContainersInjected, 1);
  const zip = await open(out);
  assert.equal(await zip.file('Primary1/SeqContainer3.xml').async('string'), '<three/>');
  assert.ok(zip.file('Primary1/SeqContainer4.xml'));

  const native = at('.drt');
  await drt('assemble', { spec: reel('R'), outputPath: native });
  const refused = at('.drp');
  await assert.rejects(drt('inject_into_drp', { drtPath: native, drpPath: out, outputPath: refused }), /Resolve's own format/);
  await assert.rejects(fs.access(refused));
  const empty = new JSZip();
  empty.file('project.xml', '<P/>');
  await assert.rejects(drt('inject_into_drp', { drtPath: await save(empty, '.drt'), drpPath: out, outputPath: refused }), /nothing to graft/);
});

test('a version that could break out of a comment or attribute is refused', async () => {
  const source = at('.drt');
  await drt('assemble', { spec: reel('R'), outputPath: source });
  for (const bad of ['19.1--><x/><!--', '21"', 'constructor']) {
    await assert.rejects(drt('downgrade', { drtPath: source, outputPath: at('.drt'), targetProjectVersion: 14, appVersionString: bad }), /version number/, bad);
    await assert.rejects(drt('downgrade', { drtPath: source, outputPath: at('.drt'), targetAppVersion: bad }), /version number/, bad);
    await assert.rejects(drt('assemble', { spec: reel('R'), outputPath: at('.drt'), targetAppVersion: bad }), undefined, bad);
  }
  await drt('downgrade', { drtPath: source, outputPath: at('.drt'), targetAppVersion: '19.1.3', appVersionString: '19.1.3.0007' });
});

test('two different files that would share one pool clip are refused', async () => {
  await assert.rejects(
    drt('assemble_project', { outputPath: at('.drp'), timelines: [reel('R1', '/m/a.mp4'), reel('R2', '/m/b.mp4')] }),
    /would share one media pool clip[\s\S]*capture_media_template/,
  );
  await drt('assemble_project', { outputPath: at('.drp'), timelines: [reel('R1'), reel('R2')] });
});

test('every merged element names a pool folder that is in the file', async () => {
  for (const targetAppVersion of ['19.1.3', '21.0']) {
    for (const timelines of [[{ timelineName: 'EMPTY' }, reel('R1')], [reel('R1'), { timelineName: 'EMPTY' }], [reel('R1'), reel('R2', '/m/a.mp4', { folder: 'Bin' })]]) {
      const out = at('.drp');
      await drt('assemble_project', { outputPath: out, targetAppVersion, timelines });
      const zip = await open(out);
      const folders = new Set();
      const refs = new Set();
      for (const e of Object.keys(zip.files).filter((p) => /MpFolder\.xml$/.test(p))) {
        const xml = await zip.file(e).async('string');
        for (const m of xml.matchAll(/<Sm2MpFolder DbId="([^"]+)"/g)) folders.add(m[1]);
        for (const m of xml.matchAll(/<MpFolder>([^<]+)<\/MpFolder>/g)) refs.add(m[1]);
      }
      assert.deepEqual([...refs].filter((r) => !folders.has(r)), [], `${targetAppVersion} ${timelines.map((t) => t.timelineName)}`);
    }
  }
});

test('a new bin is listed beside the bins the template already has', async () => {
  const out = at('.drp');
  await drt('assemble_project', { outputPath: out, targetAppVersion: '19.1.3', timelines: [reel('R1'), reel('R2', '/m/a.mp4', { folder: 'Reel 2' })] });
  const zip = await open(out);
  const master = await zip.file('MediaPool/Master/MpFolder.xml').async('string');
  const listed = readSubfolders(master.match(/<Sm2MpFolder DbId="[^"]+">\s*<FieldsBlob>([0-9a-f]+)/)[1]);
  const bin = (await zip.file('MediaPool/Master/Reel 2/MpFolder.xml').async('string')).match(/<Sm2MpFolder DbId="([^"]+)"/)[1];
  assert.ok(listed.includes(bin));
  for (const folder of ['..', '.', 'a/b', 'a\\b']) {
    await assert.rejects(drt('assemble_project', { outputPath: at('.drp'), timelines: [reel('R1'), reel('R2', '/m/a.mp4', { folder })] }), /plain bin name/, folder);
  }
  await drt('assemble_project', { outputPath: at('.drp'), timelines: [reel('R\\1', '/m/a.mp4', { folder: 'B' }), reel('R2')] });
});

test('extract keeps a nested timeline, drops the rest from the timeline list, and names only the source file', async () => {
  const two = at('.drp');
  await drt('assemble_project', { outputPath: two, timelines: [reel('KEEP'), reel('NESTED'), reel('OTHER')] });
  const zip = await open(two);
  const pool = await zip.file('MediaPool/Master/MpFolder.xml').async('string');
  const clip = (name) => [...pool.matchAll(/<Sm2MpTimelineClip DbId="([^"]+)">[\s\S]*?<\/Sm2MpTimelineClip>/g)].find((m) => m[0].includes(`<Name>${name}</Name>`));
  const handle = (name) => clip(name)[0].match(/<Sm2Timeline DbId="([^"]+)"/)[1];
  const seq = (name) => clip(name)[0].match(/<Sm2Sequence DbId="([^"]+)"/)[1];
  for (const e of Object.keys(zip.files).filter((p) => /SeqContainer\/.+\.xml$/.test(p))) {
    const xml = await zip.file(e).async('string');
    if (xml.includes(`<Sequence>${seq('KEEP')}<`)) zip.file(e, xml.replace(/<MediaRef>[^<]*<\/MediaRef>/, `<MediaRef>${clip('NESTED')[1]}</MediaRef>`));
  }
  const src = await save(zip);
  const out = at('.drt');
  const r = await drt('extract_from_drp', { drpPath: src, outputPath: out, timelineName: 'KEEP' });
  assert.equal(r.droppedTimelines, 1);
  assert.deepEqual(r.keptContainers.map((c) => c.name).sort(), ['KEEP', 'NESTED']);
  const back = await open(out);
  const list = (await back.file('project.xml').async('string')).match(/<TimelineHandleVec>[\s\S]*?<\/TimelineHandleVec>/)[0];
  assert.ok(list.includes(handle('KEEP')) && list.includes(handle('NESTED')));
  assert.ok(!list.includes(handle('OTHER')));
  assert.equal(JSON.parse(await back.file('metadata.json').async('string')).sourceDrp, path.basename(src));
});
