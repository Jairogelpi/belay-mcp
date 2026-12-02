"""Verify the npm wrapper before publishing it to a registry."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

NPM_DIR = Path(__file__).parents[2] / "npm"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is not installed")


def test_python_discovery_skips_interpreters_below_supported_version() -> None:
    assert NODE is not None
    script = """
        const assert = require("node:assert/strict");
        const calls = [];
        require("node:child_process").spawnSync = (command) => {
            calls.push(command);
            return { status: 0, stdout: calls.length === 1 ? "Python 3.11.9" : "Python 3.12.1" };
        };
        const { findPython } = require("./scripts/find-python.js");
        assert.equal(findPython(), calls[1]);
        assert.equal(calls.length, 2);
    """
    result = subprocess.run(
        [NODE, "-e", script], cwd=NPM_DIR, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(os.name != "posix", reason="uses POSIX shell and executable bits")
def test_wrapper_uses_python_even_when_another_belay_is_on_path(tmp_path: Path) -> None:
    assert NODE is not None
    other_belay = tmp_path / "belay"
    other_belay.write_text("#!/bin/sh\nexit 37\n", encoding="utf-8")
    other_belay.chmod(0o700)
    python = tmp_path / "python3"
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    python.chmod(0o700)

    result = subprocess.run(
        [NODE, str(NPM_DIR / "bin" / "belay.js"), "--help"],
        cwd=tmp_path,
        env={**os.environ, "PATH": os.pathsep.join([str(tmp_path), os.defpath])},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "safe, reversible tool execution" in result.stdout
