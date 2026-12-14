/**
 * The one-word answer of a check, in the words of the render check (src/utils/render_check.py):
 *
 *   contradicted  something looked at is wrong
 *   unknown       nothing was looked at, or something asked for could not be
 *   verified      everything asked for was looked at and is right
 *
 * Each check carries `pass`: true, false, or null when it could not be made.
 */
export function verdictOf(checks) {
  if (checks.some((c) => c.pass === false)) return 'contradicted';
  return checks.length && checks.every((c) => c.pass === true) ? 'verified' : 'unknown';
}

/** `pass` is true only for `verified`, so a caller that reads nothing else never takes an unknown for a pass. */
export function conclude(checks) {
  const verdict = verdictOf(checks);
  const named = (pass) => [...new Set(checks.filter((c) => c.pass === pass).map((c) => c.field))];
  const unknown = named(null);
  return { pass: verdict === 'verified', verdict, failed: named(false), ...(unknown.length ? { unknown } : {}) };
}
