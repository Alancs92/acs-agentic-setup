"""Held runs: runs whose processes outlived the finish (ADR 0003).

A run's own processes can write its run dir. If any of them survive the finish, the finish
writes and deletes nothing there: it puts the run's final status in
<data_dir>/survivors/<run-id>.json, which no run can write (the data dir is denied to every
run's sandbox), and leaves the run's checkout, config copy and profile in place. Every
reader of a run's status asks `status_of`, which takes that record over the run dir's
status.json (a survivor could forge that file). Each loop start tries again to kill a held
run's processes (nightly.retry_held_runs); once none is left it finishes the run (the final
status written into the run dir, the harness's files there deleted) and removes the record.
"""

from __future__ import annotations

import os
from pathlib import Path

from harness.jsonio import read_json, write_json

SURVIVORS_DIR = "survivors"


def record_path(data_dir: Path, run_id: str) -> Path:
    if not run_id or "/" in run_id or run_id in (".", ".."):
        raise ValueError(f"not a run id: {run_id!r}")
    return Path(data_dir) / SURVIVORS_DIR / f"{run_id}.json"


def hold(data_dir: Path, run_id: str, final: dict) -> None:
    """Record a run whose processes survived, with the final status the finish would have written."""
    path = record_path(data_dir, run_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_json(path, final)


def held(data_dir: Path) -> list[str]:
    """The ids of the runs still held."""
    folder = Path(data_dir) / SURVIVORS_DIR
    if not folder.is_dir():
        return []
    return sorted(p.stem for p in folder.glob("*.json") if p.is_file() and not p.is_symlink())


def record(data_dir: Path, run_id: str) -> dict:
    """The held run's final status, or {} if the run is not held."""
    return read_json(record_path(data_dir, run_id))


def release(data_dir: Path, run_id: str) -> None:
    try:
        os.unlink(record_path(data_dir, run_id))
    except FileNotFoundError:
        pass


def status_of(run_dir: Path) -> dict:
    """A run's status: its held record if it has one, else its run dir's status.json.
    A run dir is <data_dir>/runs/<run-id>."""
    run_dir = Path(run_dir)
    found = record(run_dir.parent.parent, run_dir.name)
    return found if found else read_json(run_dir / "status.json")
