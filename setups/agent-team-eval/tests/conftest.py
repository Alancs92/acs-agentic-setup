"""Shared test helpers. No network, no real model, no real `claude`."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SETUP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = Path(
    subprocess.run(
        ["git", "-C", str(SETUP_DIR), "rev-parse", "--show-toplevel"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
).resolve()

MINIMAL_CONFIG = """\
data_dir = "{data_dir}"

[logins.personal]
config_dir = "~/claude-personal"
classes = ["public", "personal"]
"""


@pytest.fixture
def write_config(tmp_path):
    """Write a config file and return its path. `body` is TOML; `{data_dir}` is filled in."""

    def _write(body: str = MINIMAL_CONFIG, data_dir: Path | str | None = None) -> Path:
        path = tmp_path / "config.toml"
        path.write_text(body.replace("{data_dir}", str(data_dir or tmp_path / "data")))
        return path

    return _write


@pytest.fixture
def git_env(tmp_path):
    """Environment for git in a temp repo: no global or system config, no inherited GIT_* state."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
        HOME=str(tmp_path / "home"),
    )
    return env
