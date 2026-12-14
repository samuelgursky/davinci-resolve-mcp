/**
 * davinci-resolve-advanced-mcp — MCP server (stdio).
 *
 * The "beyond-the-API" sibling to the live Python davinci-resolve-mcp: authors
 * and edits DaVinci Resolve files (.drp/.drt/.drx) with no Resolve running.
 * Runs cloud or local. Each tool takes an `action` and its `args`, mirroring the
 * Python server's shape; the tool's schema lists its actions.
 */

// CRITICAL (stdio MCP): stdout is the JSON-RPC channel — any stray write
// corrupts the protocol. Several vendored libs (e.g. drx-generator) use
// console.log for debug output. Redirect the stdout-bound console methods to
// stderr BEFORE anything else loads, so vendored chatter can't break the wire.
const asText = (value) => {
  try {
    return String(value);
  } catch {
    return Object.prototype.toString.call(value); // no toString of its own, such as Object.create(null)
  }
};
for (const m of ['log', 'info', 'debug']) {
  console[m] = (...a) => {
    try {
      process.stderr.write(a.map(asText).join(' ') + '\n');
    } catch {
      // A lost debug line. The original method would print it into the protocol.
    }
  };
}

import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { z } from 'zod';
import { assertNoBinaryOverrides } from './spawn-guard.mjs';
import { normaliseDryRun } from './dry-run.mjs';

import { drpTool } from './tools/drp.mjs';
import { drtTool } from './tools/drt.mjs';
import { drxTool } from './tools/drx.mjs';
import { offlineRefTool } from './tools/offline_ref.mjs';
import { fusionTool } from './tools/fusion.mjs';
import { audioPlanTool } from './tools/audio_plan.mjs';
import { fairlightTool } from './tools/fairlight.mjs';
import { audioTool } from './tools/audio.mjs';
import { conformTool } from './tools/conform.mjs';
import { projectDbTool } from './tools/project_db.mjs';
import { projectReadTool } from './tools/project_read.mjs';
import { colorTraceTool } from './tools/color_trace.mjs';
import { capabilitiesTool } from './tools/capabilities.mjs';
import { pipelineTool } from './tools/pipeline.mjs';
import { deliverableTool } from './tools/deliverable.mjs';
import { mediaTool } from './tools/media.mjs';
import { editorialTool } from './tools/editorial.mjs';
import { provenanceTool } from './tools/provenance.mjs';
import { logCapabilities } from './capabilities.mjs';

export const TOOLS = [
  drpTool,
  drtTool,
  drxTool,
  offlineRefTool,
  fusionTool,
  audioPlanTool,
  fairlightTool,
  audioTool,
  conformTool,
  projectDbTool,
  projectReadTool,
  colorTraceTool,
  capabilitiesTool,
  pipelineTool,
  deliverableTool,
  mediaTool,
  editorialTool,
  provenanceTool,
];
const NAME = 'davinci-resolve-advanced-mcp';
const VERSION = '0.0.0-dev';

const toContent = (payload) => ({ content: [{ type: 'text', text: JSON.stringify(payload, null, 2) }] });
const toError = (err) => ({
  isError: true,
  content: [{ type: 'text', text: JSON.stringify({ error: err?.message || String(err) }, null, 2) }],
});

/**
 * Run one tool call: the single path every MCP request takes into a handler.
 * Exported so the trust boundary is testable without a stdio transport.
 */
export async function callTool(tool, { action, args }) {
  try {
    // The caller chooses data, never the program the server spawns.
    assertNoBinaryOverrides(args || {});
    const refusal = unknownActionMessage(tool, action);
    if (refusal) return toError(new Error(refusal));
    return toContent(await tool.handler({ action, args: normaliseDryRun(args || {}) }));
  } catch (err) {
    return toError(err);
  }
}

/** Edit distance, for "did you mean". Small inputs only: action names are short. */
function distance(a, b) {
  const row = Array.from({ length: b.length + 1 }, (_, i) => i);
  for (let i = 1; i <= a.length; i += 1) {
    let previous = row[0];
    row[0] = i;
    for (let j = 1; j <= b.length; j += 1) {
      const current = row[j];
      row[j] = Math.min(row[j] + 1, row[j - 1] + 1, previous + (a[i - 1] === b[j - 1] ? 0 : 1));
      previous = current;
    }
  }
  return row[b.length];
}

/**
 * What to tell a caller that asked a tool for an action it does not have, or null when it has it.
 *
 * Each tool used to answer "Unknown x action: y" and nothing more, so a model that guessed a name
 * had to re-read the description to find the right one. The answer now carries the list, and the
 * closest names first. A tool with no `actions` list takes any action and is left to answer itself.
 */
export function unknownActionMessage(tool, action) {
  const actions = toolActions(tool);
  if (!actions || actions.includes(action)) return null;
  const asked = String(action ?? '');
  const near = actions
    .map((name) => [name, distance(asked, name)])
    .filter(([name, d]) => asked && (d <= Math.max(2, Math.floor(name.length / 3)) || name.includes(asked) || asked.includes(name)))
    .sort((x, y) => x[1] - y[1])
    .slice(0, 3)
    .map(([name]) => name);
  const hint = near.length ? ` Did you mean: ${near.join(', ')}?` : '';
  return `Unknown ${tool.name} action '${asked}'.${hint} Valid actions: ${actions.join(', ')}`;
}

/** A tool's declared actions as a non-empty list of strings, or null when it declares none. */
export function toolActions(tool) {
  const actions = tool?.actions;
  return Array.isArray(actions) && actions.length ? actions : null;
}

/**
 * The input schema a tool is registered with.
 *
 * `action` advertises the tool's actions as an enum and still accepts any string. The enum is
 * what a client or model reads to see what the tool can do. Accepting any string is deliberate:
 * with a bare enum the SDK rejects a wrong name before this server sees it, and the caller gets a
 * generic validation error in place of the answer above, which names the closest actions.
 */
export function toolInputSchema(tool) {
  const actions = toolActions(tool);
  return {
    action: (actions ? z.union([z.enum(actions), z.string()]) : z.string()).describe('Action name within this tool'),
    args: z.object({}).passthrough().optional().describe('Action arguments'),
  };
}

export async function startServer() {
  const server = new McpServer({ name: NAME, version: VERSION }, { capabilities: { tools: {} } });

  for (const tool of TOOLS) {
    server.registerTool(
      tool.name,
      {
        description: tool.description,
        inputSchema: toolInputSchema(tool),
      },
      async ({ action, args }) => callTool(tool, { action, args }),
    );
  }

  await server.connect(new StdioServerTransport());
  // stdio MCP servers must never write to stdout (it's the protocol channel).
  process.stderr.write(`[${NAME}] ready — ${TOOLS.length} tools registered\n`);
  logCapabilities();
}
