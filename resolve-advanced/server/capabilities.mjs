/**
 * Optional-capability detection. The published package is pure-JS/MIT with ZERO
 * required native modules or bundled binaries. A few tools need an external tool
 * the user installs themselves:
 *
 * ffmpeg / ffprobe (on PATH) — audio ops (split/trim/convert) + conform frame ops
 * sharp, better-sqlite3, js-yaml, pg — optional npm dependencies; OPTIONAL_DEPS
 *   below says what each enables, installCommand() the exact command to add it
 *
 * We DON'T bundle ffmpeg-static (its FFmpeg binaries are GPL — incompatible with a
 * clean MIT distribution). Resolve users already have ffmpeg, or: `brew install ffmpeg`.
 */

import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { BuiltinSqlite, prefersBuiltinSqlite } from './sqlite.mjs';

const require = createRequire(import.meta.url);
const cache = new Map();

function onPath(bin) {
  if (cache.has(bin)) return cache.get(bin);
  let ok = false;
  try {
    const r = spawnSync(bin, ['-version'], { stdio: 'ignore', timeout: 4000 });
    ok = !r.error && (r.status === 0 || r.status === null);
  } catch {
    ok = false;
  }
  cache.set(bin, ok);
  return ok;
}

// A native module can be installed and still not run, most often because it was built for another
// Node. sharp fails while loading; better-sqlite3 only when a database is opened.
const NATIVE_CHECKS = {
  sharp: () => require('sharp'),
  'better-sqlite3': () => new (require('better-sqlite3'))(':memory:').close(),
};

/** null when the module is usable, 'missing' when it is not installed, else the load error. */
function moduleProblem(name) {
  const key = `mod:${name}`;
  if (cache.has(key)) return cache.get(key);
  let problem = null;
  try {
    require.resolve(name);
  } catch {
    problem = 'missing';
  }
  if (!problem && NATIVE_CHECKS[name]) {
    try {
      NATIVE_CHECKS[name]();
    } catch (err) {
      problem = String((err && err.message) || err);
    }
  }
  cache.set(key, problem);
  return problem;
}

const nodeModuleAvailable = (name) => moduleProblem(name) === null;

// The directory holding this package's package.json and node_modules. In a
// managed install it is inside the Python checkout; from npx it is the npx
// cache. An install command must name it, or `npm i` lands somewhere the
// server never looks.
export const PACKAGE_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

/**
 * The optional dependencies, what each one turns on, and what works without it.
 * A managed install omits optional dependencies, so a native build failure
 * cannot break the install. Each feature that needs one says how to add it.
 */
export const OPTIONAL_DEPS = {
  sharp: {
    enables: [
      'drx grading catalog (shot/skin/white-balance/saturation/tone-curve match, exposure, contrast, black balance, gamut, scope read)',
      'conform.verify and conform.qc run (frame compare)',
      'deliverable reframe_blanking_check',
    ],
  },
  'better-sqlite3': {
    enables: [
      'pipeline (project DB)',
      'project_db and fairlight live Project.db paths',
      'conform lineage, reversed-clip and live offline-reference DB paths',
    ],
    without: 'Node 24+ has SQLite built in and needs nothing. Project.db patching also runs on Node 22.16+ (or 23.8+) through node:sqlite. The .drp-zip Fairlight path needs neither.',
  },
  'js-yaml': { enables: ['pipeline compile from a YAML directory'], without: 'JSON specs need nothing.' },
  pg: { enables: ['Postgres project-library paths (lineage ingest, reversed-clip, offline_ref)'], without: 'Disk project libraries need nothing.' },
};

function declaredRange(name) {
  try {
    const pkg = JSON.parse(fs.readFileSync(path.join(PACKAGE_ROOT, 'package.json'), 'utf8'));
    return (pkg.optionalDependencies && pkg.optionalDependencies[name]) || null;
  } catch {
    return null;
  }
}

/**
 * The one command that installs an optional dependency where this server loads
 * it from. Double quotes work in sh, zsh, cmd and PowerShell, and keep cmd from
 * reading the caret in a version range as an escape.
 */
export function installCommand(name) {
  const range = declaredRange(name);
  const spec = range ? `${name}@${range}` : name;
  return `npm install --no-save --prefix "${PACKAGE_ROOT}" "${spec}"`;
}

/** The command that installs every optional dependency at once. */
export function installAllCommand() {
  return `npm install --omit=dev --include=optional --prefix "${PACKAGE_ROOT}"`;
}

/** The refusal a feature gives when its optional dependency is missing. */
export function optionalDepMessage(name, feature) {
  return `${feature} needs the optional dependency '${name}', which is not installed. Install it: ${installCommand(name)}`;
}

export const hasFfmpeg = () => onPath('ffmpeg');
export const hasFfprobe = () => onPath('ffprobe');
export const hasSharp = () => nodeModuleAvailable('sharp');
export const hasBetterSqlite3 = () => nodeModuleAvailable('better-sqlite3');
export const hasJsYaml = () => nodeModuleAvailable('js-yaml');
export const hasPg = () => nodeModuleAvailable('pg');

/**
 * Load better-sqlite3 or throw the RIGHT actionable error. Two distinct
 * failures hide behind one require: the module is not installed (install it),
 * or it IS installed but compiled against a different Node ABI — which is
 * what a client config pointing at a different Node than the one that ran
 * `npm install` produces (measured live: server under nvm v18, module built
 * under v20 → cryptic NODE_MODULE_VERSION mismatch). Name the real fix.
 */
export function requireBetterSqlite3(featureLabel = 'This feature') {
  try {
    const Database = require('better-sqlite3');
    const problem = moduleProblem('better-sqlite3');
    if (problem) throw new Error(problem);
    return Database;
  } catch (err) {
    const msg = String(err && err.message);
    if (/NODE_MODULE_VERSION/.test(msg)) {
      throw new Error(
        `${featureLabel} needs better-sqlite3, which is installed but compiled for a DIFFERENT Node ` +
          `than this server is running under (${process.version} at ${process.execPath}). ` +
          `Fix: run \`npm rebuild --prefix "${PACKAGE_ROOT}" better-sqlite3\` using THIS node, ` +
          `or point the MCP registration at the node that built it.`,
      );
    }
    throw new Error(optionalDepMessage('better-sqlite3', featureLabel));
  }
}

/** The SQLite class to open databases with: built into Node 24+, else better-sqlite3. */
export function sqliteBackend(featureLabel) {
  return prefersBuiltinSqlite() ? BuiltinSqlite : requireBetterSqlite3(featureLabel);
}

/** Throw a clear, actionable error if ffmpeg/ffprobe aren't on PATH. */
export function requireFfmpeg() {
  if (!hasFfmpeg() || !hasFfprobe()) {
    throw new Error(
      'This feature needs ffmpeg + ffprobe on your PATH (not bundled — FFmpeg binaries are GPL). ' +
        'Install: macOS `brew install ffmpeg`, Debian/Ubuntu `apt install ffmpeg`, Windows `choco install ffmpeg`.',
    );
  }
}

/** Capability snapshot — what's available + how to enable what isn't. */
export function capabilities() {
  const ff = hasFfmpeg() && hasFfprobe();
  const available = { sharp: hasSharp(), 'better-sqlite3': prefersBuiltinSqlite() || hasBetterSqlite3(), 'js-yaml': hasJsYaml(), pg: hasPg() };
  const optional = {
    ffmpeg: { available: ff, enables: 'audio (split/trim/convert)', install: 'brew install ffmpeg / apt install ffmpeg / choco install ffmpeg' },
  };
  for (const [name, spec] of Object.entries(OPTIONAL_DEPS)) {
    if (name === 'better-sqlite3' && prefersBuiltinSqlite()) {
      // Not even probed: the probe itself would load the native module.
      optional[name] = { available: true, provided_by: `node:sqlite, built into Node ${process.version}`, enables: spec.enables.join('; '), install: installCommand(name), without: 'Not needed on this Node: SQLite is built in, and better-sqlite3 is not loaded.' };
      continue;
    }
    const problem = moduleProblem(name);
    optional[name] = {
      available: available[name],
      ...(problem && problem !== 'missing'
        ? { problem: `installed but does not load under ${process.version}: ${problem.replace(/\s+/g, ' ').slice(0, 400)} ` +
            `Rebuild it with this Node: npm rebuild --prefix "${PACKAGE_ROOT}" ${name}` }
        : {}),
      enables: spec.enables.join('; '),
      install: installCommand(name),
      ...(spec.without ? { without: spec.without } : {}),
    };
  }
  return {
    core: 'always available (pure-JS): drp, drt, drx, offline_ref, editorial, fusion, audio_plan, conform(core)',
    optional,
    install_all_optional: installAllCommand(),
    package_root: PACKAGE_ROOT,
  };
}

/** One-line startup summary to stderr (never stdout — that's the MCP channel). */
export function logCapabilities() {
  const c = capabilities();
  const miss = Object.entries(c.optional)
    .filter(([, v]) => !v.available)
    .map(([k]) => k);
  if (miss.length) {
    process.stderr.write(
      `[davinci-resolve-advanced-mcp] optional features needing setup: ${miss.join(', ')} — call the 'capabilities' tool for install hints.\n`,
    );
  }
}
