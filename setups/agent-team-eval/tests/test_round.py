"""R7: a round is planned task by task with a saved seed, and its state resumes without re-running a run."""

from __future__ import annotations

import json
import re

import pytest

from harness import held
from harness import round as rounds
from harness.config import load_config
from harness.judge import round_run_dirs
from harness.tasks import load_set
from round_fixture import make_task, save_tasks

ARCHS = ("a-solo", "b-hub-and-spoke", "c-team-generalists", "d-team-specialists")


@pytest.fixture
def setup(write_config, tmp_path):
    data_dir = tmp_path / "data"
    save_tasks(data_dir, make_task("t-1"), make_task("t-2"), make_task("t-3"))
    config = load_config(write_config(data_dir=data_dir))
    return config, load_set(data_dir, "set-1")


def test_the_plan_is_task_major_and_every_architecture_runs_once_per_pass():
    order = rounds.plan(["t-1", "t-2"], ARCHS, runs_per_task=2, seed=11)

    assert [task for task, _, _ in order] == ["t-1"] * 8 + ["t-2"] * 8
    for start in range(0, 16, 4):  # each pass of a task: all four architectures, then the next pass
        one_pass = order[start : start + 4]
        assert sorted(arch for _, arch, _ in one_pass) == sorted(ARCHS)
        assert len({p for _, _, p in one_pass}) == 1
    assert [p for _, _, p in order[:8]] == [1, 1, 1, 1, 2, 2, 2, 2]


def test_the_same_seed_gives_the_same_order_and_another_seed_a_different_one():
    first = rounds.plan(["t-1", "t-2", "t-3"], ARCHS, runs_per_task=2, seed=11)

    assert rounds.plan(["t-1", "t-2", "t-3"], ARCHS, runs_per_task=2, seed=11) == first
    assert rounds.plan(["t-1", "t-2", "t-3"], ARCHS, runs_per_task=2, seed=12) != first


def test_a_new_round_saves_its_seed_set_and_runs_where_judge_and_report_read_them(setup):
    config, task_set = setup

    rnd = rounds.new_round(config, task_set, seed=5, architectures=ARCHS, now=100.0)

    state = json.loads((config.data_dir / "rounds" / rnd.id / "state.json").read_text())
    assert state["seed"] == 5
    assert state["set_id"] == "set-1"
    assert state["status"] == "open"
    assert state["position"] == 0
    assert len(state["runs"]) == 3 * 4 * config.runs_per_task
    assert len({r["run_id"] for r in state["runs"]}) == len(state["runs"])
    assert all(r["status"] == "pending" and r["login"] == "personal" for r in state["runs"])
    planned = [(r["task_id"], r["architecture"], r["pass"]) for r in state["runs"]]
    assert planned == rounds.plan(["t-1", "t-2", "t-3"], ARCHS, runs_per_task=2, seed=5)

    # The judge finds a round's runs through state.json: started runs only, in plan order.
    for run in state["runs"][:2]:
        (config.data_dir / "runs" / run["run_id"]).mkdir(parents=True)
        (config.data_dir / "runs" / run["run_id"] / "status.json").write_text(json.dumps({"status": "done"}))
    assert [d.name for d in round_run_dirs(config.data_dir, rnd.id)] == [r["run_id"] for r in state["runs"][:2]]


def test_run_ids_are_opaque_and_the_order_lives_in_the_state_only(setup):
    """A run can see its own run id (run dir, checkout, tmux session), so it names neither
    the set, the round, the task nor the architecture, nor where the run falls in the order."""
    config, task_set = setup

    rnd = rounds.new_round(config, task_set, seed=5, architectures=ARCHS)

    state = json.loads((config.data_dir / "rounds" / rnd.id / "state.json").read_text())
    for n, run in enumerate(state["runs"], start=1):
        assert re.fullmatch(r"r-[0-9a-f]{8}", run["run_id"]), run["run_id"]
        for hidden in (task_set.id, rnd.id, run["task_id"], *ARCHS):  # the pattern also leaves no room for the order
            assert hidden not in run["run_id"], (hidden, run["run_id"])
        assert run["order"] == n
    rnd.requeue(rnd.runs[0])
    assert re.fullmatch(r"r-[0-9a-f]{8}-a\d+", rnd.runs[0]["run_id"])


def test_round_ids_are_numbered_per_set_and_never_reused(setup):
    config, task_set = setup

    first = rounds.new_round(config, task_set, seed=1, architectures=ARCHS)
    second = rounds.new_round(config, task_set, seed=1, architectures=ARCHS)

    assert (first.id, second.id) == ("set-1-r1", "set-1-r2")
    with pytest.raises(rounds.RoundError, match="set-1-r1"):
        rounds.new_round(config, task_set, round_id="set-1-r1", architectures=ARCHS)


def test_a_resumed_round_skips_every_run_that_ended(setup):
    config, task_set = setup
    rnd = rounds.new_round(config, task_set, seed=5, architectures=ARCHS)
    for status in ("done", "stuck", "invalid-output", "failed-launch"):
        run = rnd.next_run()
        rnd.start(run, now=1.0)
        rnd.finish(run, status, now=2.0)
    rnd.save()

    again = rounds.load_round(config.data_dir, rnd.id)

    assert again.position == 4
    assert again.next_run()["run_id"] == again.runs[4]["run_id"]
    assert [r["status"] for r in again.runs[:4]] == ["done", "stuck", "invalid-output", "failed-launch"]
    assert len(again.pending()) == len(again.runs) - 4


def test_a_requeued_run_gets_a_new_run_id_and_keeps_its_attempts(setup):
    config, task_set = setup
    rnd = rounds.new_round(config, task_set, seed=5, architectures=ARCHS)
    run = rnd.next_run()
    first_id = run["run_id"]
    rnd.start(run, now=1.0)
    rnd.finish(run, "failed-launch", now=2.0, reason="tmux failed")

    rnd.requeue(run)

    assert run["status"] == "pending"
    assert run["run_id"] == f"{first_id}-a2"
    assert [(a["run_id"], a["status"]) for a in run["attempts"]] == [(first_id, "failed-launch")]
    assert rnd.next_run() is run


def test_only_a_held_record_ends_a_run_left_running_by_a_dead_loop(setup):
    """A run dir is the run's to write: a run still going after its loop died could mark
    itself done there and skip the finish audit. Only a held record (held.py), which no run
    can write, ends a run left running; every other is requeued, whatever its status.json says."""
    config, task_set = setup
    rnd = rounds.new_round(config, task_set, seed=5, architectures=ARCHS)
    kept, forged, lost = rnd.runs[0], rnd.runs[1], rnd.runs[2]
    for run in (kept, forged, lost):
        rnd.start(run, now=1.0)
    held.hold(config.data_dir, kept["run_id"], {"run_id": kept["run_id"], "status": "failed", "reason": "survivors"})
    forged_dir = config.data_dir / "runs" / forged["run_id"]
    forged_dir.mkdir(parents=True)
    (forged_dir / "status.json").write_text(json.dumps({"status": "done"}))
    rnd.save()

    again = rounds.load_round(config.data_dir, rnd.id)
    interrupted = again.recover(config.data_dir, now=3.0)

    assert again.runs[0]["status"] == rounds.FAILED_LAUNCH
    assert interrupted == [forged["run_id"], lost["run_id"]]
    for run, before in ((again.runs[1], forged), (again.runs[2], lost)):
        assert run["status"] == "pending" and run["run_id"] == f"{before['run_id']}-a2"
        assert run["attempts"][0]["status"] == "abandoned"


def test_a_task_no_login_may_see_is_refused_when_planning(write_config, tmp_path):
    data_dir = tmp_path / "data"
    save_tasks(data_dir, make_task("t-1"), make_task("t-9", data_class="work-code"))
    config = load_config(write_config(data_dir=data_dir))

    with pytest.raises(rounds.RoundError, match="work-code"):
        rounds.new_round(config, load_set(data_dir, "set-1"), architectures=ARCHS)
    assert not (data_dir / "rounds").exists()
