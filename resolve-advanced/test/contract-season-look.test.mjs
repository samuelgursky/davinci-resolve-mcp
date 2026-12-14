/**
 * runner→apply CONTRACT + grade_transfer season-look authoring/versioning. Deterministic.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { toApplyContract, APPLY_CONTRACT, CONTRACT_ACTIONS, CONTRACT_VERSION } from '../server/runner-apply-contract.mjs';
import { authorLook, carryLook } from '../server/season-look.mjs';
import { drxTool } from '../server/tools/drx.mjs';

test('conform with a timeline file is executable and passes only what import_timeline reads', () => {
  const c = toApplyContract({
    stage: 'conform',
    config: { path_maps: [{ from: '/a', to: '/b' }], xml: '/turnover/reel1.xml' },
  });
  const a = c.actions[0];
  assert.equal(a.action, 'media_pool.import_timeline');
  assert.equal(a.server, 'live');
  assert.equal(a.executable, true);
  // `xml`/`pathMaps` used to be sent as arguments; the handler reads `path` and `options`.
  assert.deepEqual(a.args, { path: '/turnover/reel1.xml', options: { importSourceClips: true } });
  assert.deepEqual(a.context.pathMaps, [{ from: '/a', to: '/b' }]);
  assert.equal(c.executable, true);
});

test('conform without a file on disk is advisory, not a call that will fail', () => {
  for (const config of [{ xml: '<xmeml version="5"/>' }, {}, null]) {
    const c = toApplyContract({ stage: 'conform', config });
    const a = c.actions[0];
    assert.equal(a.action, 'media_pool.import_timeline');
    assert.equal(a.executable, false);
    assert.deepEqual(a.args, {});
    assert.match(a.reason, /path/);
    assert.equal(c.executable, false);
  }
});

test('grade names the real action, says why it cannot be called yet, and names the artifact', () => {
  const c = toApplyContract({ stage: 'grade', config: { mode: 'group' } });
  const a = c.actions[0];
  assert.equal(a.action, 'timeline_item_color.safe_apply_drx');
  assert.equal(a.executable, false);
  assert.deepEqual(a.args, {});
  assert.match(a.reason, /per clip/);
  assert.match(a.context.perClipDrx, /ARTIFACT:/);
  assert.equal(a.context.gradeMode, 'group');
});

test('color_groups creates each named group and leaves assignment advisory', () => {
  const c = toApplyContract({
    stage: 'color_groups',
    config: { taxonomy: ['Host', { name: 'B-roll' }], source_map: { A: 'Host' } },
  });
  assert.deepEqual(
    c.actions.map((a) => [a.action, a.executable]),
    [
      ['project_settings.add_color_group', true],
      ['project_settings.add_color_group', true],
      ['timeline_item_color.assign_color_group', false],
    ],
  );
  assert.deepEqual(c.actions[0].args, { name: 'Host' });
  assert.deepEqual(c.actions[1].args, { name: 'B-roll' });
  assert.deepEqual(c.actions[2].context.sourceCameraToGroup, { A: 'Host' });
  assert.equal(c.executable, false, 'one advisory action makes the stage not executable as a whole');
});

test('a step with no real action is null with a reason, never a plausible name', () => {
  const ingest = toApplyContract({ stage: 'ingest', config: { cards: ['A001'] } });
  assert.equal(ingest.actions[0].action, null);
  assert.equal(ingest.actions[0].intent, 'copy');
  assert.ok(ingest.actions[0].reason.length > 20);
  assert.deepEqual(ingest.actions[0].context.cards, ['A001']);
  // Verifying the copy does have an owner: the advanced media tool.
  assert.equal(ingest.actions[1].action, 'media.ingest_verify');
  assert.equal(ingest.actions[1].server, 'advanced');
  assert.equal(ingest.actions[1].executable, false);

  const audio = toApplyContract({ stage: 'audio_sync', config: { bus_map: { A1: 'DX' }, loudness: '-24 LKFS' } });
  assert.deepEqual(
    audio.actions.map((a) => a.action),
    ['media_pool.auto_sync_audio', null, 'deliverable.loudness_qc'],
  );
  assert.deepEqual(audio.actions.map((a) => a.intent), [undefined, 'route_buses', undefined]);
});

test('an unknown stage is reported, not mapped', () => {
  const c = toApplyContract({ stage: 'teleport', config: {} });
  assert.equal(c.unknownStage, true);
  assert.equal(c.unmapped, undefined, '`unmapped` is a list of strings on deliver and nothing else');
  assert.equal(c.executable, false);
  assert.equal(c.actions[0].action, null);
});

test('every contract says which version of the shape it is', () => {
  for (const stage of ['conform', 'deliver', 'teleport']) {
    assert.equal(toApplyContract({ stage, config: {} }).version, CONTRACT_VERSION);
  }
  assert.equal(CONTRACT_VERSION, 2);
});

test('color group names are trimmed and created once', () => {
  const c = toApplyContract({ stage: 'color_groups', config: { groups: [' Host ', 'Host', { name: 'Host' }, 7, null] } });
  assert.deepEqual(
    c.actions.filter((a) => a.action === 'project_settings.add_color_group').map((a) => a.args),
    [{ name: 'Host' }],
  );
});

test('the advisory reasons name the constraint that would otherwise fail the call', () => {
  const grade = toApplyContract({ stage: 'grade', config: {} }).actions[0];
  assert.match(grade.reason, /require_temp_path/);
  const deliver = toApplyContract({ stage: 'deliver', config: {} }).actions[0];
  assert.match(deliver.reason, /require_temp_target/);
});

// A representative config per stage, used to check the two invariants below over everything the
// contract can emit.
const SAMPLE_CONFIGS = {
  ingest: [{}, { cards: ['A001'] }],
  conform: [{}, { path: '/t/reel.aaf' }, { xml: '<x/>' }],
  offline_ref: [{}, { picref: '/ref.mov' }],
  color_groups: [{}, { taxonomy: ['Host'] }, { groups: [{ name: 'B' }], assign: { A: 'B' } }],
  grade: [{}, { mode: 'clip' }],
  leveling: [{}],
  audio_sync: [{}, { sync: 'timecode' }],
  qc: [{}],
  deliver: [{}, null, { deliverables: [{ id: 'm', video: { codec: 'ProRes 422 HQ', res: '1920x1080' } }] }],
};

test('every action the contract emits is declared in CONTRACT_ACTIONS', () => {
  const declared = new Set(CONTRACT_ACTIONS.map((a) => `${a.stage}|${a.action}|${a.server}`));
  for (const [stage, configs] of Object.entries(SAMPLE_CONFIGS)) {
    for (const config of configs) {
      for (const a of toApplyContract({ stage, config }).actions) {
        if (a.action === null) continue;
        assert.ok(
          declared.has(`${stage}|${a.action}|${a.server}`),
          `${stage} emits ${a.action} (${a.server}), which CONTRACT_ACTIONS does not declare, so nothing checks it against the real server`,
        );
      }
    }
  }
});

test('CONTRACT_ACTIONS declares nothing the contract never emits', () => {
  const emitted = new Set();
  for (const [stage, configs] of Object.entries(SAMPLE_CONFIGS)) {
    for (const config of configs) {
      for (const a of toApplyContract({ stage, config }).actions) {
        if (a.action !== null) emitted.add(`${stage}|${a.action}|${a.server}`);
      }
    }
  }
  for (const d of CONTRACT_ACTIONS) {
    assert.ok(emitted.has(`${d.stage}|${d.action}|${d.server}`), `${d.stage}/${d.action} is declared but never emitted`);
  }
});

test('an executable action carries only declared argument keys; an advisory one carries none', () => {
  for (const [stage, configs] of Object.entries(SAMPLE_CONFIGS)) {
    for (const config of configs) {
      for (const a of toApplyContract({ stage, config }).actions) {
        if (!a.executable) {
          assert.deepEqual(a.args, {}, `${stage}/${a.action} is advisory but carries args`);
          assert.ok(typeof a.reason === 'string' && a.reason.length > 20, `${stage}/${a.action} has no reason`);
          continue;
        }
        const entry = CONTRACT_ACTIONS.find((d) => d.stage === stage && d.action === a.action);
        for (const key of Object.keys(a.args)) {
          assert.ok(entry.argKeys.includes(key), `${stage}/${a.action} sends undeclared argument "${key}"`);
        }
      }
    }
  }
});

test('every deterministic-and-resolve stage in the catalog has a contract entry', () => {
  for (const stage of ['ingest', 'conform', 'offline_ref', 'color_groups', 'grade', 'audio_sync', 'qc', 'deliver']) {
    assert.ok(APPLY_CONTRACT[stage], `contract for ${stage}`);
  }
});

async function sourceDrx() {
  const g = await drxTool.handler({ action: 'generate', args: { gradeParams: { gain: [1.1, 1.0, 0.95, 1.0] } } });
  return typeof g === 'string' ? g : g.content;
}

test('authorLook produces a versioned, hashed, apply-ready look manifest', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sl-'));
  const content = await sourceDrx();
  const r = await authorLook({ content }, { name: 'Series host', version: 3, approvedBy: 'Sam', outPath: path.join(dir, 'look.drx') });
  assert.equal(r.manifest.name, 'Series host');
  assert.equal(r.manifest.version, 3);
  assert.equal(r.manifest.approvedBy, 'Sam');
  assert.ok(r.manifest.sourceHash && r.manifest.sourceHash.length === 16);
  assert.ok(fs.existsSync(r.manifest.drxPath));
  // Same source → same identity hash (deterministic).
  const r2 = await authorLook({ content }, { name: 'Series host', version: 3, outPath: path.join(dir, 'look2.drx') });
  assert.equal(r2.manifest.sourceHash, r.manifest.sourceHash);
});

test('carryLook plans a group apply per target with provenance', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sl-'));
  const content = await sourceDrx();
  const { manifest } = await authorLook({ content }, { name: 'HostLook', version: 2, outPath: path.join(dir, 'l.drx') });
  const plan = carryLook(manifest, ['Host', { group: 'Guest', episode: 'E052' }]);
  assert.equal(plan.targetCount, 2);
  assert.equal(plan.plan[0].args.group_name, 'Host');
  assert.equal(plan.plan[1].context.episode, 'E052');
  assert.match(plan.plan[0].context.provenance, /HostLook v2/);
});

test('drx author_look + carry_look dispatch end to end', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sl-'));
  const content = await sourceDrx();
  const manifest = await drxTool.handler({ action: 'author_look', args: { content, name: 'L', version: 1, outPath: path.join(dir, 'l.drx') } });
  const plan = await drxTool.handler({ action: 'carry_look', args: { look: manifest, targets: ['G1'] } });
  assert.equal(plan.targetCount, 1);
});
