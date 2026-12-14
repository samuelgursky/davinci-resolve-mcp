'use strict';

/**
 * adapters/local-ffmpeg-sampler.js — the local FrameSampler impl (spec §3.2).
 *
 * Extracts a single SOURCE frame from a media file via local ffmpeg and decodes
 * it to the normalized-grayscale shape the comparator consumes. This is the
 * post-assistant / local-surface sampler; the render node injects its own
 * ffmpeg-over-R2 sampler with the same interface.
 */

const { spawn } = require('child_process');
const { FrameSampler } = require('./frame-sampler');
const { decodeGrayNormalized } = require('../compare/decode');
const { selectFrame } = require('../../ffmpeg-filter.js');
const { ffmpegInput } = require('../../local-media.js');

/** Run ffmpeg, capture stdout (the extracted PNG) as a Buffer. */
function runFfmpeg(args, ffmpegPath, timeoutMs) {
  return new Promise((resolve, reject) => {
    const proc = spawn(ffmpegPath, args, { stdio: ['ignore', 'pipe', 'pipe'], timeout: timeoutMs, killSignal: 'SIGKILL' });
    const out = [];
    let size = 0;
    let err = '';
    proc.stdout.on('data', (d) => {
      size += d.length;
      if (size <= MAX_FRAME_BYTES) out.push(d);
      else proc.kill('SIGKILL');
    });
    proc.stderr.on('data', (d) => { err = (err + d).slice(-4096); });
    proc.on('error', reject);
    proc.on('close', (code, signal) => {
      if (signal) reject(new Error(size > MAX_FRAME_BYTES ? `ffmpeg stopped: one frame was over ${MAX_FRAME_BYTES} bytes` : `ffmpeg stopped after ${timeoutMs / 1000} seconds`));
      else if (code === 0) resolve(Buffer.concat(out));
      else reject(new Error(`ffmpeg exited ${code}: ${err.slice(-500)}`));
    });
  });
}

// The frame is found by decoding from the start, so a late frame of a long file takes minutes.
const FRAME_TIMEOUT_MS = 10 * 60 * 1000;
const MAX_FRAME_BYTES = 512 * 1024 * 1024;

class LocalFfmpegFrameSampler extends FrameSampler {
  constructor({ ffmpegPath = 'ffmpeg', timeoutMs = FRAME_TIMEOUT_MS } = {}) {
    super();
    this.timeoutMs = timeoutMs;
    this.ffmpegPath = ffmpegPath;
  }

  /**
   * @param {string} mediaRef  local file path
   * @param {number} frame     0-based source frame index
   * @param {{width:number,height:number}} size
   */
  async sample(mediaRef, frame, size) {
    if (typeof mediaRef !== 'string') {
      throw new Error('LocalFfmpegFrameSampler: mediaRef must be a local file path');
    }
    // Select exactly the requested frame, emit one PNG to stdout.
    const args = [
      '-nostdin', '-v', 'error',
      ...ffmpegInput(mediaRef, 'mediaRef'),
      '-vf', selectFrame(Math.round(frame)),
      '-vframes', '1',
      '-f', 'image2pipe',
      '-c:v', 'png',
      '-',
    ];
    const png = await runFfmpeg(args, this.ffmpegPath, this.timeoutMs);
    if (!png || png.length === 0) {
      throw new Error(`LocalFfmpegFrameSampler: no frame ${frame} extracted from ${mediaRef}`);
    }
    return decodeGrayNormalized(png, size);
  }
}

module.exports = { LocalFfmpegFrameSampler };
