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

PINNED_CLAUDE_DIR = Path.home() / ".local" / "share" / "agent-team-eval-claude"
"""Where the owner keeps a hard link to each verified claude (README, Updating Claude Code)."""


def real_claude() -> Path:
    """The real claude the live tests run: $ATE_CLAUDE_BIN, else the verified version as the
    owner pinned it, else the installer's copy of that version, else ~/.local/bin/claude. So an
    auto-update leaves the suite on the version runs use, and a new version is tested on
    purpose (ATE_CLAUDE_BIN=<its binary>)."""
    from harness.config import VERIFIED_CLAUDE_VERSION

    if os.environ.get("ATE_CLAUDE_BIN"):
        return Path(os.environ["ATE_CLAUDE_BIN"]).expanduser()
    candidates = (PINNED_CLAUDE_DIR / VERIFIED_CLAUDE_VERSION,
                  Path.home() / ".local" / "share" / "claude" / "versions" / VERIFIED_CLAUDE_VERSION)
    return next((c for c in candidates if c.exists()), Path.home() / ".local" / "bin" / "claude")


REAL_CLAUDE = real_claude()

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
