"""Small JSON and JSON-lines file helpers shared by the harness modules.

`read_json` and `read_jsonl` never raise: a missing, broken or non-object file reads as
empty, so callers decide what an empty answer means. `read_json_strict` raises instead, for
callers that must name the problem. Writes go to a new temporary file in the same folder and
are renamed into place, so a reader never sees half a file, and no planted link is followed.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path

from harness.hooks.events import open_plain


def read_json(path: str | Path) -> dict:
    """The JSON object in `path`, or {}. Opened with `open_plain`: a link or a FIFO (which a
    run could leave in its run dir as result.json, status.json or metrics.json) reads as
    empty, never followed or waited on (review 6, N4)."""
    try:
        fd = open_plain(path, os.O_RDONLY)
        with os.fdopen(fd, "rb") as handle:
            data = json.loads(handle.read().decode())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def read_json_strict(path: str | Path) -> dict:
    """The JSON object in `path`, for callers that must say why a file cannot be used.
    Raises FileNotFoundError when it is missing and ValueError when it is not a JSON object
    (json.JSONDecodeError, which is a ValueError, says where it broke)."""
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"the top level is {type(data).__name__}, not a JSON object")
    return data


def read_jsonl(path: str | Path) -> list[dict]:
    """Every JSON object in a JSON-lines file, in order. Never raises: a missing or unreadable
    file reads as `[]`, and a broken, half-written or non-object line is skipped. Bytes that
    are not UTF-8 become U+FFFD, so one bad byte does not lose the whole file."""
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return []
    return parse_jsonl(text)


def parse_jsonl(text: str) -> list[dict]:
    """Every JSON object in JSON-lines text (a file's, or a command's output), in order.
    A broken or non-object line is skipped."""
    records = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def write_text(path: str | Path, text: str) -> None:
    """Write `text` to a new temporary file in the same folder (O_CREAT|O_EXCL|O_NOFOLLOW, a
    random name, so a planted file or link there is never opened), then rename it over
    `path`. The rename replaces a link at `path`; it never writes through it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as out:
            out.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_json(path: str | Path, data: dict) -> None:
    write_text(path, json.dumps(data, indent=2) + "\n")


# Writes relative to a folder fd: for a folder another process may swap for a link (a run's
# run dir). The fd is opened once, never through a link, and every name below is one plain
# name inside it, so a later swap of the folder's path changes nothing the harness writes.

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _plain(name: str) -> str:
    if not name or "/" in name or name in (".", ".."):
        raise ValueError(f"not a plain file name: {name!r}")
    return name


def open_dir(path: str | Path, *, dir_fd: int | None = None) -> int:
    """An fd on the folder `path` (O_DIRECTORY|O_NOFOLLOW): OSError if it is a link or not a folder."""
    return os.open(path, _DIR_FLAGS, dir_fd=dir_fd)


def make_dir_at(dir_fd: int, name: str) -> int:
    """The folder `name` inside `dir_fd`, made if missing; an fd on it, never through a link."""
    try:
        os.mkdir(_plain(name), 0o755, dir_fd=dir_fd)
    except FileExistsError:
        pass
    return open_dir(name, dir_fd=dir_fd)


def write_bytes_at(dir_fd: int, name: str, data: bytes) -> None:
    """Write a new temporary file inside `dir_fd` (O_EXCL|O_NOFOLLOW), then rename it over `name`."""
    tmp = f".{_plain(name)}.{os.getpid()}.{time.time_ns()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        raise


def write_json_at(dir_fd: int, name: str, data: dict) -> None:
    write_bytes_at(dir_fd, name, (json.dumps(data, indent=2) + "\n").encode())


def remove_at(dir_fd: int, name: str) -> None:
    """Delete `name` inside `dir_fd`: a folder with everything in it, anything else unlinked.
    A link is removed, never followed."""
    try:
        mode = os.stat(_plain(name), dir_fd=dir_fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode):
        shutil.rmtree(name, dir_fd=dir_fd)
    else:
        os.unlink(name, dir_fd=dir_fd)


def exists_at(dir_fd: int, name: str) -> bool:
    try:
        os.stat(_plain(name), dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True
