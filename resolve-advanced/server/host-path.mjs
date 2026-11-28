/**
 * Host-path helpers. A path that names a file on THIS machine (a render the server probes, footage it
 * indexes, a MediaFilePath Resolve wrote here) is in this machine's form, so it is split the way this
 * OS splits it. On Windows both `\` and `/` separate folders and a drive or UNC prefix is dropped
 * (`D:\Renders\EP012.mov` has no '/', so splitting on '/' alone kept the whole path as the "name").
 * On macOS and Linux only '/' does: `\` is an ordinary file-name character there and is kept.
 *
 * Do NOT use this for a path read out of an interchange file (EDL/XML/OTIO/AAF), which may have been
 * written on another OS; those keep their own parsing.
 */
import path from 'node:path';

/**
 * The last component of a host path.
 * @param {string} p
 * @param {string} [platform] defaults to process.platform
 */
export function hostBasename(p, platform = process.platform) {
  const s = String(p);
  return platform === 'win32' ? path.win32.basename(s) : s.split('/').pop();
}
