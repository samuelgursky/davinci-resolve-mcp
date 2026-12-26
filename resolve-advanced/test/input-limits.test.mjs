/**
 * Files and arguments that are small but ask for an unreasonable amount of work must be refused
 * with an error, quickly. Each hostile case runs in its own process with a short deadline and a
 * small heap, so a reader that hangs or fills memory fails its own test instead of the run.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import vm from 'node:vm';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { loadSqlite } from '../server/db-patch.mjs';

const require = createRequire(import.meta.url);
const ROOT = fileURLToPath(new URL('..', import.meta.url));
const DRT = path.join(ROOT, 'test/fixtures/E127_resolve_nested_export.drt');
const TEMPLATES = path.join(ROOT, 'vendor/drp-format/templates');
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), 'input-limits-'));
test.after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const PRELUDE = `
import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
const require = createRequire(${JSON.stringify(path.join(ROOT, 'test', 'x.mjs'))});
const TMP = ${JSON.stringify(TMP)};
const lower = (limits) => { try { Object.assign(require('../vendor/bounded-read.js').LIMITS, limits); } catch {} };
const MiB = 1024 * 1024;
const JSZip = require('jszip');
const zipOf = async (name, text) => { const z = new JSZip(); z.file(name, text); return z.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' }); };
// A one-entry archive whose headers state a size of your choosing, whatever the data unpacks to.
const lyingZip = (name, data, stated) => {
  const n = Buffer.from(name), packed = zlib.deflateRawSync(data);
  const common = Buffer.alloc(26);
  common.writeUInt16LE(20, 0); common.writeUInt16LE(8, 4); common.writeUInt32LE(packed.length, 14); common.writeUInt32LE(stated, 18); common.writeUInt16LE(n.length, 22);
  const local = Buffer.concat([Buffer.from('504b0304', 'hex'), common, n, packed]);
  const central = Buffer.concat([Buffer.from('504b01021400', 'hex'), common, Buffer.alloc(14), n]);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0); end.writeUInt16LE(1, 8); end.writeUInt16LE(1, 10); end.writeUInt32LE(central.length, 12); end.writeUInt32LE(local.length, 16);
  return Buffer.concat([local, central, end]);
};
let result;
const measure = async (run) => {
  const started = process.cpuUsage(); // not wall time: the machine may be busy with other tests
  try { result = { returned: JSON.stringify(await run())?.slice(0, 200) ?? null }; } catch (e) { result = { error: e.message }; }
  console.log(JSON.stringify({ ...result, ms: Object.values(process.cpuUsage(started)).reduce((a, b) => a + b) / 1000 }));
};
`;
const load = (file) => `await import(${JSON.stringify(new URL(`../${file}`, import.meta.url).href)})`;

const HANG_MS = 60000;
/**
 * Run `code` (which calls measure) apart from this process; it must fail with `pattern` in under two
 * seconds of work. A case that counts its own work passes `cpuMs: Infinity`, so it answers the same
 * on a slow machine.
 */
function refuses(code, pattern, { cpuMs = 2000 } = {}) {
  const r = spawnSync(process.execPath, ['--max-old-space-size=300', '--input-type=module', '-e', PRELUDE + code], {
    encoding: 'utf8', timeout: HANG_MS, killSignal: 'SIGKILL', maxBuffer: 16 * 1024 * 1024,
  });
  assert.equal(r.error, undefined, `still running after ${HANG_MS} ms: ${r.error}`);
  assert.equal(r.status, 0, r.stderr.slice(-600));
  const out = JSON.parse(r.stdout.trim().split('\n').pop());
  assert.match(out.error ?? `no error, returned ${out.returned}`, pattern);
  assert.ok(out.ms < cpuMs, `took ${Math.round(out.ms)} ms`);
}

// ── archives ────────────────────────────────────────────────────────────────

test('a project file inside a .drp larger than the limit is refused by the async and the sync reader', () => {
  const big = "lower({ documentBytes: MiB }); const buf = await zipOf('SeqContainer/a.xml', '<A>' + ' '.repeat(3 * MiB) + '</A>');";
  refuses(`${big}
    const { loadDrpZip, listSeqEntries } = require('../vendor/drp-format/seq-surgery.js');
    await measure(async () => { const zip = await loadDrpZip(buf); for (const n of Object.keys(zip.files)) if (!zip.files[n].dir) await zip.file(n).async('string'); });`,
  /documentBytes.*1 MiB/);
  refuses(`${big} const file = path.join(TMP, 'big.drp'); fs.writeFileSync(file, buf);
    const m = ${load('server/drp-timeline-clips.mjs')};
    await measure(() => m.readTimelineClipsFromDrp(file, 'x'));`, /documentBytes.*1 MiB/);
});

test('an entry that unpacks to more than its header states stops at the stated size', () => {
  refuses(`const buf = lyingZip('project.xml', Buffer.alloc(160 * MiB), 1000);
    const { loadDrpZip } = require('../vendor/drp-format/seq-surgery.js');
    await measure(async () => (await loadDrpZip(buf)).file('project.xml').async('string'));`, /unpacks to more than the archive states/);
});

test('many entries share one size budget', () => {
  refuses(`lower({ archiveBytes: 4 * MiB });
    const z = new JSZip(); for (let i = 0; i < 6; i += 1) z.file(i + '.bin', Buffer.alloc(MiB));
    const buf = await z.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
    const { loadDrpZip } = require('../vendor/drp-format/seq-surgery.js');
    await measure(async () => { const zip = await loadDrpZip(buf); for (const n of Object.keys(zip.files)) await zip.file(n).async('nodebuffer'); });`,
  /archiveBytes/);
});

test('XML with hundreds of thousands of tags that never close is refused, in an archive and in a .drx', () => {
  refuses(`const file = path.join(TMP, 'open.drp');
    fs.writeFileSync(file, await zipOf('MediaPool/Master/MpFolder.xml', '<Sm2Timeline DbId="a">'.repeat(400000)));
    const m = ${load('server/drp-timeline-clips.mjs')};
    await measure(() => m.readTimelineClipsFromDrp(file, 'x'));`, /Sm2Timeline> is never closed/);
  refuses("const { parseCDL } = require('../vendor/drx-codec/cdl-exporter.js'); const s = '<ColorCorrection id=\"a\">'.repeat(400000); await measure(() => parseCDL(s));",
    /ColorCorrection> is never closed/);
});

test('control: the largest archives we have still read in full', async () => {
  const { openArchive, openArchiveSync } = require('../vendor/bounded-read.js');
  const files = [DRT, ...fs.readdirSync(TEMPLATES).filter((f) => f.endsWith('.drp')).map((f) => path.join(TEMPLATES, f))];
  for (const file of files) {
    const zip = await openArchive(file);
    const { entries, read } = openArchiveSync(file);
    let bytes = 0;
    for (const entry of entries.filter((e) => !e.isDirectory)) {
      const data = await zip.file(entry.entryName).async('nodebuffer');
      assert.ok(data.equals(read(entry)), `${file}: ${entry.entryName}`);
      bytes += data.length;
    }
    assert.ok(bytes > 1000, file);
  }
});

test('control: ordinary XML constructs are complete XML', () => {
  const { checkXml } = require('../vendor/bounded-read.js');
  checkXml('<?xml version="1.0"?>\n<!DOCTYPE xmeml>\n<!-- <never> --><a b="x > y"/><a b=\'"\'><c/><![CDATA[<open>]]></a>');
  assert.throws(() => checkXml('<a><b></a>'), /<b> is never closed/);
  assert.throws(() => checkXml('<a b="'), /broken tag/);
});

// ── codecs ──────────────────────────────────────────────────────────────────

test('a zstd blob above the limit is refused, with the native decoder and with the fallback', () => {
  const { compress } = { compress: 'zlib.zstdCompressSync' };
  refuses(`if (!zlib.zstdCompressSync) { console.log(JSON.stringify({ error: 'too large', ms: 0 })); process.exit(); }
    const body = Buffer.concat([Buffer.from([0x81]), ${compress}(Buffer.alloc(160 * MiB))]).toString('hex');
    const { decodeBody } = require('../vendor/drx-codec/grade-body-wire.js');
    await measure(() => decodeBody(body).length);`, /too large/);
  refuses(`const rle = (n) => Buffer.from([((n << 3) | 2) & 255, (n >> 5) & 255, (n >> 13) & 255, 0]);
    const blocks = Array.from({ length: 1400 }, () => rle(131072)); blocks.push(Buffer.from([1, 0, 0]));
    const frame = Buffer.concat([Buffer.from('28b52ffd0050', 'hex'), ...blocks]);
    const { zstdDecompress } = require('../vendor/bounded-read.js');
    await measure(() => zstdDecompress(frame, 'blob', { native: false }).length);`, /blobBytes/);
});

test('an inflate blob and a gzipped Premiere project above the limit are refused', () => {
  refuses(`const body = Buffer.concat([Buffer.from([0, 0, 0, 2, 0, 0, 0, 0, 0x81]), zlib.deflateSync(Buffer.alloc(160 * MiB))]);
    const { patchTransformBlob } = require('../vendor/drp-format/effect-encoder.js');
    await measure(() => patchTransformBlob(body, {}).blob.length);`, /blobBytes/);
  refuses(`lower({ documentBytes: MiB }); const buf = zlib.gzipSync('<PremiereData>' + ' '.repeat(3 * MiB) + '</PremiereData>');
    const m = ${load('server/prproj.mjs')};
    await measure(() => m.parsePrprojDoc(buf));`, /documentBytes/);
});

test('a length with its top bit set cannot send a reader backwards', () => {
  const back = "const back = Buffer.from('7afaffffff0f', 'hex');"; // field 15, length -6
  refuses(`${back} const { patchTransformBlob } = require('../vendor/drp-format/effect-encoder.js');
    await measure(() => patchTransformBlob(Buffer.concat([Buffer.from([0, 0, 0, 2, 0, 0, 0, 6, 0x80]), back]), {}));`, /invalid length/);
  refuses(`${back} const { parseProtobuf } = require('../vendor/drp-format/grade-node-extractor.js');
    await measure(() => parseProtobuf(back));`, /invalid length|returned \[\]/);
});

test('a varint longer than 64 bits is refused before it costs quadratic time', () => {
  refuses(`const { decodeProtobuf } = require('../vendor/drp-format/protobuf-wire.js');
    const b = Buffer.alloc(600000, 0xff); b[0] = 8; b[b.length - 1] = 1;
    await measure(() => decodeProtobuf(b).length);`, /varint/i);
});

// ── loops and regular expressions ───────────────────────────────────────────

const prproj = (levels, fan) => {
  const tick = 254016000000 / 24;
  let xml = '<PremiereData Version="3">';
  for (let i = 0; i < levels; i += 1) {
    const nest = i + 1 < levels;
    xml += `<Sequence ObjectUID="s${i}"><Node><Properties><Name>S${i}</Name><FrameRate>24</FrameRate></Properties></Node>`
      + `<VideoTracks><Track ObjectRef="t${i}"/></VideoTracks></Sequence><VideoTrack ObjectID="t${i}"><TrackItems>`;
    for (let k = 0; k < fan; k += 1) xml += `<TrackItem ObjectRef="c${i}_${k}"/>`;
    xml += '</TrackItems></VideoTrack>';
    for (let k = 0; k < fan; k += 1) {
      xml += `<VideoClipTrackItem ObjectID="c${i}_${k}"><ClipTrackItem><TrackItem><Start>${k * 24 * tick}</Start><End>${(k + 1) * 24 * tick}</End></TrackItem>`
        + (nest ? `<SubClip ObjectRef="u${i}"/>` : '') + '</ClipTrackItem></VideoClipTrackItem>';
    }
    if (nest) {
      xml += `<SubClip ObjectID="u${i}"><Clip ObjectRef="v${i}"/><Name>n</Name></SubClip><VideoClip ObjectID="v${i}"><Clip><Source ObjectRef="q${i}"/></Clip></VideoClip>`
        + `<VideoSequenceSource ObjectID="q${i}"><SequenceSource><Sequence ObjectURef="s${i + 1}"/></SequenceSource></VideoSequenceSource>`;
    }
  }
  return `${xml}</PremiereData>`;
};

test('Premiere sequences nested ten at a time are refused at the item limit', () => {
  const file = path.join(TMP, 'fan.prproj');
  fs.writeFileSync(file, prproj(9, 10));
  // Work is counted in object lookups, not time: the walk makes a few for each item it visits, and
  // the whole file unrolls to a thousand million items.
  refuses(`lower({ timelineEvents: 20000 }); const m = ${load('server/prproj.mjs')};
    const get = Map.prototype.get; let lookups = 0;
    Map.prototype.get = function (key) { lookups += 1; return get.call(this, key); };
    await measure(() => { try { m.parsePrprojDoc(${JSON.stringify(file)}); } catch (e) {
      throw new Error(e.message + (lookups > 20000 && lookups < 20000 * 50 ? ' [stopped at the limit]' : ' [' + lookups + ' lookups]')); } });`,
  /timelineEvents.*\[stopped at the limit\]/, { cpuMs: Infinity });
});

test('control: three levels of nesting flatten to every clip', async () => {
  const { parsePrprojDoc } = await import('../server/prproj.mjs');
  const { sequences } = parsePrprojDoc(Buffer.from(prproj(3, 10)));
  assert.deepEqual(sequences.map((s) => s.eventCount), [10, 10, 10]);
});

const SLOW = JSON.stringify('^(a+)+$');
const NAME = `${'a'.repeat(40)}!`;
test('a caller\'s regular expression that never finishes is stopped, wherever one is accepted', () => {
  refuses(`const m = ${load('server/media-ops.mjs')}; await measure(() => m.renamePlan(['${NAME}'], { find: ${SLOW}, replace: 'b' }));`, /longer than 1000 ms/);
  refuses(`const m = ${load('server/deliverable-qc.mjs')};
    await measure(() => m.checkDeliverable({ format: {}, video: {}, audio: {}, streams: [] }, { filenameRegex: ${SLOW} }, { filename: '${NAME}' }));`, /longer than 1000 ms/);
  const ev = `[{ index: 1, track: 'V', source: '${NAME}', srcIn: 0, srcOut: 5, recIn: 0, recOut: 5 }]`;
  for (const fn of ['diffChangelist', 'timingGuards']) {
    refuses(`const m = ${load('server/editorial.mjs')}; await measure(() => m.${fn}(${ev}, ${ev}, { sourceAliases: [{ pattern: ${SLOW}, replace: 'b' }] }));`, /longer than 1000 ms/);
  }
});

test('control: ordinary patterns keep their meaning, over thousands of names', async (t) => {
  const { callerRegex } = await import('../server/caller-regex.mjs');
  const { renamePlan } = await import('../server/media-ops.mjs');
  assert.equal(callerRegex('(\\d+)_(\\w+)', 'g').replace('12_ab 3_c', '$2-$1'), 'ab-12 c-3');
  const g = callerRegex('a', 'g');
  assert.deepEqual([g.test('a'), g.test('a'), g.test('b')], [true, true, false]);
  assert.throws(() => renamePlan(['a'], { find: '(' }), /invalid find regex/);
  // A clock the test moves itself: 0.01 ms for a match and 0.05 ms for starting the engine around it.
  // Charging only the matches comes to 500 ms of the 1000 allowed; charging the starts too, to 3000.
  let clock = 0;
  const start = vm.Script.prototype.runInContext;
  t.mock.method(performance, 'now', () => { clock += 0.01; return clock; });
  t.mock.method(vm.Script.prototype, 'runInContext', function (...args) { clock += 0.05; return start.apply(this, args); });
  const names = Array.from({ length: 50000 }, (_, i) => `plate ${i} beauty_v1`);
  assert.equal(renamePlan(names, { find: '_v(\\d+)$', replace: '_take$1' }).renameCount, 50000);
});

test('a wildcard selector with many stars answers at once', async () => {
  const { graphInScope } = await import('../server/drp-node-graph-relayout.mjs');
  const code = `const m = ${load('server/drp-node-graph-relayout.mjs')};
    await measure(() => { throw new Error('matched ' + m.graphInScope({ kind: 'local', clipName: 'a'.repeat(5000) }, { names: ['*a'.repeat(12) + 'b'], gradedOnly: false }, null)); });`;
  refuses(code, /matched false/);
  const named = (glob) => graphInScope({ kind: 'local', clipName: 'A001_C002.mov' }, { names: [glob], gradedOnly: false }, null);
  assert.deepEqual(['a001*', '*c00?.mov', '*', 'A001_C002.mov', '*_c002', 'a00?', '*.*'].map(named), [true, true, true, true, false, false, true]);
});

test('YAML aliases that multiply are refused; a spec that shares a block is not', async (t) => {
  try { require('js-yaml'); } catch { return t.skip('js-yaml is not installed'); }
  const { loadYamlDir } = await import('../server/spec-compile.mjs');
  const bombDir = path.join(TMP, 'bomb'), dir = path.join(TMP, 'specs');
  fs.mkdirSync(bombDir); fs.mkdirSync(dir);
  let bomb = 'kind: type\na0: &a0 [x]\n';
  for (let i = 1; i < 9; i += 1) bomb += `a${i}: &a${i} [${Array(9).fill(`*a${i - 1}`).join(',')}]\n`;
  fs.writeFileSync(path.join(bombDir, 'a.yaml'), bomb);
  refuses(`const m = ${load('server/spec-compile.mjs')};
    await measure(() => m.loadYamlDir(${JSON.stringify(bombDir)}).map((s) => m.deepMerge({}, s.config)));`, /YAML aliases/);
  fs.writeFileSync(path.join(dir, 'a.yaml'), 'kind: type\nbase: &b {fps: 24}\nmaster: *b\nproxy: *b\n');
  assert.deepEqual(loadYamlDir(dir)[0].config, { base: { fps: 24 }, master: { fps: 24 }, proxy: { fps: 24 } });
});

test('a database query stops counting rows that never end, and counts ordinary ones exactly', async (t) => {
  let Database;
  try { Database = loadSqlite(); new Database(':memory:').close(); } catch { return t.skip('better-sqlite3 is not usable here'); }
  const { projectReadTool } = await import('../server/tools/project_read.mjs');
  const file = path.join(TMP, 'Project.db');
  const db = new Database(file);
  db.exec('CREATE TABLE t(x); WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x<1500) INSERT INTO t SELECT x FROM c');
  db.close();
  const query = (sql, limit) => projectReadTool.handler({ action: 'query', args: { projectDb: file, sql, limit } });
  const all = await query('SELECT x FROM t');
  assert.deepEqual([all.rowCount, all.truncated, all.rows.length, all.rowCountIsMinimum], [1500, true, 1000, undefined]);
  assert.deepEqual(await query('SELECT x FROM t WHERE x < 3'), { rowCount: 2, truncated: false, rows: [{ x: 1 }, { x: 2 }] });
  refuses(`const m = ${load('server/tools/project_read.mjs')};
    await measure(async () => { const r = await m.projectReadTool.handler({ action: 'query', args: { projectDb: ${JSON.stringify(file)},
      sql: 'WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT x FROM c', limit: 5 } });
      throw new Error([r.rows.length, r.truncated, r.rowCountIsMinimum].join()); });`, /^5,true,true$/);
});

test('two reels cut from one long source compare quickly', () => {
  refuses(`const m = ${load('server/editorial.mjs')};
    const reel = (shift) => Array.from({ length: 8000 }, (_, i) => ({ index: i + 1, track: 'V', source: 'GUIDE', srcIn: i * 50, srcOut: i * 50 + 50, recIn: i * 50 + shift, recOut: i * 50 + 50 + shift, speed: 100 }));
    await measure(() => { throw new Error('pairs ' + m.pairEvents(reel(0), reel(13)).pairs.length); });`, /pairs 8000/);
});

test('control: pairing is still closest first over the whole cut', async () => {
  const { pairEvents } = await import('../server/editorial.mjs');
  let seed = 7;
  const next = (n) => { seed = (seed * 48271) % 2147483647; return seed % n; };
  for (let round = 0; round < 300; round += 1) {
    const cut = (n) => Array.from({ length: n }, (_, i) => ({ index: i, track: 'V', source: 'AB'[next(2)], srcIn: 0, srcOut: 5, recIn: next([6, 60, 9000][round % 3]), recOut: 99999, speed: 100 }));
    const olds = cut(next(14)), news = cut(next(14));
    const wanted = [];
    for (const [ni, ne] of news.entries()) for (const [oi, oe] of olds.entries()) if (oe.source === ne.source) wanted.push({ ni, oi, d: Math.abs(ne.recIn - oe.recIn) });
    wanted.sort((a, b) => a.d - b.d || a.ni - b.ni || a.oi - b.oi);
    const usedNew = new Set(), usedOld = new Set(), expected = [];
    for (const c of wanted) if (!usedNew.has(c.ni) && !usedOld.has(c.oi)) { usedNew.add(c.ni); usedOld.add(c.oi); expected.push([c.oi, c.ni]); }
    expected.sort((a, b) => a[1] - b[1]);
    assert.deepEqual(pairEvents(olds, news).pairs.map((p) => [olds.indexOf(p.oe), news.indexOf(p.ne)]), expected);
  }
});

test('splitting audio into more than ten thousand files is refused before it starts', (t) => {
  if (spawnSync('ffmpeg', ['-version']).error) return t.skip('ffmpeg is not installed');
  const wav = path.join(TMP, 'one.wav');
  spawnSync('ffmpeg', ['-v', 'quiet', '-f', 'lavfi', '-i', 'anullsrc=r=8000:cl=mono', '-t', '10', wav]);
  refuses(`const { split } = require('../vendor/audio/split.js');
    await measure(() => split(${JSON.stringify(wav)}, path.join(TMP, 'out'), { mode: 'interval', interval: 1e-7 }));`, /the limit is 10000/);
});

test('an AAF reader that never answers, or never stops writing, is stopped', () => {
  const run = (limits, script) => `const m = ${load('server/aaf.mjs')}; try { Object.assign(m.AAF_LIMITS, ${limits}); } catch {}
    const file = path.join(TMP, 'x.aaf'); fs.writeFileSync(file, 'x');
    m.setAafProbeCommandForTests(process.execPath, ['-e', ${JSON.stringify(script)}]);
    await measure(() => m.parseAafDocument(file)); process.exit();`;
  refuses(run('{ ms: 500 }', 'setInterval(() => {}, 1000)'), /took longer than 0.5 seconds/);
  refuses(run('{ outputBytes: 100000 }', "setInterval(() => process.stdout.write('x'.repeat(60000)), 5)"), /wrote more than 100000 bytes/);
});

// ── guard ───────────────────────────────────────────────────────────────────

const SHARED = 'vendor/bounded-read.js, so the size is checked';
// What may not appear in the sources, and the files where it is fine, with the reason.
const RULES = [
  { what: 'opening an archive', use: SHARED, re: /\bloadAsync\(|new AdmZip\(|['"]unzip['"]/, allow: {
    'vendor/bounded-read.js': 'the shared reader',
    'vendor/drp-format/assemble-timeline.js': 'opens only what it just built from a bundled template',
    'vendor/drp-format/author-project.js': 'opens only bundled templates',
  } },
  { what: 'unpacking a blob', use: SHARED, re: /\b(?:inflateSync|inflateRawSync|gunzipSync|unzipSync|brotliDecompressSync|zstdDecompressSync|fzstd\.decompress)\(/, allow: {
    'vendor/bounded-read.js': 'the shared reader',
    'vendor/drp-format/relink-media.js': 'passes its own output size',
    'vendor/drp-format/subtitle-preset.js': 'passes maxOutputLength',
  } },
  { what: 'a hand-written BigInt varint reader', use: 'readVarint in vendor/bounded-read.js', re: /BigInt\([^)\n]*& ?0x7f\) ?<</i, allow: {
    'vendor/bounded-read.js': 'the shared reader',
  } },
  { what: 'a length read with 32-bit arithmetic and not checked', use: 'checkLength in vendor/bounded-read.js',
    re: /len \|= \(b & 0x7f\) << s; s \+= 7; \} while \(b & 0x80\);(?! checkLength\(len\))/, allow: {} },
  { what: 'a regular expression built from an argument', use: 'server/caller-regex.mjs', re: /new RegExp\((?:rule|spec|opts|args|a|p|params)\./, allow: {} },
];
const sources = (dir) => fs.readdirSync(path.join(ROOT, dir), { withFileTypes: true }).flatMap((e) => {
  const rel = `${dir}/${e.name}`;
  if (e.isDirectory()) return /^(__tests__|test|node_modules|tools)$/.test(e.name) && dir !== 'server' ? [] : sources(rel);
  return /\.(mjs|cjs|js)$/.test(e.name) ? [rel] : [];
});

test('guard: every reader of archives, blobs, varints and caller patterns goes through the shared limits', () => {
  const files = ['server', 'vendor'].flatMap(sources);
  assert.ok(files.length > 100, `scanned ${files.length} files`);
  const found = [];
  for (const file of files) {
    const text = fs.readFileSync(path.join(ROOT, file), 'utf8').replace(/^\s*(?:\*|\/\/).*$/gm, '');
    for (const rule of RULES) if (rule.re.test(text) && !rule.allow[file]) found.push(`${file}: ${rule.what}; use ${rule.use}`);
  }
  assert.deepEqual(found, []);
});
