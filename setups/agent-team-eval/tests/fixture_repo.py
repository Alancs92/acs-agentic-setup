"""Synthetic git repositories for the task-set tests. Local paths only: no network.

`upstream` plays the hosted repository: it has `main` and, per pull request, a branch and a
`refs/pull/<n>/head` ref. The work repository is a bare `--no-local` clone of it, like the
owner's bare + worktree layout, so a pull request head can be missing locally until fetched.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


def isolation(home: Path) -> dict[str, str]:
    """Variables that make git ignore the user's own config (same as conftest's git_env)."""
    return {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "HOME": str(home),
    }


@pytest.fixture
def isolated_git(monkeypatch, tmp_path):
    """Make every git call in the process (the harness's too) ignore the user's git config."""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    for key, value in isolation(tmp_path / "home").items():
        monkeypatch.setenv(key, value)


# Who wrote a pull request's head commit, and when: unlike the test's own git identity, so a
# test can tell a copied identity from the default one.
PR_IDENTITY = {
    "GIT_AUTHOR_NAME": "Pat Example",
    "GIT_AUTHOR_EMAIL": "pat@example.invalid",
    "GIT_AUTHOR_DATE": "2026-10-01T10:00:00+11:00",
    "GIT_COMMITTER_NAME": "Hosted Example",
    "GIT_COMMITTER_EMAIL": "hosted@example.invalid",
    "GIT_COMMITTER_DATE": "2026-10-02T09:30:00+11:00",
}


def git(repo: Path, *args: str, input: str | None = None, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], input=input, capture_output=True, text=True, env={**os.environ, **(env or {})}
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def git_ok(repo: Path, *args: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True).returncode == 0


def make_upstream(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    commit_files(path, files or {"src/app.py": "def add(a, b):\n    return a + b\n"}, "Initial version")
    return path


def commit_files(repo: Path, files: dict[str, str], message: str, env: dict[str, str] | None = None) -> str:
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        git(repo, "add", name)
    git(repo, "commit", "-q", "-m", message, env=env)
    return git(repo, "rev-parse", "HEAD")


def add_pull_request(upstream: Path, number: int, files: dict[str, str]) -> tuple[str, str]:
    """Branch from main, commit `files`, publish it only as refs/pull/<n>/head (the branch is
    deleted, as after a merge). Returns (base, head)."""
    base = git(upstream, "rev-parse", "main")
    git(upstream, "checkout", "-q", "-b", f"pr-{number}", "main")
    head = commit_files(upstream, files, f"Change {number}", env=PR_IDENTITY)
    git(upstream, "update-ref", f"refs/pull/{number}/head", head)
    git(upstream, "checkout", "-q", "main")
    git(upstream, "branch", "-q", "-D", f"pr-{number}")
    return base, head


def clone_work_repo(upstream: Path, dest: Path) -> Path:
    """A bare clone that copies only the objects its branches reach."""
    subprocess.run(["git", "clone", "-q", "--bare", "--no-local", str(upstream), str(dest)], check=True)
    return dest
