import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const { parseSilenceStarts } = createRequire(import.meta.url)('../vendor/audio/split.js');

test('a negative silence_start at the head is kept and clamped, so later starts stay paired', () => {
  const stderr = '[silencedetect @ 0x1] silence_start: -0.00133333\n[silencedetect @ 0x1] silence_end: 1.5 | silence_duration: 1.50133\n[silencedetect @ 0x1] silence_start: 4.25\n';
  assert.deepEqual(parseSilenceStarts(stderr), [0, 4.25]);
});

test('a silence_start printed in exponent form is read whole, not as its mantissa', () => {
  const stderr = '[silencedetect @ 0x1] silence_start: 8.33333e-05\n[silencedetect @ 0x1] silence_end: 2.50002 | silence_duration: 2.49994\n[silencedetect @ 0x1] silence_start: 7\n';
  const starts = parseSilenceStarts(stderr);
  assert.equal(starts.length, 2);
  assert.ok(starts[0] < 0.001, `first start read as ${starts[0]}`);
  assert.equal(starts[1], 7);
});
