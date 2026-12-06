#!/usr/bin/env node

import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PACKAGE_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

function resolvePython() {
  const isWin = process.platform === "win32";
  const venvRel = isWin ? ["Scripts", "python.exe"] : ["bin", "python"];
  const candidates = [
    process.env.DAVINCI_RESOLVE_CLI_PYTHON,
    process.env.DAVINCI_RESOLVE_MCP_PYTHON,
    path.join(PACKAGE_ROOT, "venv", ...venvRel),
    path.join(PACKAGE_ROOT, ".venv", ...venvRel),
    isWin ? "python" : "python3",
  ].filter(Boolean);

  for (const candidate of candidates) {
    if (candidate === "python3" || candidate === "python" || fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return isWin ? "python" : "python3";
}

const pythonBin = resolvePython();
const existingPyPath = process.env.PYTHONPATH || "";
const pythonPath = existingPyPath ? `${PACKAGE_ROOT}${path.delimiter}${existingPyPath}` : PACKAGE_ROOT;

const res = spawnSync(pythonBin, ["-m", "src.cli", ...process.argv.slice(2)], {
  stdio: "inherit",
  env: {
    ...process.env,
    PYTHONPATH: pythonPath,
  },
});

if (res.error) {
  process.stderr.write(`davinci-resolve-cli error: ${res.error.message}\n`);
  process.exit(1);
}
process.exit(res.status ?? 1);
