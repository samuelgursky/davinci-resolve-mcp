/**
 * fusion tool — declarative Fusion composition (.comp) authoring (offline).
 *
 * generate — spec →.comp text (optionally written to outputPath)
 * generate_from_template — named template + params →.comp
 * list_templates — available built-in templates
 * to_api_calls — spec → equivalent davinci-resolve-mcp Fusion API calls
 */

import fs from 'node:fs/promises';
import { writeToolOutput } from '../output-root.mjs';
import { z } from 'zod';
import { fusion } from '../libs.mjs';

const generateSchema = z.object({
  spec: z.object({}).passthrough().describe(
    'Composition spec: { nodes: [{ type, name?, inputs?: { Input: value }, connections?: { Input: "Tool.Output" }, effectMask?: "Tool.Mask" }], '
    + 'keyframes?: [{ tool, input, time, value }] }'),
  outputPath: z.string().optional().describe('If set, write the.comp here'),
});
const fromTemplateSchema = z.object({
  templateName: z.string(),
  params: z.object({}).passthrough().optional(),
  outputPath: z.string().optional(),
});
const toApiSchema = z.object({ spec: z.object({}).passthrough() });

export const fusionTool = {
  name: 'fusion',
  // Every action this tool dispatches. The server advertises these in the tool's schema and
  // names them when an unknown one is asked for; test/tool-actions.test.mjs keeps the list equal
  // to the dispatch below.
  actions: [
    'generate', 'generate_from_template', 'list_templates', 'to_api_calls',
  ],
  description:
    'Declarative Fusion composition (.comp) authoring — offline, no Resolve required. Actions: generate, generate_from_template, list_templates, to_api_calls. Caller text is written as data: Saver/uSaver/RunCommand/ExporterFBX tools, script inputs (*Script*, *Execute*) and text on Custom Tool inputs are refused; node types are identifiers, Fuse.<name> (an installed Fuse) or ofx.<id>; names must be plain identifiers. Text in inputs is always text, even "Blur1.Output": tools are wired only by a node\'s connections and effectMask. Keyframes take numeric inputs. to_api_calls plans for a clip\'s comp, which already holds MediaIn1 and MediaOut1, so it wires those without adding them.',
  async handler({ action, args }) {
    const fx = fusion();
    if (action === 'generate') {
      const p = generateSchema.parse(args);
      const text = fx.generateComp(p.spec);
      const found = fx.connectionLookalikes(p.spec);
      const warnings = found.length ? { warnings: found } : {};
      if (p.outputPath) {
        p.outputPath = await writeToolOutput(p.outputPath, text, { field: 'outputPath', args });
        return { outputPath: p.outputPath, bytes: Buffer.byteLength(text), ...warnings };
      }
      return { comp: text, ...warnings };
    }
    if (action === 'generate_from_template') {
      const p = fromTemplateSchema.parse(args);
      const text = fx.generateFromTemplate(p.templateName, p.params || {}).compContent;
      if (p.outputPath) {
        p.outputPath = await writeToolOutput(p.outputPath, text, { field: 'outputPath', args });
        return { outputPath: p.outputPath, bytes: Buffer.byteLength(text) };
      }
      return { comp: text };
    }
    if (action === 'list_templates') {
      return { templates: fx.listTemplates() };
    }
    if (action === 'to_api_calls') {
      const p = toApiSchema.parse(args);
      return { apiCalls: fx.specToApiCalls(p.spec) };
    }
    throw new Error(`Unknown fusion action: ${action}`);
  },
};
