"""R7, R9: the nightly loop runs a round one run at a time, stops at the quota caps, resumes,
stops after three failed launches with one alert, and never runs a pending set."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import time
import uuid
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from harness import notify, nightly, quota
from harness import round as rounds
from harness.cli import build_parser
from harness.config import load_config
from harness.tasks import TaskSet, save_set
from round_fixture import make_task, save_tasks

CONFIG = """\
data_dir = "{data_dir}"
runs_per_task = 1

[logins.personal]
config_dir = "~/claude-personal"
classes = ["public", "personal"]
"""


@pytest.fixture
def config(write_config, tmp_path):
    data_dir = tmp_path / "data"
    save_tasks(data_dir, make_task("t-1"), make_task("t-2"))
    return load_config(write_config(CONFIG, data_dir=data_dir))


class FakeQuota:
    """The login's quota; each run adds its cost. Fractions, as quota.Reading holds them."""

    def __init__(self, seven_day=0.50, five_hour=0.10):
        self.seven_day, self.five_hour = seven_day, five_hour

    def read(self, login):
        return quota.Reading(five_hour=self.five_hour, seven_day=self.seven_day, five_hour_resets_at=None,
                             seven_day_resets_at=2_000_000.0, at=0.0, source="test")


class StubRuns:
    """A run_fn that records each call, writes the run's status.json and spends quota."""

    def __init__(self, config, fake_quota, outcomes=None, *, weekly=0.01, five_hour=0.05):
        self.config, self.quota, self.outcomes = config, fake_quota, list(outcomes or [])
        self.weekly, self.five_hour = weekly, five_hour
        self.calls = []

    def __call__(self, task, architecture, login, run_id):
        self.calls.append((task.id, architecture, login, run_id))
        status = self.outcomes.pop(0) if self.outcomes else "done"
        run_dir = self.config.data_dir / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "status.json").write_text(json.dumps({
            "run_id": run_id, "task_id": task.id, "architecture": architecture, "login": login,
            "status": "failed" if status == "failed-launch" else status, "reason": "stub reason"}))
        self.quota.seven_day += self.weekly
        self.quota.five_hour += self.five_hour
        return status


class Steps:
    """Stub judge and report. The report records the round-end alert as `report --alert` does."""

    def __init__(self, judge_code=0, report_code=0, alert="sent"):
        self.codes = {"judge": judge_code, "report": report_code}
        self.alert = alert
        self.calls = []

    def judge(self, config, round_id):
        self.calls.append(("judge", round_id))
        return self.codes["judge"]

    def report(self, config, round_id):
        self.calls.append(("report", round_id))
        alerts = config.data_dir / "rounds" / round_id / "alerts.json"
        alerts.write_text(json.dumps({f"agent-team-eval-round-{round_id}": {"status": self.alert}}))
        return self.codes["report"]


SYDNEY = ZoneInfo("Australia/Sydney")


def at(day=0, hour=23, minute=30):
    """A clock fixed at 23:30 Sydney time on 18 December 2026 plus `day` days (or the time given)."""
    moment = datetime(2026, 12, 18, hour, minute, tzinfo=SYDNEY) + timedelta(days=day)
    return lambda: moment.timestamp()


def night(config, runs, fake_quota, steps=None, *, alerts=None, clock=None, **kwargs):
    steps = steps or Steps()
    loop_stopped = partial(notify.loop_stopped, transport=(alerts if alerts is not None else []).append)
    return nightly.run_nightly(config, run_fn=runs, read_quota=fake_quota.read, judge=steps.judge,
                               report=steps.report, loop_stopped=loop_stopped, kill_session=lambda name: None,
                               out=lambda line: None, seed=3, clock=clock or at(0), **kwargs)


def only_round(config):
    (state_file,) = (config.data_dir / "rounds").glob("*/state.json")
    return rounds.load_round(config.data_dir, state_file.parent.name)


def test_a_round_cut_at_the_five_hour_cap_resumes_next_night_without_rerunning_a_run(config):
    fake = FakeQuota(five_hour=0.50)
    runs, steps = StubRuns(config, fake, five_hour=0.10), Steps()

    assert night(config, runs, fake, steps) == 0  # 0.50, 0.60, 0.70 run; 0.80 stops

    rnd = only_round(config)
    assert len(runs.calls) == 3
    assert rnd.position == 3
    assert rnd.state["stops"][-1]["kind"] == "five-hour-cap"
    assert steps.calls == []

    fake.five_hour = 0.0  # the 5-hour window reset during the day
    assert night(config, runs, fake, steps, clock=at(1)) == 0

    rnd = only_round(config)
    run_ids = [call[3] for call in runs.calls]
    assert run_ids == [run["run_id"] for run in rnd.runs]  # every run once, in plan order
    assert sorted((t, a) for t, a, _, _ in runs.calls) == sorted(
        (t, a) for t in ("t-1", "t-2") for a in rnds_architectures())
    assert all(run["status"] == "done" for run in rnd.runs)
    assert steps.calls == [("judge", rnd.id), ("report", rnd.id)]
    assert rnd.status == "finished"


def test_the_weekly_ceiling_ends_the_night_normally_and_the_round_resumes_after_the_reset(config):
    fake = FakeQuota(seven_day=0.85)  # above weekly_max (80% by default) before any run
    runs, steps = StubRuns(config, fake), Steps()

    assert night(config, runs, fake, steps) == 0  # an expected stop, like the other caps

    rnd = only_round(config)
    assert runs.calls == [] and steps.calls == []
    assert rnd.state["stops"][-1]["kind"] == "weekly-max"

    fake.seven_day = 0.05  # the weekly window reset
    assert night(config, runs, fake, steps, clock=at(1)) == 0
    assert len(runs.calls) == 8
    assert only_round(config).status == "finished"


def test_a_night_that_spends_the_weekly_cap_stops_and_the_next_night_runs_again(config):
    fake = FakeQuota(seven_day=0.10)  # low enough that three nights stay below weekly_max
    runs = StubRuns(config, fake, weekly=0.06)

    assert night(config, runs, fake) == 0  # tonight used 0, 0.06, 0.12 -> run; 0.18 -> stop

    rnd = only_round(config)
    assert len(runs.calls) == 3
    assert rnd.state["position"] == 3
    assert rnd.state["stops"][-1]["kind"] == "weekly-cap"

    fake.seven_day += 0.20  # the owner's own use during the day
    assert night(config, runs, fake, clock=at(1)) == 0  # night two takes its own baseline: 3 more runs
    assert len(runs.calls) == 6
    assert night(config, runs, fake, clock=at(2)) == 0  # night three ends the round
    assert len(runs.calls) == 8

    nights = only_round(config).state["nights"]
    assert [len(n["runs"]) for n in nights] == [3, 3, 2]
    assert [n["end"] for n in nights] == ["weekly-cap", "weekly-cap", "round-ended"]
    assert [n["quota"]["personal"]["weekly_used"] for n in nights] == pytest.approx([0.18, 0.18, 0.06])
    assert [r for n in nights for r in n["runs"]] == [r["run_id"] for r in only_round(config).runs]


def test_a_night_runs_noon_to_noon_in_its_time_zone():
    assert nightly.night_of(at(0)(), "Australia/Sydney") == "2026-12-18"
    assert nightly.night_of(at(1, hour=5, minute=59)(), "Australia/Sydney") == "2026-12-18"
    assert nightly.night_of(at(1, hour=12, minute=1)(), "Australia/Sydney") == "2026-12-19"
    two_utc = datetime(2026, 12, 18, 2, 0, tzinfo=ZoneInfo("UTC")).timestamp()  # 13:00 in Sydney
    assert (nightly.night_of(two_utc, "Australia/Sydney"), nightly.night_of(two_utc, "UTC")) == ("2026-12-18", "2026-12-17")


def test_a_second_start_in_the_same_night_continues_that_nights_budget(config):
    fake = FakeQuota(seven_day=0.30, five_hour=0.70)  # stays below weekly_max
    runs = StubRuns(config, fake, weekly=0.06, five_hour=0.05)

    night(config, runs, fake)  # 23:30: two runs (0.70, 0.75), then the 5-hour cap at 0.80
    assert len(runs.calls) == 2
    fake.five_hour = 0.0
    night(config, runs, fake, clock=at(1, hour=2))  # 02:00, same night: 0.12 used, one run, then 0.18
    assert len(runs.calls) == 3
    night(config, runs, fake, clock=at(1))  # the next night has its own budget
    assert len(runs.calls) == 6

    nights = only_round(config).state["nights"]
    assert [n["night"] for n in nights] == ["2026-12-18", "2026-12-19"]
    assert len(nights[0]["starts"]) == 2
    assert [len(n["runs"]) for n in nights] == [3, 3]
    assert nights[0]["quota"]["personal"]["weekly_used"] == pytest.approx(0.18)
    assert nights[0]["end"] == "weekly-cap"


def test_three_failed_launches_in_a_row_stop_the_loop_with_one_alert(config):
    fake, alerts = FakeQuota(), []
    runs = StubRuns(config, fake, outcomes=["failed-launch"] * 6)

    assert night(config, runs, fake, alerts=alerts) == 1

    rnd = only_round(config)
    assert len(runs.calls) == 3
    assert rnd.state["stops"][-1]["kind"] == "failed-launches"
    assert [a["dedupe_key"] for a in alerts] == [f"agent-team-eval-loop-{rnd.id}"]
    assert alerts[0]["priority"] == 2
    # The setup failed, not the architectures: those runs go back to pending under new run ids.
    assert [r["status"] for r in rnd.runs[:3]] == ["pending"] * 3
    assert [r["run_id"] for r in rnd.runs[:3]] == [f"{r['slot']}-a2" for r in rnd.runs[:3]]

    assert night(config, runs, fake, alerts=alerts) == 1  # still broken the next night
    assert [call[3] for call in runs.calls[3:]] == [f"{r['slot']}-a2" for r in rnd.runs[:3]]
    assert len(alerts) == 1  # one alert per round


def test_a_launch_that_works_resets_the_failed_launch_count(config):
    fake, alerts = FakeQuota(), []
    runs = StubRuns(config, fake, outcomes=["failed-launch", "failed-launch", "done"] * 3)

    assert night(config, runs, fake, alerts=alerts) == 0

    assert len(runs.calls) == 8
    assert alerts == []
    assert [r["status"] for r in only_round(config).runs][:3] == ["failed-launch", "failed-launch", "done"]


def test_a_pending_set_never_runs(write_config, tmp_path):
    data_dir = tmp_path / "data"
    save_set(data_dir, TaskSet(id="set-p", status="pending-approval", created_at="2026-12-18T00:00:00Z",
                               tasks=(make_task("t-1"),)))
    config = load_config(write_config(CONFIG, data_dir=data_dir))
    fake = FakeQuota()
    runs = StubRuns(config, fake)

    assert night(config, runs, fake) == 0
    assert night(config, runs, fake, set_id="set-p") == 2

    assert runs.calls == []
    assert not (data_dir / "rounds").exists()


def test_the_newest_approved_set_is_picked_and_its_open_round_resumed(config):
    save_set(config.data_dir, TaskSet(id="set-2", status="approved", created_at="2026-12-19T00:00:00Z",
                                      tasks=(make_task("t-9"),)))
    fake = FakeQuota(five_hour=0.75)
    runs = StubRuns(config, fake)

    night(config, runs, fake)  # one run, then the 5-hour cap
    fake.five_hour = 0.0
    night(config, runs, fake)

    assert {call[0] for call in runs.calls} == {"t-9"}
    assert len(runs.calls) == 4
    assert [p.parent.name for p in (config.data_dir / "rounds").glob("*/state.json")] == ["set-2-r1"]


def test_a_runs_login_no_longer_allowed_is_skipped_on_resume_not_failed(write_config, tmp_path):
    data_dir = tmp_path / "data"
    save_tasks(data_dir, make_task("t-1", data_class="public"), make_task("t-2", data_class="personal"))
    config = load_config(write_config(CONFIG, data_dir=data_dir))
    fake, alerts = FakeQuota(five_hour=0.75), []
    runs = StubRuns(config, fake)
    night(config, runs, fake, alerts=alerts)  # one run of t-1, then the 5-hour cap
    narrowed = load_config(write_config(CONFIG.replace('["public", "personal"]', '["personal"]'), data_dir=data_dir))
    fake.five_hour = 0.0

    assert night(narrowed, runs, fake, alerts=alerts, clock=at(1)) == 0

    rnd = only_round(narrowed)
    assert [c[0] for c in runs.calls] == ["t-1"] + ["t-2"] * 4
    t1 = [r for r in rnd.runs if r["task_id"] == "t-1"]
    assert [r["status"] for r in t1] == ["done", "skipped", "skipped", "skipped"]
    assert "public" in t1[1]["skipped"]["reason"]
    assert all(r["status"] == "done" for r in rnd.runs if r["task_id"] == "t-2")
    assert alerts == []
    assert rnd.status == "finished"


def test_a_round_whose_alert_was_not_sent_stays_open_until_it_is(config):
    fake = FakeQuota()
    runs = StubRuns(config, fake)

    first = Steps(alert="unsent")
    assert night(config, runs, fake, first) == 1
    assert only_round(config).status == "alert-pending"
    assert [name for name, _ in first.calls] == ["judge", "report"]

    second = Steps(alert="sent")
    assert night(config, runs, fake, second, clock=at(1)) == 0
    assert [name for name, _ in second.calls] == ["report"]  # judged already: only the alert is retried
    assert only_round(config).status == "finished"
    assert len(runs.calls) == 8


def test_the_lock_prevents_a_second_loop(config):
    fake = FakeQuota()
    runs = StubRuns(config, fake)
    lines = []

    with nightly.loop_lock(config.data_dir):
        code = nightly.run_nightly(config, run_fn=runs, read_quota=fake.read, judge=Steps().judge,
                                   report=Steps().report, out=lines.append)

    assert code == 1
    assert runs.calls == []
    assert any("another nightly loop" in line for line in lines)


def test_an_unknown_quota_stops_the_night_and_records_why(config):
    def unknown(login):
        raise quota.QuotaError("the probe exited with 1")

    runs = StubRuns(config, FakeQuota())
    code = nightly.run_nightly(config, run_fn=runs, read_quota=unknown, judge=Steps().judge,
                               report=Steps().report, out=lambda line: None)

    assert code == 1
    assert runs.calls == []
    stop = only_round(config).state["stops"][-1]
    assert stop["kind"] == "quota-unknown"
    assert "exited with 1" in stop["reason"]


def test_a_round_whose_judge_failed_is_judged_again_on_the_next_start(config):
    fake = FakeQuota()
    runs = StubRuns(config, fake)

    assert night(config, runs, fake, Steps(judge_code=1)) == 1
    assert only_round(config).status == "judging"

    steps = Steps()
    assert night(config, runs, fake, steps) == 0
    assert len(runs.calls) == 8
    assert [name for name, _ in steps.calls] == ["judge", "report"]
    assert only_round(config).status == "finished"
    assert night(config, runs, fake, Steps()) == 0  # a finished round does not run again
    assert len(runs.calls) == 8


def test_a_run_left_running_by_a_dead_loop_is_closed_and_run_again(config):
    fake = FakeQuota(five_hour=0.75)
    runs = StubRuns(config, fake)
    night(config, runs, fake)  # one run, then the cap
    rnd = only_round(config)
    lost = rnd.runs[1]
    rnd.start(lost, now=1.0)
    rnd.save()
    killed = []
    fake.five_hour = 0.0

    nightly.run_nightly(config, run_fn=runs, read_quota=fake.read, judge=Steps().judge, report=Steps().report,
                        kill_session=killed.append, out=lambda line: None)

    assert killed == [f"ate-{lost['run_id']}"]
    assert runs.calls[1][3] == f"{lost['slot']}-a2"


def test_a_finished_round_is_judged_and_reported_by_the_real_judge_and_report(config, capsys):
    from harness import judge

    fake = FakeQuota()
    runs = StubRuns(config, fake)
    verdict = '{"verdicts": [{"finding": "R1", "verdict": "matched", "known_id": "K1", "reason": "same"}]}'

    def judge_with_stub_model(cfg, round_id):
        for run_dir in judge.round_run_dirs(cfg.data_dir, round_id):
            (run_dir / "result.json").write_text(json.dumps({"task_id": "t", "architecture": "x", "assumptions": [],
                                                             "summary": "s", "findings": [{"id": "F1", "severity": "critical",
                                                             "file": "src/auth.py", "line": 10, "title": "t", "description": "d"}]}))
        judgements = judge.judge_round(cfg, round_id, model_call=lambda request: verdict)
        return 0 if all(j["status"] == "judged" for j in judgements) else 1

    code = nightly.run_nightly(config, run_fn=runs, read_quota=fake.read, judge=judge_with_stub_model,
                               report=nightly.report_step, kill_session=lambda name: None, out=lambda line: None)

    rnd = only_round(config)
    assert code == 0  # no [alerts] in this config: the alert is skipped and the round finishes
    assert rnd.status == "finished"
    card = json.loads((config.data_dir / "rounds" / rnd.id / "scorecard.json").read_text())
    assert sorted(r["run_id"] for r in card["runs"]) == sorted(r["run_id"] for r in rnd.runs)
    assert {r["architecture"] for r in card["ranking"]} == set(rnds_architectures())
    alerts = json.loads((config.data_dir / "rounds" / rnd.id / "alerts.json").read_text())
    assert [(key, entry["status"]) for key, entry in alerts.items()] == [(f"agent-team-eval-round-{rnd.id}", "skipped")]

    # A second start on the finished round runs nothing, leaves the report alone and exits 0.
    round_dir = config.data_dir / "rounds" / rnd.id
    files = lambda: {str(path.relative_to(round_dir)): path.read_bytes() for path in round_dir.rglob("*") if path.is_file()}
    before = files()
    assert any(name.startswith("judgements/") for name in before)  # the judge keeps judgements in the round dir
    again = nightly.run_nightly(config, run_fn=runs, read_quota=fake.read, judge=judge_with_stub_model,
                                report=nightly.report_step, kill_session=lambda name: None, out=lambda line: None)
    assert again == 0
    assert files() == before

class FakeTmux:
    def __init__(self, running=False):
        self.running, self.started = running, []

    def has_session(self, name):
        return self.running

    def new_session(self, name, cwd, command):
        self.started.append((name, cwd, command))


def test_detach_starts_the_loop_in_its_own_tmux_session_and_returns_at_once(config):
    tmux, lines = FakeTmux(), []

    assert nightly.detach(config, tmux=tmux, out=lines.append) == 0

    rnd = only_round(config)  # planned before detaching, so the exit code means something
    ((name, cwd, command),) = tmux.started
    assert name == "ate-nightly"
    assert Path(cwd) == nightly.SETUP_DIR
    assert "-m harness.cli nightly" in command
    assert f"--round {rnd.id}" in command
    assert f"--config {config.path}" in command
    assert "--detach" not in command
    assert str(config.data_dir / "nightly.log") in command
    assert all(run["status"] == "pending" for run in rnd.runs)


def test_the_detached_command_survives_the_shell(config):
    tmux = FakeTmux()
    nightly.detach(config, tmux=tmux, out=lambda line: None, python="/bin/echo")
    ((_, cwd, command),) = tmux.started

    subprocess.run(["sh", "-c", command], cwd=cwd, check=True)

    logged = (config.data_dir / "nightly.log").read_text().split()
    assert logged[:3] == ["-m", "harness.cli", "nightly"]
    assert logged[logged.index("--config") + 1] == str(config.path)
    assert logged[logged.index("--round") + 1] == only_round(config).id


def test_detach_refuses_while_a_loop_is_running(config):
    tmux = FakeTmux(running=True)

    assert nightly.detach(config, tmux=tmux, out=lambda line: None) == 1
    assert tmux.started == []


@pytest.fixture
def private_tmux():
    tmux = nightly.Tmux(socket=f"ate-nightly-test-{uuid.uuid4().hex[:8]}")
    yield tmux
    subprocess.run(["tmux", "-L", tmux.socket, "kill-server"], capture_output=True)
    socket_dir = Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"
    (socket_dir / tmux.socket).unlink(missing_ok=True)


def detach_and_read_env(config, tmux, tmp_path):
    """Detach with a stand-in python that prints its environment into nightly.log, then waits,
    so the tmux server stays up to be inspected (the fixture kills it)."""
    show_env = tmp_path / "show-env"
    show_env.write_text("#!/bin/sh\n/usr/bin/env\nexec sleep 30\n")
    show_env.chmod(0o755)
    assert nightly.detach(config, tmux=tmux, out=lambda line: None, python=str(show_env)) == 0
    log = config.data_dir / "nightly.log"
    deadline = time.time() + 10
    while time.time() < deadline and "PATH=" not in (log.read_text() if log.exists() else ""):
        time.sleep(0.1)
    return dict(line.split("=", 1) for line in log.read_text().splitlines() if "=" in line)


@pytest.fixture
def dirty_caller(config, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("AGENT_TEAM_EVAL_CONFIG", str(config.path))


def test_the_loop_gets_a_clean_environment_even_in_a_tmux_server_that_is_not(config, private_tmux, tmp_path,
                                                                              dirty_caller):
    # A tmux server already running with the caller's variables, as a long-lived one often is.
    subprocess.run(["tmux", "-L", private_tmux.socket, "new-session", "-d", "-s", "other", "sleep 60"],
                   check=True, env=dict(os.environ))

    seen = detach_and_read_env(config, private_tmux, tmp_path)

    assert "ANTHROPIC_BASE_URL" not in seen
    assert "CLAUDECODE" not in seen
    assert seen["PATH"] == os.environ["PATH"]
    assert seen["AGENT_TEAM_EVAL_CONFIG"] == str(config.path)
    assert {"HOME", "USER", "LANG"} <= set(seen)


def test_a_tmux_server_that_detach_starts_never_holds_the_callers_variables(config, private_tmux, tmp_path,
                                                                            dirty_caller):
    detach_and_read_env(config, private_tmux, tmp_path)

    server_env = subprocess.run(["tmux", "-L", private_tmux.socket, "show-environment", "-g"],
                                capture_output=True, text=True).stdout
    assert "PATH=" in server_env
    assert "ANTHROPIC_BASE_URL" not in server_env
    assert "CLAUDECODE" not in server_env


def test_detach_is_refused_while_runs_are_attended_only(config, monkeypatch, capsys):
    """ADR 0004: the owner starts each round from a supervising session and watches it, so
    neither `--detach` nor the Orca automation (which runs `nightly --detach`) may start one."""
    import argparse

    monkeypatch.setattr(nightly, "detach", lambda *a, **kw: pytest.fail("detach ran"))
    monkeypatch.setattr(nightly, "run_nightly", lambda *a, **kw: pytest.fail("the loop ran"))

    code = nightly.run(config, argparse.Namespace(detach=True, set_id=None, round_id=None))

    out = capsys.readouterr().out
    assert code == 2
    assert "attended" in out and "ADR 0004" in out and "without --detach" in out and "Orca" in out
    assert nightly.ATTENDED_ONLY is True


def test_the_nightly_command_is_registered():
    args = build_parser().parse_args(["nightly", "--detach", "--set", "set-1", "--round", "set-1-r2"])

    assert (args.detach, args.set_id, args.round_id) == (True, "set-1", "set-1-r2")


# The default run_fn: work group 2's run-one code path.


def test_the_default_run_fn_runs_run_one_and_maps_its_outcome(config, monkeypatch):
    from harness import run_one

    seen = []

    def fake_run(cfg, args):
        seen.append(args)
        run_dir = cfg.data_dir / "runs" / args.run_id
        if args.architecture == "a-solo":
            run_dir.mkdir(parents=True)
            (run_dir / "status.json").write_text(json.dumps({"status": "done"}))
            return 0
        if args.architecture == "b-hub-and-spoke":
            run_dir.mkdir(parents=True)
            (run_dir / "status.json").write_text(json.dumps({"status": "failed", "reason": "no hook fired"}))
            return 1
        if args.architecture == "d-team-specialists":
            run_dir.mkdir(parents=True)
            (run_dir / "status.json").write_text(json.dumps({"status": "running", "run_id": args.run_id}))
            raise RuntimeError("the watcher broke")
        return 2  # refused before a run dir was made

    monkeypatch.setattr(run_one, "run", fake_run)
    run_fn = nightly.run_one_run_fn(config)
    task = make_task("t-1")

    assert run_fn(task, "a-solo", "personal", "x-01") == "done"
    assert run_fn(task, "b-hub-and-spoke", "personal", "x-02") == "failed-launch"
    assert run_fn(task, "c-team-generalists", "personal", "x-03") == "failed-launch"

    assert Path(seen[0].task) == config.data_dir / "tasks" / "set-1" / "t-1" / "task.json"
    assert (seen[0].architecture, seen[0].login, seen[0].run_id) == ("a-solo", "personal", "x-01")
    refused = json.loads((config.data_dir / "runs" / "x-03" / "status.json").read_text())
    assert refused["status"] == "failed"  # so judge and report count the refused launch as a fail
    assert refused["architecture"] == "c-team-generalists"
    assert run_fn(task, "d-team-specialists", "personal", "x-04") == "failed-launch"
    crashed = json.loads((config.data_dir / "runs" / "x-04" / "status.json").read_text())
    assert (crashed["status"], crashed["reason"]) == ("failed", "run-one raised RuntimeError: the watcher broke")


def rnds_architectures():
    return rounds.ARCHITECTURE_NAMES


def test_the_default_run_fn_tells_run_one_the_round_of_the_run(config, monkeypatch):
    from harness import run_one

    seen = []

    def fake_run(cfg, args):
        seen.append(args)
        run_dir = cfg.data_dir / "runs" / args.run_id
        run_dir.mkdir(parents=True)
        (run_dir / "status.json").write_text(json.dumps({"status": "done"}))
        return 0

    monkeypatch.setattr(run_one, "run", fake_run)
    state = config.data_dir / "rounds" / "set-1-r1" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"round_id": "set-1-r1", "runs": [{"run_id": "set-1-r1-01-a2", "attempts": [{"run_id": "set-1-r1-01-a1"}]}]}))
    run_fn = nightly.run_one_run_fn(config)

    run_fn(make_task("t-1"), "a-solo", "personal", "set-1-r1-01-a2")
    run_fn(make_task("t-1"), "a-solo", "personal", "set-1-r1-01-a1")
    run_fn(make_task("t-1"), "a-solo", "personal", "not-in-a-round")

    assert [a.round_id for a in seen] == ["set-1-r1", "set-1-r1", None]


def test_the_loop_and_the_runs_share_one_tmux_class_and_server(config):
    from harness import launch

    tmux, lines = FakeTmux(), []
    nightly.detach(config, tmux=tmux, out=lines.append)

    assert nightly.Tmux is launch.Tmux
    assert "tmux -L ate attach -t ate-nightly" in lines[-1]


def test_a_sent_round_end_alert_is_found_for_a_long_round_id(config):
    from harness import notify

    long_id = "round-" + "x" * 120
    alerts = config.data_dir / "rounds" / long_id / notify.ALERTS_FILE
    alerts.parent.mkdir(parents=True)
    alerts.write_text(json.dumps({notify.dedupe_key("round", long_id): {"status": "sent"}}))

    assert nightly.round_alert_sent(config, long_id)


# B2: the loop refuses to start on inputs a run could have changed.


def inputs_config(write_config, tmp_path, *, bin_mode=0o755, config_mode=0o644, link_into_runs=False, token_mode=0o600):
    data = tmp_path / "data"
    target = tmp_path / "bin" / "claude"
    target.parent.mkdir()
    target.write_text("#!/bin/sh\n")
    target.chmod(bin_mode)
    claude_bin = target
    if link_into_runs:
        planted = data / "runs" / "r-1" / "claude"
        planted.parent.mkdir(parents=True)
        planted.write_text("#!/bin/sh\n")
        planted.chmod(0o755)
        claude_bin = tmp_path / "bin" / "claude-link"
        claude_bin.symlink_to(planted)
    token = tmp_path / "token"
    token.write_text("x")
    token.chmod(token_mode)
    path = write_config(f'data_dir = "{{data_dir}}"\nclaude_bin = "{claude_bin}"\n[logins.personal]\n'
                        f'config_dir = "{tmp_path}/login"\nclasses = ["public"]\ntoken_file = "{token}"\n', data_dir=data)
    path.chmod(config_mode)
    return load_config(path)


def test_owner_only_inputs_pass_the_loop_s_start_check(write_config, tmp_path):
    assert nightly.harness_input_problems(inputs_config(write_config, tmp_path)) == []


@pytest.mark.parametrize("changes, words", [
    ({"bin_mode": 0o775}, "writable"),
    ({"config_mode": 0o666}, "writable"),
    ({"link_into_runs": True}, "link into"),
    ({"token_mode": 0o644}, "readable"),
])
def test_the_loop_refuses_to_start_on_inputs_others_or_a_run_could_change(write_config, tmp_path, capsys, changes, words):
    config = inputs_config(write_config, tmp_path, **changes)
    args = build_parser().parse_args(["nightly", "--config", str(config.path)])

    code = nightly.run(config, args)

    assert code == 2
    assert words in capsys.readouterr().out


def test_the_loop_refuses_to_start_when_claude_does_not_start_under_a_run_s_profile(config, monkeypatch, capsys):
    monkeypatch.setattr(nightly, "harness_input_problems", lambda cfg: [])
    monkeypatch.setattr(nightly, "claude_start_problem", lambda cfg: "claude_bin does not start (a wrapper?)")
    monkeypatch.setattr(nightly, "run_nightly", lambda *a, **kw: pytest.fail("the loop must not start"))
    args = build_parser().parse_args(["nightly", "--config", str(config.path)])

    assert nightly.run(config, args) == 2
    assert "claude_bin does not start" in capsys.readouterr().out


def test_a_lost_run_is_closed_on_its_own_tmux_server_and_its_files_outside_the_run_dir_go(config, monkeypatch):
    from harness import sandbox

    data = config.data_dir
    (data / "gh-config" / "r-lost").mkdir(parents=True)
    profile = sandbox.profile_path(data, "r-lost")
    sandbox.write_profile(profile, "(version 1)\n")
    servers = []
    monkeypatch.setattr(nightly.Tmux, "kill_server", lambda self: servers.append(self.socket))
    monkeypatch.setattr(nightly.sandbox, "reap", lambda processes, **kw: [] if processes.marker == profile else ["wrong"])

    nightly.close_lost_run(config, "r-lost")

    assert servers == [f"{config.tmux_socket or 'ate'}-r-lost"]
    assert not (data / "gh-config" / "r-lost").exists()
    assert not profile.exists() and not sandbox.id_file(profile).exists()


def _held_run(config):
    """A run whose processes outlived the finish: its record, and a run dir it forged."""
    from harness import held, sandbox

    data = config.data_dir
    run_dir = data / "runs" / "r-held"
    run_dir.mkdir(parents=True)
    (run_dir / "status.json").write_text('{"status": "done"}')  # forged by a survivor
    (run_dir / "metrics.json").write_text('{"forged": true}')
    (data / "checkouts" / "r-held").mkdir(parents=True)
    profile = sandbox.profile_path(data, "r-held")
    sandbox.write_profile(profile, "(version 1)\n")
    final = {"run_id": "r-held", "status": "failed", "reason": "processes of the run survived the finish (pids 4242)"}
    held.hold(data, "r-held", final)
    return run_dir, profile, final


@pytest.mark.parametrize("still_alive", [[], [4242]])
def test_each_start_tries_again_to_kill_a_held_run_and_finishes_it_once_none_is_left(config, monkeypatch, still_alive):
    from harness import held

    run_dir, profile, final = _held_run(config)
    monkeypatch.setattr(nightly.Tmux, "kill_server", lambda self: None)
    monkeypatch.setattr(nightly.sandbox, "reap", lambda processes, **kw: list(still_alive) if processes.marker == profile else ["wrong"])

    nightly.retry_held_runs(config)

    if still_alive:
        assert held.held(config.data_dir) == ["r-held"]
        assert json.loads((run_dir / "status.json").read_text()) == {"status": "done"}  # still not touched
        assert profile.exists()
    else:
        assert held.held(config.data_dir) == []
        assert json.loads((run_dir / "status.json").read_text()) == final
        assert not (run_dir / "metrics.json").exists()  # nothing the survivor wrote passes for the harness's
        assert not (config.data_dir / "checkouts" / "r-held").exists() and not profile.exists()
    assert held.status_of(run_dir)["status"] == "failed"


def test_a_held_run_is_failed_for_the_round_whatever_its_run_dir_says(config):
    from harness import held

    run_dir, _, _ = _held_run(config)

    assert held.status_of(run_dir)["status"] == "failed"
    assert held.status_of(config.data_dir / "runs" / "r-none") == {}


def test_held_runs_are_retried_after_every_run_and_at_the_loop_s_end(config, monkeypatch):
    """A survivor keeps the network and its token until it is killed: never wait a day."""
    calls = []
    monkeypatch.setattr(nightly, "retry_held_runs", lambda cfg, **kw: calls.append(len(runs.calls)) or [])
    fake = FakeQuota()
    runs = StubRuns(config, fake)

    assert night(config, runs, fake) == 0

    assert len(runs.calls) == 8
    assert calls == [0, *range(1, 9), 8]  # the start, after each of the 8 runs, the end


def test_the_loop_s_end_retries_held_runs_even_when_the_night_stops_early(config, monkeypatch):
    calls = []
    monkeypatch.setattr(nightly, "retry_held_runs", lambda cfg, **kw: calls.append("retry") or [])
    fake = FakeQuota(seven_day=0.85)  # stops before any run

    night(config, StubRuns(config, fake), fake)

    assert calls == ["retry", "retry"]


def test_the_owner_is_alerted_once_for_each_run_still_held(config, monkeypatch):
    from harness import held

    run_dir, profile, final = _held_run(config)
    held.hold(config.data_dir, "r-held", {**final, "round_id": "rnd-1"})
    (config.data_dir / "rounds" / "rnd-1").mkdir(parents=True)
    monkeypatch.setattr(nightly.Tmux, "kill_server", lambda self: None)
    monkeypatch.setattr(nightly.sandbox, "reap", lambda processes, **kw: [4242])
    sent = []
    alert = partial(notify.run_held, transport=sent.append)

    nightly.retry_held_runs(config, alert=alert)
    nightly.retry_held_runs(config, alert=alert)

    assert len(sent) == 1
    assert "r-held" in sent[0]["title"] and sent[0]["dedupe_key"] == notify.dedupe_key("held", "r-held")
    assert "4242" in sent[0]["body"]


def test_a_held_run_with_no_round_found_says_its_alert_was_not_sent(config, monkeypatch):
    """No round, no alerts.json to dedupe in: the alert cannot go, and the loop must say so."""
    _held_run(config)  # its record has no round_id, and no round plans r-held
    monkeypatch.setattr(nightly.Tmux, "kill_server", lambda self: None)
    monkeypatch.setattr(nightly.sandbox, "reap", lambda processes, **kw: [4242])
    lines, sent = [], []

    nightly.retry_held_runs(config, out=lines.append, alert=partial(notify.run_held, transport=sent.append))

    assert sent == []
    assert any("r-held" in line and "alert" in line and "not sent" in line for line in lines), lines


def test_the_inputs_are_checked_again_before_every_run(config):
    """claude_bin or the config could be swapped during the night: check before each launch."""
    checks = []
    fake = FakeQuota()
    runs = StubRuns(config, fake)

    assert night(config, runs, fake, input_check=lambda cfg: checks.append(len(runs.calls))) == 0

    assert checks == list(range(8))  # before each of the 8 runs


def test_the_night_stops_before_a_run_when_the_inputs_fail_the_check(config):
    fake = FakeQuota()
    runs = StubRuns(config, fake)
    alerts = []
    problems = iter([None, None, "claude_bin is writable by group"])

    assert night(config, runs, fake, alerts=alerts, input_check=lambda cfg: next(problems, "again")) == 1

    assert len(runs.calls) == 2
    rnd = only_round(config)
    assert rnd.state["stops"][-1]["kind"] == "inputs"
    assert "claude_bin is writable by group" in rnd.state["stops"][-1]["reason"]
    assert len(rnd.pending()) == 6  # the third run never started; the next start resumes there
    assert len(alerts) == 1


def test_the_loop_checks_inputs_and_claude_s_start_before_each_run_in_production(config, monkeypatch):
    seen = {}
    monkeypatch.setattr(nightly, "harness_input_problems", lambda cfg: [])
    monkeypatch.setattr(nightly, "claude_start_problem", lambda cfg: None)
    monkeypatch.setattr(nightly, "run_nightly", lambda *a, **kw: seen.update(kw) or 0)
    args = build_parser().parse_args(["nightly", "--config", str(config.path)])

    assert nightly.run(config, args) == 0
    check = seen["input_check"]
    assert check(config) is None
    monkeypatch.setattr(nightly, "harness_input_problems", lambda cfg: ["config file is writable by others"])
    assert "config file is writable by others" in check(config)
    monkeypatch.setattr(nightly, "harness_input_problems", lambda cfg: [])
    monkeypatch.setattr(nightly, "claude_start_problem", lambda cfg: "claude_bin does not start")
    assert "claude_bin does not start" in check(config)


def test_a_config_or_claude_bin_replaced_after_the_loop_started_stops_the_next_launch(config, monkeypatch, tmp_path):
    """Review 4, N4-recheck: the loop-start checks pass on the files as they were; a file
    swapped or rewritten later (same owner and mode) must not reach the next run."""
    claude = tmp_path / "claude-bin"
    claude.write_bytes(b"binary one")
    config = dataclasses.replace(config, claude_bin=claude)
    seen = {}
    monkeypatch.setattr(nightly, "harness_input_problems", lambda cfg: [])
    monkeypatch.setattr(nightly, "claude_start_problem", lambda cfg: None)
    monkeypatch.setattr(nightly, "run_nightly", lambda *a, **kw: seen.update(kw) or 0)
    nightly.run(config, build_parser().parse_args(["nightly", "--config", str(config.path)]))
    check = seen["input_check"]
    assert check(config) is None

    claude.write_bytes(b"binary two")  # same size, other contents
    assert "claude-bin" in check(config) and "changed since the loop started" in check(config)
    claude.write_bytes(b"binary one")
    assert check(config) is None
    replacement = tmp_path / "other"
    replacement.write_bytes(b"binary one")
    os.replace(replacement, claude)  # same contents, another file
    assert "changed since the loop started" in check(config)
    claude_back = config.path.read_text()
    config.path.write_text(claude_back + "\n# edited\n")
    assert str(config.path) in check(config)


def test_the_loop_start_retries_held_runs(config, monkeypatch):
    seen = []
    monkeypatch.setattr(nightly, "retry_held_runs", lambda cfg, **kw: seen.append(cfg) or [])

    class Stop(BaseException):
        pass

    def stop(*a, **kw):
        assert seen == [config]  # before anything else of the night
        raise Stop

    with pytest.raises(Stop):
        nightly.run_nightly(config, run_fn=stop, read_quota=stop, judge=stop, report=stop,
                            loop_stopped=stop, out=lambda line: None, clock=at(0))

    assert seen == [config, config]  # and again on the way out


@pytest.mark.parametrize("still_alive", [[], [4242]])
def test_a_lost_run_is_held_until_none_of_its_processes_is_left(config, monkeypatch, still_alive):
    """A lost run whose processes outlive the kill keeps the network and its token: it is held
    like a run that outlived its finish (retried at each start, the owner alerted). Once none
    is left, its checkout goes and its run dir gets the harness's final status, not its own."""
    from harness import held, sandbox

    fake = FakeQuota(five_hour=0.75)
    runs = StubRuns(config, fake)
    night(config, runs, fake)  # one run, then the cap
    rnd = only_round(config)
    lost = rnd.runs[1]
    rnd.start(lost, now=1.0)
    rnd.save()
    data, run_id = config.data_dir, lost["run_id"]
    run_dir = data / "runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "status.json").write_text('{"status": "done"}')  # written by the lost run itself
    (data / "checkouts" / run_id).mkdir(parents=True)
    profile = sandbox.profile_path(data, run_id)
    sandbox.write_profile(profile, "(version 1)\n")
    monkeypatch.setattr(nightly.Tmux, "kill_server", lambda self: None)
    monkeypatch.setattr(nightly.sandbox, "reap",
                        lambda processes, **kw: list(still_alive) if processes.marker == profile else [])
    fake.five_hour = 0.0

    nightly.run_nightly(config, run_fn=runs, read_quota=fake.read, judge=Steps().judge, report=Steps().report,
                        out=lambda line: None)

    assert runs.calls[1][3] == f"{lost['slot']}-a2"  # it runs again either way
    assert held.status_of(run_dir)["status"] == "failed"
    if still_alive:
        assert held.held(data) == [run_id]
        assert json.loads((run_dir / "status.json").read_text()) == {"status": "done"}  # not touched while alive
        assert (data / "checkouts" / run_id).exists() and profile.exists()
        alerts = json.loads((data / "rounds" / rnd.id / notify.ALERTS_FILE).read_text())
        assert notify.dedupe_key("held", run_id) in alerts
    else:
        assert held.held(data) == []
        assert "loop that stopped" in json.loads((run_dir / "status.json").read_text())["reason"]
        assert not (data / "checkouts" / run_id).exists() and not profile.exists()
