"""The mark and move keys of the nvim plugin (ADR-068): `todonauta_keys`, run for real in a headless nvim.

The cases are `tests/nvim_todo_keys_spec.lua`, one nvim for all of them (a case is a few milliseconds, an nvim start 50): each
key on each shape a project list comes in, the pure functions that read a list, the repeat, the prefix setting, the response
form, and a stand-in for the optional `todo_merge` module. This file starts it and shows what it printed when it fails.
Skipped without nvim.
"""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("nvim") is None, reason="needs nvim")

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "tests" / "nvim_todo_keys_spec.lua"
PLUGIN = ROOT / "src" / "todonauta" / "nvim"


def run_spec(tmp_path, **extra_env):
    env = {k: v for k, v in os.environ.items() if k not in ("XDG_CONFIG_HOME", "TN_ASK_KEYS", "TN_ASK_SPLIT")}
    # the user's config and plugins must not leak in (--clean), nor vim-repeat: the spec brings its own stand-in
    env.update({
        "TN_NVIM_DIR": str(PLUGIN),
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PYTHONPATH": str(ROOT / "src"),
        **extra_env,
    })
    return subprocess.run(
        ["nvim", "--headless", "--clean", "-l", str(SPEC)],
        capture_output=True, text=True, env=env, timeout=300, stdin=subprocess.DEVNULL,
    )


def test_the_keys_pass_their_spec(tmp_path):
    done = run_spec(tmp_path, TN_TODO=f"{shlex.quote(sys.executable)} -m todonauta todo")
    output = done.stdout + done.stderr
    assert done.returncode == 0, output
    assert " 0 failed" in output, output
    assert " passed" in output, output
