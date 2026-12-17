/**
 * Audio Split — Split audio at silence, timecodes, or fixed intervals
 *
 * Modes:
 *   silence — detect silence gaps and split at each one
 *   timecodes — split at specific timecodes (user-provided)
 *   interval — split at fixed intervals (e.g., every 30 minutes)
 *
 * Dependencies: FFmpeg 5+ (v7.1.1 installed)
 */

const { execFile } = require('child_process');
const { promisify } = require('util');
const fs = require('fs').promises;
const path = require('path');
const os = require('os');

const ff = require('../ffmpeg-filter.js');
const { sameFile, writeThrough } = require('../atomic-write.js');
const { localMediaInput, ffmpegInput, ffprobeInput } = require('../local-media.js');

const execFileAsync = promisify(execFile);

// Ranges for the silence settings; server/tools/audio.mjs checks the same ones.
const LIMITS = Object.freeze({
  minThresholdDb: -120,
  maxThresholdDb: 0,
  minSilenceSeconds: 0.01,
  maxSilenceSeconds: 3600,
  maxSeconds: 7 * 24 * 3600,
  // Each segment is one ffmpeg run and one file. A day of audio in ten second pieces is 8640.
  maxSegments: 10000,
});

let ffmpegPath = 'ffmpeg';
let ffprobePath = 'ffprobe';
try {
  ffmpegPath = require('ffmpeg-static');
  ffprobePath = require('ffprobe-static').path;
} catch {}

/**
 * Get audio duration.
 */
async function getDuration(inputPath) {
  const { stdout } = await execFileAsync(ffprobePath, [
    '-v', 'quiet', '-show_entries', 'format=duration',
    '-of', 'csv=p=0', ...ffprobeInput(inputPath, 'input'),
  ], { timeout: 30000 });
  return parseFloat(stdout.trim());
}

/**
 * Silence start times from silencedetect's stderr. A file that is silent from the
 * first sample can report a slightly negative start; skipping that line would pair
 * every later start with the wrong end, so read it and clamp it to 0. A start a few
 * samples in prints in exponent form ("8.33333e-05"), so the exponent is read too.
 */
function parseSilenceStarts(stderr) {
  return [...stderr.matchAll(/silence_start:\s*(-?[\d.]+(?:[eE][-+]?\d+)?)/g)].map(m => Math.max(0, parseFloat(m[1])));
}

/** Time for ffmpeg to read a whole file: no slower than it plays, and two minutes at least. */
function readTimeout(seconds) {
  return Math.max(120000, Math.ceil((seconds || 0) * 1000));
}

/**
 * Detect silence gaps for splitting.
 */
async function detectSilencePoints(inputPath, options = {}) {
  const threshold = ff.number(options.threshold === undefined ? -40 : options.threshold, {
    field: 'threshold', min: LIMITS.minThresholdDb, max: LIMITS.maxThresholdDb,
  });
  const minDuration = ff.number(options.minDuration === undefined ? 1.0 : options.minDuration, {
    field: 'minDuration', min: LIMITS.minSilenceSeconds, max: LIMITS.maxSilenceSeconds,
  });

  const { stderr } = await execFileAsync(ffmpegPath, [
    '-nostdin', ...ffmpegInput(inputPath, 'input'),
    '-af', ff.filter('silencedetect', { noise: ff.text(`${threshold}dB`), d: minDuration }),
    '-vn', '-sn', '-dn', '-f', 'null', '-',
  ], { maxBuffer: 50 * 1024 * 1024, timeout: readTimeout(options.totalDuration) });

  const starts = parseSilenceStarts(stderr);
  const ends = [...stderr.matchAll(/silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)/g)];

  const splitPoints = [];
  for (let i = 0; i < ends.length; i++) {
    const silenceEnd = parseFloat(ends[i][1]);
    const silenceStart = starts[i] !== undefined ? starts[i] : silenceEnd;
    // Split at the midpoint of each silence gap
    const midpoint = (silenceStart + silenceEnd) / 2;
    splitPoints.push(midpoint);
  }

  return splitPoints;
}

function checkSegments(count, what) {
  if (count > LIMITS.maxSegments) {
    throw new RangeError(`${what} would make ${Math.ceil(count)} segments; the limit is ${LIMITS.maxSegments}`);
  }
}

/**
 * Split an audio file into segments.
 *
 * @param {string} inputPath - Path to input audio
 * @param {string} outputDir - Directory for output segments
 * @param {Object} options
 * @param {string} [options.mode='silence'] - Split mode: 'silence', 'timecodes', 'interval'
 * @param {number[]} [options.timecodes] - Split points in seconds (for 'timecodes' mode)
 * @param {number} [options.interval] - Interval in seconds (for 'interval' mode)
 * @param {number} [options.silenceThreshold=-40] - Silence threshold in dBFS
 * @param {number} [options.silenceMinDuration=1.0] - Min silence duration in seconds
 * @param {string} [options.prefix] - Output filename prefix
 * @param {string} [options.codec='pcm_s24le'] - Output codec
 * @param {Function} [options.onProgress] - Progress callback
 * @returns {Promise<{segments: Array<{index: number, path: string, start: number, end: number, duration: number}>, count: number}>}
 */
async function split(inputPath, outputDir, options = {}) {
  const {
    mode = 'silence',
    timecodes,
    interval,
    silenceThreshold = -40,
    silenceMinDuration = 1.0,
    codec = 'pcm_s24le',
    onProgress = () => {},
  } = options;

  localMediaInput(inputPath, 'input'); // before the output folder is made
  await fs.mkdir(outputDir, { recursive: true });

  const baseName = options.prefix || path.basename(inputPath, path.extname(inputPath));
  const ext = codec.startsWith('pcm_') ? '.wav' : '.flac';

  onProgress(10);

  const totalDuration = await getDuration(inputPath);

  // Determine split points
  let splitPoints = [];

  if (mode === 'silence') {
    splitPoints = await detectSilencePoints(inputPath, {
      threshold: silenceThreshold,
      minDuration: silenceMinDuration,
      totalDuration,
    });
  } else if (mode === 'timecodes') {
    if (!timecodes || timecodes.length === 0) {
      throw new Error('timecodes required for timecodes mode');
    }
    splitPoints = [...timecodes].sort((a, b) => a - b);
  } else if (mode === 'interval') {
    if (!interval || interval <= 0) {
      throw new Error('interval required for interval mode');
    }
    checkSegments(totalDuration / interval, `a ${interval} second interval`);
    for (let t = interval; t < totalDuration; t += interval) {
      splitPoints.push(t);
    }
  } else {
    throw new Error(`Unknown mode: ${mode}`);
  }

  checkSegments(splitPoints.length, `${mode} mode`);

  onProgress(30);

  // Build segment boundaries
  const boundaries = [0, ...splitPoints, totalDuration];
  const segments = [];

  for (let i = 0; i < boundaries.length - 1; i++) {
    const start = boundaries[i];
    const end = boundaries[i + 1];
    const duration = end - start;

    if (duration < 0.1) continue; // Skip tiny segments

    const segPath = path.join(outputDir, `${baseName}_${String(i + 1).padStart(3, '0')}${ext}`);

    if (sameFile(segPath, inputPath)) throw new Error(`${segPath} is the input file itself`);
    await writeThrough(segPath, (staging) => execFileAsync(ffmpegPath, [
      '-nostdin', '-y', ...ffmpegInput(inputPath, 'input'),
      '-ss', String(start),
      '-t', String(duration),
      '-c:a', codec,
      staging,
    ], { timeout: 120000, maxBuffer: 10 * 1024 * 1024 }), { overwrite: options.overwrite !== false });

    segments.push({
      index: i + 1,
      path: segPath,
      start,
      end,
      duration,
    });

    onProgress(30 + Math.round((i / (boundaries.length - 1)) * 60));
  }

  onProgress(100);

  return {
    segments,
    count: segments.length,
    totalDuration,
    mode,
  };
}

module.exports = {
  split,
  detectSilencePoints,
  parseSilenceStarts,
  readTimeout,
  LIMITS,
};
