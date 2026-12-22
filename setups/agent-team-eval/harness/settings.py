"""The per-run settings.json passed to Claude Code with `--settings`.

It wires the run's hooks and status line, all pointing at scripts in harness/hooks/, with
the run's paths written into each command (not passed by environment variable):

  PreToolUse "*"               block_outward.py: outward writes, answer leaks, read guard,
                               no writes to the run's settings.json or events.jsonl, and
                               only the architecture's agents (--agent) started or messaged
  PreToolUse AskUserQuestion   unattended.py: first question auto-reply, second = stuck
  Stop                         unattended.py: records the stop, never blocks it
  Notification                 unattended.py: recorded; the watcher answers prompt ones
  UserPromptSubmit             unattended.py: notes the session as soon as it starts
  statusLine                   statusline.py: rate-limit snapshots, refreshed on a timer, saved
                               to <data_dir>/quota-snapshots/<run-id>.jsonl (outside the
                               run dir; the guard denies the data dir)

These are the only hooks a run gets: the run's config copy keeps none of the login's hooks
(launch.SETTINGS_KEPT; review 5, B1), and --setting-sources user keeps the reviewed
checkout's out.
"""

from __future__ import annotations

import glob
import os
import shlex
import sys
from pathlib import Path
from typing import Iterable

from harness.metrics import snapshots_path

HOOKS_DIR = Path(__file__).resolve().parent / "hooks"
STATUS_REFRESH_SECONDS = 30
HOOK_TIMEOUT_SECONDS = 30
"""Set on every hook. claude 2.1.353 lets a tool call through when its PreToolUse hook times
out (review 6, R-B), so the audit re-checks the guard's Agent and SendMessage rules."""
GUARD_FAIL_CLOSED = " || exit 2"
"""Appended to the guard's command: claude treats exit 2 as a block and any other non-zero
exit as a non-blocking error that lets the call through (R-B). With this, a Python that
cannot start or a guard that dies with any other code blocks the call."""
SESSION_STATE = ("projects", "tasks", "teams", "file-history", "plans", "todos", "history.jsonl")
"""What a config dir keeps about past sessions: transcripts, team and task lists, file
snapshots, plans, todos and the prompt history. A run may read none of it."""
PROTECTED = ("settings.json", "events.jsonl")
"""Run files no Write or Edit may touch: the run's hook wiring and its event log."""


def guarded_roots(
    *,
    home: Path,
    data_dir: Path,
    login_config_dir: Path,
    repos: Iterable[Path] = (),
    review_records: Iterable[str] = (),
) -> list[Path]:
    """Paths no run may read or write.

    The owner's repos and notes (~/repos), every configured work repository wherever it is,
    the folders that hold past review records (the known answers), the data dir (other runs
    and the task sets), and past session state (SESSION_STATE) in the login's and the default
    config dir. The run's own team under teams/ and tasks/ is let through by the guard.
    """
    roots = [home / "repos", *repos, *review_record_dirs(review_records, home=home), data_dir]
    roots += [config_dir / name for config_dir in (login_config_dir, home / ".claude") for name in SESSION_STATE]
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def team_roots(login_config_dir: Path, *, home: Path) -> list[Path]:
    """Where Claude Code keeps agent-team state: teams/ and tasks/ in both config dirs."""
    return [config_dir / name for config_dir in (login_config_dir, home / ".claude") for name in ("teams", "tasks")]


def review_record_dirs(globs: Iterable[str], *, home: Path) -> list[Path]:
    """The folders a review-records glob can reach: the part before its first wildcard.

    If that part is the home dir or above (for example `~/**/*.record.json`), guarding it
    would fence off everything, so the folders of the files it matches now are used instead.
    """
    dirs: list[Path] = []
    for pattern in globs:
        expanded = Path(os.path.expanduser(pattern.replace("~", str(home), 1) if pattern.startswith("~") else pattern))
        fixed: list[str] = []
        for part in expanded.parts:
            if any(ch in part for ch in "*?["):
                break
            fixed.append(part)
        prefix = Path(*fixed) if fixed else Path("/")
        if len(fixed) == len(expanded.parts):  # no wildcard: one file or folder
            prefix = prefix if prefix.is_dir() else prefix.parent
        if prefix == home or prefix in home.parents:
            found = sorted({Path(match).parent for match in glob.glob(str(expanded), recursive=True)})
        else:
            found = [prefix]
        dirs += [d for d in found if d not in dirs]
    return dirs


def build_settings(
    *,
    run_dir: Path,
    allow: list[Path],
    deny: list[Path],
    teams: list[Path] = (),
    home: Path | None = None,
    python: str | None = None,
    snapshots: Path | None = None,
    agents: Iterable[str] = (),
) -> dict:
    """Return the settings for one run. Paths under `deny` are guarded unless also under
    `allow`; `teams` are the teams/ and tasks/ dirs whose `session-<8>` entry is the run's own.
    `snapshots` is where the status line saves readings (default: metrics.snapshots_path).
    `agents` are the only agents the run may start or message (the guard's --agent)."""
    python = python or sys.executable
    home = home or Path.home()
    snapshots = snapshots or snapshots_path(run_dir)

    def command(script: str, *args: str | Path) -> str:
        return shlex.join([python, "-E", "-s", str(HOOKS_DIR / script), "--run-dir", str(run_dir), *map(str, args)])

    def hook(script: str, *args: str | Path, fail_closed: bool = False) -> list[dict]:
        text = command(script, *args) + (GUARD_FAIL_CLOSED if fail_closed else "")
        return [{"type": "command", "command": text, "timeout": HOOK_TIMEOUT_SECONDS}]

    guard_args: list[str | Path] = ["--home", home]
    for root in allow:
        guard_args += ["--allow", root]
    for root in deny:
        guard_args += ["--deny", root]
    for root in teams:
        guard_args += ["--team-root", root]
    for name in PROTECTED:
        guard_args += ["--protect", run_dir / name]
    for name in agents:
        guard_args += ["--agent", name]

    return {
        "hooks": {
            "PreToolUse": [
                {"matcher": "*", "hooks": hook("block_outward.py", *guard_args, fail_closed=True)},
                {"matcher": "AskUserQuestion", "hooks": hook("unattended.py")},
            ],
            "Stop": [{"hooks": hook("unattended.py")}],
            "Notification": [
                {"matcher": "permission_prompt|elicitation_dialog", "hooks": hook("unattended.py", "--notification", "prompt")},
                {"matcher": "idle_prompt", "hooks": hook("unattended.py", "--notification", "idle")},
            ],
            "UserPromptSubmit": [{"hooks": hook("unattended.py")}],
        },
        "statusLine": {
            "type": "command",
            "command": command("statusline.py", "--snapshots", snapshots),
            "refreshInterval": STATUS_REFRESH_SECONDS,
        },
    }
