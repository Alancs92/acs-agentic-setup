"""R6: `approve <set-id>` makes a set runnable; `list-sets` shows each set's status."""

from __future__ import annotations

import json

import pytest

from harness.cli import main
from harness.tasks import Finding, Task, TaskSet, load_set, runnable_sets, save_set


@pytest.fixture
def pending_set(write_config, tmp_path):
    data_dir = tmp_path / "data"
    task = Task(
        id="t-0001", kind="planted", source_repo="repo-a", head_ref="refs/heads/eval/t-0001",
        base_ref="refs/ate/tasks/t-0001/base", data_class="public",
        known_answer=(Finding("P1", "high", "src/app.py", 3, "Wrong check", "d"),), review_instructions="Review.",
    )
    save_set(data_dir, TaskSet(id="set-1", status="pending-approval", created_at="2026-12-18T00:00:00Z", tasks=(task,)))
    return write_config(data_dir=data_dir), data_dir


def test_a_new_set_is_pending_and_not_runnable(pending_set):
    _, data_dir = pending_set

    assert load_set(data_dir, "set-1").status == "pending-approval"
    assert runnable_sets(data_dir) == []


def test_approve_flips_the_set_and_makes_it_runnable(pending_set, capsys):
    config, data_dir = pending_set

    assert main(["approve", "set-1", "--config", str(config)]) == 0

    assert load_set(data_dir, "set-1").status == "approved"
    assert [s.id for s in runnable_sets(data_dir)] == ["set-1"]
    assert "set-1" in capsys.readouterr().out


def test_approve_refuses_an_unknown_set(pending_set, capsys):
    config, data_dir = pending_set

    assert main(["approve", "set-9", "--config", str(config)]) != 0

    assert "set-9" in capsys.readouterr().err
    assert runnable_sets(data_dir) == []


def test_approve_refuses_a_set_with_a_broken_known_answer(pending_set, capsys):
    config, data_dir = pending_set
    task_file = data_dir / "tasks" / "set-1" / "t-0001" / "task.json"
    task = json.loads(task_file.read_text())
    del task["known_answer"][0]["title"]
    task_file.write_text(json.dumps(task))

    assert main(["approve", "set-1", "--config", str(config)]) != 0

    assert "title" in capsys.readouterr().err
    assert runnable_sets(data_dir) == []


def test_list_sets_shows_each_set_and_its_status(pending_set, capsys):
    config, data_dir = pending_set
    save_set(data_dir, TaskSet(id="set-2", status="approved", created_at="2026-12-19T00:00:00Z", tasks=()))

    assert main(["list-sets", "--config", str(config)]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert any("set-1" in line and "pending-approval" in line and "1 task" in line for line in lines)
    assert any("set-2" in line and "approved" in line for line in lines)


def test_list_sets_with_no_sets_says_so(write_config, tmp_path, capsys):
    assert main(["list-sets", "--config", str(write_config(data_dir=tmp_path / "empty"))]) == 0

    assert "no task sets" in capsys.readouterr().out
