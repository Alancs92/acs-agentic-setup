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
import errno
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


_WRITE = os.O_WRONLY | os.O_APPEND | os.O_CREAT


def open_plain(name: str | Path, flags: int, *, dir_fd: int | None = None, mode: int = 0o600) -> int:
    """Open a file that must be a plain file, never following a link and never blocking on a
    FIFO: O_NOFOLLOW and O_NONBLOCK, then fstat; anything but a regular file is closed and
    refused (OSError). O_NONBLOCK is cleared again on the open fd (review 5, N1)."""
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, f"{name} is not a plain file")
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
    except BaseException:
        os.close(fd)
        raise
    return fd


def append(run_dir: str | Path, event: dict, *, now: float | None = None) -> dict:
    """Append one event with a timestamp. One write per line keeps parallel hooks from interleaving.
    A link or FIFO at events.jsonl raises (the guard then exits 2: the call is blocked)."""
    record = {"ts": time.time() if now is None else now, **event}
    line = json.dumps(record, sort_keys=True) + "\n"
    fd = open_plain(Path(run_dir) / EVENTS_FILE, _WRITE)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)
    return record


def append_at(run_fd: int, event: dict, *, now: float | None = None) -> dict:
    """`append` for the harness after a run: relative to an fd on the run dir. A link or a FIFO
    the run left as events.jsonl is removed, not followed or waited on, and a fresh log is
    started. Any other error (EACCES, ENOSPC, a folder) raises and leaves the log as it is
    (review 5, N2): the caller treats that as an incomplete audit."""
    record = {"ts": time.time() if now is None else now, **event}
    line = json.dumps(record, sort_keys=True) + "\n"
    try:
        fd = open_plain(EVENTS_FILE, _WRITE, dir_fd=run_fd)
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENXIO, errno.EINVAL) or _is_dir(run_fd):
            raise
        os.unlink(EVENTS_FILE, dir_fd=run_fd)  # a link, or a FIFO no one reads (ENXIO)
        fd = open_plain(EVENTS_FILE, _WRITE | os.O_EXCL, dir_fd=run_fd)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)
    return record


def _is_dir(run_fd: int) -> bool:
    try:
        return stat.S_ISDIR(os.stat(EVENTS_FILE, dir_fd=run_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def read(run_dir: str | Path) -> list[dict]:
    """Every event so far. A half-written or broken line is skipped. A link, FIFO or folder at
    events.jsonl reads as no events: never followed, never waited on (review 5, N1)."""
    return _parse(_read_plain(Path(run_dir) / EVENTS_FILE))


def read_at(run_fd: int) -> list[dict]:
    """`read` relative to an fd on the run dir, for the finish."""
    return _parse(_read_plain(EVENTS_FILE, dir_fd=run_fd))


def _read_plain(name: str | Path, *, dir_fd: int | None = None) -> str:
    try:
        fd = open_plain(name, os.O_RDONLY, dir_fd=dir_fd)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EINVAL, errno.EISDIR, errno.ENXIO):
            return ""
        raise
    with os.fdopen(fd, "r", errors="replace") as handle:
        return handle.read()


def _parse(text: str) -> list[dict]:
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
