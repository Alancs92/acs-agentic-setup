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


def test_remove_checkout_deletes_it(source, tmp_path, git_env):
    dest = make_checkout(source["repo"], "feature", "main", tmp_path / "co", env=git_env)

    remove_checkout(dest)

    assert not dest.exists()
