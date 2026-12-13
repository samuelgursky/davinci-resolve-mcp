// Library path for the matchers: generate a .drx and write it to outPath.
//
// The MCP `generate` action confines its outputPath to the output root
// (GHSA-8vh3-54gx-85jp). Code that imports the matchers chooses its own
// directory, and the drx tool confines a matcher's outDir before the matcher
// runs, so the file is written here rather than through the tool.
import { createRequire } from 'node:module';
import { drxTool } from './tools/drx.mjs';

const { writeFileAtomicSync } = createRequire(import.meta.url)('../vendor/atomic-write.js');

export async function writeGeneratedDrx(args, outPath) {
  const out = await drxTool.handler({ action: 'generate', args: { ...args, outputPath: undefined } });
  const content = out?.content ?? out?.drxContent;
  if (typeof content !== 'string' || !content) throw new Error('generate returned no .drx content');
  writeFileAtomicSync(outPath, content);
  return outPath;
}
