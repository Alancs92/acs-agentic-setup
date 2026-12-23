"""A round: every architecture on every task of one approved task set, run over one or more nights (R7).

The plan is made once and saved, with its seed, in <data_dir>/rounds/<round-id>/state.json:

  round_id, set_id, seed, created_at, architectures, runs_per_task
  status    open (runs left) | judging (every run ended; judge and report still to do) |
            alert-pending (reported, but the round-end alert is not sent yet) | finished
  position  index of the first run that has not ended
  nights    one entry per night (noon to noon in the config's night_timezone; every start
            in that night shares it): the night's date, its starts, when it ended and how,
            the run ids it started, and `quota` per login (that night's weekly use, its
            segments and last reading; harness/quota.py), so the cost of each night shows
  stops     why a night stopped early, newest last
  runs[]    in run order: run_id, slot, order, task_id, architecture, pass, login, status, attempts[]

Order: task by task, in the set's order. Inside a task, pass 1 runs every architecture once
in a seeded random order, then pass 2 in another seeded order, up to runs_per_task. So a
round cut short has given every architecture the same tasks. The same seed gives the same
order. Each task runs on the first login in the config allowed to see its data class (R5),
so every architecture gets the same login setup on a task.

A run is `pending`, then `running`, then ends `done`, `stuck`, `invalid-output` or
`failed-launch`. A pending run whose login may no longer see its task's data class is
`skipped`, with the reason; it never starts and is not a failed launch. An ended run is
never run again. Two cases put a run back to `pending`
with a new attempt run id (`<slot>-a2`, ...), keeping the earlier attempt in `attempts`:
the nightly loop requeues failed launches that came three in a row (the setup failed, not
the architecture), and `recover` requeues a run left `running` by a loop that died.
Judge and report read the current `run_id` of each run, so an earlier attempt is never
judged.

Run ids are opaque, `r-<8 hex digits>` like `run-one`'s: a run sees its own id (run dir,
checkout, tmux session), so the id never names the set, round, task or architecture, nor
where the run falls in the order. The slot is the run's first id; the order lives only here,
as `order` and as the place in `runs`.
"""

from __future__ import annotations

import random
import secrets
import time
from pathlib import Path

from harness import held
from harness.claude_cli import NoLoginError, pick_login
from harness.config import Config
from harness.jsonio import read_json, write_json
from harness.judge import ARCHITECTURE_NAMES
from harness.run_one import new_run_id
from harness.tasks import ID_PATTERN, TaskSet

PENDING, RUNNING = "pending", "running"
DONE, STUCK, INVALID_OUTPUT, FAILED_LAUNCH = "done", "stuck", "invalid-output", "failed-launch"
SKIPPED = "skipped"
ENDED = (DONE, STUCK, INVALID_OUTPUT, FAILED_LAUNCH, SKIPPED)
OPEN, JUDGING, ALERT_PENDING, FINISHED = "open", "judging", "alert-pending", "finished"

# A held record's status (held.py, which no run can write) mapped to a round run status.
_HELD_STATUS = {"done": DONE, "stuck": STUCK, "invalid-output": INVALID_OUTPUT, "failed": FAILED_LAUNCH}


class RoundError(Exception):
    """A round cannot be planned or loaded. The message names the round, set, task or class."""


def plan(task_ids: list[str], architectures: tuple[str, ...] | list[str], *, runs_per_task: int, seed: int) -> list[tuple[str, str, int]]:
    """The run order as (task id, architecture, pass): task-major, seeded shuffle per pass."""
    order = []
    for task_id in task_ids:
        for run_pass in range(1, runs_per_task + 1):
            shuffled = list(architectures)
            random.Random(f"{seed}:{task_id}:{run_pass}").shuffle(shuffled)
            order += [(task_id, architecture, run_pass) for architecture in shuffled]
    return order


class Round:
    """A round's state.json, loaded. Change it with the methods below, then `save()`."""

    def __init__(self, path: Path, state: dict):
        self.path = Path(path)
        self.state = state

    @property
    def id(self) -> str:
        return self.state["round_id"]

    @property
    def set_id(self) -> str:
        return self.state["set_id"]

    @property
    def runs(self) -> list[dict]:
        return self.state["runs"]

    @property
    def status(self) -> str:
        return self.state.get("status", OPEN)

    @status.setter
    def status(self, value: str) -> None:
        self.state["status"] = value

    @property
    def position(self) -> int:
        return next((n for n, run in enumerate(self.runs) if run["status"] not in ENDED), len(self.runs))

    def pending(self) -> list[dict]:
        return [run for run in self.runs if run["status"] not in ENDED]

    def next_run(self) -> dict | None:
        return next(iter(self.pending()), None)

    def start(self, run: dict, *, now: float) -> None:
        run["status"] = RUNNING
        run["attempts"].append({"run_id": run["run_id"], "status": RUNNING, "started_at": now})

    def finish(self, run: dict, status: str, *, now: float, reason: str | None = None) -> None:
        if status not in ENDED:
            raise ValueError(f"run status {status!r} is not one of {', '.join(ENDED)}")
        run["status"] = status
        if not run["attempts"]:
            run["attempts"].append({"run_id": run["run_id"]})
        run["attempts"][-1].update(status=status, ended_at=now, **({"reason": reason} if reason else {}))

    def skip(self, run: dict, reason: str, *, now: float) -> None:
        """End a pending run that may not start any more. It is not a failed launch."""
        run["status"] = SKIPPED
        run["skipped"] = {"at": now, "reason": reason}

    def requeue(self, run: dict) -> None:
        """Put a run back to pending under a new attempt run id."""
        run["status"] = PENDING
        run["run_id"] = f"{run['slot']}-a{len(run['attempts']) + 1}"

    def recover(self, data_dir: Path, *, now: float) -> list[str]:
        """Settle runs left `running` by a loop that died. A held run (held.py) takes its
        record's status: no run can write that record. Any other is requeued, whatever its run
        dir's status.json says: a run still going after its loop died can write that file, and
        could mark itself done there to skip the finish audit. Returns the requeued run ids."""
        abandoned = []
        for run in self.runs:
            if run["status"] != RUNNING:
                continue
            ended = _HELD_STATUS.get(held.record(Path(data_dir), run["run_id"]).get("status"))
            if ended:
                self.finish(run, ended, now=now)
                continue
            abandoned.append(run["run_id"])
            run["attempts"][-1].update(status="abandoned", ended_at=now)
            self.requeue(run)
        return abandoned

    def begin_night(self, night: str, *, now: float, timezone: str) -> dict:
        """The night log entry for `night` (a date, see nightly.night_of): the last entry if
        it is the same night, so a second start continues its budget, else a new one."""
        nights = self.state.setdefault("nights", [])
        if nights and nights[-1].get("night") == night:
            entry = nights[-1]
            entry["starts"].append(now)
            entry.update(ended_at=None, end=None)
            return entry
        entry = {"night": night, "timezone": timezone, "started_at": now, "starts": [now],
                 "ended_at": None, "end": None, "runs": [], "quota": {}}
        nights.append(entry)
        return entry

    def end_night(self, night: dict, end: str, *, now: float) -> None:
        night.update(ended_at=now, end=end)

    def stop(self, kind: str, reason: str, *, now: float) -> None:
        self.state.setdefault("stops", []).append({"at": now, "kind": kind, "reason": reason, "position": self.position})

    def save(self) -> None:
        self.state["position"] = self.position
        write_json(self.path, self.state)


def new_round(
    config: Config,
    task_set: TaskSet,
    *,
    round_id: str | None = None,
    seed: int | None = None,
    architectures: tuple[str, ...] | list[str] = ARCHITECTURE_NAMES,
    now: float | None = None,
) -> Round:
    """Plan a round of `task_set` and save it. Refuses (RoundError) a task no login may see,
    and a round id that is taken or not a plain word."""
    rounds_dir = Path(config.data_dir) / "rounds"
    round_id = round_id or _next_round_id(rounds_dir, task_set.id)
    if not ID_PATTERN.match(round_id):
        raise RoundError(f"round id {round_id!r} must be letters, digits, '-' or '_'")
    if (rounds_dir / round_id).exists():
        raise RoundError(f"round {round_id} already exists in {rounds_dir}")
    logins = {task.id: _login_name(config, task.data_class, task.id) for task in task_set.tasks}
    seed = secrets.randbelow(2**31) if seed is None else seed
    order = plan([task.id for task in task_set.tasks], architectures, runs_per_task=config.runs_per_task, seed=seed)
    runs, taken = [], {p.name for p in (Path(config.data_dir) / "runs").glob("*")}
    for n, (task_id, architecture, run_pass) in enumerate(order, start=1):
        slot = new_run_id()
        while slot in taken:  # 8 hex digits rarely collide; never reuse an id
            slot = new_run_id()
        taken.add(slot)
        runs.append({"run_id": slot, "slot": slot, "order": n, "task_id": task_id, "architecture": architecture,
                     "pass": run_pass, "login": logins[task_id], "status": PENDING, "attempts": []})
    rnd = Round(rounds_dir / round_id / "state.json", {
        "round_id": round_id,
        "set_id": task_set.id,
        "seed": seed,
        "created_at": time.time() if now is None else now,
        "architectures": list(architectures),
        "runs_per_task": config.runs_per_task,
        "status": OPEN,
        "position": 0,
        "nights": [],
        "stops": [],
        "runs": runs,
    })
    rnd.save()
    return rnd


def load_round(data_dir: Path, round_id: str) -> Round:
    if not ID_PATTERN.match(round_id or ""):
        raise RoundError(f"no round {round_id!r}: a round id is a plain word, not a path")
    path = Path(data_dir) / "rounds" / round_id / "state.json"
    state = read_json(path)
    if not state:
        raise RoundError(f"no round {round_id!r}: {path} is missing or not a JSON object")
    if state.get("round_id") != round_id or not isinstance(state.get("runs"), list) or "set_id" not in state:
        raise RoundError(f"round {round_id!r}: {path} is not a round state the nightly loop wrote")
    return Round(path, state)


def rounds_of_set(data_dir: Path, set_id: str) -> list[Round]:
    """Every round of a task set, oldest first."""
    root = Path(data_dir) / "rounds"
    found = []
    for path in sorted(root.glob("*/state.json")) if root.is_dir() else []:
        try:
            rnd = load_round(data_dir, path.parent.name)
        except RoundError:
            continue
        if rnd.set_id == set_id:
            found.append(rnd)
    return sorted(found, key=lambda r: (r.state.get("created_at") or 0, r.id))


def _login_name(config: Config, data_class: str, task_id: str) -> str:
    """The first login in the config that may see `data_class` (R5)."""
    try:
        return pick_login(config, data_class).name
    except NoLoginError as exc:
        raise RoundError(f"no login may run task {task_id!r}: {exc}") from None


def _next_round_id(rounds_dir: Path, set_id: str) -> str:
    n = 1
    while (rounds_dir / f"{set_id}-r{n}").exists():
        n += 1
    return f"{set_id}-r{n}"
