/**
 * audio tool — offline audio operations via ffmpeg (M5, clean subset).
 * split — split on silence / timecodes / intervals
 * trim — tail-trim to a duration
 * convert — batch format conversion (WAV/MOV/MP3…)
 *
 * Uses ffmpeg via the OPTIONAL deps ffmpeg-static/ffprobe-static — lazy-loaded
 * per call so the core server never depends on them. align/loudness/QC (D1/rest
 * of D2) live in scattered/server-coupled sources and are not yet vendored.
 */

import { z } from 'zod';
import { createRequire } from 'node:module';
import { requireFfmpeg } from '../capabilities.mjs';
import { resolveOutputPath } from '../output-root.mjs';
import { isSafeFileComponent } from '../safe-path.mjs';

const require = createRequire(import.meta.url);

// The vendored modules default to system ffmpeg/ffprobe on PATH (no bundled
// binary — FFmpeg is GPL). Pre-flight a clear error if they aren't installed.
function load(mod) {
  requireFfmpeg();
  return require(`../../vendor/audio/${mod}.js`);
}

// .strict(): a mistyped window key (start/duration/…) must refuse, not be
// silently stripped — a stripped window turned `trim` into a whole-file copy
// reported as success (measured through the MCP layer, E59 sweep). Extra
// ffmpeg knobs belong in `opts`, which stays passthrough.
// output is a DIRECTORY for split (segments are named inside it) and a FILE
// for trim/convert. Both are confined to the output root (GHSA-8vh3-54gx-85jp);
// ffmpeg is run with -y, so an existing file is refused here unless overwrite.
const splitSchema = z.object({ input: z.string(), output: z.string().describe('Directory for the segments'), mode: z.string().optional(), opts: z.object({}).passthrough().optional() }).strict();
// durationFrames is REQUIRED: trim without a window is a no-op copy wearing
// a trim's name. Use `convert` for windowless transcodes. fps converts it to
// the vendored module's seconds vocabulary (default 24) — the module knows
// {startTime, endTime, duration} in SECONDS only, so an untranslated
// durationFrames was silently discarded and trim NEVER trimmed (measured
// through the MCP layer, E59: durationFrames 24 returned the whole file).
const trimSchema = z.object({ input: z.string(), output: z.string(), overwrite: z.boolean().optional(), durationFrames: z.number().positive(), fps: z.number().positive().optional(), opts: z.object({}).passthrough().optional() }).strict();
const convertSchema = z.object({ input: z.string(), output: z.string(), overwrite: z.boolean().optional(), opts: z.object({}).passthrough().optional() }).strict();

export const audioTool = {
  name: 'audio',
  // Every action this tool dispatches. The server advertises these in the tool's schema and
  // names them when an unknown one is asked for; test/tool-actions.test.mjs keeps the list equal
  // to the dispatch below.
  actions: [
    'split', 'trim', 'convert',
  ],
  description:
    'Offline audio ops via system ffmpeg/ffprobe (must be on PATH — not bundled, FFmpeg is GPL; `brew install ffmpeg`). Actions: split (on silence/TC/intervals), trim (tail-trim), convert (format). align/loudness/QC not yet vendored.',
  async handler({ action, args }) {
    if (action === 'split') {
      const p = splitSchema.parse(args);
      const m = load('split');
      const fn = m.splitAudio || m.split || m.default;
      const outDir = resolveOutputPath(p.output, { field: 'output', kind: 'dir' });
      // The prefix names the segment files: it must not climb out of outDir.
      if (p.opts && p.opts.prefix !== undefined && !isSafeFileComponent(p.opts.prefix)) {
        throw new Error(`opts.prefix ${JSON.stringify(String(p.opts.prefix))} is not a safe file name: use letters, digits, spaces, ".", "_" or "-"`);
      }
      return fn(p.input, outDir, { ...(p.opts || {}), ...(p.mode !== undefined ? { mode: p.mode } : {}) });
    }
    if (action === 'trim') {
      const p = trimSchema.parse(args);
      const m = load('trim');
      const fn = m.trimAudio || m.trim || m.default;
      const output = resolveOutputPath(p.output, { field: 'output', overwrite: p.overwrite === true });
      return fn(p.input, output, { duration: p.durationFrames / (p.fps ?? 24), ...(p.opts || {}) });
    }
    if (action === 'convert') {
      const p = convertSchema.parse(args);
      const m = load('format-converter');
      const fn = m.convert || m.convertAudio || m.default;
      const output = resolveOutputPath(p.output, { field: 'output', overwrite: p.overwrite === true });
      return fn(p.input, output, p.opts || {});
    }
    throw new Error(`Unknown audio action: ${action}`);
  },
};
