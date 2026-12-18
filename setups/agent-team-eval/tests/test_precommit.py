"""R3: the pre-commit hook rejects staged evaluation data and names the path.

Each test makes a throwaway git repository, installs the hook, stages files and runs a
real `git commit`.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import SETUP_DIR

HOOK = SETUP_DIR / "hooks" / "pre-commit"
INSTALL = SETUP_DIR / "hooks" / "install.sh"
SETUP = "setups/agent-team-eval"


@pytest.fixture
def repo(tmp_path, git_env):
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True, env=git_env)
    hooks = root / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    shutil.copy(HOOK, hooks / "pre-commit")
    (hooks / "pre-commit").chmod(0o755)
    return root


def git(repo: Path, env: dict, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)


def stage(repo: Path, env: dict, *paths: str) -> None:
    for rel in paths:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic\n")
    assert git(repo, env, "add", "--", *paths).returncode == 0


@pytest.mark.parametrize(
    "path",
    [
        f"{SETUP}/tasks/x.json",
        f"{SETUP}/runs/run-1/result.json",
        f"{SETUP}/tests/fixtures/runs/events.jsonl",
        f"{SETUP}/data/tasks/set-1/set.json",
        f"{SETUP}/checkouts/run-1/main.py",
        f"{SETUP}/data/rounds/r1/state.json",
        "tasks/x.json",
        "runs/run-1/result.json",
        "setups/other-setup/tasks/todo.md",
        "notes/change.diff",
        "fix.patch",
        "deep/nested/UPPER.PATCH",
        f"{SETUP}/runs/run 1/result.json",
        "my notes/review fix.diff",
    ],
)
def test_a_commit_with_evaluation_data_is_rejected_and_names_the_path(repo, git_env, path):
    stage(repo, git_env, "README.md", path)

    result = git(repo, git_env, "commit", "-q", "-m", "try")

    assert result.returncode != 0
    assert path in result.stderr
    assert "README.md" not in result.stderr
    assert git(repo, git_env, "rev-parse", "--verify", "-q", "HEAD").returncode != 0, "nothing was committed"


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        f"{SETUP}/harness/round.py",
        f"{SETUP}/tests/test_tasks.py",
        f"{SETUP}/architectures/a-solo/brief.md",
        "docs/patches.md",
        "docs/diff.md",
        "docs/my tasks.md",
        "setups/other-setup/checkouts/notes.md",
        "setups/other-setup/rounds/notes.md",
        f"{SETUP}/harness/rounds.py",
    ],
)
def test_a_commit_without_evaluation_data_is_accepted(repo, git_env, path):
    stage(repo, git_env, path)

    result = git(repo, git_env, "commit", "-q", "-m", "ok")

    assert result.returncode == 0, result.stderr


def test_every_offending_path_is_named(repo, git_env):
    stage(repo, git_env, f"{SETUP}/tasks/a.json", f"{SETUP}/runs/b.json", "c.diff")

    result = git(repo, git_env, "commit", "-q", "-m", "try")

    assert result.returncode != 0
    for path in (f"{SETUP}/tasks/a.json", f"{SETUP}/runs/b.json", "c.diff"):
        assert path in result.stderr


def test_deleting_a_leaked_file_is_allowed(repo, git_env):
    stage(repo, git_env, "leak.diff")
    assert git(repo, git_env, "commit", "-q", "--no-verify", "-m", "leak").returncode == 0

    assert git(repo, git_env, "rm", "-q", "leak.diff").returncode == 0
    result = git(repo, git_env, "commit", "-q", "-m", "remove leak")

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("target", [f"{SETUP}/tasks/notes.md", "tasks/notes.md", "old.diff"])
def test_renaming_a_file_into_a_blocked_path_is_rejected(repo, git_env, target):
    stage(repo, git_env, "notes.md")
    assert git(repo, git_env, "commit", "-q", "-m", "first").returncode == 0
    (repo / target).parent.mkdir(parents=True, exist_ok=True)
    assert git(repo, git_env, "mv", "notes.md", target).returncode == 0

    result = git(repo, git_env, "commit", "-q", "-m", "rename")

    assert result.returncode != 0
    assert target in result.stderr


def test_the_hook_still_works_when_git_dir_is_set_from_outside(repo, git_env, tmp_path):
    stage(repo, git_env, "tasks/x.json")
    env = dict(git_env, GIT_DIR=str(repo / ".git"), GIT_WORK_TREE=str(repo))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    result = subprocess.run(["git", "commit", "-q", "-m", "try"], cwd=elsewhere, capture_output=True, text=True, env=env)

    assert result.returncode != 0
    assert "tasks/x.json" in result.stderr


# install.sh: puts a shim in the hooks dir that runs the current worktree's copy of the hook.


def run_install(repo: Path, env: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", str(INSTALL)], cwd=repo, capture_output=True, text=True, env=env)


@pytest.fixture
def unhooked_repo(tmp_path, git_env):
    """A repo with no hooks installed that carries its own copy of the hook, like this one."""
    root = tmp_path / "plain"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True, env=git_env)
    shutil.rmtree(root / ".git" / "hooks", ignore_errors=True)
    copy = root / SETUP / "hooks" / "pre-commit"
    copy.parent.mkdir(parents=True)
    shutil.copy(HOOK, copy)
    return root


def test_install_wires_the_hook_so_a_staged_task_is_rejected(unhooked_repo, git_env):
    assert run_install(unhooked_repo, git_env).returncode == 0
    stage(unhooked_repo, git_env, f"{SETUP}/tasks/x.json")

    result = git(unhooked_repo, git_env, "commit", "-q", "-m", "try")

    assert result.returncode != 0
    assert f"{SETUP}/tasks/x.json" in result.stderr


def test_install_twice_is_a_no_op(unhooked_repo, git_env):
    assert run_install(unhooked_repo, git_env).returncode == 0
    second = run_install(unhooked_repo, git_env)

    assert second.returncode == 0
    assert "already installed" in second.stdout


def test_install_refuses_to_overwrite_a_different_hook(unhooked_repo, git_env):
    hooks = unhooked_repo / ".git" / "hooks"
    hooks.mkdir()
    existing = hooks / "pre-commit"
    existing.write_text("#!/bin/sh\necho mine\n")

    result = run_install(unhooked_repo, git_env)

    assert result.returncode != 0
    assert str(existing.name) in result.stderr
    assert existing.read_text() == "#!/bin/sh\necho mine\n"


def test_install_from_a_linked_worktree_guards_every_worktree(unhooked_repo, git_env, tmp_path):
    assert git(unhooked_repo, git_env, "add", "--", f"{SETUP}/hooks/pre-commit").returncode == 0
    assert git(unhooked_repo, git_env, "commit", "-q", "-m", "hook").returncode == 0
    linked = tmp_path / "linked"
    assert git(unhooked_repo, git_env, "worktree", "add", "-q", "-b", "other", str(linked)).returncode == 0

    installed = run_install(linked, git_env)

    assert installed.returncode == 0, installed.stderr
    for tree in (linked, unhooked_repo):
        stage(tree, git_env, "runs/r.json")
        result = git(tree, git_env, "commit", "-q", "-m", "try")
        assert result.returncode != 0, tree
        assert "runs/r.json" in result.stderr
