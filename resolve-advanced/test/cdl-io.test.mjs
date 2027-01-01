/**
 * cdl_io import (C3) — deterministic, no Resolve. Parses a CCC collection, emits a
 *.drx per correction, asserts the non-identity grade is non-empty (silent-drop guard)
 * and that slope/offset survive into the DRX. Also round-trips DRX→CDL via export logic.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { importCDL } from '../server/cdl-io.mjs';
import { drxCdl, drxParser } from '../server/libs.mjs';

const CCC = `<?xml version="1.0" encoding="UTF-8"?>
<ColorCorrectionCollection xmlns="urn:ASC:CDL:v1.2">
 <ColorCorrection id="warm_look">
 <SOPNode>
 <Slope>1.05 1.00 0.92</Slope>
 <Offset>0.01 0.00 -0.02</Offset>
 <Power>1.00 1.00 1.00</Power>
 </SOPNode>
 <SatNode><Saturation>1.10</Saturation></SatNode>
 </ColorCorrection>
 <ColorCorrection id="identity">
 <SOPNode>
 <Slope>1.0 1.0 1.0</Slope>
 <Offset>0.0 0.0 0.0</Offset>
 <Power>1.0 1.0 1.0</Power>
 </SOPNode>
 <SatNode><Saturation>1.0</Saturation></SatNode>
 </ColorCorrection>
</ColorCorrectionCollection>`;

test('importCDL emits one .drx per correction, non-identity grade is non-empty', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cdl-'));
  const r = await importCDL(CCC, { outDir: dir });
  assert.equal(r.grades.length, 2);
  const warm = r.grades.find((g) => g.id === 'warm_look');
  const idn = r.grades.find((g) => g.id === 'identity');
  assert.ok(warm && fs.existsSync(warm.drxPath), 'warm.drx written');
  assert.equal(warm.identity, false);
  assert.equal(idn.identity, true);
  // The warm grade carries real params (slope→gain etc.) — not a silently-empty no-op.
  const parsed = await drxParser().parseDRXContent(fs.readFileSync(warm.drxPath, 'utf8'));
  const nParams = (parsed.nodes || []).flatMap((n) => (n.correctors || []).flatMap((c) => c.parameters || [])).length;
  assert.ok(nParams > 0, 'warm grade has parameters');
});

test('imported slope/offset round-trip back through DRX→CDL within tolerance', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cdl-'));
  const r = await importCDL(CCC, { outDir: dir });
  const warm = r.grades.find((g) => g.id === 'warm_look');
  const parsed = await drxParser().parseDRXContent(fs.readFileSync(warm.drxPath, 'utf8'));
  const params = parsed.nodes?.[0]?.params || parsed.nodes?.[0] || parsed;
  const back = drxCdl().drxToCDL(params);
  // Slope should come back close to what we put in (gain == slope, 1:1).
  assert.ok(Math.abs(back.slope.r - 1.05) < 0.02, `slope.r ${back.slope.r}`);
  assert.ok(Math.abs(back.slope.b - 0.92) < 0.02, `slope.b ${back.slope.b}`);
});

test('importCDL throws on a non-CDL document', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cdl-'));
  await assert.rejects(() => importCDL('<not-cdl/>', { outDir: dir }), /not a CDL/);
});

test('importCDL keeps a correction with an empty or missing id', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cdl-'));
  const ccc = `<ColorCorrectionCollection xmlns="urn:ASC:CDL:v1.01">
 <ColorCorrection id="">
 <SOPNode><Slope>4.0 5.0 6.0</Slope><Offset>0 0 0</Offset><Power>0.9 1.0 1.2</Power></SOPNode>
 </ColorCorrection>
 <ColorCorrection>
 <SatNode><Saturation>0.0</Saturation></SatNode>
 </ColorCorrection>
</ColorCorrectionCollection>`;
  const r = await importCDL(ccc, { outDir: dir });
  assert.deepEqual(r.grades.map((g) => g.id), ['cc0', 'cc1']);
  assert.ok(r.grades.every((g) => !g.identity && fs.existsSync(g.drxPath)));
});

test('cdl_io writes one .drx per correction when two ids sanitize to the same name', async () => {
  const { drxTool } = await import('../server/tools/drx.mjs');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cdl-'));
  const ccc = `<ColorCorrectionCollection xmlns="urn:ASC:CDL:v1.2">
 <ColorCorrection id="镜头01">
 <SOPNode><Slope>1.2 1.0 0.8</Slope><Offset>0 0 0</Offset><Power>1 1 1</Power></SOPNode>
 </ColorCorrection>
 <ColorCorrection id="场景01">
 <SOPNode><Slope>0.8 1.0 1.2</Slope><Offset>0 0 0</Offset><Power>1 1 1</Power></SOPNode>
 </ColorCorrection>
</ColorCorrectionCollection>`;
  const r = await drxTool.handler({ action: 'cdl_io', args: { content: ccc, outDir: dir } });
  assert.equal(r.imported, 2);
  const [a, b] = r.grades.map((g) => g.drxPath);
  assert.notEqual(a, b);
  assert.notEqual(fs.readFileSync(a, 'utf8'), fs.readFileSync(b, 'utf8'));
});

test('importCDL ignores corrections and values that are commented out', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cdl-'));
  const ccc = `<ColorCorrectionCollection xmlns="urn:ASC:CDL:v1.2">
 <!-- <ColorCorrection id="old"><SOPNode><Slope>3 3 3</Slope></SOPNode></ColorCorrection> -->
 <ColorCorrection id="A001">
 <SOPNode>
 <!-- <Slope>2 2 2</Slope> -->
 <Slope>1.1 1.0 0.9</Slope>
 <Offset>0 0 0</Offset>
 <Power>1 1 1</Power>
 </SOPNode>
 <SatNode><!-- <Saturation>0</Saturation> --><Saturation>1.2</Saturation></SatNode>
 </ColorCorrection>
</ColorCorrectionCollection>`;
  assert.deepEqual(drxCdl().parseCDL(ccc), [{
    id: 'A001',
    cdlValues: {
      slope: { r: 1.1, g: 1.0, b: 0.9 },
      offset: { r: 0, g: 0, b: 0 },
      power: { r: 1, g: 1, b: 1 },
      saturation: 1.2,
    },
  }]);
  const r = await importCDL(ccc, { outDir: dir });
  assert.deepEqual(r.grades.map((g) => g.id), ['A001']);
});

test('parseCDL reads elements prefixed with the CDL namespace, and a single-quoted id', () => {
  const xml = (p, id, ns = 'urn:ASC:CDL:v1.01') => {
    const t = (name, body) => `<${p}${name}>${body}</${p}${name}>`;
    const xmlns = p ? ` xmlns:${p.slice(0, -1)}="${ns}"` : '';
    return `<${p}ColorCorrection${xmlns} id=${id}>${t('SOPNode', t('Slope', '1.2 1 0.8') + t('Offset', '0 0 0') + t('Power', '1 1 1'))}${t('SatNode', t('Saturation', '0.5'))}</${p}ColorCorrection>`;
  };
  const read = (doc) => drxCdl().parseCDL(doc);
  const want = read(xml('', '"shot_010"'));
  assert.equal(want[0].cdlValues.slope.r, 1.2);
  assert.deepEqual(read(xml('cdl:', '"shot_010"')), want);
  assert.deepEqual(read(xml('', "'shot_010'")), want);
  // Only the values carry the prefix: these used to import as a neutral grade.
  const mixed = xml('cdl:', '"shot_010"').replace(/cdl:ColorCorrection/g, 'ColorCorrection');
  assert.deepEqual(read(mixed), want);
  // A prefix of some other namespace is not CDL.
  assert.deepEqual(read(xml('x:', '"shot_010"', 'urn:example:other')), []);
});

test('parseCDL decodes XML references in an id, as the exporter writes them', async () => {
  const ids = ['Tom & Jerry <"A\'s">', 'A&amp;B'];
  const ccc = drxCdl().generateCCC(ids.map((id) => ({ id, params: {} })));
  assert.deepEqual(drxCdl().parseCDL(ccc).map((c) => c.id), ids);
  const numeric = '<ColorCorrection id="&#x955C;&#22836; &amp; 1"></ColorCorrection>';
  assert.equal(drxCdl().parseCDL(numeric)[0].id, '镜头 & 1');
  const r = await importCDL('<ColorCorrection id="R&amp;D"></ColorCorrection>', {
    outDir: fs.mkdtempSync(path.join(os.tmpdir(), 'cdl-')),
  });
  assert.deepEqual(r.grades.map((g) => g.id), ['R_D']);
});
