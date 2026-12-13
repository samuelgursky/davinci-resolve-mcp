/**
 * caller-regex — run a regular expression a caller supplied, with a deadline.
 *
 * Some patterns take years on a short name (`^(a+)+$`), and nothing else on this thread runs
 * until the match ends. Judging a pattern by its syntax refuses useful ones and still misses
 * bad ones, so the match itself runs under node:vm's timeout, which V8 honours inside a regular
 * expression. Only our own fixed call runs in there; the pattern is data.
 */
import vm from 'node:vm';

export const REGEX_LIMITS = {
  // Longest real naming rule seen is under 200 characters.
  patternChars: 2000,
  // For all the names one rule is applied to. Thousands of ordinary names take milliseconds.
  totalMs: 1000,
};

const context = vm.createContext({ task: null });
const runTask = new vm.Script('task()');

/**
 * @param {string} pattern
 * @param {string} [flags]
 * @param {string} [what] the argument name to use in errors
 * @returns {{test:(text)=>boolean, replace:(text, replacement)=>string}}
 * @throws {SyntaxError} when the pattern is not a regular expression, as `new RegExp` does
 */
export function callerRegex(pattern, flags = '', what = 'pattern') {
  const source = String(pattern);
  if (source.length > REGEX_LIMITS.patternChars) {
    throw new Error(`${what} is ${source.length} characters long; the limit is ${REGEX_LIMITS.patternChars}`);
  }
  const re = new RegExp(source, flags);
  let left = REGEX_LIMITS.totalMs;
  const run = (task) => {
    try {
      if (left <= 0) throw Object.assign(new Error(), { code: 'ERR_SCRIPT_EXECUTION_TIMEOUT' });
      // Only the match is charged: starting the timeout costs more than matching one name does.
      context.task = () => {
        const started = performance.now();
        const answer = task();
        left -= performance.now() - started;
        return answer;
      };
      return runTask.runInContext(context, { timeout: Math.max(1, Math.ceil(left)) });
    } catch (err) {
      if (err.code !== 'ERR_SCRIPT_EXECUTION_TIMEOUT') throw err;
      left = 0;
      throw new Error(
        `${what} ${JSON.stringify(source.slice(0, 80))} took longer than ${REGEX_LIMITS.totalMs} ms to match. ` +
          'Avoid repeats inside repeats such as (a+)+, and several .* in one pattern.',
      );
    } finally {
      context.task = null;
    }
  };
  const replaced = new Map(); // the same few source names come back for every cut
  return {
    test(text) {
      return run(() => { re.lastIndex = 0; return re.test(String(text)); });
    },
    replace(text, replacement) {
      const key = `${replacement}\u0000${text}`;
      if (!replaced.has(key)) replaced.set(key, run(() => { re.lastIndex = 0; return String(text).replace(re, replacement); }));
      return replaced.get(key);
    },
  };
}
