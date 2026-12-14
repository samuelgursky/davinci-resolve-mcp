/**
 * Integrated loudness, true peak and range of every audio stream of a file, by ffmpeg's ebur128.
 *
 * ffmpeg that is stopped part way still prints a summary, of the part it got to, so the numbers
 * count only when it exited cleanly and got to the end of the stream.
 */
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';

const { ffmpegInput } = createRequire(import.meta.url)('../vendor/local-media.js');

const MIN_TIMEOUT_MS = 120000;

/** How much of the stream was read, in seconds, or null when ffmpeg did not say. */
function measuredSeconds(stdout) {
  const times = [...String(stdout ?? '').matchAll(/^out_time_us=(\d+)\s*$/gm)];
  return times.length ? Number(times[times.length - 1][1]) / 1e6 : null;
}

/** ffmpeg's stderr for one audio stream, or throw. A stream is read no slower than it plays. */
export function runEbur128(file, stream, { seconds = 0, spawn = spawnSync }) {
  const timeout = Math.max(MIN_TIMEOUT_MS, Math.ceil(seconds * 1000));
  const r = spawn(
    'ffmpeg',
    ['-nostdin', '-nostats', ...ffmpegInput(file, 'file'), '-map', `0:a:${stream}`, '-vn', '-sn', '-dn', '-af', 'ebur128=peak=true', '-progress', 'pipe:1', '-f', 'null', '-'],
    { encoding: 'utf8', timeout, maxBuffer: 32 * 1024 * 1024 },
  );
  const where = `loudness_qc: audio stream ${stream} of '${file}'`;
  if (r.error || r.signal) {
    const why = r.error?.code === 'ETIMEDOUT' ? `stopped after ${Math.round(timeout / 1000)} s` : r.error?.message || r.signal;
    throw new Error(`${where}: ffmpeg did not finish (${why}), so there is no measurement`);
  }
  if (r.status !== 0) {
    const last = String(r.stderr || '').trim().split(/\r?\n/).pop() || '';
    throw new Error(`${where}: ffmpeg failed with exit code ${r.status}, so there is no measurement. ${last.slice(0, 300)}`);
  }
  return { stderr: r.stderr || '', seconds: measuredSeconds(r.stdout) };
}

/** The streams to measure: those the target names, else all. */
export function chosenStreams(wanted, count, file) {
  if (wanted == null) return Array.from({ length: count }, (_, i) => i);
  if (!Array.isArray(wanted) || !wanted.length) throw new Error('loudness_qc: target.streams must be a list of audio stream numbers, counted from 0');
  for (const n of wanted) {
    if (!Number.isInteger(n) || n < 0 || n >= count) throw new Error(`loudness_qc: '${file}' has no audio stream ${n}; it has ${count}, counted from 0`);
  }
  return [...new Set(wanted)];
}

/** Why the measurement covers less than the stream, or null. */
export function shortfall(seconds, expected) {
  if (seconds == null || !expected || expected - seconds <= Math.max(1, expected * 0.01)) return null;
  return `only ${seconds.toFixed(1)} of ${expected.toFixed(1)} seconds could be read`;
}
