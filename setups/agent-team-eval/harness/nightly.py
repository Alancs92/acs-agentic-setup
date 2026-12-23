"""`nightly`: run the next part of a round, one run at a time, until a quota cap or the end (R7, D8, D9).

One start of the loop:

  0. Refuse (exit 2) if claude_bin or the config file is writable by anyone but the owner,
     or is a link into a place a run can write, or a login's token_file is readable by
     anyone but the owner (`harness_input_problems`; ADR 0003).
  1. Take the lock <data_dir>/nightly.lock, so only one loop runs at a time (D8).
  2. Pick the newest approved task set (or `--set`). A pending set never runs (R6). Resume
     its open round, or plan a new one (harness/round.py). A set whose rounds have all
     finished is not run again unless `--round <new id>` asks for it.
  3. Close any run a dead loop left `running`, whatever its own status.json says (the run
     could write that): it is held (harness/held.py) and closed like a held run, so its tmux
     server and every process of it are killed, and its checkout, gh config dir and sandbox
     profile removed; if a process survives, the run stays held, is tried again at each
     start, and the owner is alerted. It runs again under a new run id.
     Skip any pending run whose login may no longer see its task's data class (R5).
  4. Loop: check the quota gate (harness/quota.py), start the run, save the state. A
     night runs noon to noon in `[quota] night_timezone`; every start in one night shares
     that night's budget and its entry in the state's `nights` log.
     - A cap (weekly-max, weekly-cap or five-hour-cap) stops the night (exit 0); the next
       start resumes at the next pending run.
     - An unknown quota stops the night (exit 1), with the reason saved in the state.
     - Three failed launches in a row stop the loop (exit 1) and send one alert per round
       (notify.loop_stopped). Those runs go back to pending, since the setup failed, not
       the architecture.
  5. When every run has ended: `judge <round>`, then `report <round> --alert`. If either
     fails, the round stays `judging` and the next start tries again. The round is
     `finished` once alerts.json shows the round-end alert as sent, or as skipped because
     [alerts] is not configured. Only a configured alert that failed keeps it
     `alert-pending`, and each start runs `report --alert` again. A start on a finished
     round runs nothing and exits 0.

Every step that would reach a model or tmux is passed in, so tests run the loop with stubs.
The defaults: `run_one_run_fn` (work group 2's run-one code path), `quota.current_reading`
with `quota.claude_probe`, and the `judge` and `report` commands.

Runs are attended for now (ADR 0004; ATTENDED_ONLY): the owner starts a round in the
foreground from a supervising session, and each run prints one line per event (run_one).
`--detach`, and so the Orca automation (D9), is refused with that reason. The detach code
below stays for when unattended rounds come back.

`--detach` does steps 1 and 2 in the foreground (so its exit code means something), then
starts the loop in the detached tmux session `ate-nightly` and returns at once. The loop's
output goes to <data_dir>/nightly.log. The loop gets a clean environment (`env -i` with
PATH, HOME, USER, LANG and, if set, TMPDIR and AGENT_TEAM_EVAL_CONFIG). tmux is
`launch.Tmux`, the one class runs use too: the harness's own server (`tmux -L ate` unless
the config's `tmux_socket` names another), started with a clean environment, so the
caller's API keys, base URLs and session markers stay out of it.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import hashlib
import io
import os
import shlex
import shutil
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator
from zoneinfo import ZoneInfo

from harness import boundary, held, notify, quota, sandbox
from harness import round as rounds
from harness.checkout import remove_checkout
from harness.config import Config, Login
from harness.jsonio import read_json, write_json
from harness.launch import (  # one tmux class for runs and the loop
    GH_CONFIG_DIRS,
    RUN_CONFIG_DIRS,
    Tmux,
    attach_command,
    claude_start_problem,
    run_socket,
)
from harness.tasks import Task, TaskError, TaskSet, load_task_file, runnable_sets
from harness.watch import settle_held_run

SETUP_DIR = Path(__file__).resolve().parent.parent
SESSION = "ate-nightly"
LOCK_FILE = "nightly.lock"
LOG_FILE = "nightly.log"
FAILED_LAUNCH_LIMIT = 3
CAP_STOPS = ("weekly-max", "weekly-cap", "five-hour-cap", "overage-warning", "overage-rejected")
"""Expected stops: the night ends normally. The last two are a spend-billed login's (quota.py)."""
NIGHT_STARTS_AT_HOUR = 12  # a night runs noon to noon, so 23:30 to 06:00 is one night
CLEAN_ENV_OPTIONAL = ("TMPDIR", "AGENT_TEAM_EVAL_CONFIG")
ATTENDED_ONLY = True
"""Runs are attended (ADR 0004): the owner starts each round in the foreground and watches it.
While True, `--detach` (and so the Orca automation, D9) is refused. The detach code stays."""

RunFn = Callable[[Task, str, str, str], str]
"""run_fn(task, architecture, login name, run id) -> done | stuck | invalid-output | failed-launch."""

Step = Callable[[Config, str], int]
"""judge or report for a round id; returns the command's exit code."""


class LockHeld(Exception):
    """Another nightly loop holds the lock."""


@contextlib.contextmanager
def loop_lock(data_dir: Path) -> Iterator[None]:
    """Hold <data_dir>/nightly.lock for the block. The OS frees it when the process ends,
    so a loop that dies never leaves a stale lock."""
    path = Path(data_dir) / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = path.read_text().strip() or "unknown"
            raise LockHeld(f"another nightly loop is running (lock {path}, held by pid {holder.split()[0]})") from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()} {time.time():.0f}\n".encode())
        yield
    finally:
        os.close(fd)


def run_nightly(
    config: Config,
    *,
    run_fn: RunFn,
    read_quota: quota.Reader,
    judge: Step,
    report: Step,
    set_id: str | None = None,
    round_id: str | None = None,
    loop_stopped: Callable[[Config, str, str], str] = notify.loop_stopped,
    kill_session: Callable[[str], None] | None = None,
    out: Callable[[str], None] = print,
    clock: Callable[[], float] = time.time,
    seed: int | None = None,
    input_check: Callable[[Config], str | None] = lambda config: None,
) -> int:
    """One start of the loop. `input_check` runs before each launch (`launch_problem` in
    production): a non-None answer stops the night before that run. Exit codes: 0 the night ended as planned (round finished, a
    quota cap reached, or nothing to run); 1 it stopped on a problem (failed launches,
    unknown quota, judge or report failed, a configured round-end alert not sent, another
    loop running); 2 refused (see the message)."""
    try:
        with loop_lock(config.data_dir):
            retry_held_runs(config, out=out)
            try:
                return _start(config, set_id=set_id, round_id=round_id, run_fn=run_fn, read_quota=read_quota,
                              judge=judge, report=report, loop_stopped=loop_stopped, kill_session=kill_session,
                              out=out, clock=clock, seed=seed, input_check=input_check)
            finally:  # however the night ends: a held run's survivors must not wait for tomorrow
                retry_held_runs(config, out=out)
    except LockHeld as exc:
        out(f"nightly: refused: {exc}")
        return 1


def _start(config, *, set_id, round_id, run_fn, read_quota, judge, report, loop_stopped, kill_session, out, clock,
           seed, input_check) -> int:
    try:
        rnd, why = resolve_round(config, set_id=set_id, round_id=round_id, seed=seed, now=clock())
        if rnd is None:
            out(why)
            return 0
        task_set = _approved_set(config, rnd.set_id)
        tasks, logins = _check_runs(config, rnd, task_set)
    except (rounds.RoundError, TaskError) as exc:
        out(f"nightly: refused: {exc}")
        return 2
    lost = rnd.recover(config.data_dir, now=clock())
    for run_id in lost:
        if kill_session is not None:
            kill_session(f"ate-{run_id}")
        else:  # held like a run that outlived its finish, so its processes cannot outlive the kill unseen
            held.hold(config.data_dir, run_id, {
                "run_id": run_id, "round_id": rnd.id, "status": "failed", "ended_at": clock(),
                "reason": "left running by a loop that stopped; it runs again under a new run id"})
        out(f"round {rnd.id}: run {run_id} was left running by a loop that stopped; it runs again")
    if lost and kill_session is None:
        retry_held_runs(config, out=out)  # kills them now: none left, closed; else held, retried and alerted
    for run in rnd.pending():
        try:
            boundary.check(logins[run["login"]], tasks[run["task_id"]].data_class)
        except boundary.BoundaryError as exc:
            rnd.skip(run, str(exc), now=clock())
            out(f"round {rnd.id}: run {run['run_id']} skipped: {exc}")
    rnd.save()
    return _night(config, rnd, tasks, logins, run_fn=run_fn, read_quota=read_quota, judge=judge,
                  report=report, loop_stopped=loop_stopped, out=out, clock=clock, input_check=input_check)


def _night(config, rnd, tasks, logins, *, run_fn, read_quota, judge, report, loop_stopped, out, clock,
           input_check=lambda config: None) -> int:
    total = len(rnd.runs)
    if rnd.status == rounds.OPEN:
        out(f"round {rnd.id} (set {rnd.set_id}, seed {rnd.state['seed']}): {total - len(rnd.pending())} of {total} runs ended")
        now = clock()
        timezone = config.quota.night_timezone
        night = rnd.begin_night(night_of(now, timezone), now=now, timezone=timezone)
        gate = quota.QuotaGate(config.quota, night["quota"], read_quota)
        failed_in_a_row: list[dict] = []
        while (run := rnd.next_run()) is not None:
            decision = gate.check(logins[run["login"]])
            if not decision.go:
                rnd.stop(decision.kind, decision.reason, now=clock())
                rnd.end_night(night, decision.kind, now=clock())
                rnd.save()
                out(f"round {rnd.id}: stopped before run {rnd.position + 1} of {total}: {decision.reason}. "
                    "The next start resumes there.")
                return 0 if decision.kind in CAP_STOPS else 1
            problem = input_check(config)  # claude_bin or the config could have changed since the last run
            if problem:
                why = f"the harness inputs failed the check before run {rnd.position + 1}: {problem}"
                rnd.stop("inputs", why, now=clock())
                rnd.end_night(night, "inputs", now=clock())
                rnd.save()
                outcome = loop_stopped(config, rnd.id, why)
                out(f"round {rnd.id}: stopped: {why}. The next start resumes there. Alert: {outcome}.")
                return 1
            rnd.start(run, now=clock())
            night["runs"].append(run["run_id"])
            rnd.save()
            out(f"round {rnd.id}: run {rnd.position + 1} of {total}: {run['run_id']}, {run['architecture']} "
                f"on task {run['task_id']} ({decision.reason})")
            status, reason = _call(run_fn, config, tasks[run["task_id"]], run)
            rnd.finish(run, status, now=clock(), reason=reason)
            rnd.save()
            out(f"round {rnd.id}: run {run['run_id']} ended {status}{': ' + reason if reason else ''}")
            retry_held_runs(config, out=out)  # this run's, or an earlier one's, survivors: try again now

            failed_in_a_row = failed_in_a_row + [run] if status == rounds.FAILED_LAUNCH else []
            if len(failed_in_a_row) >= FAILED_LAUNCH_LIMIT:
                for failed in failed_in_a_row:
                    rnd.requeue(failed)
                why = f"{FAILED_LAUNCH_LIMIT} failed launches in a row" + (f" (last: {reason})" if reason else "")
                rnd.stop("failed-launches", why, now=clock())
                rnd.end_night(night, "failed-launches", now=clock())
                rnd.save()
                outcome = loop_stopped(config, rnd.id, why)
                out(f"round {rnd.id}: stopped: {why}. Those runs go back to pending. Alert: {outcome}.")
                return 1
        rnd.end_night(night, "round-ended", now=clock())
        rnd.status = rounds.JUDGING
        rnd.save()

    if rnd.status in (rounds.JUDGING, rounds.ALERT_PENDING):
        if rnd.status == rounds.JUDGING:
            out(f"round {rnd.id}: every run has ended; judging, then the report")
            steps = (("judge", judge), ("report", report))
        else:
            out(f"round {rnd.id}: the round-end alert was not sent; running the report and its alert again")
            steps = (("report", report),)
        for name, step in steps:
            code = step(config, rnd.id)
            if code != 0:
                out(f"round {rnd.id}: {name} exited with {code}; the next start tries again")
                return 1
        if not round_alert_sent(config, rnd.id):
            rnd.status = rounds.ALERT_PENDING
            rnd.save()
            out(f"round {rnd.id}: reported, but the round-end alert is not sent (see alerts.json); "
                "the next start sends it again")
            return 1
        rnd.status = rounds.FINISHED
        rnd.save()
        out(f"round {rnd.id}: finished")
    return 0


def close_lost_run(config: Config, run_id: str) -> list[int]:
    """Close a run a dead loop left `running`: kill its own tmux server and every process
    under its sandbox profile, then remove its gh config dir and profile. Returns the pids
    that would not die (the profile is then kept, so a later start can find them again)."""
    Tmux(run_socket(config.tmux_socket, run_id)).kill_server()
    profile = sandbox.profile_path(config.data_dir, run_id)
    survivors = sandbox.reap(sandbox.RunProcesses(marker=profile))
    shutil.rmtree(Path(config.data_dir) / GH_CONFIG_DIRS / run_id, ignore_errors=True)
    if not survivors:
        shutil.rmtree(Path(config.data_dir) / RUN_CONFIG_DIRS / run_id, ignore_errors=True)
        sandbox.remove_profile(profile)
    return survivors


def retry_held_runs(config: Config, *, out: Callable[[str], None] = lambda line: None,
                    alert: Callable[..., str] = notify.run_held) -> list[str]:
    """Try again to kill the processes of every held run (harness/held.py). The loop calls it
    at its start, after every run and at its end. A run with none left is finished: its
    checkout goes, its run dir gets the final status the watcher recorded (and loses the
    harness's files a survivor may have planted), and its record is removed. For a run still
    held, the owner gets one alert (notify.run_held). Returns the ids still held."""
    still = []
    for run_id in held.held(config.data_dir):
        survivors = close_lost_run(config, run_id)
        if survivors:
            still.append(run_id)
            pids = ", ".join(map(str, survivors))
            out(f"run {run_id}: processes of the run are still alive (pids {pids}); "
                "its run dir is left as it was until a later try can kill them")
            round_id = held.record(config.data_dir, run_id).get("round_id") or _round_of(config, run_id)
            if not round_id:  # no round's alerts.json to record it in: notify cannot send it
                out(f"run {run_id}: held, but no round plans it, so the owner alert was not sent; "
                    f"check its processes (pids {pids}) by hand")
                continue
            alert(config, str(round_id), run_id, f"pids {pids} are still alive after repeated kills")
            continue
        remove_checkout(Path(config.data_dir) / "checkouts" / run_id)
        settle_held_run(Path(config.data_dir) / "runs" / run_id, held.record(config.data_dir, run_id))
        held.release(config.data_dir, run_id)
        out(f"run {run_id}: its surviving processes are gone; the run is closed as failed")
    return still


def harness_input_problems(config: Config) -> list[str]:
    """What the loop checks before it starts (B2): claude_bin and the config file must be the
    owner's, writable by no one else, and neither inside nor passing (by a link) through a
    place a run can write; each login's token_file must be readable by the owner only."""
    area = sandbox.run_area(config.data_dir, [login.config_dir for login in config.logins.values()])
    tokens = [login.token_file for login in config.logins.values() if login.token_file is not None]
    return sandbox.check_harness_inputs([config.claude_bin, config.path], area, secrets=tokens)


def round_alert_sent(config: Config, round_id: str) -> bool:
    """True once alerts.json records the round-end alert as sent, or as skipped because
    [alerts] is not configured (harness/notify.py). Only a configured alert that failed to
    send keeps the round `alert-pending`."""
    record = read_json(Path(config.data_dir) / "rounds" / round_id / notify.ALERTS_FILE)
    return record.get(notify.dedupe_key("round", round_id), {}).get("status") in notify.DONE


def night_of(now: float, timezone: str) -> str:
    """The night `now` falls in, named by its evening's date. A night runs from noon to noon
    in `timezone`, so 23:30 and 05:00 the next morning are the same night."""
    local = datetime.fromtimestamp(now, ZoneInfo(timezone))
    return (local - timedelta(hours=NIGHT_STARTS_AT_HOUR)).date().isoformat()


def _call(run_fn: RunFn, config: Config, task: Task, run: dict) -> tuple[str, str | None]:
    """Run one run; any error or unknown answer is a failed launch. The reason comes from
    the run's own status.json when it has one."""
    try:
        status = run_fn(task, run["architecture"], run["login"], run["run_id"])
    except Exception as exc:  # one broken run must not end the round's record
        return rounds.FAILED_LAUNCH, f"the run raised {type(exc).__name__}: {exc}"[:300]
    if status == "failed":
        status = rounds.FAILED_LAUNCH
    if status not in rounds.ENDED:
        return rounds.FAILED_LAUNCH, f"the run returned {status!r}, which is not a run status"
    reason = held.status_of(Path(config.data_dir) / "runs" / run["run_id"]).get("reason")
    return status, (str(reason)[:300] if reason and status != rounds.DONE else None)


def resolve_round(
    config: Config, *, set_id: str | None, round_id: str | None, seed: int | None = None, now: float | None = None
) -> tuple[rounds.Round | None, str]:
    """The round to run, or (None, why there is nothing to run). Raises RoundError or
    TaskError to refuse. Only an approved set is ever picked."""
    sets = {s.id: s for s in runnable_sets(config.data_dir)}
    if round_id and (Path(config.data_dir) / "rounds" / round_id / "state.json").is_file():
        rnd = rounds.load_round(config.data_dir, round_id)
        if set_id and rnd.set_id != set_id:
            raise rounds.RoundError(f"round {round_id} is a round of set {rnd.set_id}, not {set_id}")
        if rnd.set_id not in sets:
            raise rounds.RoundError(f"round {round_id} runs set {rnd.set_id}, which is not approved")
        if rnd.status == rounds.FINISHED:
            return None, f"round {rnd.id} has finished; nothing to run"
        return rnd, ""
    if set_id:
        if set_id not in sets:
            raise rounds.RoundError(f"task set {set_id!r} is not approved or does not exist; check it, then run `approve {set_id}`")
        task_set = sets[set_id]
    elif sets:
        task_set = max(sets.values(), key=lambda s: (s.created_at, s.id))
    else:
        return None, "no approved task set, so nothing to run. Build one with build-tasks, check it, then approve it."
    if round_id:
        return rounds.new_round(config, task_set, round_id=round_id, seed=seed, now=now), ""
    existing = rounds.rounds_of_set(config.data_dir, task_set.id)
    still_open = [r for r in existing if r.status != rounds.FINISHED]
    if still_open:
        return still_open[0], ""
    if existing:
        return None, (f"round {existing[-1].id} of set {task_set.id} has finished; nothing to run. "
                      f"To run the set again, pass --round <new round id>.")
    return rounds.new_round(config, task_set, seed=seed, now=now), ""


def _approved_set(config: Config, set_id: str) -> TaskSet:
    for task_set in runnable_sets(config.data_dir):
        if task_set.id == set_id:
            return task_set
    raise rounds.RoundError(f"set {set_id} is not approved")


def _check_runs(config: Config, rnd: rounds.Round, task_set: TaskSet) -> tuple[dict[str, Task], dict[str, Login]]:
    tasks = {task.id: task for task in task_set.tasks}
    for run in rnd.pending():
        if run["task_id"] not in tasks:
            raise rounds.RoundError(f"round {rnd.id} lists task {run['task_id']}, which set {rnd.set_id} no longer has")
        if run["login"] not in config.logins:
            raise rounds.RoundError(f"round {rnd.id} runs task {run['task_id']} on login {run['login']}, "
                                    f"which is not in {config.path}")
    return tasks, dict(config.logins)


# Detach: run the loop in its own tmux session.


def detach(
    config: Config,
    *,
    set_id: str | None = None,
    round_id: str | None = None,
    tmux=None,
    out: Callable[[str], None] = print,
    python: str = sys.executable,
) -> int:
    """Pick or plan the round now, then start `nightly --round <id>` in tmux session
    `ate-nightly` and return. Same exit codes as `run_nightly`; 0 means the loop started
    (or there was nothing to run)."""
    tmux = tmux or Tmux(config.tmux_socket)
    watch = attach_command(config.tmux_socket, SESSION)
    if tmux.has_session(SESSION):
        out(f"nightly: refused: tmux session {SESSION} is still running a loop; watch it with `{watch}`")
        return 1
    try:
        with loop_lock(config.data_dir):
            rnd, why = resolve_round(config, set_id=set_id, round_id=round_id)
    except LockHeld as exc:
        out(f"nightly: refused: {exc}")
        return 1
    except (rounds.RoundError, TaskError) as exc:
        out(f"nightly: refused: {exc}")
        return 2
    if rnd is None:
        out(why)
        return 0
    log = Path(config.data_dir) / LOG_FILE
    env = [f"{name}={value}" for name, value in clean_env(CLEAN_ENV_OPTIONAL).items()]
    argv = ["/usr/bin/env", "-i", *env, python, "-m", "harness.cli", "nightly", "--config", str(config.path),
            "--data-dir", str(config.data_dir), "--round", rnd.id]
    try:
        tmux.new_session(SESSION, SETUP_DIR, f"exec {shlex.join(argv)} >> {shlex.quote(str(log))} 2>&1")
    except RuntimeError as exc:
        out(f"nightly: could not start the loop: {exc}")
        return 1
    out(f"nightly: started round {rnd.id} in tmux session {SESSION}. Log: {log}. Watch it: {watch}")
    return 0


def clean_env(optional: tuple[str, ...] = CLEAN_ENV_OPTIONAL) -> dict[str, str]:
    """PATH, HOME, USER and LANG, plus each `optional` variable that is set. Nothing else."""
    env = {
        "PATH": os.environ.get("PATH") or "/usr/bin:/bin",
        "HOME": str(Path.home()),
        "USER": os.environ.get("USER") or getpass.getuser(),
        "LANG": os.environ.get("LANG") or "en_US.UTF-8",
    }
    env.update({name: os.environ[name] for name in optional if os.environ.get(name)})
    return env


# Defaults.


def run_one_run_fn(config: Config) -> RunFn:
    """DEFAULT run_fn: work group 2's `run-one` code path, imported lazily so this module
    loads even while that code changes. It parses run-one's own arguments, so new run-one
    options keep their defaults. A run that did not end done, stuck or invalid-output is a
    failed launch. The run's round goes into run-one's `--round-id` (so status.json names
    it); the watch poll and tmux server come from the config (poll_seconds, tmux_socket),
    which run-one reads itself. If run-one refused before making a run dir, or crashed and left one
    `prepared` or `running`, its status.json is set to `failed` with the reason, so judge
    and report count the launch as a fail instead of waiting for it."""

    def run(task: Task, architecture: str, login: str, run_id: str) -> str:
        from harness import run_one  # work group 2

        task_file = _task_file(config, task)
        parser = argparse.ArgumentParser(add_help=False)
        run_one.add_arguments(parser)
        round_id = _round_of(config, run_id)
        args = parser.parse_args(["--task", str(task_file), "--architecture", architecture,
                                  "--login", login, "--run-id", run_id,
                                  *(["--round-id", round_id] if round_id else [])])
        errors, crash, code = io.StringIO(), None, None
        try:
            with contextlib.redirect_stderr(errors):
                code = run_one.run(config, args)
        except Exception as exc:  # recorded below as a failed launch
            crash = f"run-one raised {type(exc).__name__}: {exc}"
        finally:
            sys.stderr.write(errors.getvalue())
        status_file = Path(config.data_dir) / "runs" / run_id / "status.json"
        current = held.status_of(status_file.parent)  # a held run's record, never what a survivor wrote
        if current.get("status") in (rounds.DONE, rounds.STUCK, rounds.INVALID_OUTPUT):
            return current["status"]
        if current.get("status") != "failed":  # refused before a run dir, or left prepared/running
            reason = crash or (errors.getvalue().strip().splitlines() or [f"run-one exited with {code}"])[-1]
            write_json(status_file, {**current, "run_id": run_id, "task_id": task.id, "architecture": architecture,
                                     "login": login, "status": "failed", "reason": reason[:300]})
        return rounds.FAILED_LAUNCH

    return run


def _round_of(config: Config, run_id: str) -> str | None:
    """The round whose state.json holds `run_id`, as a run or an earlier attempt."""
    for state_file in sorted((Path(config.data_dir) / "rounds").glob("*/state.json")):
        state = read_json(state_file)
        for run in state.get("runs") or []:
            if not isinstance(run, dict):
                continue
            ids = [run.get("run_id")] + [a.get("run_id") for a in run.get("attempts") or [] if isinstance(a, dict)]
            if run_id in ids:
                return str(state.get("round_id") or state_file.parent.name)
    return None


def _task_file(config: Config, task: Task) -> Path:
    """The task.json in an approved set that holds exactly this task."""
    for candidate in sorted((Path(config.data_dir) / "tasks").glob(f"*/{task.id}/task.json")):
        try:
            if load_task_file(candidate) == task:
                return candidate
        except TaskError:
            continue
    raise TaskError(f"no approved task set holds task {task.id!r} as the round planned it")


def quota_reader(config: Config, *, probe: quota.Probe | None = None, clock: Callable[[], float] = time.time) -> quota.Reader:
    """DEFAULT quota reader: the headless probe, before every run. Status-line snapshots
    never decide the gate (a run could forge them)."""
    probe = probe or quota.claude_probe(config)
    return lambda login: quota.current_reading(config.data_dir, login, probe=probe, now=clock())


def judge_step(config: Config, round_id: str) -> int:
    from harness import judge

    parser = argparse.ArgumentParser(add_help=False)
    judge.add_arguments(parser)
    return judge.run(config, parser.parse_args([round_id]))


def report_step(config: Config, round_id: str) -> int:
    from harness import report

    parser = argparse.ArgumentParser(add_help=False)
    report.add_arguments(parser)
    return report.run(config, parser.parse_args([round_id, "--alert"]))


# Command: `nightly [--detach] [--set <id>] [--round <id>]` (registered in harness/cli.py).


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--detach", action="store_true",
                        help=f"start the loop in tmux session {SESSION} and return at once (for the scheduled start; "
                             "refused while runs are attended-only, ADR 0004)")
    parser.add_argument("--set", dest="set_id", metavar="SET_ID", help="run this approved set (default: the newest approved set)")
    parser.add_argument("--round", dest="round_id", metavar="ROUND_ID",
                        help="resume this round, or plan a new round with this id")


def run(config: Config, args: argparse.Namespace) -> int:
    def say(line: str) -> None:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}", flush=True)

    if args.detach and ATTENDED_ONLY:
        say("nightly: refused: runs are attended-only for now (ADR 0004). Start the round from a supervising "
            "session with `nightly` without --detach, and watch each run's tmux session; it prints one line per "
            "run event. --detach and the Orca automation (D9) are deferred.")
        return 2
    problems = harness_input_problems(config)
    if problems:
        for problem in problems:
            say(f"nightly: refused: {problem}. A run could change it; fix its owner, mode or link (ADR 0003)")
        return 2
    problem = claude_start_problem(config)  # `claude --version` under a run-like profile; no model call
    if problem:
        say(f"nightly: refused: {problem}")
        return 2
    if args.detach:
        return detach(config, set_id=args.set_id, round_id=args.round_id, out=say)
    if config.max_concurrent != 1:
        say(f"note: max_concurrent is {config.max_concurrent}, but the loop runs one run at a time (D8)")
    baseline = input_fingerprints(config)  # what the checks above passed: each launch compares against it
    return run_nightly(config, run_fn=run_one_run_fn(config), read_quota=quota_reader(config), judge=judge_step,
                       report=report_step, set_id=args.set_id, round_id=args.round_id, out=say,
                       input_check=lambda cfg: launch_problem(cfg, baseline=baseline))


def input_fingerprints(config: Config) -> dict[str, tuple[int, int, str] | None]:
    """claude_bin (the file it ends at) and the config file: inode, size and SHA-256 of
    each, or None if it cannot be read."""
    found: dict[str, tuple[int, int, str] | None] = {}
    for path in (Path(config.claude_bin).expanduser(), Path(config.path)):
        real = os.path.realpath(path)
        try:
            with open(real, "rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
                info = os.fstat(handle.fileno())
            found[str(path)] = (info.st_ino, info.st_size, digest)
        except OSError:
            found[str(path)] = None
    return found


def launch_problem(config: Config, *, baseline: dict | None = None) -> str | None:
    """The loop-start checks again, before each launch (N-recheck): the harness inputs
    (owner, mode, links), that claude_bin and the config file are the same files, with the
    same contents, as at loop start (N4-recheck), and claude's start under a run-like
    profile. None if all pass."""
    problems = harness_input_problems(config)
    if problems:
        return "; ".join(problems) + ". A run could change it; fix its owner, mode or link (ADR 0003)"
    if baseline is not None:
        now = input_fingerprints(config)
        changed = [name for name, mark in baseline.items() if now.get(name) != mark]
        if changed:
            return (f"{', '.join(changed)} changed since the loop started (another file, size or contents); "
                    "check it, then start the loop again (ADR 0003)")
    return claude_start_problem(config)
