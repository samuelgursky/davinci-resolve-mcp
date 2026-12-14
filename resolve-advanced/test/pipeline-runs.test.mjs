/**
 * A pipeline run keeps the settings it was planned with and the results it earned: planning again
 * makes another run, and a stage is done only when its own tool's result says so.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

import { openProjectDb, getEntity, getRun, listRuns } from '../server/project-db.mjs';
import { compileSpecs } from '../server/spec-compile.mjs';
import { approveGate, executeStage, markStageApplied, planRun, rerunStage, runAll } from '../server/runner.mjs';
import { PLANNED_SETTINGS, judgeStageResult, withPlannedSettings } from '../server/stage-result.mjs';
import { STAGE_PLAN, getDescriptor } from '../server/tool-catalog.mjs';
import { toApplyContract } from '../server/runner-apply-contract.mjs';
import { authorLook, carryLook, CARRY_ARG_KEYS } from '../server/season-look.mjs';
import { pipelineTool } from '../server/tools/pipeline.mjs';
import { drxTool } from '../server/tools/drx.mjs';

const require = createRequire(import.meta.url);
const T = '2026-06-29T00:00:00Z';
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'runs-'));

function withDb(config, fn) {
  const dbPath = path.join(tmp(), 'project.db');
  const db = openProjectDb(dbPath);
  const compile = (c) => compileSpecs(db, [{ slug: 'ep', kind: 'episode', config: c }], { now: T });
  const close = () => db.open && db.close();
  compile(config);
  return Promise.resolve(fn({ db, dbPath, compile })).finally(close);
}

// ── planning ──────────────────────────────────────────────────────────

test('planning again makes a new run and leaves the finished one alone', () =>
  withDb({ pipeline: ['qc'] }, async ({ db }) => {
    for (const now of [T, null]) {
      const first = planRun(db, 'ep', { now });
      await executeStage(db, first.runId, 0, { executor: async () => ({ kept: true }), now });
      const second = planRun(db, 'ep', { now });
      assert.notEqual(second.runId, first.runId);
      assert.deepEqual(getRun(db, first.runId).stages[0].result, { kept: true });
      assert.equal(getRun(db, first.runId).stages[0].status, 'done');
      assert.equal(getRun(db, second.runId).stages[0].status, 'pending');
      assert.equal(listRuns(db, 'ep')[0].run_id, second.runId, 'the newest run is listed first');
    }
  }));

const PROFILED = { qc: { maxIllegalPct: 1 }, pipeline: ['qc'], profiles: { strict: { qc: { maxIllegalPct: 0.1 } } } };

test('a stage runs the settings it was planned with', () =>
  withDb(PROFILED, async ({ db, compile }) => {
    const seen = [];
    const executor = async (s) => (seen.push(s.config.maxIllegalPct), { ok: 1 });
    const strict = planRun(db, 'ep', { profile: 'strict', now: T });
    const base = planRun(db, 'ep', { now: T });
    compile({ ...PROFILED, qc: { maxIllegalPct: 50 } });
    await executeStage(db, strict.runId, 0, { executor, now: T });
    await executeStage(db, base.runId, 0, { executor, now: T });
    assert.deepEqual(seen, [0.1, 1]);
    // A reset stage takes the settings as they are now, still under the run's profile.
    compile({ ...PROFILED, profiles: { strict: { qc: { maxIllegalPct: 0.2 } } } });
    rerunStage(db, strict.runId, 0, { now: T });
    await executeStage(db, strict.runId, 0, { executor, now: T });
    assert.equal(seen[2], 0.2);
  }));

test('a profile the episode does not have is refused', () =>
  withDb(PROFILED, ({ db }) => {
    assert.throws(() => planRun(db, 'ep', { profile: 'strcit', now: T }), /strcit.*strict/);
    assert.equal(listRuns(db, 'ep').length, 0, 'and leaves no half-made run');
  }));

test('a database saved by an older version opens, and its runs go on under their profile', () =>
  withDb(PROFILED, async ({ db, dbPath }) => {
    db.exec(`DROP TABLE run_stages;
      CREATE TABLE run_stages (run_id TEXT, stage_index INTEGER, stage TEXT, gate TEXT, status TEXT,
        tool TEXT, config_hash TEXT, result_json TEXT, ran_at TEXT, PRIMARY KEY (run_id, stage_index));
      INSERT INTO pipeline_runs VALUES ('old','ep','strict','planned','h','${T}','${T}');
      INSERT INTO run_stages VALUES ('old',0,'qc',NULL,'pending','gamut_legal','h',NULL,'${T}');
      INSERT INTO run_stages VALUES ('old',1,'conform',NULL,'done',NULL,'h','{"a":1}','${T}');`);
    db.close();
    const read = await pipelineTool.handler({ action: 'get_run', args: { dbPath, runId: 'old' } });
    assert.equal(read.stages[1].result.a, 1);
    const again = openProjectDb(dbPath);
    try {
      let config;
      await executeStage(again, 'old', 0, { executor: async (s) => ((config = s.config), { ok: 1 }), now: T });
      assert.deepEqual(config, { maxIllegalPct: 0.1 });
      assert.equal(getRun(again, 'old').stages[1].status, 'done');
    } finally {
      again.close();
    }
    openProjectDb(dbPath).close(); // a second open finds the column there
  }));

// ── completing a stage ────────────────────────────────────────────────

test('a gate is approved only where there is one, and never undoes a finished stage', () =>
  withDb({ pipeline: ['conform', { stage: 'conform', gate: 'review' }, { stage: 'qc', gate: 'review' }] }, async ({ db }) => {
    const { runId } = planRun(db, 'ep', { now: T });
    assert.throws(() => approveGate(db, runId, 0), /no gate/);
    approveGate(db, runId, 2, { now: T });
    await executeStage(db, runId, 2, { executor: async () => ({ ok: 1 }), now: T });
    assert.throws(() => approveGate(db, runId, 2), /already done/);
    assert.equal(getRun(db, runId).stages[2].status, 'done');
    // Asking a planned live stage for its plan again does not ask for the sign-off again.
    assert.equal((await executeStage(db, runId, 1, { now: T })).status, 'awaiting_gate');
    approveGate(db, runId, 1, { now: T });
    assert.equal((await executeStage(db, runId, 1, { now: T })).status, 'planned_resolve');
    assert.equal((await executeStage(db, runId, 1, { now: T })).status, 'planned_resolve');
  }));

test('mark_applied finishes only a live stage that was planned, with the answer it got', () =>
  withDb({ pipeline: ['conform', { stage: 'deliver', gate: 'review' }, 'qc'], deliverables: [] }, async ({ db }) => {
    const { runId } = planRun(db, 'ep', { now: T });
    const result = { success: true, imported: 1 };
    assert.throws(() => markStageApplied(db, runId, 0, { result }), /execute_stage/);
    await executeStage(db, runId, 1, { now: T });
    assert.throws(() => markStageApplied(db, runId, 1, { result }), /awaiting_gate/);
    assert.throws(() => markStageApplied(db, runId, 2, { result }), /execute_stage/);
    await executeStage(db, runId, 0, { now: T });
    assert.throws(() => markStageApplied(db, runId, 0, {}), /result/);
    for (const bad of [{ success: false }, { error: 'x' }, { verdict: 'contradicted' }, { verification: { verdict: 'unverified' } }])
      assert.throws(() => markStageApplied(db, runId, 0, { result: bad }), /not done/, JSON.stringify(bad));
    assert.equal(getRun(db, runId).stages[0].status, 'planned_resolve');
    assert.equal(markStageApplied(db, runId, 0, { result, now: T }).status, 'done');
    assert.deepEqual(getRun(db, runId).stages[0].result, result);
    assert.throws(() => markStageApplied(db, runId, 0, { result: { other: 1 } }), /already done/);
  }));

test('a run stops at a stage whose result is wrong or unknown', () =>
  withDb({ pipeline: ['qc', 'conform'] }, async ({ db }) => {
    const { runId } = planRun(db, 'ep', { now: T });
    for (const [result, status] of [[{ verdict: 'contradicted', reason: 'too bright' }, 'contradicted'], [{ verdict: 'unknown' }, 'unknown'], [undefined, 'unknown'], [{ error: 'x' }, 'contradicted']]) {
      const r = await runAll(db, runId, { executor: async () => result, now: T });
      assert.equal(r.stopped, status);
      assert.equal(getRun(db, runId).stages[0].status, status);
      assert.equal(getRun(db, runId).status, status);
    }
    const r = await runAll(db, runId, { executor: async () => ({ verdict: 'verified' }), now: T });
    assert.equal(r.stopped, 'planned_resolve');
  }));

test('each stage tool is judged by what it made', () => {
  const file = path.join(tmp(), 'a.drx');
  fs.writeFileSync(file, 'x');
  const gone = path.join(path.dirname(file), 'gone.drx');
  const clips = [{ id: 'a' }, { id: 'b' }];
  const grades = [{ id: 'a', drxPath: file }, { id: 'b', drxPath: file }];
  const judge = (tool, out, args) => judgeStageResult(tool, out, args).verdict;
  assert.equal(judge('gamut_legal', { clips: { a: { pass: true }, b: { pass: true } }, skipped: [] }, { clips }), 'verified');
  assert.equal(judge('gamut_legal', { clips: { a: { pass: true }, b: { pass: false } }, skipped: [] }, { clips }), 'contradicted');
  assert.equal(judge('gamut_legal', { clips: { a: { pass: true } }, skipped: [{ id: 'b' }] }, { clips }), 'unknown');
  assert.equal(judge('gamut_legal', { clips: {}, skipped: [] }, { clips: [] }), 'unknown');
  assert.equal(judge('exposure_level', { grades }, { clips }), 'verified');
  assert.equal(judge('exposure_level', { grades: grades.slice(1) }, { clips }), 'unknown');
  assert.equal(judge('skin_match', { grades: [{ id: 'a', drxPath: gone }, grades[1]] }, { clips }), 'contradicted');
  assert.equal(judge('grade_transfer', { outPath: file, nodeCount: 2 }), 'verified');
  assert.equal(judge('grade_transfer', { outPath: gone, nodeCount: 2 }), 'contradicted');
  assert.equal(judge('some_new_tool', { ok: true }), 'unknown');
});

test('guard: every tool a stage may run has a judge and real settings', () => {
  const source = fs.readFileSync(new URL('../server/tools/drx.mjs', import.meta.url), 'utf8');
  for (const [stage, plan] of Object.entries(STAGE_PLAN)) {
    if (plan.mode !== 'deterministic') continue;
    for (const id of plan.tools) {
      assert.doesNotMatch(judgeStageResult(id, {}, {}).reason, /no way to judge/, `${stage}: ${id}`);
      const start = source.indexOf(`action === '${getDescriptor(id).action}'`);
      const branch = source.slice(start, source.indexOf("if (action === '", start + 10));
      for (const key of PLANNED_SETTINGS[id]) assert.match(branch, new RegExp(`p\\.${key}\\b`), `${id} does not read ${key}`);
    }
  }
});

test('planned settings reach the tool, and a different one is refused', () => {
  const planned = withPlannedSettings('gamut_legal', { max_illegal_pct: 0.1, conform: {} }, { clips: [] });
  assert.deepEqual(planned, { args: { clips: [], maxIllegalPct: 0.1 }, settings: { maxIllegalPct: 0.1 } });
  assert.deepEqual(withPlannedSettings('exposure_level', { clamp_gain: [0.5, 2] }, { clampGain: [0.5, 2] }).args, { clampGain: [0.5, 2] });
  assert.throws(() => withPlannedSettings('gamut_legal', { maxIllegalPct: 0.1 }, { maxIllegalPct: 5 }), /planned.*0\.1.*5/);
  assert.deepEqual(withPlannedSettings('gamut_legal', null, { low: 1 }), { args: { low: 1 }, settings: {} });
});

test('the pipeline tool runs only the stage\'s own tools, with the planned settings', async () => {
  const dir = tmp();
  const dbPath = path.join(dir, 'p.db');
  const png = path.join(dir, 'f.png');
  // 2% of the frame is out of range: legal at 5%, not at 1%.
  const buf = Buffer.alloc(100 * 100 * 3, 128);
  buf.fill(255, 0, 200 * 3);
  await require('sharp')(buf, { raw: { width: 100, height: 100, channels: 3 } }).png().toFile(png);
  const call = (action, args) => pipelineTool.handler({ action, args: { dbPath, now: T, ...args } });
  await call('compile', { specs: [{ slug: 'ep', kind: 'episode', config: { qc: { maxIllegalPct: 5 }, pipeline: ['qc'], profiles: { strict: { qc: { maxIllegalPct: 1 } } } } }] });
  const clips = [{ id: 'f', png }];
  const run = async (profile) => {
    const { runId } = await call('plan', { episodeSlug: 'ep', profile });
    return { runId, answer: await call('execute_stage', { runId, stageIndex: 0, toolArgs: { args: { clips } } }) };
  };
  assert.equal((await run()).answer.status, 'done');
  const strict = await run('strict');
  assert.equal(strict.answer.status, 'contradicted');
  assert.deepEqual(strict.answer.result.settings, { maxIllegalPct: 1 });

  const { runId } = await call('plan', { episodeSlug: 'ep' });
  await assert.rejects(call('execute_stage', { runId, stageIndex: 0, toolArgs: { tool: 'scope_read', args: { png } } }), /scope_read.*gamut_legal/);
  assert.equal((await call('get_run', { runId })).stages[0].status, 'pending');
});

// ── specs ─────────────────────────────────────────────────────────────

test('two deliverables with one id are refused', () =>
  withDb({}, ({ compile }) => {
    const d = (id, codec) => ({ id, video: { codec } });
    assert.throws(() => compile({ deliverables: [d('master', 'ProRes'), d('master', 'H.264')] }), /master/);
    compile({ deliverables: [d('master', 'ProRes'), d('web', 'H.264'), { video: { codec: 'x' } }, { video: { codec: 'y' } }] });
  }));

test('a compile that fails part way writes nothing', () =>
  withDb({}, ({ db }) => {
    db.exec("CREATE TRIGGER stop BEFORE INSERT ON entities WHEN NEW.slug = 'two' BEGIN SELECT RAISE(ABORT, 'disk full'); END");
    assert.throws(() => compileSpecs(db, [{ slug: 'one', kind: 'type' }, { slug: 'two', kind: 'type' }], { now: T }), /disk full/);
    assert.equal(getEntity(db, 'one'), null);
  }));

test('colour groups written as a plain list are created', () => {
  const names = (config) => toApplyContract({ stage: 'color_groups', config }).actions.filter((a) => a.executable).map((a) => a.args.name);
  assert.deepEqual(names(['Host', { name: 'B-roll' }]), ['Host', 'B-roll']);
  assert.deepEqual(names({ taxonomy: ['Host'] }), ['Host']);
  assert.deepEqual(toApplyContract({ stage: 'color_groups', config: [7] }).actions[0].context.groups, [7]);
});

// ── looks ─────────────────────────────────────────────────────────────

const generate = async (gradeParams) => (await drxTool.handler({ action: 'generate', args: { gradeParams } })).content;

test('two looks that differ only outside the sliders have different identities', async () => {
  const dir = tmp();
  const hash = async (content, n) => (await authorLook({ content }, { name: 'L', version: 1, outPath: path.join(dir, `${n}.drx`) })).manifest.sourceHash;
  const plain = await generate({ gain: [1.1, 1, 1, 1] });
  const drx = path.join(dir, 'plain.drx');
  fs.writeFileSync(drx, plain);
  const { content: withLut } = await drxTool.handler({ action: 'lut_apply', args: { content: plain, lutPath: 'Film/print_a.cube' } });
  const { content: withOther } = await drxTool.handler({ action: 'lut_apply', args: { content: plain, lutPath: 'Film/print_b.cube' } });
  const ids = [await hash(plain, 1), await hash(withLut, 2), await hash(withOther, 3)];
  assert.equal(new Set(ids).size, 3, ids.join());
  assert.equal(await hash(plain, 4), ids[0]);
});

test('carrying a look names the group graph, in the keys the apply reads', () => {
  const look = { name: 'L', version: 1, sourceHash: 'h', drxPath: '/looks/l.drx' };
  const plan = carryLook(look, ['Host', { group: 'Guest', episode: 'E052' }]);
  assert.deepEqual(plan.plan[0].args, { path: '/looks/l.drx', source: 'color_group_post', group_name: 'Host' });
  assert.equal(plan.plan[1].context.episode, 'E052');
  assert.match(plan.plan[1].context.provenance, /L v1/);
  assert.equal(carryLook({ ...look, which: 'pre' }, ['Host']).plan[0].args.source, 'color_group_pre');
  for (const step of plan.plan) for (const key of Object.keys(step.args)) assert.ok(CARRY_ARG_KEYS.includes(key), key);
  assert.throws(() => carryLook(look, [{ episode: 'E1' }]), /group/);
});
