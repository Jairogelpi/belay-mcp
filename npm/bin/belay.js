#!/usr/bin/env node
"use strict";

const { spawnSync } = require("node:child_process");
const { findPython } = require("../scripts/find-python.js");

const python = findPython();
if (!python) {
  console.error(
    "belay-mcp: no Python 3.12+ interpreter found on PATH. " +
    "Install Python (https://python.org), then `pip install belay-mcp`."
  );
  process.exit(1);
}

// Use the interpreter selected by postinstall. The npm bin itself can
// appear on PATH as "belay", so resolving it by name can recurse.
const result = spawnSync(
  python,
  ["-P", "-m", "belay.cli.main", ...process.argv.slice(2)],
  { stdio: "inherit" }
);

if (result.error) {
  console.error(
    "belay-mcp: failed to launch (" + result.error.message + "). " +
    "Try: pip install belay-mcp"
  );
  process.exit(1);
}
process.exit(result.status === null ? 1 : result.status);
