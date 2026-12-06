// Where MCP tool calls may write (GHSA-8vh3-54gx-85jp).
//
// Every whole-path output argument a caller supplies (outputPath, outPath,
// output, and the outDir/emitDir of batch emitters) is resolved here before
// anything is written. A prompt-injected agent must not be able to replace a
// shell profile or a project file just by naming it.
//
// Rules:
//   - The destination must resolve inside an output root. The roots are the
//     directories listed in RESOLVE_ADVANCED_OUTPUT_DIR (separated by the
//     platform path delimiter), or the system temp directory when it is unset.
//     Both sides are compared after realpath, so a symlinked parent cannot lead
//     out of the root.
//   - An existing symlink at the destination is refused.
//   - An existing file is refused unless the caller passes overwrite: true.
//   - On POSIX, an existing destination or directory between the root and the
//     destination must belong to the current user: a directory another local
//     user planted in a shared /tmp can be re-pointed after the check.
//
// This is the MCP trust boundary. The library functions in server/ still take
// any path, because code that imports them can already write files.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const OUTPUT_ROOT_ENV = 'RESOLVE_ADVANCED_OUTPUT_DIR';

const realpathOrNull = (p) => {
  try {
    return fs.realpathSync.native(p);
  } catch {
    return null;
  }
};

/** The output roots in force, realpath-resolved. Roots that do not exist are skipped. */
export function outputRoots(env = process.env) {
  const raw = (env[OUTPUT_ROOT_ENV] || '').split(path.delimiter).map((s) => s.trim()).filter(Boolean);
  const listed = raw.length ? raw : [os.tmpdir()];
  const roots = [];
  for (const r of listed) {
    if (!path.isAbsolute(r)) continue;
    const real = realpathOrNull(r);
    if (real && !roots.includes(real)) roots.push(real);
  }
  return roots;
}

const isInside = (root, p) => {
  const rel = path.relative(root, p);
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
};

const lstatOrNull = (p) => {
  try {
    return fs.lstatSync(p);
  } catch (e) {
    if (e.code === 'ENOENT') return null;
    throw e;
  }
};

const myUid = typeof process.getuid === 'function' ? process.getuid() : null;

function refuse(field, value, why) {
  const roots = outputRoots();
  const where = roots.length ? roots.join(path.delimiter) : '(none: no configured root exists)';
  throw new Error(
    `${field} ${JSON.stringify(String(value))} refused: ${why}. Tool output is confined to ${where}; ` +
      `set ${OUTPUT_ROOT_ENV} to allow other directories.`,
  );
}

/**
 * Resolve a caller-supplied output location, or throw.
 *
 * @param {string} value          the caller's path
 * @param {object} o
 * @param {string} o.field        argument name, for the error message
 * @param {'file'|'dir'} [o.kind] 'file' (default) or 'dir' for batch emitters
 * @param {boolean} [o.overwrite] allow replacing an existing file (files only)
 * @returns {string} the caller's path, made absolute and normalised. The checks run on
 *   its realpath; the caller's spelling is returned so results echo what was asked for
 *   (on macOS the temp dir is /var/..., whose realpath is /private/var/...).
 */
export function resolveOutputPath(value, { field = 'outputPath', kind = 'file', overwrite = false } = {}) {
  if (typeof value !== 'string' || !value.trim()) refuse(field, value, 'it must be a non-empty path');
  if (value.includes('\0')) refuse(field, value, 'it contains a NUL byte');
  if (!path.isAbsolute(value)) refuse(field, value, 'it must be an absolute path');
  const roots = outputRoots();
  if (!roots.length) refuse(field, value, 'no output root exists');

  // Walk up to the deepest component that exists, realpath it, and re-attach
  // the part that does not exist yet.
  const wanted = path.resolve(value);
  let existing = wanted;
  const tail = [];
  while (!lstatOrNull(existing)) {
    const parent = path.dirname(existing);
    if (parent === existing) break;
    tail.unshift(path.basename(existing));
    existing = parent;
  }
  const target = lstatOrNull(wanted);
  if (target && target.isSymbolicLink()) refuse(field, value, 'it is a symbolic link');
  const realBase = realpathOrNull(existing);
  if (!realBase) refuse(field, value, 'its parent directory cannot be resolved');
  const resolved = path.join(realBase, ...tail);

  const root = roots.find((r) => isInside(r, resolved));
  if (!root) refuse(field, value, 'it is outside the output root');
  if (kind === 'file' && resolved === root) refuse(field, value, 'it names the output root itself, not a file');

  if (target) {
    if (kind === 'dir' && !target.isDirectory()) refuse(field, value, 'it exists and is not a directory');
    if (kind === 'file') {
      if (target.isDirectory()) refuse(field, value, 'it is a directory');
      if (!overwrite) refuse(field, value, 'the file already exists (pass overwrite: true to replace it)');
    }
  }

  // Ownership: every existing component strictly below the root.
  if (myUid !== null) {
    for (let p = realBase; isInside(root, p) && p !== root; p = path.dirname(p)) {
      const st = fs.statSync(p);
      if (st.uid !== myUid) refuse(field, value, `${p} belongs to another user`);
    }
  }
  return wanted;
}

/** resolveOutputPath for an optional argument: undefined/null passes through. */
export function resolveOptionalOutputPath(value, opts) {
  return value === undefined || value === null ? value : resolveOutputPath(value, opts);
}

const C = fs.constants;
const NOFOLLOW = C.O_NOFOLLOW || 0;

/**
 * Write data to a path already returned by resolveOutputPath. Without
 * overwrite the file must not exist (O_EXCL, which also refuses a symlink);
 * with overwrite an existing symlink is still refused (O_NOFOLLOW).
 */
export async function writeOutputFile(resolved, data, { overwrite = false } = {}) {
  const flags = C.O_WRONLY | C.O_CREAT | (overwrite ? C.O_TRUNC | NOFOLLOW : C.O_EXCL);
  const fh = await fs.promises.open(resolved, flags, 0o644);
  try {
    await fh.writeFile(data);
  } finally {
    await fh.close();
  }
}

/** Synchronous writeOutputFile. */
export function writeOutputFileSync(resolved, data, { overwrite = false } = {}) {
  const flags = C.O_WRONLY | C.O_CREAT | (overwrite ? C.O_TRUNC | NOFOLLOW : C.O_EXCL);
  const fd = fs.openSync(resolved, flags, 0o644);
  try {
    fs.writeFileSync(fd, data);
  } finally {
    fs.closeSync(fd);
  }
}

/** The caller's overwrite flag, read strictly: only boolean true counts. */
export const wantsOverwrite = (args) => Boolean(args && args.overwrite === true);

/**
 * Confine and write one tool output in a single step. `args` are the raw tool
 * arguments (for the overwrite flag). Returns the path written.
 */
export async function writeToolOutput(value, data, { field = 'outputPath', args } = {}) {
  const overwrite = wantsOverwrite(args);
  const out = resolveOutputPath(value, { field, overwrite });
  await writeOutputFile(out, data, { overwrite });
  return out;
}
