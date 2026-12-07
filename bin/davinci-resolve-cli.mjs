#!/usr/bin/env node
/**
 * davinci-resolve-cli — the command-line surface over the compound tools.
 *
 * A second name for `davinci-resolve-mcp cli`. The launcher owns everything
 * about where the managed install is and which Python runs it; this file adds
 * nothing to that, so the two cannot disagree.
 */

import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const launcher = path.join(path.dirname(fileURLToPath(import.meta.url)), "davinci-resolve-mcp.mjs");
const result = spawnSync(process.execPath, [launcher, "cli", ...process.argv.slice(2)], { stdio: "inherit" });

if (result.error) {
  process.stderr.write(`davinci-resolve-cli: ${result.error.message}\n`);
  process.exit(1);
}
if (result.signal) {
  process.kill(process.pid, result.signal);
}
process.exit(result.status ?? 1);
