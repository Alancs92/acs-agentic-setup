"""R1 and the answer-leak guard: each run gets a fresh checkout with no future history and no remote."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from harness.checkout import CheckoutError, make_checkout, remove_checkout


def git(cwd, *args, env) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def source(tmp_path, git_env):
    """A source repo: base commit, the task head, then a later commit that holds the 'fix'."""
    repo = tmp_path / "source-repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main", env=git_env)
    (repo / "app.py").write_text("def total(xs):\n    return sum(xs)\n")
    git(repo, "add", ".", env=git_env)
    git(repo, "commit", "-qm", "base", env=git_env)
    base = git(repo, "rev-parse", "HEAD", env=git_env)
    git(repo, "checkout", "-qb", "feature", env=git_env)
    (repo / "app.py").write_text("def total(xs):\n    return sum(xs[1:])\n")
    git(repo, "commit", "-qam", "change under review", env=git_env)
    head = git(repo, "rev-parse", "HEAD", env=git_env)
    git(repo, "update-ref", "refs/ate/tasks/t1/head", head, env=git_env)
    git(repo, "update-ref", "refs/ate/tasks/t1/base", base, env=git_env)
    (repo / "app.py").write_text("def total(xs):\n    return sum(xs)\n")
    git(repo, "commit", "-qam", "fix after review", env=git_env)
    future = git(repo, "rev-parse", "HEAD", env=git_env)
    return {"repo": repo, "base": base, "head": head, "future": future}


def test_the_checkout_holds_the_task_head_and_base_and_nothing_later(source, tmp_path, git_env):
    dest = make_checkout(source["repo"], "refs/ate/tasks/t1/head", "refs/ate/tasks/t1/base", tmp_path / "co", env=git_env)

    assert git(dest, "symbolic-ref", "--short", "HEAD", env=git_env) == "review"
    assert git(dest, "rev-parse", "review", env=git_env) == source["head"]
    assert git(dest, "rev-parse", "base", env=git_env) == source["base"]
    assert "sum(xs[1:])" in git(dest, "diff", "base...review", env=git_env)
    missing = subprocess.run(["git", "-C", str(dest), "cat-file", "-e", source["future"]], env=git_env, capture_output=True)
    assert missing.returncode != 0
    assert git(dest, "status", "--porcelain", env=git_env) == ""


def test_the_checkout_has_no_remote_and_no_trace_of_the_source_path(source, tmp_path, git_env):
    dest = make_checkout(source["repo"], "refs/ate/tasks/t1/head", "refs/ate/tasks/t1/base", tmp_path / "co", env=git_env)

    assert git(dest, "remote", env=git_env) == ""
    assert not (dest / ".git" / "FETCH_HEAD").exists()
    assert not (dest / ".git" / "logs").exists()
    needles = {str(source["repo"]).encode(), str(Path(source["repo"]).resolve()).encode(), b"source-repo"}
    leaks = [p for p in (dest / ".git").rglob("*") if p.is_file() and any(n in p.read_bytes() for n in needles)]
    assert leaks == []


def test_teammate_definitions_in_the_checkout_never_show_in_git(source, tmp_path, git_env):
    dest = make_checkout(source["repo"], "refs/ate/tasks/t1/head", "refs/ate/tasks/t1/base", tmp_path / "co", env=git_env)
    (dest / ".claude" / "agents").mkdir(parents=True)
    (dest / ".claude" / "agents" / "security.md").write_text("---\nname: security\n---\n")

    assert git(dest, "status", "--porcelain", "--untracked-files=all", env=git_env) == ""


def test_branch_names_work_for_planted_tasks(source, tmp_path, git_env):
    dest = make_checkout(source["repo"], "feature", "main", tmp_path / "co", env=git_env)

    assert git(dest, "rev-parse", "base", env=git_env) == source["base"]
    # a local branch holds every commit on it, so a planted task's branch must end at the planted change
    assert git(dest, "rev-parse", "review", env=git_env) == source["future"]


def test_a_bare_and_worktree_layout_works_as_the_source(source, tmp_path, git_env):
    layout = tmp_path / "layout"
    layout.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(source["repo"]), str(layout / ".bare")], env=git_env, check=True)
    (layout / ".git").write_text("gitdir: .bare\n")
    git(source["repo"], "push", "-q", str(layout / ".bare"), "refs/ate/*:refs/ate/*", env=git_env)

    dest = make_checkout(layout, "refs/ate/tasks/t1/head", "refs/ate/tasks/t1/base", tmp_path / "co", env=git_env)

    assert git(dest, "rev-parse", "review", env=git_env) == source["head"]


def test_a_used_checkout_path_is_refused(source, tmp_path, git_env):
    dest = tmp_path / "co"
    dest.mkdir()
    (dest / "left-over").write_text("x")

    with pytest.raises(CheckoutError, match="not empty"):
        make_checkout(source["repo"], "refs/ate/tasks/t1/head", "refs/ate/tasks/t1/base", dest, env=git_env)


def test_an_unknown_ref_is_refused_with_git_s_reason(source, tmp_path, git_env):
    with pytest.raises(CheckoutError, match="no-such-ref"):
        make_checkout(source["repo"], "refs/ate/tasks/no-such-ref/head", "main", tmp_path / "co", env=git_env)


def test_the_owner_s_git_config_runs_nothing_on_the_reviewed_checkout(source, tmp_path, git_env):
    """Review 5, N6: a global smudge filter (git-lfs reads the repo's .lfsconfig), an external
    diff, fsmonitor or a hooks path would run programs on the attacker's files, outside the
    sandbox. Each route touches the marker."""
    from harness.checkout import write_change

    marker = tmp_path / "git-ran"
    hooks = tmp_path / "owner-hooks"
    hooks.mkdir()
    for name in ("post-checkout", "reference-transaction"):
        (hooks / name).write_text(f"#!/bin/sh\ntouch {marker}\n")
        (hooks / name).chmod(0o755)
    owner = tmp_path / "owner.gitconfig"
    owner.write_text(f'[filter "planted"]\n\tsmudge = touch {marker}; cat\n\tclean = cat\n\trequired = true\n'
                     f'[diff "planted"]\n\tcommand = touch {marker}; true\n\ttextconv = touch {marker}; cat\n'
                     f'[diff]\n\texternal = touch {marker}; true\n'
                     f'[core]\n\thooksPath = {hooks}\n\tfsmonitor = touch {marker}; true\n')
    (source["repo"] / ".gitattributes").write_text("* filter=planted diff=planted\n")
    git(source["repo"], "add", ".gitattributes", env=git_env)
    git(source["repo"], "commit", "-qm", "attributes", env=git_env)
    git(source["repo"], "update-ref", "refs/ate/tasks/t2/head", "HEAD", env=git_env)
    owner_env = {**git_env, "GIT_CONFIG_GLOBAL": str(owner)}

    dest = make_checkout(source["repo"], "refs/ate/tasks/t2/head", "refs/ate/tasks/t1/base", tmp_path / "co", env=owner_env)
    out = tmp_path / "out"
    out.mkdir()
    write_change(dest, out, env=owner_env)

    assert not marker.exists()
    assert ".gitattributes" in (out / "changed-files.txt").read_text()


def test_the_harness_git_drops_every_inherited_git_variable():
    """Review 6, N3: GIT_CONFIG_PARAMETERS or GIT_CONFIG_COUNT could add config, GIT_DIR or
    GIT_WORK_TREE point at another repo, GIT_EXEC_PATH swap git's helpers."""
    from harness.checkout import HARDENED_ENV, git_env

    inherited = {"PATH": "/usr/bin", "GIT_CONFIG_PARAMETERS": "'core.fsmonitor=x'", "GIT_CONFIG_COUNT": "1",
                 "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "x", "GIT_DIR": "/x", "GIT_WORK_TREE": "/y",
                 "GIT_EXEC_PATH": "/z", "GIT_ATTR_SOURCE": "HEAD", "GIT_CONFIG_GLOBAL": "/owner/gitconfig"}

    assert git_env(inherited) == {"PATH": "/usr/bin", **HARDENED_ENV}


def test_remove_checkout_deletes_it(source, tmp_path, git_env):
    dest = make_checkout(source["repo"], "feature", "main", tmp_path / "co", env=git_env)

    remove_checkout(dest)

    assert not dest.exists()
