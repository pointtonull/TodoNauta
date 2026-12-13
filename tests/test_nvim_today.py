"""`,mtt` of the nvim plugin (ADR-068): `todonauta_today`, run for real in a headless nvim.

The cases are `tests/nvim_todo_today_spec.lua`, one nvim for all of them. Some answer `tn todo` through the module's `system`
seam (the steps, the note, the dedupe, the sort lock, how a sort ends); the last ones run the real `python -m todonauta todo` in
a throwaway HOME with a sorter of their own, so the phrases the note reads are the ones the verbs print and a waiting sorter
shows the lock and the edits-win rerun with a real process. This file starts it and shows what it printed when it fails.
Skipped without nvim.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("nvim") is None, reason="needs nvim")

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "tests" / "nvim_todo_today_spec.lua"
PLUGIN = ROOT / "src" / "todonauta" / "nvim"


def run_spec(tmp_path, **extra_env):
    env = {k: v for k, v in os.environ.items() if k not in ("XDG_CONFIG_HOME", "TN_ASK_KEYS", "TN_ASK_SPLIT")}
    home = tmp_path / "home"
    home.mkdir()
    # the user's config and plugins must not leak in (--clean); the list's own state and the similar-task check stay in the sandbox
    env.update({
        "TN_NVIM_DIR": str(PLUGIN),
        "TN_PYTHON": sys.executable,
        "HOME": str(home),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PTODO_STATE_DIR": str(tmp_path / "todo-state"),
        "PTODO_SIMILAR": "off",
        "PYTHONPATH": str(ROOT / "src"),
        **extra_env,
    })
    return subprocess.run(
        ["nvim", "--headless", "--clean", "-l", str(SPEC)],
        capture_output=True, text=True, env=env, timeout=300, stdin=subprocess.DEVNULL,
    )


def test_the_today_key_passes_its_spec(tmp_path):
    done = run_spec(tmp_path)
    output = done.stdout + done.stderr
    assert done.returncode == 0, output
    assert " 0 failed" in output, output
    assert " passed" in output, output
