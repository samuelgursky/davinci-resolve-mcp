// Where MCP tool calls may write (GHSA-8vh3-54gx-85jp).
//
// Every whole-path output argument a caller supplies (outputPath, outPath,
// output, and the outDir/emitDir of batch emitters) is resolved here before
// anything is written. A prompt-injected agent must not be able to replace a
// shell profile or a project file just by naming it.
//
// Rules:
//   - The destination must resolve inside an output root. The operator lists
//     the roots in DAVINCI_RESOLVE_MCP_OUTPUT_DIR, which the Python server reads
//     too (separated by the platform path delimiter). RESOLVE_ADVANCED_OUTPUT_DIR
//     does the same for this server only, and wins when it is set. The list
//     REPLACES the standard folders; the word `default` in it stands for them, so
//     `default:/Volumes/Renders` adds one folder. The standard folders are the
//     user's Documents, Movies, Videos, Desktop and Downloads, the system temp
//     directory, /tmp on POSIX, and `outputs` in the analysis folder. Both sides
//     are compared as real folders, so a symlinked parent cannot lead out.
//   - Inside a root, hidden (dot) names, PowerShell profile folders and the
//     per-user application folders are refused unless the operator listed that
//     very folder. Files the analysis folder already holds are not outputs.
//   - An existing symlink at the destination is refused.
//   - An existing file is refused unless the caller passes overwrite: true, and
//     never replaced when it has more than one hard link.
//   - A file the same call reads is never its output.
//   - On POSIX, an existing destination or directory between the root and the
//     destination must belong to the current user: a directory another local
//     user planted in a shared /tmp can be re-pointed after the check.
//
// src/utils/output_paths.py holds the Python twin; keep them in step.
//
// This is the MCP trust boundary. The library functions in server/ still take
// any path, because code that imports them can already write files.
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';

const { sameFile, writeFileAtomic, writeFileAtomicSync } = createRequire(import.meta.url)('../vendor/atomic-write.js');

export const OUTPUT_ROOT_ENV = 'RESOLVE_ADVANCED_OUTPUT_DIR';
export const SHARED_OUTPUT_ROOT_ENV = 'DAVINCI_RESOLVE_MCP_OUTPUT_DIR';
/** In either variable, stands for the standard folders. */
export const DEFAULT_ROOTS_WORD = 'default';

const STANDARD_FOLDERS = ['Documents', 'Movies', 'Videos', 'Desktop', 'Downloads'];
const OUTPUTS_DIRNAME = 'outputs';
// Its presence marks a folder as an analysis root, wherever it is.
const ANALYSIS_MARKER = 'analysis_registry.json';
const ANALYSIS_STATE = /^\.(json|jsonl|sqlite|db|md|txt|log|tmp)/i;

const realpathOrNull = (p) => {
  try {
    return fs.realpathSync.native(p);
  } catch {
    return null;
  }
};

const expandHome = (p) => (p === '~' || /^~[\\/]/.test(p) ? path.join(os.homedir(), p.slice(1)) : p);

const analysisRoot = (env) =>
  expandHome((env.DAVINCI_RESOLVE_MCP_ANALYSIS_ROOT || '').trim() || path.join(os.homedir(), 'Documents', 'davinci-resolve-mcp-analysis'));

function defaultRoots(env) {
  const roots = [os.tmpdir(), path.join(analysisRoot(env), OUTPUTS_DIRNAME)];
  if (process.platform !== 'win32') roots.push('/tmp');
  for (const name of STANDARD_FOLDERS) roots.push(path.join(os.homedir(), name));
  // Windows can keep the user's Documents and Desktop in OneDrive.
  if (process.platform === 'win32' && env.OneDrive) {
    roots.push(path.join(env.OneDrive, 'Documents'), path.join(env.OneDrive, 'Desktop'));
  }
  return roots;
}

const configured = (env, name) => (env[name] || '').split(path.delimiter).map((s) => s.trim()).filter(Boolean);

/** The variable this server takes its list from: its own when set, else the shared one. */
const activeVariable = (env = process.env) => (configured(env, OUTPUT_ROOT_ENV).length ? OUTPUT_ROOT_ENV : SHARED_OUTPUT_ROOT_ENV);

/** [{listed, real}]: each root as it is spelled, and as the folder it is. */
function roots(env = process.env) {
  const raw = configured(env, activeVariable(env));
  const listed = (raw.length ? raw : [DEFAULT_ROOTS_WORD])
    .flatMap((entry) => (entry.toLowerCase() === DEFAULT_ROOTS_WORD ? defaultRoots(env) : [expandHome(entry)]));
  const found = [];
  for (const entry of listed) {
    if (!path.isAbsolute(entry)) continue;
    const real = realpathOrNull(entry);
    if (real && !found.some((r) => r.real === real)) found.push({ listed: path.resolve(entry), real });
  }
  return found;
}

/** The output roots in force, realpath-resolved. Roots that do not exist are skipped. */
export function outputRoots(env = process.env) {
  return roots(env).map((r) => r.real);
}

const isInside = (root, p) => {
  const rel = path.relative(root, p);
  return rel === '' || (rel !== '..' && !rel.startsWith(`..${path.sep}`) && !path.isAbsolute(rel));
};

/** `p` or the parent of it that is `folder`, as `p` spells it; else null. */
function ancestor(folder, p) {
  for (let at = p; ; at = path.dirname(at)) {
    if (at === folder || sameFile(at, folder)) return at;
    if (path.dirname(at) === at) return null;
  }
}

const isBelow = (folder, p) => isInside(folder, p) || ancestor(realpathOrNull(folder) || folder, p) !== null;

/** Why a Windows spelling is refused before the file system is asked about it. */
export function windowsTextProblem(value, listed) {
  const text = value.replace(/\//g, '\\');
  if (text.startsWith('\\\\')) {
    // Only looking at \\machine\share contacts that machine.
    const folded = text.toLowerCase();
    const known = listed
      .map((r) => r.replace(/\//g, '\\').replace(/\\+$/, '').toLowerCase())
      .some((r) => r.startsWith('\\\\') && (folded === r || folded.startsWith(`${r}\\`)));
    if (!known) return 'it is a network or device path outside the output root';
  }
  const rest = /^[A-Za-z]:/.test(text) ? text.slice(2) : text;
  if (rest.includes(':')) return 'it contains a colon after the drive letter';
  if (rest.split('\\').some((part) => !['', '.', '..'].includes(part) && /[ .]$/.test(part))) {
    return 'a name in it ends with a dot or a space, which Windows drops';
  }
  return null;
}

/** Why a place inside `root` still takes no tool output, or null. */
function protectedPlace(root, p, kind) {
  const parts = path.relative(root, p).split(path.sep).filter(Boolean);
  const hidden = parts.find((part) => part.startsWith('.'));
  if (hidden) return `${JSON.stringify(hidden)} is a hidden name`;
  if (parts.some((part) => /^(windows)?powershell$/i.test(part))) {
    return 'it is in a PowerShell profile folder, whose scripts run by themselves';
  }
  for (const name of ['Library', 'AppData', 'Applications']) {
    const folder = path.join(realpathOrNull(os.homedir()) || os.homedir(), name);
    if (isBelow(folder, p) && !isBelow(folder, root)) return `it is in ${folder}, which holds application settings`;
  }
  return kind === 'file' ? analysisStateProblem(root, p, parts) : null;
}

function analysisStateProblem(root, p, parts) {
  const analysis = analysisRoot(process.env);
  let folder = root;
  for (let i = 0; i < parts.length - 1; i++) {
    folder = path.join(folder, parts[i]);
    if (!sameFile(folder, analysis) && !lstatOrNull(path.join(folder, ANALYSIS_MARKER))) continue;
    if (parts[i + 1].toLowerCase() === OUTPUTS_DIRNAME) return null;
    if (lstatOrNull(p)) return 'it is a file of the analysis folder, which outputs never replace';
    const ext = path.extname(p);
    return ANALYSIS_STATE.test(ext) ? `a ${ext} file in the analysis folder is analysis state; use its "${OUTPUTS_DIRNAME}" folder` : null;
  }
  return null;
}

/** Is this a folder an operator could sensibly approve? Never home, a parent of it, or settings. */
function maySuggest(folder) {
  const home = realpathOrNull(os.homedir()) || os.homedir();
  if (isBelow(folder, home) || path.dirname(folder) === folder) return false;
  const synced = ['CloudStorage', 'Mobile Documents'].some((name) => isBelow(path.join(home, 'Library', name), folder));
  return synced || protectedPlace(path.parse(folder).root, folder, 'dir') === null;
}

const lstatOrNull = (p) => {
  try {
    return fs.lstatSync(p);
  } catch (e) {
    if (e.code === 'ENOENT') return null;
    throw e;
  }
};

const myUid = typeof process.getuid === 'function' ? process.getuid() : null;

function refuse(field, value, why, approve) {
  const known = outputRoots();
  const where = known.length ? known.join(path.delimiter) : '(none: no configured root exists)';
  let text = `${field} ${JSON.stringify(String(value))} refused: ${why}. Nothing was written. Tool output is confined to ${where}.`;
  if (approve && maySuggest(approve)) {
    text +=
      ` To allow ${JSON.stringify(approve)} (it must exist), the person who runs this server sets ${activeVariable()} in its ` +
      'environment and restarts it; no tool call can. The value replaces the folders listed here: ' +
      `${JSON.stringify(DEFAULT_ROOTS_WORD + path.delimiter + approve)} keeps the standard folders and adds this one, ` +
      `${JSON.stringify(approve)} alone allows nothing else.`;
  }
  throw new Error(text);
}

/** Every absolute path in a tool's arguments except the output itself. */
function* pathsIn(value, skip, depth = 0) {
  if (typeof value === 'string') {
    const p = expandHome(value);
    if (p.length < 4096 && path.isAbsolute(p)) yield p;
  } else if (value && typeof value === 'object' && depth < 8) {
    for (const [key, item] of Object.entries(value)) {
      if (depth > 0 || key !== skip) yield* pathsIn(item, skip, depth + 1);
    }
  }
}

/**
 * Resolve a caller-supplied output location, or throw.
 *
 * @param {string} value          the caller's path
 * @param {object} o
 * @param {string} o.field        argument name, for the error message
 * @param {'file'|'dir'} [o.kind] 'file' (default) or 'dir' for batch emitters
 * @param {boolean} [o.overwrite] allow replacing an existing file (files only)
 * @param {object} [o.args]       the tool's arguments: a file any other one names is refused
 * @returns {string} the path to write: absolute, with every link resolved except those in the
 *   root's own spelling (on macOS the temp dir is /var/..., whose realpath is /private/var/...).
 */
export function resolveOutputPath(value, { field = 'outputPath', kind = 'file', overwrite = false, args } = {}) {
  if (typeof value !== 'string' || !value.trim()) refuse(field, value, 'it must be a non-empty path');
  if (value.includes('\0')) refuse(field, value, 'it contains a NUL byte');
  const expanded = expandHome(value);
  if (!path.isAbsolute(expanded)) refuse(field, value, 'it must be an absolute path');
  const known = roots();
  if (!known.length) refuse(field, value, 'no output root exists');
  if (process.platform === 'win32') {
    const problem = windowsTextProblem(expanded, known.flatMap((r) => [r.listed, r.real]));
    if (problem) refuse(field, value, problem);
  }

  // Walk up to the deepest component that exists, realpath it, and re-attach
  // the part that does not exist yet.
  const wanted = path.resolve(expanded);
  let existing = wanted;
  const tail = [];
  while (!lstatOrNull(existing)) {
    const parent = path.dirname(existing);
    if (parent === existing) break;
    tail.unshift(path.basename(existing));
    existing = parent;
  }
  // An approved folder may itself be a link: Movies kept on another drive, say.
  const approved = kind === 'dir' ? known.find((r) => r.listed === wanted) : undefined;
  const target = lstatOrNull(approved ? approved.real : wanted);
  if (target && target.isSymbolicLink()) refuse(field, value, 'it is a symbolic link');
  const realBase = realpathOrNull(existing);
  if (!realBase) refuse(field, value, 'its parent directory cannot be resolved');
  const resolved = path.join(realBase, ...tail);

  let root = null;
  let below = '';
  for (const r of known) {
    const top = ancestor(r.real, resolved);
    if (top !== null && (!root || r.real.length > root.real.length)) {
      root = r;
      below = path.relative(top, resolved);
    }
  }
  if (!root) refuse(field, value, 'it is outside the output root', kind === 'dir' ? resolved : path.dirname(resolved));
  if (kind === 'file' && below === '') refuse(field, value, 'it names the output root itself, not a file');
  const problem = protectedPlace(root.real, path.join(root.real, below), kind);
  if (problem) refuse(field, value, problem);

  if (target) {
    if (kind === 'dir' && !target.isDirectory()) refuse(field, value, 'it exists and is not a directory');
    if (kind === 'file') {
      if (target.isDirectory()) refuse(field, value, 'it is a directory');
      if (!overwrite) refuse(field, value, 'the file already exists (pass overwrite: true to replace it)');
      if (target.nlink > 1) refuse(field, value, 'it has more than one hard link');
      for (const other of new Set(pathsIn(args, field))) {
        if (sameFile(other, resolved)) refuse(field, value, 'this operation reads that file, so it cannot also write it');
      }
    }
  }

  // Ownership: every existing component strictly below the root.
  if (myUid !== null) {
    for (let p = realBase; isBelow(root.real, p) && !sameFile(p, root.real); p = path.dirname(p)) {
      const st = fs.statSync(p);
      if (st.uid !== myUid) refuse(field, value, `${p} belongs to another user`);
    }
  }
  // Nothing in the returned path can be re-pointed: below the root it has no links.
  return path.join(isInside(root.listed, wanted) ? root.listed : root.real, below);
}

/** resolveOutputPath for an optional argument: undefined/null passes through. */
export function resolveOptionalOutputPath(value, opts) {
  return value === undefined || value === null ? value : resolveOutputPath(value, opts);
}

/** An error with the code a plain exclusive open gives. */
function refuseLink(resolved) {
  if (lstatOrNull(resolved)?.isSymbolicLink()) {
    throw Object.assign(new Error(`EEXIST: ${resolved} is a symbolic link`), { code: 'EEXIST' });
  }
}

/**
 * Write data to a path already returned by resolveOutputPath, whole or not at
 * all. Without overwrite the file must not exist; a symlink is never followed.
 */
export async function writeOutputFile(resolved, data, { overwrite = false } = {}) {
  refuseLink(resolved);
  fs.mkdirSync(path.dirname(resolved), { recursive: true });
  await writeFileAtomic(resolved, data, { overwrite });
}

/** Synchronous writeOutputFile. */
export function writeOutputFileSync(resolved, data, { overwrite = false } = {}) {
  refuseLink(resolved);
  fs.mkdirSync(path.dirname(resolved), { recursive: true });
  writeFileAtomicSync(resolved, data, { overwrite });
}

/** The caller's overwrite flag, read strictly: only boolean true counts. */
export const wantsOverwrite = (args) => Boolean(args && args.overwrite === true);

/**
 * Confine and write one tool output in a single step. `args` are the raw tool
 * arguments (for the overwrite flag). Returns the path written.
 */
export async function writeToolOutput(value, data, { field = 'outputPath', args } = {}) {
  const overwrite = wantsOverwrite(args);
  const out = resolveOutputPath(value, { field, overwrite, args });
  await writeOutputFile(out, data, { overwrite });
  return out;
}
