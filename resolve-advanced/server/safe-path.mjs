// File names built from caller data (clip ids, group and scene names).
//
// A clip id such as "../../x" interpolated into `${outDir}/${id}.drx` writes
// outside outDir (GHSA-c3m4-m58c-4pc7). Values are refused rather than
// rewritten: sanitising "a/b" and "a_b" to the same name would let one clip's
// grade overwrite another's in the same run.
import fs from 'node:fs';
import path from 'node:path';

const SAFE_COMPONENT = /^[A-Za-z0-9 ._-]{1,200}$/;

// A device whatever its extension, or an ending Windows drops, so two names become one.
const WINDOWS_CANNOT_HOLD = /^(con|prn|aux|nul|com\d|lpt\d)(\.|$)|[. ]$/i;

/** Whether a caller value can be used as part of a file name. */
export function isSafeFileComponent(value) {
  const name = String(value);
  return SAFE_COMPONENT.test(name) && !/^\.+$/.test(name);
}

/**
 * The path of `name` directly inside `dir`, or null when `name` is not a plain
 * file name. `name` is checked as a whole after the caller's parts are joined.
 */
export function fileInside(dir, name, platform = process.platform) {
  if (!isSafeFileComponent(name)) return null;
  if (platform === 'win32' && WINDOWS_CANNOT_HOLD.test(String(name))) return null;
  const root = path.resolve(dir);
  const out = path.resolve(root, String(name));
  return path.dirname(out) === root ? out : null;
}

/**
 * `file` when it lies inside `dir`, links followed, else null. A file that is not there is judged
 * by its path. For reading a copy: a link from the copy folder back to the original is not a copy.
 */
export function copyPath(dir, file) {
  const inside = (root, p) => {
    const rest = path.relative(root, p);
    return rest !== '' && rest !== '..' && !rest.startsWith(`..${path.sep}`) && !path.isAbsolute(rest);
  };
  if (!inside(path.resolve(dir), path.resolve(file))) return null;
  if (!fs.existsSync(file)) return file;
  return inside(fs.realpathSync(dir), fs.realpathSync(file)) ? file : null;
}

/** A batch tool names its own files, but may still meet one the user made. */
export function refuseExisting(file) {
  if (fs.lstatSync(file, { throwIfNoEntry: false })) {
    throw new Error(`${file} already exists (pass overwrite: true to replace it, or choose another folder)`);
  }
}

/**
 * Like fileInside, but every caller-supplied part is checked on its own and a
 * refusal throws, naming the field. `parts` maps field name → value. With
 * `overwrite: false` a file that is already there is refused too.
 */
export function outputFileIn(dir, parts, suffix, { overwrite } = {}) {
  for (const [field, value] of Object.entries(parts)) {
    if (!isSafeFileComponent(value)) {
      throw new Error(`${field} ${JSON.stringify(String(value))} is not a safe file name: use letters, digits, spaces, ".", "_" or "-"`);
    }
  }
  const out = fileInside(dir, `${Object.values(parts).map(String).join('_')}${suffix}`);
  if (!out) throw new Error(`output file name for ${Object.keys(parts).join('/')} is not a safe file name`);
  if (overwrite === false) refuseExisting(out);
  return out;
}
