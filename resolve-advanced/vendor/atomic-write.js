/**
 * The one way a file is written: a private new file beside the destination,
 * renamed into place when it is complete. A crash leaves the old file whole,
 * and a link planted at the destination is replaced instead of followed.
 *
 * src/utils/output_paths.py holds the Python twin; keep them in step.
 * Where a tool call may write is decided in server/output-root.mjs.
 */

'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

/** Do two paths name one existing file, however each is spelled or linked? */
function sameFile(a, b) {
  try {
    const one = fs.statSync(a, { bigint: true });
    const two = fs.statSync(b, { bigint: true });
    return one.dev === two.dev && one.ino === two.ino;
  } catch {
    return false;
  }
}

/** A new empty file beside `dest`. It keeps the extension: ffmpeg picks the format by it. */
function reserveStaging(dest) {
  const staging = path.join(path.dirname(dest), `.resolve-mcp-${crypto.randomBytes(8).toString('hex')}${path.extname(dest)}`);
  fs.closeSync(fs.openSync(staging, 'wx'));
  try {
    const before = fs.lstatSync(dest, { throwIfNoEntry: false });
    if (before && before.isFile()) fs.chmodSync(staging, before.mode & 0o777);
  } catch {
    // Some network drives have no modes to set.
  }
  return staging;
}

function renameWithRetry(from, to) {
  for (let attempt = 0; ; attempt++) {
    try {
      fs.renameSync(from, to);
      return;
    } catch (e) {
      // Windows refuses while a scanner or indexer still holds the old file.
      if (process.platform !== 'win32' || attempt >= 5 || !['EPERM', 'EACCES', 'EBUSY'].includes(e.code)) throw e;
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 50 * (attempt + 1));
    }
  }
}

function moveIntoPlace(staging, dest, overwrite) {
  if (!overwrite) {
    // Looked at first because on Windows 'wx' creates the file a dangling link points at.
    if (fs.lstatSync(dest, { throwIfNoEntry: false })) {
      throw Object.assign(new Error(`EEXIST: file already exists, '${dest}'`), { code: 'EEXIST' });
    }
    // 'wx' claims the name; the rename then replaces our own empty file.
    fs.closeSync(fs.openSync(dest, 'wx'));
  }
  try {
    renameWithRetry(staging, dest);
  } catch (e) {
    if (!overwrite) fs.rmSync(dest, { force: true });
    throw e;
  }
}

/**
 * Let `produce(stagingPath)` write `dest`. Without `overwrite` a file that is
 * already there fails with EEXIST. Returns what `produce` returned.
 */
async function writeThrough(dest, produce, { overwrite = true } = {}) {
  const staging = reserveStaging(dest);
  try {
    const result = await produce(staging);
    moveIntoPlace(staging, dest, overwrite);
    return result;
  } finally {
    fs.rmSync(staging, { force: true });
  }
}

/** Synchronous writeThrough. */
function writeThroughSync(dest, produce, { overwrite = true } = {}) {
  const staging = reserveStaging(dest);
  try {
    const result = produce(staging);
    moveIntoPlace(staging, dest, overwrite);
    return result;
  } finally {
    fs.rmSync(staging, { force: true });
  }
}

/** Write `data` to `dest`; text is UTF-8. */
const writeFileAtomic = (dest, data, options) => writeThrough(dest, (staging) => fs.promises.writeFile(staging, data, 'utf8'), options);
const writeFileAtomicSync = (dest, data, options) => writeThroughSync(dest, (staging) => fs.writeFileSync(staging, data, 'utf8'), options);

module.exports = { sameFile, writeThrough, writeThroughSync, writeFileAtomic, writeFileAtomicSync };
