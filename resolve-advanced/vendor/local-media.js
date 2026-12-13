/**
 * The one check a caller's path passes before ffmpeg or ffprobe opens it.
 *
 * Both accept URLs, `concat:`, `data:`, `pipe:` and devices wherever they
 * accept a file name, and some files (playlists, manifests) name further
 * inputs. A path from a tool call must be a plain local file and nothing else,
 * so every such call builds its argv here:
 *
 *   ['-nostdin', '-v', 'error', ...ffmpegInput(p), ...]
 *   ['-v', 'error', '-show_streams', ...ffprobeInput(p)]
 *
 * src/utils/local_media.py is the Python twin; keep them in step.
 * test/local-media-input.test.mjs fails when a call skips this.
 */

'use strict';

const fs = require('node:fs');
const path = require('node:path');

// Two or more characters, so a Windows drive letter is not a protocol.
const PROTOCOL = /^[A-Za-z][A-Za-z0-9+.-]+[:,]/;
// ffmpeg looks at no more than this much of a file to decide what it is.
const PROBE_BYTES = 1 << 20;
const CHUNK = 4096;
const STILL = /\.(bmp|dpx|exr|gif|hdr|j2k|jp2|jpe?g|jxl|pam|pbm|pcx|pfm|pgm|png|ppm|psd|qoi|ras|sgi|sun|tga|tiff?|webp|xbm|xpm|xwd)$/i;

/** The argument does not name a local file at all (a URL, a protocol, nothing). */
const MEDIA_INPUT_REFUSED = 'MEDIA_INPUT_REFUSED';
/** It names one that is missing, is not a regular file, or points elsewhere. */
const MEDIA_FILE_UNUSABLE = 'MEDIA_FILE_UNUSABLE';

function refusal(code, message) {
  const error = new Error(message);
  error.code = code;
  return error;
}

/** The text a file starts with, up to its first NUL; media files have one early. */
function leadingText(file) {
  const fd = fs.openSync(file, 'r');
  try {
    const buf = Buffer.alloc(CHUNK);
    const tag = buf.subarray(0, fs.readSync(fd, buf, 0, 10, 0));
    let at = 0;
    // ffmpeg skips one leading ID3v2 tag before it identifies the file.
    if (tag.length === 10 && tag.toString('latin1', 0, 3) === 'ID3') {
      at = 10 + (((tag[6] & 0x7f) << 21) | ((tag[7] & 0x7f) << 14) | ((tag[8] & 0x7f) << 7) | (tag[9] & 0x7f)) + (tag[5] & 0x10 ? 10 : 0);
    }
    let text = '';
    while (text.length < PROBE_BYTES) {
      const n = fs.readSync(fd, buf, 0, CHUNK, at);
      if (!n) break;
      const nul = buf.subarray(0, n).indexOf(0);
      text += buf.toString('latin1', 0, nul < 0 ? n : nul);
      if (nul >= 0) break;
      at += n;
    }
    return text;
  } finally {
    fs.closeSync(fd);
  }
}

/**
 * Why this file would make the decoder open something else, or null.
 * Recognised by content, as ffmpeg does, whatever the extension says.
 */
function referenceReason(file) {
  if (/\.avs$/i.test(file)) return 'is an AviSynth script, which is a program';
  const text = leadingText(file);
  if (text.startsWith('#EXTM3U') || text.startsWith('ffconcat version') || text.includes('<CompositionPlaylist') || /<mpd/i.test(text)) {
    return 'is a playlist that points at other files';
  }
  if (/(^|\n)c=IN IP/.test(text)) return 'is a description of a network stream';
  return null;
}

/**
 * The absolute path of an existing regular file, or throw.
 *
 * Links are followed, so a link to a file passes and a link to a device does
 * not. The result is absolute, which is also what makes a legal name that
 * contains a colon or starts with a dash safe to hand over.
 */
function localMediaInput(value, label = 'path') {
  if (typeof value !== 'string' || !value.length) throw refusal(MEDIA_INPUT_REFUSED, `${label} is required: the path of a media file`);
  if (value.startsWith('-')) {
    throw refusal(
      'OPTION_LIKE_PATH_REFUSED',
      `${label} '${value}' starts with '-', so the program would read it as an option. Pass it as an absolute path or prefix it with ./`,
    );
  }
  // Not path.resolve on POSIX: folding "link/.." away can name a different file.
  const absolute = process.platform === 'win32' ? path.resolve(value) : value.startsWith('/') ? value : `${process.cwd()}/${value}`;
  let reason;
  try {
    reason = fs.statSync(absolute).isFile() ? referenceReason(absolute) : 'is not a regular file';
  } catch (e) {
    if (PROTOCOL.test(value)) {
      throw refusal(MEDIA_INPUT_REFUSED, `${label} '${value}' is not a local file. URLs and ffmpeg protocols are not accepted; pass the path of a file on this machine`);
    }
    const missing = e.code === 'ENOENT' || e.code === 'ENOTDIR' || e.code === 'ERR_INVALID_ARG_VALUE';
    throw refusal(MEDIA_FILE_UNUSABLE, missing ? `${label} not found: ${value}` : `${label} '${value}' could not be read: ${e.message}`);
  }
  if (reason) throw refusal(MEDIA_FILE_UNUSABLE, `${label} '${value}' ${reason}; pass the media file itself`);
  return absolute;
}

function inputOptions(absolute) {
  const options = ['-protocol_whitelist', 'file'];
  // Otherwise `shot%03d.png` is read as a numbered sequence, not as the file
  // of that name that was just checked.
  if (absolute.includes('%') && STILL.test(absolute)) options.push('-f', 'image2', '-pattern_type', 'none');
  return options;
}

/** ffmpeg arguments that open `value` and nothing else, `-i` included. `-ss` and `-t` for the input go before them. */
function ffmpegInput(value, label) {
  const absolute = localMediaInput(value, label);
  return [...inputOptions(absolute), '-i', absolute];
}

/** ffprobe arguments that open `value` and nothing else. */
function ffprobeInput(value, label) {
  const absolute = localMediaInput(value, label);
  return [...inputOptions(absolute), absolute];
}

module.exports = { localMediaInput, ffmpegInput, ffprobeInput, MEDIA_INPUT_REFUSED, MEDIA_FILE_UNUSABLE };
