"""Tasks and task sets, saved in the data directory (R6).

Layout, always under the data directory and never in a repo:

    <data_dir>/tasks/<set-id>/set.json             id, status, use case, task ids in order
    <data_dir>/tasks/<set-id>/<task-id>/task.json  one task with its known answer

A new set is `pending-approval`. Only `approve` makes it `approved`, and only approved
sets are runnable. The owner may edit a task's known answer by hand before approving;
`approve` loads every task first, so a broken edit is refused instead of run.

A task file never says where its code lives. `source_repo` is a key of the config's
`[repos.<key>]` tables, so the file alone cannot reach a repository.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from harness.config import DATA_CLASSES, Config
from harness.jsonio import read_json_strict, write_json

PENDING = "pending-approval"
APPROVED = "approved"
STATUSES = (PENDING, APPROVED)
KINDS = ("real", "planted")
SEVERITIES = ("critical", "high", "medium", "low", "info")
USE_CASE = "code-review"

# Set ids, task ids and repo keys become directory names and ref names, so they are plain
# words: no slash, no `..`, no `~`.
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class TaskError(Exception):
    """A task or task set cannot be used. The message names the set, task or field."""


@dataclass(frozen=True)
class Finding:
    """One finding of a known answer. Same fields and severities as a run's result."""

    id: str
    severity: str
    file: str
    line: int | None
    title: str
    description: str

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise TaskError(f"finding {self.id!r} has severity {self.severity!r}; use one of {', '.join(SEVERITIES)}")
        if self.line is not None and (isinstance(self.line, bool) or not isinstance(self.line, int)):
            raise TaskError(f"finding {self.id!r} has line {self.line!r}; use a whole number or null")


@dataclass(frozen=True)
class Task:
    id: str
    kind: str
    source_repo: str
    head_ref: str
    base_ref: str
    data_class: str
    known_answer: tuple[Finding, ...]
    review_instructions: str

    def __post_init__(self) -> None:
        _check_id("task id", self.id)
        if not ID_PATTERN.match(self.source_repo or ""):
            raise TaskError(
                f"task {self.id!r}: source_repo {self.source_repo!r} must be a key of a [repos.<key>] "
                "table in the config, not a path or a repository name"
            )
        if self.kind not in KINDS:
            raise TaskError(f"task {self.id!r}: kind {self.kind!r}; use one of {', '.join(KINDS)}")
        if self.data_class not in DATA_CLASSES:
            raise TaskError(f"task {self.id!r}: data class {self.data_class!r}; use one of {', '.join(DATA_CLASSES)}")
        seen: set[str] = set()
        for finding in self.known_answer:
            if finding.id in seen:
                raise TaskError(f"task {self.id!r}: known finding {finding.id!r} appears twice")
            seen.add(finding.id)


@dataclass(frozen=True)
class TaskSet:
    id: str
    status: str
    created_at: str
    tasks: tuple[Task, ...]

    def __post_init__(self) -> None:
        _check_id("set id", self.id)
        if self.status not in STATUSES:
            raise TaskError(f"set {self.id!r}: status {self.status!r}; use one of {', '.join(STATUSES)}")


def save_set(data_dir: Path, task_set: TaskSet) -> Path:
    """Write the set and each of its tasks. Returns the set's directory."""
    set_dir = _set_dir(data_dir, task_set.id)
    for task in task_set.tasks:
        write_json(set_dir / task.id / "task.json", _task_to_dict(task))
    write_json(
        set_dir / "set.json",
        {
            "id": task_set.id,
            "status": task_set.status,
            "use_case": USE_CASE,
            "created_at": task_set.created_at,
            "tasks": [task.id for task in task_set.tasks],
        },
    )
    return set_dir


def load_set(data_dir: Path, set_id: str) -> TaskSet:
    """Load a set and every task in it. Raises TaskError if any part is missing or invalid."""
    set_dir = _set_dir(data_dir, set_id)
    raw = _read_json(set_dir / "set.json", missing=f"no task set {set_id!r} in {Path(data_dir) / 'tasks'}")
    if raw.get("id") != set_id:
        raise TaskError(f"set {set_id!r}: set.json says its id is {raw.get('id')!r}; they must match")
    try:
        task_ids = [str(task_id) for task_id in raw["tasks"]]
        tasks = tuple(_load_task(set_dir, task_id) for task_id in task_ids)
        return TaskSet(id=raw["id"], status=raw["status"], created_at=raw.get("created_at", ""), tasks=tasks)
    except KeyError as exc:
        raise TaskError(f"set {set_id!r}: set.json has no {exc.args[0]!r}") from None


def load_task_file(path: str | Path) -> Task:
    """Load one task from its task.json, which sits at <set dir>/<task id>/task.json.

    For `run-one`, which takes a task file rather than a set. The task must belong to an
    approved set that lists it: a task from a pending set, or a stray task.json, is refused,
    so no command can run a task the owner has not approved (R6).
    """
    path = Path(path)
    if path.name != "task.json":
        raise TaskError(f"{path}: a task file is named task.json and sits in a folder named by its task id")
    set_dir, task_id = path.parent.parent, path.parent.name
    raw = _read_json(set_dir / "set.json", missing=f"{path} is not in a task set: {set_dir / 'set.json'} is missing")
    if raw.get("status") != APPROVED:
        raise TaskError(
            f"task {task_id!r}: its set {set_dir.name!r} is {raw.get('status')!r}, not approved; "
            f"check it, then run `approve {set_dir.name}`"
        )
    if task_id not in raw.get("tasks", []):
        raise TaskError(f"set {set_dir.name!r} does not list task {task_id!r}")
    return _load_task(set_dir, task_id)


def set_ids(data_dir: Path) -> list[str]:
    """The id of every task set in the data directory, sorted."""
    root = Path(data_dir) / "tasks"
    if not root.is_dir():
        return []
    return [d.name for d in sorted(root.iterdir()) if (d / "set.json").is_file()]


def runnable_sets(data_dir: Path) -> list[TaskSet]:
    """The sets a round may run: approved ones only. A pending set is never runnable (R6).

    The status is read before the tasks, so a pending set that is half edited does not
    stop the approved ones. An approved set that no longer loads raises TaskError."""
    approved = []
    for set_id in set_ids(data_dir):
        status = _read_json(_set_dir(data_dir, set_id) / "set.json", missing=f"no task set {set_id!r}").get("status")
        if status == APPROVED:
            approved.append(load_set(data_dir, set_id))
    return approved


def approve(data_dir: Path, set_id: str) -> TaskSet:
    """Mark a set approved. Loads every task first, so an invalid hand edit is refused."""
    task_set = load_set(data_dir, set_id)
    set_file = _set_dir(data_dir, set_id) / "set.json"
    raw = _read_json(set_file, missing=f"no task set {set_id!r}")
    raw["status"] = APPROVED
    raw["approved_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    write_json(set_file, raw)
    return replace(task_set, status=APPROVED)


# Commands: `approve <set-id>` and `list-sets` (registered in harness/cli.py).


def approve_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("set_id", metavar="SET_ID", help="the task set to approve, as list-sets shows it")


def run_approve(config: Config, args: argparse.Namespace) -> int:
    try:
        task_set = approve(config.data_dir, args.set_id)
    except TaskError as exc:
        print(f"agent-team-eval approve: refused: {exc}", file=sys.stderr)
        return 1
    print(f"Task set {task_set.id} approved: its {_count(len(task_set.tasks))} can run from the next round.")
    return 0


def run_list_sets(config: Config, args: argparse.Namespace) -> int:
    ids = set_ids(config.data_dir)
    if not ids:
        print(f"no task sets in {Path(config.data_dir) / 'tasks'}; make one with build-tasks")
        return 0
    broken = 0
    for set_id in ids:
        try:
            task_set = load_set(config.data_dir, set_id)
        except TaskError as exc:
            broken += 1
            print(f"{set_id}  broken: {exc}")
            continue
        print(f"{task_set.id}  {task_set.status:<16}  {_count(len(task_set.tasks))}  created {task_set.created_at}")
    return 1 if broken else 0


def _count(n: int) -> str:
    return f"{n} task" if n == 1 else f"{n} tasks"


def _load_task(set_dir: Path, task_id: str) -> Task:
    _check_id("task id", task_id)
    path = set_dir / task_id / "task.json"
    raw = _read_json(path, missing=f"set {set_dir.name!r} lists task {task_id!r}, but {path} is missing")
    try:
        findings = tuple(
            Finding(
                id=str(f["id"]),
                severity=f["severity"],
                file=f["file"],
                line=f.get("line"),
                title=f["title"],
                description=f.get("description", ""),
            )
            for f in raw["known_answer"]
        )
        return Task(
            id=raw["id"],
            kind=raw["kind"],
            source_repo=raw["source_repo"],
            head_ref=raw["head_ref"],
            base_ref=raw["base_ref"],
            data_class=raw["data_class"],
            known_answer=findings,
            review_instructions=raw["review_instructions"],
        )
    except KeyError as exc:
        raise TaskError(f"{path}: missing field {exc.args[0]!r}") from None
    except TaskError as exc:
        raise TaskError(f"{path}: {exc}") from None


def _task_to_dict(task: Task) -> dict:
    data = asdict(task)
    data["known_answer"] = [asdict(f) for f in task.known_answer]
    return data


def _set_dir(data_dir: Path, set_id: str) -> Path:
    if not ID_PATTERN.match(set_id or ""):
        raise TaskError(f"no task set {set_id!r}: a set id is a plain word, not a path")
    return Path(data_dir) / "tasks" / set_id


def _check_id(what: str, value: str) -> None:
    if not ID_PATTERN.match(value or ""):
        raise TaskError(f"{what} {value!r} must be letters, digits, '-' or '_'")


def _read_json(path: Path, *, missing: str) -> dict:
    """jsonio's strict reader, with its errors turned into a TaskError that names the file."""
    try:
        return read_json_strict(path)
    except FileNotFoundError:
        raise TaskError(missing) from None
    except ValueError as exc:
        raise TaskError(f"{path} is not valid JSON: {exc}") from None
