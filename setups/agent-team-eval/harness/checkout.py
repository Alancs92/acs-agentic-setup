"""A fresh checkout for one run, with no history after the task and no way back to the source.

The checkout is not a clone. A clone would bring every later commit, and later commits hold
the fixes made after the review, which is the answer. Instead:

  1. `git init` an empty repository (no templates, so no hooks from the owner's setup).
  2. Fetch only the task's head and base refs into local branches `review` and `base`.
  3. Check out `review`.
  4. Delete `.git/FETCH_HEAD` and `.git/logs/`, which name the source path.
  5. Add `.claude/agents/` to `.git/info/exclude` (kept from when teammate definitions
     were written there; they now go in by `--agents`).

No remote is ever added. The harness writes `git diff base...review` into the run dir
(`write_change`); the run reads it there, since it has no shell (ADR 0004).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Mapping

REVIEW_BRANCH = "review"
BASE_BRANCH = "base"
EXCLUDED = (".claude/agents/",)


class CheckoutError(Exception):
    """The checkout could not be made. The message carries git's reason."""


def make_checkout(
    repo: str | Path,
    head_ref: str,
    base_ref: str,
    dest: str | Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Make the run's checkout at `dest` and return its path. `dest` must be new or empty."""
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise CheckoutError(f"checkout path {dest} is not empty; every run needs a fresh one")
    dest.mkdir(parents=True, exist_ok=True)

    _git(dest, env, "init", "-q", "--template=", "-b", "ate-init")
    _git(
        dest,
        env,
        "fetch",
        "-q",
        "--no-tags",
        "--no-write-fetch-head",
        str(repo),
        f"{head_ref}:refs/heads/{REVIEW_BRANCH}",
        f"{base_ref}:refs/heads/{BASE_BRANCH}",
    )
    _git(dest, env, "checkout", "-q", REVIEW_BRANCH)

    git_dir = dest / ".git"
    (git_dir / "FETCH_HEAD").unlink(missing_ok=True)
    shutil.rmtree(git_dir / "logs", ignore_errors=True)
    info = git_dir / "info"
    info.mkdir(exist_ok=True)
    with open(info / "exclude", "a") as exclude:
        exclude.writelines(f"{pattern}\n" for pattern in EXCLUDED)
    return dest


CHANGE_FILE = "change.diff"
CHANGED_FILES = "changed-files.txt"


def write_change(checkout: str | Path, out_dir: str | Path, *, env: Mapping[str, str] | None = None) -> None:
    """Write `git diff base...review` to <out_dir>/change.diff and its `--stat` to
    <out_dir>/changed-files.txt, as the owner, before the run starts: the run has no shell,
    so it reads the change from these files (ADR 0004). No external diff or textconv
    program of the owner's git config runs."""
    flags = ("--no-ext-diff", "--no-textconv", "--no-color")
    span = f"{BASE_BRANCH}...{REVIEW_BRANCH}"
    for name, extra in ((CHANGE_FILE, ()), (CHANGED_FILES, ("--stat=200",))):
        proc = subprocess.run(["git", *HARDENED_CONFIG, "-C", str(checkout), "diff", *flags, *extra, span],
                              env=git_env(env), capture_output=True)
        if proc.returncode != 0:
            raise CheckoutError(f"git diff failed: {proc.stderr.decode(errors='replace').strip()}")
        Path(out_dir, name).write_bytes(proc.stdout)


def remove_checkout(dest: str | Path) -> None:
    """Delete a run's checkout. Missing is fine."""
    shutil.rmtree(dest, ignore_errors=True)


HARDENED_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_LFS_SKIP_SMUDGE": "1",
                "GIT_TERMINAL_PROMPT": "0"}
HARDENED_CONFIG = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
"""The harness's own git on the reviewed checkout runs outside the sandbox, on files the
reviewed repo controls, so the owner's global and system git config are left out: no smudge
filter (git-lfs would read the repo's .lfsconfig), external diff, textconv, fsmonitor or
hooks path of theirs runs (review 5, N6). The run's own session gets the same protections
in its environment (launch.credential_env: GIT_CONFIG_GLOBAL, GIT_CONFIG_NOSYSTEM,
GIT_TERMINAL_PROMPT, GIT_LFS_SKIP_SMUDGE, and fsmonitor and hooksPath through
GIT_CONFIG_COUNT), and its profile denies writes to the checkout's .git (review 6, S4)."""


def git_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """The environment for the harness's git: the caller's, without any GIT_* variable (one
    could add config, point at another repo, exec path or attribute source: review 6, N3),
    plus HARDENED_ENV."""
    base = os.environ if env is None else env
    return {**{k: v for k, v in base.items() if not k.startswith("GIT_")}, **HARDENED_ENV}


def _git(cwd: Path, env: Mapping[str, str] | None, *args: str) -> None:
    proc = subprocess.run(
        ["git", *HARDENED_CONFIG, "-C", str(cwd), *args],
        env=git_env(env),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise CheckoutError(f"git {args[0]} failed: {proc.stderr.strip() or proc.stdout.strip()}")
