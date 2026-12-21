"""The run's event log as the unsandboxed harness reads and writes it (review 5, N1, N2 and
the security review's item (b)): a FIFO, a link or a folder the run left in place of a file
never blocks the harness, is never followed, and an ordinary error never deletes the log."""

from __future__ import annotations

import json
import os
import threading

import pytest

from harness.hooks import events
from harness.jsonio import open_dir
from harness.result import check_result


def finishes(fn, *args, seconds: float = 5.0, **kwargs):
    """Run fn in a thread; fail if it is still blocked after `seconds`. Returns (value, error)."""
    out: dict = {}

    def target():
        try:
            out["value"] = fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - handed back to the test
            out["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"{fn.__name__} blocked on a FIFO"
    return out.get("value"), out.get("error")


def test_append_at_replaces_a_fifo_without_blocking(tmp_path):
    os.mkfifo(tmp_path / events.EVENTS_FILE)
    run_fd = open_dir(tmp_path)
    try:
        _, error = finishes(events.append_at, run_fd, {"kind": "blocked"})
    finally:
        os.close(run_fd)

    assert error is None
    assert [e["kind"] for e in events.read(tmp_path)] == ["blocked"]


def test_append_at_removes_a_link_and_never_writes_its_target(tmp_path):
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / events.EVENTS_FILE).symlink_to(target)
    run_fd = open_dir(run_dir)
    try:
        events.append_at(run_fd, {"kind": "blocked"})
    finally:
        os.close(run_fd)

    assert target.read_text() == ""
    assert not (run_dir / events.EVENTS_FILE).is_symlink()


def test_append_at_keeps_the_log_on_an_ordinary_error(tmp_path):
    """N2: EACCES (or ENOSPC) is not a link; the run's hook events must survive."""
    log = tmp_path / events.EVENTS_FILE
    log.write_text('{"kind": "session"}\n')
    log.chmod(0o400)
    run_fd = open_dir(tmp_path)
    try:
        with pytest.raises(PermissionError):
            events.append_at(run_fd, {"kind": "blocked"})
    finally:
        os.close(run_fd)
        log.chmod(0o600)

    assert log.read_text() == '{"kind": "session"}\n'


def test_append_at_refuses_a_folder_without_removing_it(tmp_path):
    (tmp_path / events.EVENTS_FILE).mkdir()
    run_fd = open_dir(tmp_path)
    try:
        with pytest.raises(OSError):
            events.append_at(run_fd, {"kind": "blocked"})
    finally:
        os.close(run_fd)
    assert (tmp_path / events.EVENTS_FILE).is_dir()


@pytest.mark.parametrize("plant", ["fifo", "link", "folder"])
def test_read_never_blocks_or_follows(tmp_path, plant):
    target = tmp_path / "elsewhere.jsonl"
    target.write_text(json.dumps({"kind": "blocked", "tool": "Planted"}) + "\n")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    log = run_dir / events.EVENTS_FILE
    {"fifo": lambda: os.mkfifo(log), "link": lambda: log.symlink_to(target), "folder": log.mkdir}[plant]()

    value, error = finishes(events.read, run_dir)
    assert error is None and value == []
    run_fd = open_dir(run_dir)
    try:
        value, error = finishes(events.read_at, run_fd)
    finally:
        os.close(run_fd)
    assert error is None and value == []


def test_read_at_reads_a_plain_log(tmp_path):
    events.append(tmp_path, {"kind": "stop"})
    run_fd = open_dir(tmp_path)
    try:
        assert [e["kind"] for e in events.read_at(run_fd)] == ["stop"]
    finally:
        os.close(run_fd)


def test_the_hooks_own_append_refuses_a_link_or_a_fifo(tmp_path):
    """Inside the sandbox a hook that cannot log exits 2, which blocks the call (fail closed)."""
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / events.EVENTS_FILE).symlink_to(target)
    with pytest.raises(OSError):
        events.append(run_dir, {"kind": "stop"})
    assert target.read_text() == ""

    (run_dir / events.EVENTS_FILE).unlink()
    os.mkfifo(run_dir / events.EVENTS_FILE)
    _, error = finishes(events.append, run_dir, {"kind": "stop"})
    assert isinstance(error, OSError)


@pytest.mark.parametrize("plant", ["fifo", "link"])
def test_a_result_that_is_a_fifo_or_a_link_is_unreadable_without_blocking(tmp_path, plant):
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    path = tmp_path / "result.json"
    os.mkfifo(path) if plant == "fifo" else path.symlink_to(target)

    check, error = finishes(check_result, path, architecture="a-solo")

    assert error is None and not check.valid and check.error_paths == ["(unreadable)"]
