"""R2: the unattended hook. A question gets the fixed auto-reply and counts; stops and
notifications are only recorded, for the watcher to judge.

The hook runs for PreToolUse on AskUserQuestion, for Stop, for Notification and for
UserPromptSubmit. Interruptions share one count, kept in the run's events.jsonl.
"""

from __future__ import annotations

import json

import pytest

from harness.hooks import events
from hook_runner import run_hook

AUTO_REPLY = "No one is available. Decide, state your assumption in the result, and continue."


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run"
    d.mkdir()
    return d


def fire(run_dir, event: str, *extra: str, in_process: bool = True, session: str = "s-1", **fields):
    payload = {"session_id": session, "transcript_path": "/x/s.jsonl", "cwd": "/c", "hook_event_name": event, **fields}
    code, out = run_hook("unattended.py", ["--run-dir", str(run_dir), *extra], json.dumps(payload), in_process=in_process)
    assert code == 0
    return json.loads(out) if out.strip() else None


def ask(run_dir, **kw):
    return fire(run_dir, "PreToolUse", tool_name="AskUserQuestion", tool_input={"questions": []}, **kw)


def kinds(run_dir) -> list[str]:
    """Event kinds in order, without the `session` bookkeeping event."""
    return [e["kind"] for e in events.read(run_dir) if e["kind"] != "session"]


def events_of(run_dir, kind):
    return [e for e in events.read(run_dir) if e["kind"] == kind]


def test_a_first_question_is_denied_with_the_auto_reply_and_counted(run_dir):
    out = ask(run_dir)

    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == AUTO_REPLY
    [event] = events_of(run_dir, "interruption")
    assert event["source"] == "ask"


def test_a_second_question_marks_the_run_stuck(run_dir):
    ask(run_dir)
    ask(run_dir)

    assert kinds(run_dir) == ["interruption", "stuck"]
    assert events_of(run_dir, "stuck")[0]["source"] == "ask"


def test_nothing_more_is_counted_once_the_run_is_stuck(run_dir):
    ask(run_dir)
    ask(run_dir)
    out = ask(run_dir)

    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert kinds(run_dir) == ["interruption", "stuck"]


def test_a_stop_is_never_blocked_and_only_recorded(run_dir):
    assert fire(run_dir, "Stop", last_assistant_message="Waiting for my teammates.") is None
    assert fire(run_dir, "Stop") is None

    stops = events_of(run_dir, "stop")
    assert [s["session_id"] for s in stops] == ["s-1", "s-1"]
    assert kinds(run_dir) == ["stop", "stop"]


@pytest.mark.parametrize("kind", ["prompt", "idle"])
def test_notifications_are_only_recorded(run_dir, kind):
    assert fire(run_dir, "Notification", "--notification", kind, message="Claude needs your attention") is None

    [event] = events_of(run_dir, "notification")
    assert event["type"] == kind
    assert kinds(run_dir) == ["notification"]


def test_a_prompt_submit_marks_its_session_active(run_dir):
    assert events.activity_at(run_dir, "s-1") is None

    assert fire(run_dir, "UserPromptSubmit", prompt="the brief") is None

    assert events.activity_at(run_dir, "s-1") is not None
    assert events.activity_at(run_dir, "s-2") is None
    assert kinds(run_dir) == []


def test_the_script_runs_as_claude_code_runs_it(run_dir):
    out = ask(run_dir, in_process=False)

    assert out["hookSpecificOutput"]["permissionDecisionReason"] == AUTO_REPLY
    assert kinds(run_dir) == ["interruption"]


def test_a_question_is_still_denied_when_the_run_dir_cannot_be_written(tmp_path):
    import subprocess
    import sys

    from hook_runner import hook_dir

    payload = {"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "tool_input": {}}
    proc = subprocess.run(
        [sys.executable, "-E", "-s", str(hook_dir() / "unattended.py"), "--run-dir", str(tmp_path / "missing")],
        input=json.dumps(payload), capture_output=True, text=True, timeout=10,
    )

    assert proc.returncode == 2
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecisionReason"] == AUTO_REPLY
    assert AUTO_REPLY in proc.stderr


def test_a_stop_that_cannot_be_recorded_is_still_let_through(tmp_path):
    import subprocess
    import sys

    from hook_runner import hook_dir

    proc = subprocess.run(
        [sys.executable, "-E", "-s", str(hook_dir() / "unattended.py"), "--run-dir", str(tmp_path / "missing")],
        input=json.dumps({"session_id": "s", "hook_event_name": "Stop"}), capture_output=True, text=True, timeout=10,
    )

    assert proc.returncode == 0  # exit 2 on Stop would block the stop, which a logging fault must not do


def test_the_interruption_count_is_shared_with_the_watcher(run_dir):
    assert events.count_interruption(run_dir, "notification", "s-1") == "interruption"
    ask(run_dir)

    assert kinds(run_dir) == ["interruption", "stuck"]
