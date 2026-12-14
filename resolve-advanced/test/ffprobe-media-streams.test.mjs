/** Reading an ffprobe report: cover art is not the picture, and unknown is not interlaced. */

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { describeProbe } from '../server/ffprobe-media.mjs';

const video = (extra) => ({ codec_type: 'video', codec_name: 'prores', width: 1920, height: 1080, r_frame_rate: '25/1', ...extra });

test('cover art is passed over for the real picture', () => {
  const art = video({ codec_name: 'mjpeg', width: 600, height: 600, disposition: { attached_pic: 1 } });
  assert.equal(describeProbe({ streams: [art, video()] }).video.codec, 'prores');
  assert.equal(describeProbe({ streams: [art, { codec_type: 'audio' }] }).video, null, 'a song with a cover has no video');
  assert.equal(describeProbe({ streams: [video({ disposition: { attached_pic: 0 } })] }).video.codec, 'prores');
});

test('scan type: only a stated field order means interlaced', () => {
  const scan = (field_order) => describeProbe({ streams: [video({ field_order })] }).video.scan;
  assert.equal(scan('tt'), 'interlaced');
  assert.equal(scan('bb'), 'interlaced');
  assert.equal(scan('progressive'), 'progressive');
  assert.equal(scan('unknown'), 'unknown');
  assert.equal(scan(undefined), 'progressive');
});
