/**
 * Pipeline runner (B1) — the orchestration spine. Reads an episode's RESOLVED `pipeline:`
 * from the canonical DB and runs the stages in order: gates pause for sign-off, every
 * action writes provenance, deterministic stages execute now, Resolve-apply stages emit
 * an action plan for the live agent (Node can't drive Resolve). Idempotent + re-runnable.
 *
 *
 * The executor is INJECTED — the runner owns ordering/gates/provenance/status; the caller
 * owns "actually run this tool with these frames" (and live apply). That boundary keeps
 * the spine testable offline and honest about what Node can and can't do.
 */
import { allOrNothing, getEntity, createRun, forgetStageConfig, setRunStatus, upsertRunStage, getRun, recordProvenance, hashConfig } from './project-db.mjs';
import { STAGE_PLAN } from './tool-catalog.mjs';
import { deepMerge, resolveDeliverableInherits, validateResolved } from './spec-compile.mjs';
import { toApplyContract } from './runner-apply-contract.mjs';
import { statusOf } from './stage-result.mjs';

// Where each stage reads its config block out of the resolved episode config — keyed to
// the real authoring schema (the `grade:` block holds color/groups/leveling).
const STAGE_CONFIG_PATH = {
  ingest: 'ingest',
  conform: 'conform',
  offline_ref: 'offline_ref',
  color_groups: 'grade.groups',
  leveling: 'grade.leveling',
  grade: 'grade',
  audio_sync: 'audio',
  qc: 'qc',
  deliver: 'deliverables',
};
const getByPath = (o, p) =>
  String(p)
    .split('.')
    .reduce((x, k) => (x == null ? undefined : x[k]), o);

function normalizeStage(st) {
  return typeof st === 'string' ? { stage: st, gate: null } : { stage: st.stage, gate: st.gate ?? null, ...st };
}

const stageConfig = (resolved, stage) => getByPath(resolved, STAGE_CONFIG_PATH[stage] ?? stage) ?? null;

/** The episode's settings under a profile, as the compile step would have resolved them. */
function underProfile(resolved, profile) {
  const override = resolved.profiles?.[profile];
  return override ? resolveDeliverableInherits(deepMerge(resolved, override)) : resolved;
}

/**
 * Plan a run: create the run + one pending row per pipeline stage with its resolved
 * config + execution mode. No mutation of Resolve. Returns the ordered plan.
 *
 * The config is kept on the stage row, so the run carries out what was planned, under the
 * profile it was planned with, whatever the spec says later. Plan again to take up a changed spec.
 */
export function planRun(db, episodeSlug, { profile = null, now = null } = {}) {
  const ep = getEntity(db, episodeSlug);
  if (!ep) throw new Error(`planRun: unknown episode '${episodeSlug}'`);
  if (ep.kind !== 'episode') throw new Error(`planRun: '${episodeSlug}' is a ${ep.kind}, not an episode`);
  const profiles = Object.keys(ep.resolved?.profiles || {});
  if (profile && !profiles.includes(profile)) {
    throw new Error(`planRun: episode '${episodeSlug}' has no profile '${profile}' (it has: ${profiles.join(', ') || 'none'})`);
  }
  const resolved = underProfile(ep.resolved || {}, profile);
  if (profile) validateResolved(ep.kind, episodeSlug, resolved);
  const pipeline = resolved.pipeline;
  if (!Array.isArray(pipeline) || !pipeline.length) throw new Error(`planRun: episode '${episodeSlug}' has no pipeline:`);

  const specHash = hashConfig({ pipeline, profile });
  return allOrNothing(db, () => {
    const runId = createRun(db, { episodeSlug, profile, specHash, now });
    const stages = pipeline.map(normalizeStage).map((st, i) => {
      const plan = STAGE_PLAN[st.stage] || { mode: 'resolve' };
      const config = stageConfig(resolved, st.stage);
      const gate = st.gate || (plan.mode === 'deterministic' ? null : null); // gate only if authored
      upsertRunStage(db, {
        runId,
        stageIndex: i,
        stage: st.stage,
        gate,
        status: 'pending',
        tool: (plan.tools && plan.tools.join(',')) || plan.tool || null,
        config,
        now,
      });
      return { stageIndex: i, stage: st.stage, mode: plan.mode, gate, tools: plan.tools || (plan.tool ? [plan.tool] : []), note: plan.note, config };
    });
    recordProvenance(db, { runId, episodeSlug, stage: 'plan', tool: 'runner', config: { pipeline }, actor: 'system', result: 'planned', now });
    setRunStatus(db, runId, 'planned', now);
    return { runId, episodeSlug, profile, stages };
  });
}

// A stage gets to these only with its gate approved, or without one.
const PAST_GATE = new Set(['gate_approved', 'planned_resolve', 'contradicted', 'unknown']);

const stageRow = (run, idx) => run.stages.find((s) => s.stage_index === idx);

/** Mark a gated stage approved so executeStage can proceed. */
export function approveGate(db, runId, stageIndex, { actor = 'human', now = null } = {}) {
  const run = getRun(db, runId);
  if (!run) throw new Error(`approveGate: no run ${runId}`);
  const st = stageRow(run, stageIndex);
  if (!st) throw new Error(`approveGate: no stage ${stageIndex}`);
  if (!st.gate) throw new Error(`approveGate: stage ${stageIndex} (${st.stage}) has no gate to approve`);
  if (st.status === 'done') throw new Error(`approveGate: stage ${stageIndex} (${st.stage}) is already done`);
  if (PAST_GATE.has(st.status)) return { stageIndex, status: st.status };
  upsertRunStage(db, { runId, stageIndex, stage: st.stage, gate: st.gate, status: 'gate_approved', tool: st.tool, result: st.result, now });
  recordProvenance(db, { runId, episodeSlug: run.episode_slug, stage: st.stage, tool: 'gate', actor, result: 'approved', target: `stage:${stageIndex}`, now });
  return { stageIndex, status: 'gate_approved' };
}

/**
 * Execute one stage.
 * - gate present & not yet approved → status 'awaiting_gate' (pauses for sign-off).
 * - deterministic → calls executor(stageInfo) → records result + provenance. Status 'done', or
 *   'contradicted' / 'unknown' when the result says so; such a stage can be executed again.
 * - resolve → emits the action plan (resolved config), status 'planned_resolve' (live apply
 * is the agent's job), provenance.
 * @param {(stage:object)=>Promise<any>} executor — runs a deterministic stage's tool.
 */
export async function executeStage(db, runId, stageIndex, { executor, actor = 'system', now = null } = {}) {
  const run = getRun(db, runId);
  if (!run) throw new Error(`executeStage: no run ${runId}`);
  const st = stageRow(run, stageIndex);
  if (!st) throw new Error(`executeStage: no stage ${stageIndex}`);
  if (st.status === 'done') return { stageIndex, status: 'done', result: st.result, cached: true };

  const plan = STAGE_PLAN[st.stage] || { mode: 'resolve' };
  // A run saved before stages kept their config, and a stage that was reset, has none stored:
  // take the spec's, under the run's profile.
  const config = st.config_json
    ? JSON.parse(st.config_json)
    : stageConfig(underProfile(getEntity(db, run.episode_slug)?.resolved || {}, run.profile), st.stage);

  // Gate handling.
  if (st.gate && !PAST_GATE.has(st.status)) {
    upsertRunStage(db, { runId, stageIndex, stage: st.stage, gate: st.gate, status: 'awaiting_gate', tool: st.tool, config, now });
    recordProvenance(db, {
      runId,
      episodeSlug: run.episode_slug,
      stage: st.stage,
      tool: 'runner',
      actor,
      result: 'awaiting_gate',
      target: `stage:${stageIndex}`,
      now,
    });
    return { stageIndex, status: 'awaiting_gate', gate: st.gate };
  }

  if (plan.mode === 'deterministic') {
    if (typeof executor !== 'function') throw new Error(`stage '${st.stage}' is deterministic but no executor was provided`);
    const result = await executor({
      stage: st.stage,
      stageIndex,
      tools: plan.tools || (plan.tool ? [plan.tool] : []),
      config,
      episodeSlug: run.episode_slug,
    });
    const status = statusOf(result);
    upsertRunStage(db, { runId, stageIndex, stage: st.stage, gate: st.gate, status, tool: st.tool, config, result, now });
    recordProvenance(db, {
      runId,
      episodeSlug: run.episode_slug,
      stage: st.stage,
      tool: st.tool || 'tool',
      config,
      actor,
      result: status,
      target: `stage:${stageIndex}`,
      now,
    });
    return { stageIndex, status, result };
  }

  // resolve-apply stage: emit the plan + its apply CONTRACT, mark awaiting live apply. Each action
  // in the contract says which server owns it and whether it can be called as written; most need
  // something only the open project can supply (see runner-apply-contract.mjs).
  const actionPlan = { mode: 'resolve', stage: st.stage, note: plan.note, config, apply: toApplyContract({ stage: st.stage, config }) };
  upsertRunStage(db, {
    runId,
    stageIndex,
    stage: st.stage,
    gate: st.gate,
    status: 'planned_resolve',
    tool: st.tool,
    config,
    result: actionPlan,
    now,
  });
  recordProvenance(db, {
    runId,
    episodeSlug: run.episode_slug,
    stage: st.stage,
    tool: 'runner',
    config,
    actor,
    result: 'planned_resolve',
    target: `stage:${stageIndex}`,
    now,
  });
  return { stageIndex, status: 'planned_resolve', plan: actionPlan };
}

/**
 * Drive the run from the first not-done stage, executing deterministic stages until it
 * hits a gate (awaiting sign-off), a Resolve-apply stage (awaiting live apply) or a stage whose
 * result is wrong or could not be told. Returns
 * progress + where it stopped and why. Re-runnable: call again after a gate approval / live
 * apply marks the blocking stage done.
 */
export async function runAll(db, runId, { executor, now = null } = {}) {
  let run = getRun(db, runId);
  if (!run) throw new Error(`runAll: no run ${runId}`);
  setRunStatus(db, runId, 'running', now);
  const progressed = [];
  for (const st of run.stages) {
    const idx = st.stage_index;
    const cur = getRun(db, runId).stages.find((s) => s.stage_index === idx);
    if (cur.status === 'done') {
      progressed.push({ stageIndex: idx, status: 'done' });
      continue;
    }
    const r = await executeStage(db, runId, idx, { executor, now });
    progressed.push(r);
    if (r.status === 'awaiting_gate') {
      setRunStatus(db, runId, 'awaiting_gate', now);
      return { runId, stopped: 'awaiting_gate', at: idx, progressed };
    }
    if (r.status === 'planned_resolve') {
      setRunStatus(db, runId, 'awaiting_apply', now);
      return { runId, stopped: 'planned_resolve', at: idx, progressed };
    }
    if (r.status !== 'done') {
      setRunStatus(db, runId, r.status, now);
      return { runId, stopped: r.status, at: idx, progressed };
    }
  }
  setRunStatus(db, runId, 'done', now);
  return { runId, stopped: 'complete', progressed };
}

/**
 * Stage resume / partial re-run (Cluster P, PROMOTED to core). Reset a stage (and optionally all
 * downstream stages) back to 'pending' so a subsequent runAll re-executes from there — after a
 * spec edit, a failed apply, or a rejected gate. The stage takes the spec's current settings. Idempotent; records provenance.
 * @param {boolean} [resetDownstream=true] also reset every later stage (a spec change invalidates them)
 */
export function rerunStage(db, runId, stageIndex, { resetDownstream = true, actor = 'human', now = null } = {}) {
  const run = getRun(db, runId);
  if (!run) throw new Error(`rerunStage: no run ${runId}`);
  const target = run.stages.find((s) => s.stage_index === stageIndex);
  if (!target) throw new Error(`rerunStage: no stage ${stageIndex}`);
  const reset = run.stages.filter((s) => s.stage_index === stageIndex || (resetDownstream && s.stage_index > stageIndex));
  for (const st of reset) {
    upsertRunStage(db, { runId, stageIndex: st.stage_index, stage: st.stage, gate: st.gate, status: 'pending', tool: st.tool, result: null, now });
    forgetStageConfig(db, runId, st.stage_index);
  }
  recordProvenance(db, { runId, episodeSlug: run.episode_slug, stage: target.stage, tool: 'runner', actor, result: 'rerun_reset', target: `stage:${stageIndex}${resetDownstream ? '+downstream' : ''}`, now });
  setRunStatus(db, runId, 'planned', now);
  return { runId, reset: reset.map((s) => s.stage_index), from: stageIndex, resetDownstream };
}

/** Resume a paused run from its first not-done stage (thin alias over runAll — the run is re-runnable). */
export async function resumeRun(db, runId, { executor, now = null } = {}) {
  return runAll(db, runId, { executor, now });
}

/**
 * Mark a Resolve-apply stage applied, after the live agent did it, with what the live calls
 * answered. Only a stage whose plan was handed out can have been applied, and an answer that
 * reports a failure does not finish it.
 */
export function markStageApplied(db, runId, stageIndex, { result = null, actor = 'system', now = null } = {}) {
  const run = getRun(db, runId);
  if (!run) throw new Error(`markStageApplied: no run ${runId}`);
  const st = run.stages.find((s) => s.stage_index === stageIndex);
  if (!st) throw new Error(`markStageApplied: no stage ${stageIndex}`);
  const where = `markStageApplied: stage ${stageIndex} (${st.stage})`;
  if (st.status === 'done') throw new Error(`${where} is already done`);
  if ((STAGE_PLAN[st.stage] || {}).mode === 'deterministic') throw new Error(`${where} is run here, not in Resolve: use execute_stage`);
  if (st.status !== 'planned_resolve') throw new Error(`${where} is '${st.status}'; execute_stage has to hand out its plan first`);
  if (result == null) throw new Error(`${where} needs result: what the live calls answered`);
  if (statusOf(result) !== 'done') throw new Error(`${where} is not done: the result given reports ${statusOf(result)}`);
  upsertRunStage(db, { runId, stageIndex, stage: st.stage, gate: st.gate, status: 'done', tool: st.tool, result, now });
  recordProvenance(db, { runId, episodeSlug: run.episode_slug, stage: st.stage, tool: 'live', actor, result: 'applied', target: `stage:${stageIndex}`, now });
  return { stageIndex, status: 'done' };
}
