"""A fresh checkout for one run, with no history after the task and no way back to the source.

The checkout is not a clone. A clone would bring every later commit, and later commits hold
the fixes made after the review, which is the answer. Instead:

  1. `git init` an empty repository (no templates, so no hooks from the owner's setup).
  2. Fetch only the task's head and base refs into local branches `review` and `base`.
  3. Check out `review`.
  4. Delete `.git/FETCH_HEAD` and `.git/logs/`, which name the source path.
  5. Add `.claude/agents/` to `.git/info/exclude`, so teammate definitions written there
     never show in `git status` or the diff under review.

No remote is ever added. The agent reviews `git diff base...review`.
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


def remove_checkout(dest: str | Path) -> None:
    """Delete a run's checkout. Missing is fine."""
    shutil.rmtree(dest, ignore_errors=True)


def _git(cwd: Path, env: Mapping[str, str] | None, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=dict(os.environ if env is None else env),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise CheckoutError(f"git {args[0]} failed: {proc.stderr.strip() or proc.stdout.strip()}")
