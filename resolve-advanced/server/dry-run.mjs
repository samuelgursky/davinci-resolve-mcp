/**
 * One spelling of the dry-run flag at the dispatch boundary.
 *
 * Handlers read `dryRun`; callers coming from the Python server send `dry_run`. Both are
 * folded into a boolean `dryRun` before any handler sees the call, so a preview request can
 * never be dropped by a schema that only knows the other spelling. Values that disagree, or
 * that are not clearly true or false, are refused: there is no safe guess between a preview
 * and a real write.
 */

const SPELLINGS = ['dryRun', 'dry_run'];
const TRUE = new Set(['1', 'true', 'yes', 'on']);
const FALSE = new Set(['0', 'false', 'no', 'off']);

function asBoolean(key, value) {
  if (typeof value === 'boolean') return value;
  if (value === 0 || value === 1) return value === 1;
  if (typeof value === 'string') {
    const lowered = value.trim().toLowerCase();
    if (TRUE.has(lowered)) return true;
    if (FALSE.has(lowered)) return false;
  }
  throw new Error(`${key}=${JSON.stringify(value)} is not true or false; nothing was run.`);
}

/** `args` with at most one boolean `dryRun` key; throws on a conflict or an unclear value. */
export function normaliseDryRun(args) {
  if (!args || typeof args !== 'object' || !SPELLINGS.some((k) => Object.hasOwn(args, k))) return args;
  const values = [];
  for (const key of SPELLINGS) {
    const raw = args[key];
    if (raw !== undefined && raw !== null) values.push(asBoolean(key, raw));
  }
  if (new Set(values).size > 1) {
    throw new Error('dryRun and dry_run disagree; send one of them. Nothing was run.');
  }
  const { dryRun: _a, dry_run: _b, ...rest } = args;
  return values.length ? { ...rest, dryRun: values[0] } : rest;
}
