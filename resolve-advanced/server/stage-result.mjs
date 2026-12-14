/**
 * What a pipeline stage was planned to do, and whether what came back does it.
 *
 * A stage tool returns a report, not an answer: gamut_legal returns normally when every frame
 * fails, and a matcher returns normally when it could read none of its frames. So each tool a
 * stage may run has a judge here, and a tool without one gives `unknown`, never a finished stage.
 */
import fs from 'node:fs';
import { verdictOf } from './verdict.mjs';

/**
 * The settings a stage's spec may fix for each tool, in the names the tool reads. Only these are
 * taken from the spec; `mode` is left out where the leveling block's own `mode` means another thing.
 */
export const PLANNED_SETTINGS = {
  exposure_level: ['mode', 'clampGain'],
  skin_match: ['heroId', 'clampGain', 'minSkinFrac', 'metric'],
  shot_match: ['heroId', 'clampGain'],
  white_balance_match: ['heroId', 'clampGain', 'rect'],
  contrast_normalize: ['heroId', 'clampGain', 'clampOffset'],
  gamut_legal: ['low', 'high', 'maxIllegalPct'],
  grade_transfer: ['which'],
};

const snake = (key) => key.replace(/[A-Z]/g, (c) => `_${c.toLowerCase()}`);

/**
 * `args` with the planned settings filled in. A caller who passes another value is refused: the
 * run would record one tolerance and have used another.
 */
export function withPlannedSettings(tool, config, args) {
  const settings = {};
  const planned = config && typeof config === 'object' ? config : {};
  for (const key of PLANNED_SETTINGS[tool] || []) {
    const want = planned[key] ?? planned[snake(key)];
    if (want == null) continue;
    if (args[key] !== undefined && JSON.stringify(args[key]) !== JSON.stringify(want)) {
      throw new Error(
        `${tool}: this run was planned with ${key} ${JSON.stringify(want)} and toolArgs.args says ${JSON.stringify(args[key])}. ` +
          'Leave it out to use the planned value, or change the spec and plan again.',
      );
    }
    settings[key] = want;
  }
  return { args: { ...args, ...settings }, settings };
}

const written = (p) => {
  try {
    const st = fs.statSync(p);
    return st.isFile() && st.size > 0;
  } catch {
    return false;
  }
};

/** One check per clip asked for, so a clip the tool skipped shows up as one that was not looked at. */
function perClip(args, pass, reasons) {
  const ids = (args.clips || []).map((c) => String(c.id));
  const checks = ids.map((id) => ({ id, pass: pass(id) }));
  const verdict = verdictOf(checks);
  const named = (value) => checks.filter((c) => c.pass === value).map((c) => c.id).join(', ');
  const reason = !ids.length ? 'no clips were given' : verdict === 'contradicted' ? `${reasons.wrong}: ${named(false)}` : verdict === 'unknown' ? `${reasons.untold}: ${named(null)}` : reasons.right;
  return { verdict, reason };
}

const gradePerClip = (out, args) => {
  const paths = new Map((out.grades || []).map((g) => [String(g.id), g.drxPath]));
  return perClip(args, (id) => (paths.has(id) ? written(paths.get(id)) : null), {
    wrong: 'the grade file is missing or empty for',
    untold: 'no grade was made for',
    right: 'a grade file was written for every clip',
  });
};

const JUDGES = {
  gamut_legal: (out, args) =>
    perClip(args, (id) => out.clips?.[id]?.pass ?? null, {
      wrong: 'outside the legal range',
      untold: 'could not be measured',
      right: 'every frame is inside the legal range',
    }),
  exposure_level: gradePerClip,
  skin_match: gradePerClip,
  shot_match: gradePerClip,
  white_balance_match: gradePerClip,
  contrast_normalize: gradePerClip,
  grade_transfer: (out) => {
    if (!out.outPath) return { verdict: 'unknown', reason: 'no outPath was given, so no grade file was written' };
    const good = written(out.outPath) && out.nodeCount > 0;
    return { verdict: good ? 'verified' : 'contradicted', reason: good ? 'the grade file was written' : 'the grade file is missing or empty' };
  },
};

export function judgeStageResult(tool, out, args = {}) {
  const judge = JUDGES[tool];
  return judge ? judge(out || {}, args) : { verdict: 'unknown', reason: `there is no way to judge what '${tool}' returned` };
}

/**
 * The status a result gives its stage: 'contradicted' or 'unknown' when it says so itself, under
 * `verdict` or the `verification` of a render check, else 'done'. No result at all is 'unknown'.
 */
export function statusOf(result) {
  if (result == null) return 'unknown';
  if (result.error || result.success === false) return 'contradicted';
  const verdict = result.verdict ?? result.verification?.verdict;
  if (verdict === 'contradicted') return 'contradicted';
  return verdict == null || verdict === 'verified' ? 'done' : 'unknown';
}
