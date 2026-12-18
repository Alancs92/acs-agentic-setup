"""Plant a bug in a finished pull request, on a local branch with no upstream (R6).

`plant` takes a source repository, the pull request's base and head, and a bug patch. It
makes one squashed commit whose tree is the head plus the bug and whose parent is the
merge base of base and head, so `git diff <base>..eval/<id>` shows the PR change and the
bug and nothing else. The commit copies the PR head commit's author, committer, both dates
and subject, so it looks like the PR's own last commit and never mentions the bug. History
before the branch point is the repository's own. (It is still one commit where a real PR
may have several.) The branch stays local, so the copied identity never leaves the machine.

It uses git plumbing and a temporary index only. It never checks out a branch or touches a
working tree, so it works on a bare repository and on the owner's bare + worktree layout.
It never pushes, and it refuses a branch that would get an upstream.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

BRANCH_PREFIX = "eval/"
OPAQUE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
# What the planted commit copies from the PR head commit: git log format -> commit-tree env.
COPIED_FIELDS = (
    ("%an", "GIT_AUTHOR_NAME"),
    ("%ae", "GIT_AUTHOR_EMAIL"),
    ("%ad", "GIT_AUTHOR_DATE"),
    ("%cn", "GIT_COMMITTER_NAME"),
    ("%ce", "GIT_COMMITTER_EMAIL"),
    ("%cd", "GIT_COMMITTER_DATE"),
)

GitRunner = Callable[..., subprocess.CompletedProcess]
"""`git(repo, *args, input=None, env=None)`: run one git command in `repo`.

`env` holds extra variables on top of the process environment. Tests swap this runner to
watch or fake calls (a fetch, say) without touching the network."""


def run_git(repo: Path, *args: str, input: str | None = None, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=input,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )


class PlantError(Exception):
    """The bug could not be planted. Nothing was left behind in the repository."""


@dataclass(frozen=True)
class Planted:
    branch: str  # eval/<opaque-id>
    commit: str  # the squashed commit: base + PR change + bug
    base: str  # the merge base the commit sits on


def plant(
    repo: Path,
    *,
    base_ref: str,
    head_ref: str,
    bug_patch: str,
    opaque_id: str,
    git: GitRunner = run_git,
) -> Planted:
    """Make `eval/<opaque_id>` = one commit on merge-base(base, head) with head's tree plus the bug."""
    if not OPAQUE_ID.match(opaque_id or ""):
        raise PlantError(f"opaque id {opaque_id!r} must be letters, digits, '-' or '_'")
    branch = BRANCH_PREFIX + opaque_id
    ref = f"refs/heads/{branch}"

    if git(repo, "rev-parse", "--verify", "-q", ref).returncode == 0:
        raise PlantError(f"branch {branch} already exists; pick another id")
    # The opaque id is letters, digits, '-' and '_' only, so the branch name is regex-safe as is.
    upstream_config = git(repo, "config", "--get-regexp", rf"^branch\.{branch}\.(remote|merge)$")
    if upstream_config.returncode == 0:
        raise PlantError(f"branch {branch} would get an upstream: the repository config already sets one for it")

    head = _rev(git, repo, f"{head_ref}^{{commit}}", "head")
    base = _rev(git, repo, f"{base_ref}^{{commit}}", "base")
    merge_base = git(repo, "merge-base", base, head)
    if merge_base.returncode != 0:
        raise PlantError("base and head have no common history")
    merge_base_sha = merge_base.stdout.strip()

    with tempfile.TemporaryDirectory(prefix="ate-plant-") as tmp:
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _ok(git(repo, "read-tree", f"{head}^{{tree}}", env=index), "read the head tree")
        applied = git(repo, "apply", "--cached", "--recount", "-", input=bug_patch, env=index)
        if applied.returncode != 0:
            raise PlantError(f"the bug patch does not apply to the head: {applied.stderr.strip()}")
        tree = _ok(git(repo, "write-tree", env=index), "write the planted tree")

    identity, subject = _head_identity(git, repo, head)
    commit = _ok(git(repo, "commit-tree", tree, "-p", merge_base_sha, "-m", subject, env=identity), "make the commit")
    # An empty old value makes update-ref create the ref only if it does not exist yet.
    _ok(git(repo, "update-ref", "-m", "agent-team-eval plant", ref, commit, ""), f"create {branch}")

    if git(repo, "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}").returncode == 0:
        git(repo, "update-ref", "-d", ref, commit)
        raise PlantError(f"branch {branch} got an upstream, so it was deleted again")
    return Planted(branch=branch, commit=commit, base=merge_base_sha)


def _head_identity(git: GitRunner, repo: Path, head: str) -> tuple[dict[str, str], str]:
    """The head commit's author, committer and dates (raw, so time zones survive) and subject."""
    fmt = "%x00".join(field for field, _ in COPIED_FIELDS) + "%x00%s"
    values = _ok(git(repo, "log", "-1", "--date=raw", f"--format={fmt}", head), "read the head commit").split("\0")
    if len(values) != len(COPIED_FIELDS) + 1:
        raise PlantError("could not read the head commit's author, dates and subject")
    identity = {name: value for (_, name), value in zip(COPIED_FIELDS, values)}
    return identity, values[-1] or "Update"


def _rev(git: GitRunner, repo: Path, spec: str, what: str) -> str:
    result = git(repo, "rev-parse", "--verify", "-q", spec)
    if result.returncode != 0:
        raise PlantError(f"the {what} commit is not in the repository")
    return result.stdout.strip()


def _ok(result: subprocess.CompletedProcess, doing: str) -> str:
    if result.returncode != 0:
        raise PlantError(f"git could not {doing}: {result.stderr.strip()}")
    return result.stdout.strip()
