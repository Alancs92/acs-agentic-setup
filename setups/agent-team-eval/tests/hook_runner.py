"""Run a hook script the way Claude Code does: hook event JSON on stdin, decision on stdout.

`in_process=True` (the default) calls the script's `main(argv)` with stdin and stdout
swapped, which keeps the many guard cases fast. `in_process=False` starts a real Python
process on the file, which is what Claude Code does; a few tests per hook use it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from conftest import SETUP_DIR

HOOKS_DIR = SETUP_DIR / "harness" / "hooks"


@lru_cache(maxsize=None)
def _load(script: str):
    path = HOOKS_DIR / script
    spec = importlib.util.spec_from_file_location(f"_hook_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_hook(script: str, argv: list[str], stdin: str, *, in_process: bool = True) -> tuple[int, str]:
    """Return (exit code, stdout)."""
    if not in_process:
        proc = subprocess.run(
            [sys.executable, "-E", "-s", str(HOOKS_DIR / script), *argv],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert not proc.stderr, proc.stderr
        return proc.returncode, proc.stdout
    out = io.StringIO()
    old_stdin = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        with contextlib.redirect_stdout(out):
            code = _load(script).main(argv)
    finally:
        sys.stdin = old_stdin
    return code, out.getvalue()


def hook_dir() -> Path:
    return HOOKS_DIR
