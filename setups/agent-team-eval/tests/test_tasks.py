"""R6: the task and task-set model, saved in the data directory."""

from __future__ import annotations

import json

import pytest

from harness.tasks import (
    Finding, Task, TaskError, TaskSet, approve, load_set, load_task_file, runnable_sets, save_set,
)


def a_task(task_id: str = "t-0001", **changes) -> Task:
    fields = dict(
        id=task_id,
        kind="real",
        source_repo="repo-a",
        head_ref=f"refs/ate/tasks/{task_id}/head",
        base_ref=f"refs/ate/tasks/{task_id}/base",
        data_class="work-code",
        known_answer=(
            Finding(id="F1", severity="high", file="src/app.py", line=12, title="Unchecked input", description="d"),
            Finding(id="F2", severity="low", file="src/app.py", line=None, title="Naming", description=""),
        ),
        review_instructions="Review the change.",
    )
    fields.update(changes)
    return Task(**fields)


def test_a_saved_set_loads_back_with_its_tasks_in_order(tmp_path):
    task_set = TaskSet(id="set-1", status="pending-approval", created_at="2026-12-18T00:00:00Z", tasks=(a_task("t-b"), a_task("t-a")))

    save_set(tmp_path, task_set)

    assert load_set(tmp_path, "set-1") == task_set
    assert json.loads((tmp_path / "tasks" / "set-1" / "set.json").read_text())["status"] == "pending-approval"
    assert (tmp_path / "tasks" / "set-1" / "t-a" / "task.json").is_file()


def test_approve_flips_a_pending_set_and_only_approved_sets_are_runnable(tmp_path):
    save_set(tmp_path, TaskSet(id="set-1", status="pending-approval", created_at="x", tasks=(a_task(),)))
    save_set(tmp_path, TaskSet(id="set-2", status="pending-approval", created_at="x", tasks=(a_task(),)))

    assert runnable_sets(tmp_path) == []

    approve(tmp_path, "set-2")

    assert load_set(tmp_path, "set-1").status == "pending-approval"
    assert load_set(tmp_path, "set-2").status == "approved"
    assert [s.id for s in runnable_sets(tmp_path)] == ["set-2"]


def test_an_unknown_set_is_refused(tmp_path):
    with pytest.raises(TaskError, match="no task set 'nope'"):
        approve(tmp_path, "nope")


@pytest.mark.parametrize("text, message", [('{"id": ', "is not valid JSON"), ("[1, 2]", "not a JSON object")])
def test_a_broken_set_file_is_refused_with_its_path(tmp_path, text, message):
    (tmp_path / "tasks" / "set-1").mkdir(parents=True)
    (tmp_path / "tasks" / "set-1" / "set.json").write_text(text)

    with pytest.raises(TaskError, match=message) as refused:
        load_set(tmp_path, "set-1")
    assert "set.json" in str(refused.value)


def test_a_set_id_that_is_a_path_is_refused(tmp_path):
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "set.json").write_text('{"id": "x", "status": "approved", "tasks": []}')

    with pytest.raises(TaskError):
        approve(tmp_path / "data", "../../outside")


def test_approve_refuses_a_set_whose_known_answer_was_edited_badly(tmp_path):
    save_set(tmp_path, TaskSet(id="set-1", status="pending-approval", created_at="x", tasks=(a_task(),)))
    task_file = tmp_path / "tasks" / "set-1" / "t-0001" / "task.json"
    task = json.loads(task_file.read_text())
    task["known_answer"][0]["severity"] = "important"
    task_file.write_text(json.dumps(task))

    with pytest.raises(TaskError, match="severity 'important'"):
        approve(tmp_path, "set-1")
    assert json.loads((tmp_path / "tasks" / "set-1" / "set.json").read_text())["status"] == "pending-approval"


@pytest.mark.parametrize("source_repo", ["~/code/work", "/abs/path", "owner/name", "../x", ""])
def test_source_repo_must_be_a_config_key_not_a_path_or_repo_name(source_repo):
    with pytest.raises(TaskError, match="source_repo"):
        a_task(source_repo=source_repo)


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"kind": "synthetic"}, "kind"),
        ({"data_class": "secret"}, "data class"),
        ({"known_answer": (Finding("F1", "high", "a.py", 1, "t", "d"), Finding("F1", "low", "b.py", 2, "t", "d"))}, "twice"),
    ],
)
def test_a_task_with_bad_fields_is_refused(changes, message):
    with pytest.raises(TaskError, match=message):
        a_task(**changes)


def test_a_finding_with_an_unknown_severity_is_refused():
    with pytest.raises(TaskError, match="severity 'nit'"):
        Finding(id="F1", severity="nit", file="a.py", line=1, title="t", description="d")


def test_a_task_file_loads_only_once_its_set_is_approved(tmp_path):
    """`run-one` takes a task file; it must never run a task from a pending set (R6)."""
    save_set(tmp_path, TaskSet(id="set-1", status="pending-approval", created_at="x", tasks=(a_task(),)))
    task_file = tmp_path / "tasks" / "set-1" / "t-0001" / "task.json"

    with pytest.raises(TaskError, match="not approved"):
        load_task_file(task_file)

    approve(tmp_path, "set-1")
    assert load_task_file(task_file) == a_task()


def test_a_task_file_outside_a_set_or_not_listed_by_it_is_refused(tmp_path):
    save_set(tmp_path, TaskSet(id="set-1", status="approved", created_at="x", tasks=(a_task(),)))
    stray = tmp_path / "tasks" / "set-1" / "t-0002" / "task.json"
    stray.parent.mkdir()
    stray.write_text((tmp_path / "tasks" / "set-1" / "t-0001" / "task.json").read_text().replace("t-0001", "t-0002"))
    loose = tmp_path / "elsewhere" / "t-0001" / "task.json"
    loose.parent.mkdir(parents=True)
    loose.write_text((tmp_path / "tasks" / "set-1" / "t-0001" / "task.json").read_text())

    with pytest.raises(TaskError, match="does not list"):
        load_task_file(stray)
    with pytest.raises(TaskError, match="not in a task set"):
        load_task_file(loose)
