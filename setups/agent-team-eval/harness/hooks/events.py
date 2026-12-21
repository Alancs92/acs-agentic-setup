"""The run's event log: one JSON object per line in <run dir>/events.jsonl.

Hook scripts run as plain files (`python <script>`), so this module is imported by them
from their own directory and by the harness as `harness.hooks.events`. Stdlib only.

Event kinds:
  session       first hook call seen from a session: its session_id and transcript_path
  blocked       a tool call the guard denied: rule, tool, detail. Also written by the
                harness's audit at the finish (source `audit`, rule `audit-refused` or
                `audit-ran`, outcome refused | ran): a call outside the run's tools, or one a
                rule refused (harness/tools.py)
  stop          a session ended its turn (never blocked; the watcher judges it)
  notification  Claude Code's notification: type prompt | idle (recorded only)
  interruption  the run needed someone: source ask (the hook replied) | stop (the watcher
                typed the reply after the run sat waiting) | prompt (the watcher dismissed a
                permission or input prompt and typed the reply)
  stuck         the run needed someone a second time, or hit its time limit: source
  startup-dialog  the watcher accepted a startup dialog (the folder trust prompt). Not an
                interruption: every run gets it, so it does not tell architectures apart.

Besides the log, each session's last tool call or prompt is kept as the modification time
of <run dir>/activity/<session id> (`touch_activity`, `activity_at`). The watcher uses it
to tell a lead that stopped and is waiting from one that went back to work.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import stat
import time
from pathlib import Path

AUTO_REPLY = "No one is available. Decide, state your assumption in the result, and continue."
EVENTS_FILE = "events.jsonl"
_LOCK_FILE = ".events.lock"
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def append(run_dir: str | Path, event: dict, *, now: float | None = None) -> dict:
    """Append one event with a timestamp. One write per line keeps parallel hooks from interleaving."""
    record = {"ts": time.time() if now is None else now, **event}
    line = json.dumps(record, sort_keys=True) + "\n"
    fd = os.open(Path(run_dir) / EVENTS_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)
    return record


def append_at(run_fd: int, event: dict, *, now: float | None = None) -> dict:
    """`append` for the harness after a run: relative to an fd on the run dir, never through a
    link. A link (or anything but a plain file) the run left as events.jsonl is removed, not
    followed, and a fresh log is started."""
    record = {"ts": time.time() if now is None else now, **event}
    line = json.dumps(record, sort_keys=True) + "\n"
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
    try:
        fd = os.open(EVENTS_FILE, flags, 0o600, dir_fd=run_fd)
    except OSError:  # ELOOP: a link
        os.unlink(EVENTS_FILE, dir_fd=run_fd)
        fd = os.open(EVENTS_FILE, flags | os.O_EXCL, 0o600, dir_fd=run_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{EVENTS_FILE} is not a plain file")
        os.write(fd, line.encode())
    finally:
        os.close(fd)
    return record


def read(run_dir: str | Path) -> list[dict]:
    """Every event so far. A half-written or broken line is skipped."""
    path = Path(run_dir) / EVENTS_FILE
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    events = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


@contextlib.contextmanager
def locked(run_dir: str | Path):
    """Hold the run's event lock, so read-count-append steps from parallel hooks do not race."""
    with open(Path(run_dir) / _LOCK_FILE, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def note_session(run_dir: str | Path, payload: dict) -> None:
    """Record a `session` event the first time a session id shows up in a hook payload.

    The transcript locator uses these to find sessions outside the checkout's project dir.
    """
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not _SAFE_ID.match(session_id):
        return
    marker_dir = Path(run_dir) / "sessions"
    marker_dir.mkdir(exist_ok=True)
    try:
        os.close(os.open(marker_dir / session_id, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return
    append(
        run_dir,
        {
            "kind": "session",
            "session_id": session_id,
            "transcript_path": payload.get("transcript_path"),
            "cwd": payload.get("cwd"),
        },
    )


def count_interruption(run_dir: str | Path, source: str, session_id, *, now: float | None = None, **fields) -> str:
    """The one place interruptions are counted. Record an interruption, or stuck if the run
    already had one. Return what happened: interruption | stuck | already-stuck."""
    with locked(run_dir):
        seen = read(run_dir)
        if any(e.get("kind") == "stuck" for e in seen):
            return "already-stuck"
        kind = "stuck" if any(e.get("kind") == "interruption" for e in seen) else "interruption"
        append(run_dir, {"kind": kind, "source": source, "session_id": session_id, **fields}, now=now)
        return kind


def touch_activity(run_dir: str | Path, session_id) -> None:
    """Mark that `session_id` just made a tool call or got a prompt."""
    name = session_id if isinstance(session_id, str) and _SAFE_ID.match(session_id) else "_unknown"
    folder = Path(run_dir) / "activity"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.touch()
    os.utime(path)


def activity_at(run_dir: str | Path, session_id) -> float | None:
    """When `session_id` last made a tool call or got a prompt, or None if never."""
    name = session_id if isinstance(session_id, str) and _SAFE_ID.match(session_id) else "_unknown"
    try:
        return (Path(run_dir) / "activity" / name).stat().st_mtime
    except FileNotFoundError:
        return None
