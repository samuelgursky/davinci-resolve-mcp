#!/usr/bin/env node

import { spawn, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const APP_NAME = "davinci-resolve-mcp";
const PACKAGE_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const VERSION = readPackageVersion();
const MANAGED_MARKER = ".davinci-resolve-mcp-managed.json";
const SYNC_LOCK = ".davinci-resolve-mcp-sync.lock";
const PROVISION_LOCK = ".davinci-resolve-mcp-provision.lock";
// A lock older than this is treated as abandoned even if its pid is alive (pids
// are reused). A full sync is a few seconds of local copying.
const SYNC_LOCK_STALE_MS = 90 * 1000;
// How long "permission denied, and no lock file" must last before it is the
// directory and not a lock that is part-way through being deleted.
const SYNC_LOCK_REFUSED_MS = 1500;
// The same allowance for a rename Windows refuses: long enough for another
// process to close the file, short enough that a real refusal is still prompt.
const RENAME_REFUSED_MS = 1500;
// Longer than the stale threshold, so a lock whose dead holder's pid has been
// reused by an unrelated live process is still taken over inside one wait.
const SYNC_LOCK_WAIT_MS = envMilliseconds("DAVINCI_RESOLVE_MCP_SYNC_LOCK_WAIT_MS", 120 * 1000);
// npm runs to the end without a chance to say the lock's holder is still there,
// so only a dead pid or a very old lock counts as abandoned while it does.
const PROVISION_LOCK_STALE_MS = 30 * 60 * 1000;
const PROVISION_LOCK_WAIT_MS = 10 * 60 * 1000;
// How long a removal of an abandoned lock may take before it is itself taken
// for dead.
const LOCK_GUARD_STALE_MS = 10 * 1000;
// Set to 1 to replace items by clearing and copying in place instead of
// renaming a staged copy in. Slower and not swap-like; for filesystems where
// directory renames misbehave. The rename path also falls back to this by
// itself when a rename is refused.
const SYNC_COPY_ONLY = process.env.DAVINCI_RESOLVE_MCP_SYNC_COPY_ONLY === "1";
const LOCK_TOKEN = `${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2)}`;

// The only hard Python floor is the MCP SDK: mcp[cli] requires 3.10+.
// We do NOT cap the upper bound. Resolve's scripting bridge (fusionscript)
// loads cleanly into newer interpreters on recent builds — Python 3.14 is
// verified working against Resolve Studio 20.3.2. Older Resolve builds may
// fail to connect on 3.13+, but the version number is a poor proxy for that;
// the connection check in `setup`/`doctor` is the real signal, so we proceed
// with a soft heads-up rather than refusing to run.
const PY_MIN_MINOR = 10;
const PY_ABI_RISK_MINOR = 13;

const SYNC_ITEMS = [
  "bin",
  "src",
  // The Node 'advanced' bin resolves ../resolve-advanced/server/index.mjs
  // relative to itself, and install.py registers that bin into every generated
  // client config. Leaving the tree out of the sync shipped configs that
  // pointed at a module the managed install could never contain (issue #179).
  "resolve-advanced",
  "docs",
  // The knowledge tool indexes these as its workflow topics. Without them a
  // managed install served guides and kernels but none of the workflow skills,
  // and said nothing about the gap.
  ".agents/skills",
  "examples",
  "scripts",
  "install.py",
  // install.py reads this to install pyaaf2 (offline AAF preview) and skips it
  // silently when the file is absent.
  "requirements.txt",
  "README.md",
  "CHANGELOG.md",
  "LICENSE",
  "SECURITY.md",
  "AGENTS.md",
  "CLAUDE.md",
  "package.json",
];

function envMilliseconds(name, fallback) {
  const value = Number(process.env[name]);
  return Number.isFinite(value) && value >= 0 ? value : fallback;
}

function readPackageVersion() {
  const packageJsonPath = path.join(PACKAGE_ROOT, "package.json");
  const packageJson = JSON.parse(fs.readFileSync(packageJsonPath, "utf8"));
  return packageJson.version;
}

function usage() {
  return `DaVinci Resolve MCP ${VERSION}

Usage:
  davinci-resolve-mcp setup [install.py options]
  davinci-resolve-mcp doctor [install.py options]
  davinci-resolve-mcp server [server.py options]
  davinci-resolve-mcp control-panel [control panel options]
  davinci-resolve-mcp batch <plan|run|status|list|resume|cancel> [options]
  davinci-resolve-mcp cli <tool> <action> [options]   (also installed as davinci-resolve-cli)
  davinci-resolve-mcp sync [--no-deps] [--if-needed] [--force]
  davinci-resolve-mcp --version
  davinci-resolve-mcp --help

Examples:
  npx davinci-resolve-mcp setup
  npx davinci-resolve-mcp setup --clients cursor,claude-desktop
  npx davinci-resolve-mcp doctor
  npx davinci-resolve-mcp batch run /path/to/footage --depth standard
  npx davinci-resolve-mcp batch run /path/to/footage --json > progress.log
  npx davinci-resolve-mcp sync            # re-copy the managed install (repair)
  npx davinci-resolve-mcp sync --force    # also replace a NEWER install with this version

Environment:
  DAVINCI_RESOLVE_MCP_INSTALL_ROOT   Override the managed install directory.
  DAVINCI_RESOLVE_MCP_PYTHON         Python executable to use (3.10+). Set this to
                                     pin a specific interpreter, e.g. python3.12.
  PYTHON                             Fallback Python executable to use.
  DAVINCI_RESOLVE_MCP_SYNC_COPY_ONLY Set to 1 to update the managed install by copying
                                     in place instead of renaming a staged copy in.
`;
}

function defaultInstallRoot() {
  if (process.platform === "darwin") {
    return path.join(os.homedir(), "Library", "Application Support", APP_NAME);
  }
  if (process.platform === "win32") {
    const localAppData = process.env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local");
    return path.join(localAppData, APP_NAME);
  }
  const dataHome = process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share");
  return path.join(dataHome, APP_NAME);
}

function installRoot() {
  return path.resolve(process.env.DAVINCI_RESOLVE_MCP_INSTALL_ROOT || defaultInstallRoot());
}

function realPathIfExists(target) {
  try {
    return fs.realpathSync(target);
  } catch {
    return null;
  }
}

function samePath(left, right) {
  const leftReal = realPathIfExists(left);
  const rightReal = realPathIfExists(right);
  return Boolean(leftReal && rightReal && leftReal === rightReal);
}

function isRootOrHome(target) {
  const resolved = path.resolve(target);
  const home = path.resolve(os.homedir());
  const real = realPathIfExists(resolved);
  return resolved === path.parse(resolved).root || resolved === home ||
    Boolean(real && (real === path.parse(real).root || real === realPathIfExists(home)));
}

/** Present as a directory entry, including a link that leads nowhere. */
function entryExists(target) {
  return fs.lstatSync(target, { throwIfNoEntry: false }) !== undefined;
}

// The sync's own working files. The lock is created before the marker, so on a
// first launch a second launcher (or the next one after a crash) finds a root
// holding only these. That is ours, not somebody else's directory.
function isSyncScratch(entry) {
  return [SYNC_LOCK, PROVISION_LOCK, ".sync-staging-", ".sync-retired-"].some((name) => entry.startsWith(name));
}

/** A copy of this package that carries no marker: what its own files say it is. */
function isUnmarkedInstall(root) {
  try {
    const manifest = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
    return Boolean(manifest) && manifest.name === APP_NAME &&
      fs.existsSync(path.join(root, "install.py")) && fs.existsSync(path.join(root, "src", "server.py"));
  } catch {
    return false;
  }
}

/**
 * Throw unless `root` is ours to replace: absent, empty, or an install of this
 * package. Creates nothing.
 *
 * The marker is what says so. Every launcher has written one, so a folder
 * without it is somebody's, and file names as common as install.py and
 * src/server.py do not change that.
 */
function checkManagedRoot(root) {
  if (isRootOrHome(root)) {
    throw new Error(`Refusing to use unsafe install root: ${root}`);
  }
  if (!fs.existsSync(root)) {
    return;
  }
  const entries = fs.readdirSync(root).filter((entry) => entry !== ".DS_Store" && !isSyncScratch(entry));
  if (entries.length === 0 || entryExists(path.join(root, MANAGED_MARKER))) {
    return;
  }
  const clone = entryExists(path.join(root, ".git"));
  if (!clone && isUnmarkedInstall(root)) {
    return;
  }
  throw new Error(
    `Refusing to update non-managed directory: ${root}\n` +
    (clone ? "It is a git clone, and updating it would overwrite what you have changed there. " +
      "Run its own install.py instead.\n" : "") +
    `Set DAVINCI_RESOLVE_MCP_INSTALL_ROOT to an empty directory or an existing ${APP_NAME} install. ` +
    `If this is an old or damaged ${APP_NAME} install, move it aside and run this again.`
  );
}

function validateManagedRoot(root) {
  checkManagedRoot(root);
  fs.mkdirSync(root, { recursive: true });
}

// Top-level children of a synced item that the sync must NOT delete. The
// advanced server's node_modules is installed *into* the managed root by
// provisionAdvancedDeps and has no counterpart in the package, so a blanket
// clear would throw it away on every subsequent command and force a reinstall.
const SYNC_PRESERVE = {
  "resolve-advanced": ["node_modules"],
};

function shouldSyncPath(sourcePath) {
  const basename = path.basename(sourcePath);
  if (basename === "__pycache__" || basename === ".DS_Store") {
    return false;
  }
  // A dev checkout carries resolve-advanced/node_modules with optional native
  // deps (sharp, better-sqlite3) built for the developer's platform+ABI.
  // Copying those into a managed install is slow and ships binaries that may
  // not load there; provisionAdvancedDeps installs them fresh instead.
  if (basename === "node_modules") {
    return false;
  }
  if (basename.endsWith(".pyc") || basename.endsWith(".pyo")) {
    return false;
  }
  return true;
}

// ─── Managed-install sync ───────────────────────────────────────────────────
//
// Every command used to delete and re-copy the whole managed install before it
// ran. Three things went wrong with that:
//
//   - Two clients starting together each removed `src/` while the other was
//     importing from it.
//   - `doctor`, which only diagnoses, replaced the tree under a running server,
//     whose later lazy imports then loaded another version's files.
//   - A launcher pinned to an older release (a plugin pins its version) wrote
//     its older files over a newer install every time it started.
//
// So the sync is now decided, locked, and swapped in:
//
//   - decided: the marker records the installed version. Same version and a
//     finished sync means there is nothing to do. A newer install is kept and
//     run; only `sync --force` replaces it with an older one.
//   - locked: one launcher copies at a time. The others wait, then find the
//     work already done.
//   - swapped in: each item is copied beside its destination and renamed into
//     place, so no reader meets a half-copied file. It is not one atomic step
//     for the whole install: a path is absent for the instant between its two
//     renames, items change one after another, and resolve-advanced changes
//     child by child around its node_modules.

function readMarker(root) {
  try {
    const parsed = JSON.parse(fs.readFileSync(path.join(root, MANAGED_MARKER), "utf8"));
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

/**
 * Rename a file over `to`, waiting out a reader on Windows.
 *
 * Windows refuses to replace a file while another process has it open, and
 * launchers read the marker without holding the lock. That lasts an instant,
 * so it is tried again for a moment; a refusal that persists is a real one and
 * is thrown as it came. Elsewhere a refusal never means this.
 */
function renameOver(from, to) {
  const started = performance.now(); // unlike Date.now(), never set backwards
  for (;;) {
    try {
      fs.renameSync(from, to);
      return;
    } catch (error) {
      if (process.platform !== "win32" || !["EPERM", "EACCES", "EBUSY"].includes(error.code) ||
          performance.now() - started >= RENAME_REFUSED_MS) {
        throw error;
      }
      sleepMs(20);
    }
  }
}

function writeMarker(root, complete) {
  // Renamed into place: a reader never meets half a marker, and a link left
  // under this name is replaced rather than written through.
  const staged = path.join(root, `.sync-staging-marker-${process.pid}`);
  fs.rmSync(staged, { recursive: true, force: true });
  try {
    fs.writeFileSync(
      staged,
      `${JSON.stringify({
        name: APP_NAME,
        version: VERSION,
        managed: true,
        complete,
        ...(packageIsCheckout() ? { checkout: true } : {}),
        updatedAt: new Date().toISOString(),
      }, null, 2)}\n`,
      { encoding: "utf8", flag: "wx" }
    );
    renameOver(staged, path.join(root, MANAGED_MARKER));
  } catch (error) {
    try {
      fs.rmSync(staged, { force: true });
    } catch {
      // The next sync clears it; the error worth reporting is the first one.
    }
    throw error;
  }
}

function parseVersion(value) {
  const match = /^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?/.exec(String(value || ""));
  if (!match) {
    return null;
  }
  return {
    core: [Number(match[1]), Number(match[2]), Number(match[3])],
    pre: match[4] ? match[4].split(".") : null,
  };
}

/**
 * -1, 0 or 1 in semver order; null when either side is not an x.y.z version.
 *
 * Prereleases are ordered, and below their final: treating 5.8.0-rc.1 and
 * 5.8.0 as equal-but-different would make a launcher of each replace the
 * other's install on every start.
 */
function compareVersions(left, right) {
  const a = parseVersion(left);
  const b = parseVersion(right);
  if (!a || !b) {
    return null;
  }
  for (let i = 0; i < 3; i += 1) {
    if (a.core[i] !== b.core[i]) {
      return a.core[i] < b.core[i] ? -1 : 1;
    }
  }
  if (!a.pre || !b.pre) {
    return a.pre ? -1 : b.pre ? 1 : 0;
  }
  for (let i = 0; i < Math.max(a.pre.length, b.pre.length); i += 1) {
    const x = a.pre[i];
    const y = b.pre[i];
    if (x === undefined || y === undefined) {
      return x === undefined ? -1 : 1;
    }
    if (x === y) {
      continue;
    }
    const xn = /^\d+$/.test(x);
    const yn = /^\d+$/.test(y);
    if (xn && yn) {
      return Number(x) < Number(y) ? -1 : 1;
    }
    if (xn !== yn) {
      return xn ? -1 : 1;
    }
    return x < y ? -1 : 1;
  }
  return 0;
}

// A git checkout is being edited: its files change without its version
// changing, so "same version" says nothing about whether the copy is current.
function packageIsCheckout() {
  return fs.existsSync(path.join(PACKAGE_ROOT, ".git"));
}

/**
 * What a launcher should do about the managed install at `root`.
 *
 * mode "auto"   — what `server`, `setup`, `control-panel` and `batch` use.
 * mode "repair" — `sync`: re-copy even when the version matches.
 * mode "force"  — `sync --force`: re-copy even over a newer install.
 */
function syncDecision(root, mode = "auto") {
  if (mode === "force") {
    return { action: "sync", reason: "forced" };
  }
  const marker = readMarker(root);
  const installed = fs.existsSync(path.join(root, "install.py")) &&
    fs.existsSync(path.join(root, "src", "server.py"));
  if (!marker || !marker.version || !installed) {
    return { action: "sync", reason: "no managed install yet" };
  }
  // Before the version comparison: a newer install whose sync died part-way is
  // not something to keep and run. The caller takes the lock before acting on
  // this, so a newer launcher that is merely still copying is waited for, and
  // the decision is then made again against its finished marker.
  if (marker.complete !== true) {
    return { action: "sync", reason: "the previous sync did not finish" };
  }
  // Also before the comparison: a checkout is what its developer is working
  // on, whatever version its package.json says. An old branch or a bisect is
  // behind the installed version and must still be the code that runs.
  if (packageIsCheckout()) {
    return { action: "sync", reason: "running from a development checkout" };
  }
  const order = compareVersions(marker.version, VERSION);
  if (order !== null && order > 0) {
    return { action: "keep-newer", installedVersion: marker.version };
  }
  if (order === null || order < 0) {
    return { action: "sync", reason: `upgrading ${marker.version} to ${VERSION}` };
  }
  if (marker.version !== VERSION) {
    // Equal in semver order but not the same string (build metadata, say):
    // not provably what this launcher ships, so take ours.
    return { action: "sync", reason: `replacing ${marker.version} with ${VERSION}` };
  }
  if (marker.checkout === true) {
    // Copied from somebody's working tree: it has this version's number, not
    // necessarily this version's files.
    return { action: "sync", reason: "replacing a development copy with the release" };
  }
  if (mode === "repair") {
    return { action: "sync", reason: "repair" };
  }
  // The version matches, but is everything this version ships actually there?
  // An install written by a launcher from before an item was added to the
  // sync list, or one a user partly deleted, is healed here rather than left
  // for someone to think of running `sync`.
  const absent = SYNC_ITEMS.find((item) =>
    fs.existsSync(path.join(PACKAGE_ROOT, item)) && !fs.existsSync(path.join(root, item)));
  if (absent) {
    return { action: "sync", reason: `${absent} is missing from the managed install` };
  }
  return { action: "current" };
}

function sleepMs(milliseconds) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, milliseconds);
}

function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) {
    return false;
  }
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    // EPERM: it exists but belongs to someone else.
    return error.code === "EPERM";
  }
}

function readLockText(lockPath) {
  try {
    return fs.readFileSync(lockPath, "utf8");
  } catch {
    return null;
  }
}

function parseLock(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function readLock(lockPath) {
  return parseLock(readLockText(lockPath));
}

/**
 * Run `action` as the only process changing or removing an existing lock.
 * False, without running it, when another process has that right just now.
 */
function withLockGuard(lockPath, action) {
  const guard = `${lockPath}.takeover`;
  let descriptor;
  try {
    descriptor = fs.openSync(guard, "wx");
  } catch {
    // A guard left by a process that died here would block everyone for ever,
    // so an old one is cleared for next time.
    try {
      if (Date.now() - fs.lstatSync(guard).mtimeMs > LOCK_GUARD_STALE_MS) {
        fs.rmSync(guard, { force: true });
      }
    } catch {
      // already gone
    }
    return false;
  }
  try {
    action();
  } finally {
    fs.closeSync(descriptor);
    fs.rmSync(guard, { force: true });
  }
  return true;
}

/**
 * Remove a lock judged abandoned, without ever removing a live one.
 *
 * Two waiters can reach the same verdict about the same lock. If each simply
 * unlinked it and created its own, the second would unlink the first's fresh
 * lock and both would hold it. So only one at a time may remove, and it looks
 * again before it does: a lock that another waiter has since taken, or that
 * its holder has renewed, no longer reads as it did when it was judged.
 */
function removeAbandonedLock(lockPath, judgedText) {
  withLockGuard(lockPath, () => {
    if (readLockText(lockPath) === judgedText) {
      fs.rmSync(lockPath, { force: true });
    }
  });
}

function acquireSyncLock(root) {
  return acquireLock(path.join(root, SYNC_LOCK), root, SYNC_LOCK_WAIT_MS, SYNC_LOCK_STALE_MS);
}

function acquireLock(lockPath, root, waitMs, staleMs) {
  const deadline = Date.now() + waitMs;
  let refusedSince = 0;
  for (;;) {
    try {
      const descriptor = fs.openSync(lockPath, "wx");
      fs.writeSync(descriptor, JSON.stringify({ pid: process.pid, startedAt: Date.now(), token: LOCK_TOKEN }));
      fs.closeSync(descriptor);
      return lockPath;
    } catch (error) {
      // EEXIST: held. EPERM/EACCES: Windows reports these for a file that is
      // still being deleted, which is the same "try again shortly".
      if (!["EEXIST", "EPERM", "EACCES"].includes(error.code)) {
        throw error;
      }
      // With no lock file there, a permission error that persists is the
      // directory itself being unwritable, and waiting will not change that.
      // But it has to persist: on Windows a file another launcher has just
      // deleted refuses the open AND reads as absent until its last handle
      // closes, which looks exactly the same for a moment.
      if (error.code !== "EEXIST") {
        if (Date.now() >= deadline) {
          throw error;
        }
        if (fs.existsSync(lockPath)) {
          refusedSince = 0;
        } else {
          refusedSince = refusedSince || Date.now();
          if (Date.now() - refusedSince >= SYNC_LOCK_REFUSED_MS) {
            throw error;
          }
          sleepMs(20);
          continue;
        }
      } else {
        refusedSince = 0;
      }
    }

    const text = readLockText(lockPath);
    const holder = parseLock(text);
    let age = 0;
    if (holder) {
      age = Date.now() - Number(holder.startedAt || 0);
    } else {
      // Created but not yet written, or unreadable: judge it by its file time.
      try {
        age = Date.now() - fs.lstatSync(lockPath).mtimeMs;
      } catch {
        sleepMs(20); // released between the open and the read
        continue;
      }
    }
    // A clock set backwards makes the age negative, which would otherwise keep
    // a dead lock alive for ever; treat it as old.
    const abandoned = holder
      ? !pidAlive(Number(holder.pid)) || age > staleMs || age < -staleMs
      : age > 5000;
    if (abandoned) {
      removeAbandonedLock(lockPath, text);
      if (!entryExists(lockPath) || Date.now() < deadline) {
        sleepMs(20);
        continue;
      }
    }
    if (Date.now() >= deadline) {
      throw new Error(
        `Another ${APP_NAME} process${holder ? ` (pid ${holder.pid})` : ""} is still updating ` +
        `the managed install at ${root}. If no such process is running, delete ${lockPath} and try again.`
      );
    }
    sleepMs(100);
  }
}

function ownsLock(lockPath) {
  const holder = readLock(lockPath);
  return Boolean(holder && holder.token === LOCK_TOKEN);
}

/**
 * Confirm the lock is still ours and push its timestamp forward.
 *
 * A holder is presumed dead once its lock is older than SYNC_LOCK_STALE_MS, so
 * a slow copy has to keep saying it is alive. And if the lock was taken anyway
 * (a laptop that slept mid-copy), this launcher must stop: the new holder has
 * cleared its scratch directories and is installing the same paths.
 */
function keepLock(lockPath, root) {
  // Renewed under the same guard a takeover needs, so the two cannot overlap:
  // either the takeover sees the new time, or this sees the lock gone.
  const deadline = Date.now() + Math.min(SYNC_LOCK_WAIT_MS, 2 * LOCK_GUARD_STALE_MS);
  let renewed = false;
  while (!withLockGuard(lockPath, () => {
    if (ownsLock(lockPath)) {
      fs.writeFileSync(lockPath, JSON.stringify({ pid: process.pid, startedAt: Date.now(), token: LOCK_TOKEN }));
      renewed = true;
    }
  }) && Date.now() < deadline) {
    sleepMs(20);
  }
  if (!renewed) {
    throw new Error(
      `${APP_NAME}: lost the update lock on ${root} to another launcher part-way through; ` +
      `stopping so the two do not write over each other. Start again.`
    );
  }
}

function releaseSyncLock(lockPath) {
  // Only our own: if it was taken over, it is the new holder's to release.
  if (!ownsLock(lockPath)) {
    return;
  }
  try {
    fs.rmSync(lockPath, { force: true });
  } catch {
    // A lock we cannot remove goes stale by its pid; nothing else to do here.
  }
}

function removeLeftovers(root) {
  for (const entry of fs.readdirSync(root)) {
    if (entry.startsWith(".sync-staging-") || entry.startsWith(".sync-retired-")) {
      fs.rmSync(path.join(root, entry), { recursive: true, force: true });
    }
  }
}

function stageItem(name, staging) {
  const source = path.join(PACKAGE_ROOT, name);
  if (!fs.existsSync(source)) {
    return false;
  }
  const staged = path.join(staging, name);
  fs.mkdirSync(path.dirname(staged), { recursive: true });
  fs.cpSync(source, staged, {
    recursive: true,
    errorOnExist: false,
    force: true,
    preserveTimestamps: true,
    filter: (sourcePath) => shouldSyncPath(sourcePath),
  });
  return true;
}

/** Put `from` where `to` is, moving what was there to `old`. */
function swapPath(from, to, old) {
  if (!SYNC_COPY_ONLY) {
    let retiredOld = false;
    try {
      if (entryExists(to)) {
        fs.mkdirSync(path.dirname(old), { recursive: true });
        fs.renameSync(to, old);
        retiredOld = true;
      }
      fs.mkdirSync(path.dirname(to), { recursive: true });
      fs.renameSync(from, to);
      return;
    } catch {
      // A rename can be refused where a copy is not: Windows will not move a
      // directory that has a file open in it. Put the old one back if it was
      // moved, then replace it in place the way every sync used to.
      if (retiredOld && !entryExists(to)) {
        try {
          fs.renameSync(old, to);
        } catch {
          // The copy below recreates it.
        }
      }
    }
  }
  // Never remove what is installed before confirming there is something to
  // put in its place: if the staged copy is gone, the old tree is all there is.
  if (!fs.existsSync(from)) {
    throw new Error(`${APP_NAME}: the staged copy ${from} disappeared during the update`);
  }
  fs.rmSync(to, { recursive: true, force: true }); // a link goes, its target stays
  fs.mkdirSync(path.dirname(to), { recursive: true });
  fs.cpSync(from, to, { recursive: true, force: true, preserveTimestamps: true });
}

/**
 * Remove links on the way to a destination, so that nothing is replaced or
 * deleted through one. The folder the user chose as the root may itself be a
 * link; everything inside it is the launcher's, and what a link in there
 * points to is not.
 */
function unlinkParents(root, destination) {
  const parts = path.relative(root, destination).split(path.sep).slice(0, -1);
  let current = root;
  for (const part of parts) {
    current = path.join(current, part);
    const stat = fs.lstatSync(current, { throwIfNoEntry: false });
    if (stat && stat.isSymbolicLink()) {
      fs.unlinkSync(current);
    }
  }
}

function swapItem(name, root, staging, retired) {
  const staged = path.join(staging, name);
  const destination = path.join(root, name);
  const old = path.join(retired, name);
  const preserve = SYNC_PRESERVE[name] || [];

  unlinkParents(root, destination);
  // lstat: a link to a directory is replaced like a file, never looked into.
  const present = fs.lstatSync(destination, { throwIfNoEntry: false });
  const destinationIsDirectory = Boolean(present) && present.isDirectory();
  if (present && present.isSymbolicLink()) {
    console.error(
      `${APP_NAME}: ${destination} was a link. It is now a folder of its own, and what it pointed to was left alone.` +
      (preserve.length ? ` Run 'npx ${APP_NAME} sync' to install its Node dependencies.` : "")
    );
  }
  if (!preserve.length || !destinationIsDirectory || !fs.statSync(staged).isDirectory()) {
    swapPath(staged, destination, old);
    return;
  }

  // This item holds something the sync must not lose (provisioned
  // node_modules). It is never moved, not even "temporarily": anything that
  // travels through the staging directory is deleted with it if a later step
  // throws or the process is killed, and nothing on the server path would
  // install it again. So the directory itself stays, and its other children
  // are swapped one at a time around what is preserved.
  const keep = new Set(preserve);
  const incoming = new Set(fs.readdirSync(staged));
  for (const child of incoming) {
    if (!keep.has(child)) {
      swapPath(path.join(staged, child), path.join(destination, child), path.join(old, child));
    }
  }
  for (const child of fs.readdirSync(destination)) {
    if (!keep.has(child) && !incoming.has(child)) {
      fs.rmSync(path.join(destination, child), { recursive: true, force: true });
    }
  }
}

function performSync(root, lockPath) {
  removeLeftovers(root);
  // Not complete until the last item is in place: a sync that dies part-way is
  // redone by the next launcher instead of being taken for a finished one.
  writeMarker(root, false);
  const staging = path.join(root, `.sync-staging-${process.pid}`);
  const retired = path.join(root, `.sync-retired-${process.pid}`);
  fs.mkdirSync(staging, { recursive: true });
  fs.mkdirSync(retired, { recursive: true });
  try {
    const staged = [];
    for (const item of SYNC_ITEMS) {
      if (stageItem(item, staging)) {
        staged.push(item);
      }
      keepLock(lockPath, root);
    }
    for (const item of staged) {
      keepLock(lockPath, root);
      swapItem(item, root, staging, retired);
    }
    keepLock(lockPath, root);
  } finally {
    // Only our own scratch: these names carry this pid.
    fs.rmSync(staging, { recursive: true, force: true });
    fs.rmSync(retired, { recursive: true, force: true });
  }
  writeMarker(root, true);
}

/**
 * Bring the managed install to a state this launcher can run, and return its root.
 * Nothing here may write to stdout: on the server path that is the JSON-RPC channel.
 */
function syncManagedInstall(root, mode = "auto") {
  validateManagedRoot(root);
  if (samePath(PACKAGE_ROOT, root)) {
    return root;
  }

  let decision = syncDecision(root, mode);
  if (decision.action === "sync") {
    const lock = acquireSyncLock(root);
    try {
      // Another launcher may have done this exact sync while we waited.
      decision = syncDecision(root, mode);
      if (decision.action === "sync") {
        performSync(root, lock);
      }
    } finally {
      releaseSyncLock(lock);
    }
  }
  if (decision.action === "keep-newer") {
    console.error(
      `${APP_NAME}: the managed install at ${root} is v${decision.installedVersion}, newer than this ` +
      `launcher (v${VERSION}). Running the installed version. To replace it with v${VERSION}, run ` +
      `'npx ${APP_NAME}@${VERSION} sync --force'.`
    );
  }
  return root;
}

// ─── Advanced (Node) server runtime ─────────────────────────────────────────
//
// The advanced bin imports ../resolve-advanced/server/index.mjs, which in turn
// imports @modelcontextprotocol/sdk, zod, jszip, fzstd, zstd-codec and the
// vendored codecs. Syncing the tree is only half the fix for issue #179: the
// managed root has no node_modules, so the imports still fail. Node resolves
// them from resolve-advanced/node_modules, which resolve-advanced/package.json
// declares — so that manifest, not a list duplicated here, is the source of
// truth for what has to be present.

function advancedRoot(root) {
  return path.join(root, "resolve-advanced");
}

function advancedServerEntry(root) {
  return path.join(advancedRoot(root), "server", "index.mjs");
}

function advancedRequiredDeps(root) {
  const manifest = path.join(advancedRoot(root), "package.json");
  try {
    const parsed = JSON.parse(fs.readFileSync(manifest, "utf8"));
    return Object.keys(parsed.dependencies || {});
  } catch {
    return [];
  }
}

/** Can the advanced server actually boot from this root? Names what is missing. */
function advancedRuntimeStatus(root) {
  const entry = advancedServerEntry(root);
  const entryPresent = fs.existsSync(entry);
  const modulesDir = path.join(advancedRoot(root), "node_modules");
  const required = advancedRequiredDeps(root);
  const missingDeps = required.filter(
    (dep) => !fs.existsSync(path.join(modulesDir, ...dep.split("/")))
  );
  return {
    entry,
    entryPresent,
    // No manifest to read means we cannot tell what is required; treat that as
    // "not bootable" rather than quietly reporting a clean bill of health.
    depsPresent: required.length > 0 && missingDeps.length === 0,
    required,
    missingDeps,
    bootable: entryPresent && required.length > 0 && missingDeps.length === 0,
  };
}

function npmCommand() {
  return process.platform === "win32" ? "npm.cmd" : "npm";
}

/**
 * Install the advanced server's Node deps into the managed root.
 *
 * Optional deps (better-sqlite3, sharp, pg, js-yaml) stay omitted on purpose:
 * they are native or heavy, the server already reports capability-specific
 * setup gaps when they are absent, and a failed native build must not take the
 * whole setup down with it.
 *
 * stdio is inherited on stderr only — this must never write to stdout, which
 * on the server path is a JSON-RPC channel.
 */
// The package ships resolve-advanced/package-lock.json, so `npm install` there
// installs the versions the release was tested with. But node_modules survives
// an update of the tree around it (SYNC_PRESERVE), and "every dependency
// directory exists" says nothing about which versions are in them: an upgraded
// install would keep the previous release's dependencies for ever. So the
// lockfile the dependencies were installed from is recorded beside them, and a
// different lockfile means install again.
const PROVISION_STAMP = ".davinci-resolve-mcp-lock";

function advancedLockDigest(root) {
  try {
    const lock = fs.readFileSync(path.join(advancedRoot(root), "package-lock.json"));
    return crypto.createHash("sha256").update(lock).digest("hex");
  } catch {
    return null; // no lockfile shipped: nothing to compare against
  }
}

function provisionedLockDigest(root) {
  try {
    return fs.readFileSync(path.join(advancedRoot(root), "node_modules", PROVISION_STAMP), "utf8").trim();
  } catch {
    return null;
  }
}

function provisionNeed(root, force) {
  const status = advancedRuntimeStatus(root);
  if (!status.entryPresent) {
    return { status, reason: "advanced server tree is not present" };
  }
  const wanted = advancedLockDigest(root);
  const stale = wanted !== null && provisionedLockDigest(root) !== wanted;
  return { status, wanted, reason: status.depsPresent && !force && !stale ? "already provisioned" : null };
}

/** Arguments for `npm install`, keeping optional packages the user added. */
function provisionArguments(root) {
  const modules = path.join(advancedRoot(root), "node_modules");
  let optional = [];
  try {
    const manifest = JSON.parse(fs.readFileSync(path.join(advancedRoot(root), "package.json"), "utf8"));
    optional = Object.keys(manifest.optionalDependencies || {});
  } catch {
    // no manifest: nothing optional to keep
  }
  // npm removes what its command line omits, including packages installed on
  // purpose to turn a feature on.
  const keep = optional.some((dep) => fs.existsSync(path.join(modules, ...dep.split("/"))));
  return ["install", "--omit=dev", ...(keep ? [] : ["--omit=optional"]), "--no-audit", "--no-fund"];
}

function provisionAdvancedDeps(root, { force = false } = {}) {
  const first = provisionNeed(root, force);
  if (first.reason) {
    return { ...first.status, ran: false, reason: first.reason };
  }
  // Two npm runs in one folder corrupt each other's node_modules. Not the sync
  // lock: a server starting meanwhile must not wait minutes for npm.
  let lock;
  try {
    lock = acquireLock(path.join(root, PROVISION_LOCK), root, PROVISION_LOCK_WAIT_MS, PROVISION_LOCK_STALE_MS);
  } catch (error) {
    return { ...first.status, ran: true, ok: false, status: null, error: error.message };
  }
  try {
    const need = provisionNeed(root, force);
    if (need.reason) {
      return { ...need.status, ran: false, reason: need.reason };
    }
    return runProvision(root, need.wanted);
  } finally {
    releaseSyncLock(lock);
  }
}

function runProvision(root, wanted) {
  const result = spawnSync(
    npmCommand(),
    provisionArguments(root),
    {
      cwd: advancedRoot(root),
      stdio: ["ignore", "inherit", "inherit"],
      encoding: "utf8",
      // npm is npm.cmd on Windows, and Node refuses to spawn a .cmd without a
      // shell (EINVAL since the 2024 child_process hardening). The arguments
      // are fixed strings, so going through the shell quotes nothing unsafe.
      shell: process.platform === "win32",
    }
  );

  // Recorded only for an install that succeeded: a failed one is retried by the
  // next setup or sync. A stale-but-present node_modules still boots, so a
  // failure here (offline, say) leaves a working install, not a broken one.
  if (result.status === 0 && wanted !== null) {
    try {
      fs.writeFileSync(path.join(advancedRoot(root), "node_modules", PROVISION_STAMP), `${wanted}\n`, "utf8");
    } catch {
      // Not fatal: the next setup simply installs again.
    }
  }

  const after = advancedRuntimeStatus(root);
  return {
    ...after,
    ran: true,
    ok: result.status === 0 && after.bootable,
    status: result.status,
    error: result.error ? result.error.message : null,
  };
}

function reportAdvancedRuntime(root, { provision }) {
  const outcome = provision
    ? provisionAdvancedDeps(root)
    : advancedRuntimeStatus(root);

  if (outcome.bootable) {
    console.log("Advanced server (Node): ready");
    if (outcome.ran && !outcome.ok) {
      console.log(
        "  Its dependencies could not be updated" + (outcome.error ? ` (${outcome.error})` : "") +
        ", so it runs with the ones already there. " +
        `Run 'npx ${APP_NAME} sync' with a network connection to try again.`
      );
    }
    return outcome;
  }
  if (!outcome.entryPresent) {
    console.log(
      `Advanced server (Node): unavailable — ${outcome.entry} is missing. ` +
      `The 'davinci-resolve-advanced' entry will be registered as an npx command instead.`
    );
    return outcome;
  }
  const missing = outcome.missingDeps.length
    ? outcome.missingDeps.join(", ")
    : "its dependency manifest";
  console.log(
    `Advanced server (Node): not bootable — missing ${missing}. ` +
    (outcome.error ? `npm install failed: ${outcome.error}. ` : "") +
    `Fix: run 'npm install --omit=dev --omit=optional' in ${advancedRoot(root)}, ` +
    `or re-run 'npx davinci-resolve-mcp setup' with a network connection. ` +
    `Until then the 'davinci-resolve-advanced' entry falls back to an npx command.`
  );
  return outcome;
}

function parseExecutable(value) {
  if (!value) {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  return { command: trimmed, args: [] };
}

function pythonCandidates() {
  const explicit = parseExecutable(process.env.DAVINCI_RESOLVE_MCP_PYTHON || process.env.PYTHON);
  const candidates = [];
  if (explicit) {
    candidates.push(explicit);
  }
  // Prefer the lowest-ABI-risk interpreters first, then newer ones, then the
  // generic launchers. All 3.10+ are accepted; ordering just picks the safest
  // when several are installed.
  // No existence probe in front of these. `py --version` is not a reliable
  // one — the Windows launcher does not accept it on every build, and it
  // exits 101 on the ones it does not (issue #158). A probe that gets that
  // wrong discards every version-pinned candidate below and falls through to
  // bare `python`, which is exactly the 3.13 the ordering exists to avoid.
  // checkPython() runs each candidate anyway, so a missing `py` costs one
  // failed spawn and is skipped.
  if (process.platform === "win32") {
    candidates.push(
      { command: "py", args: ["-3.12"] },
      { command: "py", args: ["-3.11"] },
      { command: "py", args: ["-3.10"] },
      { command: "py", args: ["-3.13"] },
      { command: "py", args: ["-3.14"] }
    );
  }
  candidates.push(
    { command: "python3.12", args: [] },
    { command: "python3.11", args: [] },
    { command: "python3.10", args: [] },
    { command: "python3.13", args: [] },
    { command: "python3.14", args: [] },
    { command: "python3", args: [] },
    { command: "python", args: [] }
  );
  return candidates;
}

function checkPython(candidate) {
  const script = [
    "import json, sys",
    "print(json.dumps({'major': sys.version_info.major, 'minor': sys.version_info.minor, 'micro': sys.version_info.micro, 'executable': sys.executable}))",
  ].join("; ");
  const result = spawnSync(candidate.command, [...candidate.args, "-c", script], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
  if (result.status !== 0) {
    return null;
  }
  try {
    const info = JSON.parse(result.stdout.trim());
    const supported = info.major === 3 && info.minor >= PY_MIN_MINOR;
    const abiRisk = info.major === 3 && info.minor >= PY_ABI_RISK_MINOR;
    return { ...candidate, ...info, supported, abiRisk };
  } catch {
    return null;
  }
}

function findSupportedPython() {
  const checked = [];
  for (const candidate of pythonCandidates()) {
    const info = checkPython(candidate);
    if (!info) {
      continue;
    }
    checked.push(`${candidate.command}${candidate.args.length ? ` ${candidate.args.join(" ")}` : ""} (${info.major}.${info.minor}.${info.micro})`);
    if (info.supported) {
      return info;
    }
  }

  throw new Error(unsupportedPythonMessage(checked));
}

// Print the 3.13+ heads-up for run modes that never invoke install.py
// (server/control-panel/batch). setup/doctor stay quiet here because
// install.py emits a richer, connection-aware note of its own.
function maybeWarnAbiRisk(info) {
  if (info && info.abiRisk) {
    console.warn(abiRiskNote(info));
  }
}

function abiRiskNote(info) {
  return (
    `Note: using Python ${info.major}.${info.minor}.${info.micro}. ` +
    `This is verified working on recent Resolve builds (Studio 20.3.2). ` +
    `If Resolve fails to connect (scriptapp("Resolve") returns None), install ` +
    `Python 3.10-3.12 and pin it with DAVINCI_RESOLVE_MCP_PYTHON=/path/to/python3.12.`
  );
}

function unsupportedPythonMessage(checked) {
  const found = checked.length ? ` Found: ${checked.join(", ")}.` : "";
  const lines = [
    `Python 3.${PY_MIN_MINOR} or newer is required (the MCP SDK needs Python 3.${PY_MIN_MINOR}+).${found}`,
    "",
    "How to fix:",
    "  - Install Python 3.12 (the lowest-risk version for Resolve), e.g.:",
    "      macOS:   brew install python@3.12   (or: pyenv install 3.12)",
    "      Linux:   pyenv install 3.12          (or your distro's python3.12 package)",
    "      Windows: install Python 3.12 from python.org",
    `  - Point the launcher at it:  DAVINCI_RESOLVE_MCP_PYTHON=/path/to/python3.12 npx ${APP_NAME} setup`,
  ];
  return lines.join("\n");
}

function venvPython(root) {
  const relative = process.platform === "win32"
    ? path.join("venv", "Scripts", "python.exe")
    : path.join("venv", "bin", "python");
  const executable = path.join(root, relative);
  if (!fs.existsSync(executable)) {
    return null;
  }
  const info = checkPython({ command: executable, args: [] });
  if (!info || !info.supported) {
    throw new Error(
      `Managed venv Python must be 3.${PY_MIN_MINOR} or newer. ` +
        `Re-run setup to recreate it: ${executable}`
    );
  }
  return info;
}

// Windows reports a hard access violation as the process exit code, not as a
// signal and not as a traceback: the interpreter is gone before it can say
// anything. Loading Resolve's fusionscript under a Python its C ABI does not
// match is one way to get there, so name that possibility rather than letting
// the run end in a bare unexplained code (issue #158).
const WINDOWS_ACCESS_VIOLATION = [3221225477, -1073741819];

function accessViolationNote(code) {
  return [
    `The Python process was terminated by an access violation (0x${(code >>> 0).toString(16).toUpperCase()}).`,
    "It crashed inside a native library before it could report anything, so there is no traceback above.",
    "The usual cause is Resolve's scripting library being loaded by a Python whose C ABI it was not built",
    "against. If you are on Python 3.13+, install Python 3.10-3.12 and pin it:",
    "  DAVINCI_RESOLVE_MCP_PYTHON=C:\\Path\\To\\python3.12.exe",
    "then re-run setup so the managed venv is rebuilt on that interpreter.",
  ].join("\n");
}

function run(command, args, options = {}) {
  const child = spawn(command, args, {
    cwd: options.cwd,
    env: options.env || process.env,
    stdio: "inherit",
  });

  child.on("exit", (code, signal) => {
    if (signal) {
      process.kill(process.pid, signal);
      return;
    }
    if (WINDOWS_ACCESS_VIOLATION.includes(code)) {
      console.error(accessViolationNote(code));
    }
    process.exit(code ?? 1);
  });
  child.on("error", (error) => {
    console.error(error.message);
    process.exit(1);
  });
}

function pythonCommandLine(python, rest) {
  return [python.command, ...python.args, ...rest];
}

// `python -m` puts the current folder first on the import path, so a module can
// only be run from the install that way, and then every relative path the user
// typed means a file in the install. This runs it from where the user is, with
// the install first on the path and the current folder not on it at all. `sys`
// is built in; nothing else is imported until that is done.
const RUN_MODULE = "import sys; sys.path[0] = sys.argv.pop(1); import runpy; " +
  "runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)";

function runModule(python, root, module, args) {
  const [command, ...commandArgs] = pythonCommandLine(python, ["-c", RUN_MODULE, root, module, ...args]);
  run(command, commandArgs, { cwd: process.cwd() });
}

function hasOption(args, name) {
  return args.some((arg) => arg === name || arg.startsWith(`${name}=`));
}

/** What install.py takes for --dry-run; argparse accepts it shortened. */
function isDryRun(args) {
  return args.some((arg) => arg.length > 2 && "--dry-run".startsWith(arg));
}

/** The code a dry run should preview with, without copying anything. */
function previewRoot(root) {
  checkManagedRoot(root);
  if (samePath(PACKAGE_ROOT, root) || syncDecision(root).action !== "sync") {
    return root;
  }
  console.log(
    `Dry run: setup would first copy v${VERSION} to ${root}. ` +
    "Nothing is copied now, so the paths below are this package's own."
  );
  return PACKAGE_ROOT;
}

function commandSetup(args) {
  const dryRun = isDryRun(args);
  const root = dryRun ? previewRoot(installRoot()) : syncManagedInstall(installRoot());
  const python = findSupportedPython();
  const installScript = path.join(root, "install.py");
  const [command, ...commandArgs] = pythonCommandLine(python, [installScript, ...args]);

  console.log(`DaVinci Resolve MCP managed install: ${root}`);
  console.log(`Python: ${python.executable} (${python.major}.${python.minor}.${python.micro})`);
  // Before install.py, not after: it inspects this layout to decide whether the
  // 'davinci-resolve-advanced' entry can point at the managed bin.
  reportAdvancedRuntime(root, { provision: !dryRun });
  // From the user's folder: the project-scoped client configs go there.
  run(command, commandArgs, {
    cwd: process.cwd(),
    env: dryRun ? { ...process.env, PYTHONDONTWRITEBYTECODE: "1" } : process.env,
  });
}

function commandDoctor(args) {
  // Diagnose only: doctor must not rewrite an install a server may be running
  // from. It copies files only when there is no install to diagnose at all.
  // A development checkout is the exception: there the point of running
  // doctor is to check the code being worked on.
  const root = installRoot();
  const marker = readMarker(root);
  if (!marker || !fs.existsSync(path.join(root, "install.py")) || packageIsCheckout()) {
    syncManagedInstall(root);
  } else if (!samePath(PACKAGE_ROOT, root)) {
    if (marker.complete !== true) {
      console.log(
        "Managed install: its last update did not finish. Run 'npx davinci-resolve-mcp sync' to repair it."
      );
    }
    if (marker.version && marker.version !== VERSION) {
      console.log(
        `Managed install is v${marker.version}; this launcher is v${VERSION}. ` +
        `Doctor reports on the install as it is and does not update it.`
      );
    }
  }
  const python = findSupportedPython();
  const doctorArgs = [...args];
  if (!hasOption(doctorArgs, "--dry-run")) {
    doctorArgs.unshift("--dry-run");
  }
  if (!hasOption(doctorArgs, "--no-venv")) {
    doctorArgs.unshift("--no-venv");
  }
  if (!hasOption(doctorArgs, "--clients")) {
    doctorArgs.push("--clients", "manual");
  }
  const installScript = path.join(root, "install.py");
  const [command, ...commandArgs] = pythonCommandLine(python, [installScript, ...doctorArgs]);

  console.log(`DaVinci Resolve MCP managed install: ${root}`);
  console.log(`Python: ${python.executable} (${python.major}.${python.minor}.${python.micro})`);
  // Diagnose only — doctor already forces --dry-run and must not install.
  reportAdvancedRuntime(root, { provision: false });
  run(command, commandArgs, { cwd: process.cwd() });
}

function commandServer(args) {
  const root = syncManagedInstall(installRoot());
  const python = venvPython(root) || findSupportedPython();
  maybeWarnAbiRisk(python);
  const serverScript = path.join(root, "src", "server.py");
  const [command, ...commandArgs] = pythonCommandLine(python, [serverScript, ...args]);
  run(command, commandArgs, { cwd: root });
}

function commandControlPanel(args) {
  const root = syncManagedInstall(installRoot());
  const python = venvPython(root) || findSupportedPython();
  maybeWarnAbiRisk(python);
  const [command, ...commandArgs] = pythonCommandLine(python, ["-m", "src.control_panel", ...args]);
  run(command, commandArgs, { cwd: root });
}

function commandBatch(args) {
  const root = syncManagedInstall(installRoot());
  const python = venvPython(root) || findSupportedPython();
  maybeWarnAbiRisk(python);
  runModule(python, root, "src.batch_cli", args);
}

function commandCli(args) {
  // The command-line surface over the same tools the server exposes. It runs
  // from the managed install on the managed Python, exactly as the server
  // does, because that is where the server's dependencies are. Its stdout is
  // the caller's JSON: nothing here may print to it.
  const root = syncManagedInstall(installRoot());
  const python = venvPython(root) || findSupportedPython();
  runModule(python, root, "src.cli", args);
}

function commandSync(args) {
  const provision = !args.includes("--no-deps");
  // `sync` is the repair command, so it re-copies even when the version
  // matches. --if-needed applies the same rule a server launch does, and
  // --force is the one way to put an older version over a newer install.
  const mode = args.includes("--force") ? "force" : args.includes("--if-needed") ? "auto" : "repair";
  const root = syncManagedInstall(installRoot(), mode);
  console.log(`DaVinci Resolve MCP managed install: ${root}`);
  const outcome = reportAdvancedRuntime(root, { provision });
  if (provision && !outcome.bootable) {
    process.exit(1);
  }
}

function main() {
  const argv = process.argv.slice(2);
  // No args → run the MCP stdio server. Anything printed to stdout would
  // otherwise be parsed as JSON-RPC by MCP clients and break the connection.
  const [command = "server", ...args] = argv;

  try {
    if (command === "--help" || command === "-h" || command === "help") {
      console.log(usage());
      return;
    }
    if (command === "--version" || command === "-v" || command === "version") {
      console.log(VERSION);
      return;
    }
    if (command === "setup") {
      commandSetup(args);
      return;
    }
    if (command === "doctor") {
      commandDoctor(args);
      return;
    }
    if (command === "server") {
      commandServer(args);
      return;
    }
    if (command === "control-panel" || command === "control_panel") {
      commandControlPanel(args);
      return;
    }
    if (command === "batch") {
      commandBatch(args);
      return;
    }
    if (command === "sync") {
      commandSync(args);
      return;
    }
    if (command === "cli") {
      commandCli(args);
      return;
    }

    console.error(`Unknown command: ${command}\n`);
    console.error(usage());
    process.exit(2);
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}

main();
