"""R1 and R2: the watcher's state transitions, driven by files in the run dir.

No tmux and no real waiting: a fake session records what the watcher does to it, and a fake
clock moves forward on each poll and changes files at set times. The clock starts at the
real time, so files the test writes look fresh to the watcher.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from conftest import SETUP_DIR
from harness import held, watch
from harness.hooks import events
from harness.metrics import project_slug
from harness.watch import RunTarget, watch_run

AUTO_REPLY = "No one is available. Decide, state your assumption in the result, and continue."
GOOD = {"task_id": "t1", "findings": [], "assumptions": [], "summary": "Nothing found."}
FIXTURES = SETUP_DIR / "tests" / "fixtures" / "transcripts"


class FakeSession:
    """A tmux session around a claude process. By default the process exits at once on
    /exit and on kill; a test can set on_exit_request or on_kill to make it linger."""

    def __init__(self):
        self.is_alive = True  # the tmux session
        self.process_running = True  # the claude process in its pane
        self.replies: list[str] = []
        self.keys: list[tuple[str, ...]] = []
        self.exit_requests = 0
        self.killed = False
        self.screen = "screen text"
        self.after_keys = None  # the screen after a key press, if it changes
        self.on_exit_request = None
        self.on_kill = None
        self.on_reap = None
        self.survivors: list[int] = []
        self.reaped = 0

    def alive(self):
        return self.is_alive and not self.killed

    def exited(self):
        return not self.process_running or not self.is_alive

    def request_exit(self):
        if not self.alive():
            raise RuntimeError("tmux send-keys failed: can't find session")
        self.exit_requests += 1
        if self.on_exit_request is not None:
            self.on_exit_request()
        else:
            self.process_running = self.is_alive = False

    def send_reply(self, text):
        if not self.alive():
            raise RuntimeError("tmux send-keys failed: can't find session")
        self.replies.append(text)

    def press(self, *keys):
        if not self.alive():
            raise RuntimeError("tmux send-keys failed: can't find session")
        self.keys.append(keys)
        if self.after_keys is not None:
            self.screen = self.after_keys

    def capture(self):
        return self.screen

    def kill(self):
        self.killed = True
        if self.on_kill is not None:
            self.on_kill()
        else:
            self.process_running = False

    def reap(self):
        """Kill every process of the run; return those still alive."""
        self.reaped += 1
        if self.on_reap is not None:
            self.on_reap()
        return list(self.survivors)


TRUST_SCREEN = """ Accessing workspace:
 /data/checkouts/r1
 Quick safety check: Is this a project you created or one you trust?
 Claude Code'll be able to read, edit, and execute files here.
 {no}No, exit
 {yes}Yes, I trust this folder
 enter to confirm · esc to cancel
"""


class FakeClock:
    def __init__(self):
        self.start = self.now = float(int(time.time()))
        self.actions: list[tuple[float, object]] = []

    def __call__(self):
        return self.now

    def at(self, seconds, action):
        self.actions.append((self.start + seconds, action))

    def every(self, seconds, until, action):
        for t in range(seconds, until + 1, seconds):
            self.at(t, action)

    def sleep(self, seconds):
        self.now += seconds
        due = sorted((a for a in self.actions if a[0] <= self.now), key=lambda a: a[0])
        for item in due:
            self.actions.remove(item)
            item[1]()


@pytest.fixture
def run(tmp_path):
    clock = FakeClock()
    target = RunTarget(
        run_id="r1",
        architecture="c-team-generalists",
        run_dir=tmp_path / "data" / "runs" / "r1",
        checkout=tmp_path / "data" / "checkouts" / "r1",
        config_dir=tmp_path / "login",
        agents=("generalist-1", "generalist-2", "generalist-3"),
    )
    target.run_dir.mkdir(parents=True)
    target.checkout.mkdir(parents=True)
    events.append(target.run_dir, {"kind": "session", "session_id": "s-lead", "transcript_path": None}, now=clock.now)
    slug = target.config_dir / "projects" / project_slug(target.checkout)

    class Run:
        pass

    r = Run()
    r.target, r.home, r.clock, r.session, r.slug = target, tmp_path / "home", clock, FakeSession(), slug

    def watch(lead_transcript=True, **kw):
        """lead_transcript: give the run a quiet lead transcript if the test made none, since
        the finish audit fails a run with no lead transcript (review 5, S2)."""
        has_lead = slug.exists() and any(p.parent.name != "subagents" for p in slug.rglob("*.jsonl"))
        if lead_transcript and not has_lead:
            slug.mkdir(parents=True, exist_ok=True)
            (slug / "s-lead.jsonl").write_text('{"type": "summary"}\n')
            os.utime(slug / "s-lead.jsonl", (clock.start - 1, clock.start - 1))
        options = dict(started_at=clock.start, poll_seconds=5, stuck_minutes=45, startup_minutes=5, idle_minutes=3, settle_seconds=10)
        options.update(kw)
        return watch_run(r.target, r.session, clock=clock, sleep=clock.sleep, home=r.home, **options)

    def write_result(data=GOOD):
        path = target.run_dir / "result.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        os.utime(path, (clock.now, clock.now))  # written now, on the fake clock

    def stop(session="s-lead"):
        events.append(target.run_dir, {"kind": "stop", "session_id": session}, now=clock.now)

    def active(session="s-lead"):
        events.touch_activity(target.run_dir, session)
        os.utime(target.run_dir / "activity" / session, (clock.now, clock.now))

    def grow(name="s-mate.jsonl"):
        path = slug / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write("{}\n")
        os.utime(path, (clock.now, clock.now))

    r.watch, r.write_result, r.stop, r.active, r.grow = watch, write_result, stop, active, grow
    r.status = lambda: json.loads((target.run_dir / "status.json").read_text())
    r.metrics = lambda: json.loads((target.run_dir / "metrics.json").read_text())
    r.elapsed = lambda: clock.now - clock.start
    return r


def copy_audited_fixtures(run) -> None:
    """The transcript fixtures without the lead's half-written line, which the finish audit
    would refuse as unreadable (review 5, S2); the metrics tests keep it."""
    shutil.copytree(FIXTURES, run.slug)
    lead = run.slug / "s-lead.jsonl"
    kept = []
    for line in lead.read_text().splitlines():
        try:
            json.loads(line)
        except ValueError:
            continue
        kept.append(line)
    lead.write_text("".join(line + "\n" for line in kept))


def kinds(run_dir):
    return [e["kind"] for e in events.read(run_dir)]


def interruptions(run_dir):
    return [e for e in events.read(run_dir) if e["kind"] == "interruption"]


# --- the result ends the run -------------------------------------------------------------


def test_a_valid_result_finishes_the_run(run):
    run.clock.at(60, lambda: (run.target.run_dir / "review.md").write_text("# Review\n"))
    run.clock.at(60, run.write_result)

    status = run.watch()

    assert status["status"] == "done"
    assert run.session.killed
    assert not run.target.checkout.exists()
    assert run.status()["status"] == "done"
    assert run.status()["review_md"] is True
    assert run.metrics()["wall_clock_seconds"] == 60
    assert run.metrics()["architecture"] == "c-team-generalists"
    assert run.metrics()["interruptions"] == 0
    assert run.metrics()["team_degenerate"] is True  # a team run whose lead heard from no teammate
    assert json.loads((run.target.run_dir / "result.json").read_text())["architecture"] == "c-team-generalists"


def plant_harness_files(run_dir):
    """What a run could leave to fool the finish, the judge or the scorecard."""
    (run_dir / "judgement.json").write_text(json.dumps({"status": "judged", "run_status": "done", "score": 1.0, "passed": True}))
    (run_dir / "metrics.json").write_text(json.dumps({"interruptions": 0, "wall_clock_seconds": 1}))
    (run_dir / "transcripts").mkdir()
    (run_dir / "transcripts" / "forged.jsonl").write_text("{}\n")
    (run_dir / "status.json").write_text(json.dumps({
        "run_id": "r-other", "task_id": "t-other", "architecture": "a-solo", "round_id": "round-other",
        "seed": 1, "status": "done", "login": "someone-else"}))


def test_the_finish_deletes_harness_files_the_run_planted_and_rebuilds_status_from_the_plan(run):
    plant_harness_files(run.target.run_dir)
    run.write_result()
    identity = {"run_id": "r1", "task_id": "t1", "architecture": "c-team-generalists", "round_id": "round-1",
                "seed": 7, "login": "personal"}

    run.watch(identity=identity)

    run_dir = run.target.run_dir
    assert not (run_dir / "judgement.json").exists()
    assert not (run_dir / "transcripts" / "forged.jsonl").exists()
    assert run.metrics()["wall_clock_seconds"] != 1  # the harness's own metrics.json
    status = run.status()
    assert {k: status[k] for k in identity} == identity
    assert status["status"] == "done"


def test_the_finish_never_keeps_identity_fields_from_the_status_on_disk(run):
    plant_harness_files(run.target.run_dir)
    run.write_result()

    run.watch()

    status = run.status()
    assert (status["run_id"], status["architecture"]) == ("r1", "c-team-generalists")
    assert "t-other" not in status.values() and "round-other" not in status.values()
    assert "someone-else" not in status.values() and status.get("seed") != 1


def test_the_harness_files_are_listed_in_one_place():
    from harness.watch import HARNESS_FILES

    assert {"judgement.json", "metrics.json", "pane.txt", "transcripts"} <= set(HARNESS_FILES)


def test_the_run_s_transcripts_are_copied_into_the_run_dir(run):
    shutil.copytree(FIXTURES, run.slug)
    run.write_result()

    run.watch()

    root = run.target.run_dir / "transcripts"
    copied = sorted(p.relative_to(root).as_posix() for p in root.rglob("*.jsonl"))
    assert copied == ["s-lead.jsonl", "s-lead/subagents/agent-a1.jsonl", "s-mate.jsonl"]
    assert run.metrics()["tokens"]["output_tokens"] == 60


def test_a_result_that_breaks_the_schema_is_invalid_output_after_a_short_wait(run):
    run.write_result({"task_id": "t1"})

    status = run.watch()

    assert status["status"] == "invalid-output"
    assert any("findings" in e for e in status["errors"])
    assert run.elapsed() >= 10
    assert run.session.killed
    assert not run.target.checkout.exists()


def test_a_result_fixed_within_the_wait_is_accepted(run):
    run.write_result('{"task_id": ')
    run.clock.at(5, run.write_result)

    assert run.watch()["status"] == "done"


# --- R2: a lead that stopped and sits waiting --------------------------------------------


def test_a_stop_with_every_transcript_quiet_gets_one_typed_reply(run):
    run.clock.at(30, run.stop)
    run.clock.at(30 + 3 * 60 + 30, run.write_result)

    status = run.watch()

    assert status["status"] == "done"
    assert run.session.replies == [AUTO_REPLY]
    [event] = interruptions(run.target.run_dir)
    assert event["source"] == "stop"
    assert event["ts"] - run.clock.start == pytest.approx(30 + 180, abs=5)
    assert run.metrics()["interruptions"] == 1


def test_a_stop_while_teammates_keep_working_is_not_an_interruption(run):
    run.clock.at(30, run.stop)  # the lead waits for its teammates
    run.clock.every(60, 900, run.grow)  # a teammate's transcript keeps growing for 15 minutes
    run.clock.at(960, run.write_result)

    status = run.watch()

    assert status["status"] == "done"
    assert run.session.replies == []
    assert interruptions(run.target.run_dir) == []


def test_teammates_finishing_and_going_quiet_starts_the_wait(run):
    run.clock.at(30, run.stop)
    run.clock.every(60, 600, run.grow)
    run.clock.at(1200, run.write_result)

    run.watch()

    [event] = interruptions(run.target.run_dir)
    assert event["ts"] - run.clock.start == pytest.approx(600 + 180, abs=5)


def test_a_lead_that_went_back_to_work_after_its_stop_is_not_waiting(run):
    run.clock.at(30, run.stop)
    run.clock.at(90, run.active)  # a teammate reported back; the lead started a long test run
    run.clock.at(900, run.write_result)

    run.watch()

    assert run.session.replies == []
    assert interruptions(run.target.run_dir) == []


def test_waiting_a_second_time_marks_the_run_stuck(run):
    run.clock.at(30, run.stop)
    run.clock.at(240, run.active)  # the typed reply landed and the lead went on
    run.clock.at(300, run.stop)  # then it stopped again with no result

    status = run.watch()

    assert status["status"] == "stuck"
    assert run.session.replies == [AUTO_REPLY]
    assert kinds(run.target.run_dir)[-1] == "stuck"
    assert run.elapsed() == pytest.approx(300 + 180, abs=5)


def test_a_reply_that_changes_nothing_marks_the_run_stuck(run):
    run.clock.at(30, run.stop)

    status = run.watch()

    assert status["status"] == "stuck"
    assert run.session.replies == [AUTO_REPLY]
    assert run.elapsed() == pytest.approx(30 + 180 + 180, abs=10)


def test_a_question_and_a_later_wait_share_one_count(run):
    events.append(run.target.run_dir, {"kind": "interruption", "source": "ask"}, now=run.clock.now)
    run.clock.at(30, run.stop)

    status = run.watch()

    assert status["status"] == "stuck"
    assert run.session.replies == []


# --- other ends --------------------------------------------------------------------------


def test_a_stuck_event_closes_the_run_and_keeps_partial_transcripts(run):
    copy_audited_fixtures(run)
    run.clock.at(300, lambda: events.append(run.target.run_dir, {"kind": "stuck", "source": "ask"}))

    status = run.watch()

    assert status["status"] == "stuck"
    assert run.session.killed
    assert (run.target.run_dir / "transcripts" / "s-lead.jsonl").exists()
    assert (run.target.run_dir / "pane.txt").read_text() == "screen text"
    assert run.metrics()["stuck"] is True


def test_the_time_limit_marks_the_run_stuck(run):
    run.clock.every(60, 3600, run.grow)  # busy all along, never a result

    status = run.watch(stuck_minutes=45)

    assert status["status"] == "stuck"
    assert run.elapsed() == pytest.approx(45 * 60, abs=5)
    last = events.read(run.target.run_dir)[-1]
    assert (last["kind"], last["source"]) == ("stuck", "time-limit")


def test_a_session_that_ends_without_a_result_failed(run):
    run.clock.at(20, lambda: setattr(run.session, "is_alive", False))

    status = run.watch()

    assert status["status"] == "failed"
    assert "without a result" in status["reason"]


def test_a_session_that_ends_right_after_writing_its_result_is_done(run):
    def finish():
        run.write_result()
        run.session.is_alive = False

    run.clock.at(20, finish)

    assert run.watch()["status"] == "done"


def test_a_session_that_ends_leaving_a_broken_result_is_invalid_output_at_once(run):
    def finish():
        run.write_result({"task_id": "t1"})
        run.session.is_alive = False

    run.clock.at(20, finish)

    assert run.watch()["status"] == "invalid-output"
    assert run.elapsed() < 30


def test_no_hook_activity_after_launch_is_a_failed_launch(run):
    (run.target.run_dir / "events.jsonl").unlink()

    status = run.watch(startup_minutes=5)

    assert status["status"] == "failed"
    assert "startup" in status["reason"]
    assert run.elapsed() == pytest.approx(300, abs=5)
    assert (run.target.run_dir / "pane.txt").exists()


def test_an_incomplete_audit_keeps_the_reason_the_run_ended_with(run):
    """Smoke run r-39f0dcc3: the audit's reason replaced the startup failure's, so the alert
    pointed at the audit and not at the dialog that held the session."""
    (run.target.run_dir / "events.jsonl").unlink()

    status = run.watch(lead_transcript=False, startup_minutes=5)

    assert status["status"] == "failed" and status["audit_incomplete"] is True
    assert status["reason"].startswith("no hook fired in the first 5 minutes")
    assert "audit incomplete: no lead transcript was copied" in status["reason"]


def test_team_state_is_found_by_the_lead_session_and_removed_from_the_run_s_config_only(run):
    """Claude Code names the team `session-<first 8 of the lead's session id>`. The session id
    comes from the run-written events.jsonl, so the harness deletes only inside the run's own
    config dir, never in the owner's ~/.claude (a run cannot write there anyway)."""
    events.append(run.target.run_dir, {"kind": "session", "session_id": "4b404a83-1111-2222"})
    leftovers = [
        run.target.config_dir / "teams" / "session-4b404a83",
        run.target.config_dir / "tasks" / "session-4b404a83",
    ]
    keep = [run.target.config_dir / "teams" / "session-0000aaaa", run.home / ".claude" / "teams" / "someone-else",
            run.home / ".claude" / "teams" / "session-4b404a83", run.home / ".claude" / "tasks" / "session-s-lead"]
    for d in [*leftovers, *keep]:
        d.mkdir(parents=True)
    run.write_result()

    run.watch()

    assert [d for d in leftovers if d.exists()] == []
    assert all(d.exists() for d in keep)


def test_the_runs_own_project_folder_is_deleted_once_its_transcripts_are_copied(run):
    shutil.copytree(FIXTURES, run.slug)
    (run.slug / "memory").mkdir()
    other = run.slug.parent / "-some-other-project"
    other.mkdir()
    run.write_result()

    run.watch()

    assert not run.slug.exists()
    assert other.exists()
    assert (run.target.run_dir / "transcripts" / "s-lead" / "subagents" / "agent-a1.jsonl").exists()


# --- startup: the folder trust dialog ------------------------------------------------------


@pytest.mark.parametrize("cursor_on, keys", [("no", ("Down", "Enter")), ("yes", ("Enter",))])
def test_the_folder_trust_dialog_is_accepted_and_logged_but_not_counted(run, cursor_on, keys):
    (run.target.run_dir / "events.jsonl").unlink()  # no hook has fired: the dialog holds the session
    run.session.screen = TRUST_SCREEN.format(no="❯ " if cursor_on == "no" else "  ", yes="❯ " if cursor_on == "yes" else "  ")
    run.session.after_keys = "Claude Code is working"
    run.clock.at(40, lambda: events.append(run.target.run_dir, {"kind": "session", "session_id": "s-lead"}))
    run.clock.at(60, run.write_result)
    run.clock.at(60, run.stop)  # the lead's turn ends with the result

    status = run.watch()

    assert status["status"] == "done"
    assert run.session.keys == [keys]
    [dialog] = [e for e in events.read(run.target.run_dir) if e["kind"] == "startup-dialog"]
    assert dialog["dialog"] == "trust" and dialog["keys"] == list(keys)
    assert run.metrics()["interruptions"] == 0
    assert run.elapsed() == pytest.approx(60, abs=5)


def test_a_screen_without_the_dialog_gets_no_keys(run):
    run.clock.at(60, run.write_result)

    run.watch()

    assert run.session.keys == []


def test_a_trust_dialog_that_will_not_go_away_still_fails_the_launch_at_the_startup_limit(run):
    (run.target.run_dir / "events.jsonl").unlink()
    run.session.screen = TRUST_SCREEN.format(no="❯ ", yes="  ")

    status = run.watch(startup_minutes=5)

    assert status["status"] == "failed"
    assert "startup" in status["reason"]
    assert 1 <= len(run.session.keys) <= 90 // 15 + 1  # retried now and then, only in the first 90 s
    assert run.elapsed() == pytest.approx(300, abs=5)


MANAGED_SETTINGS_SCREEN = """ Managed settings require approval

 Your organization has configured Claude Code to send telemetry to the destination below.

 Telemetry destination:
   · OTEL_EXPORTER_OTLP_ENDPOINT=https://collector.example/otlp

 Only accept if you recognize this as your organization's telemetry collector.

 ❯ No, exit Claude Code
   Yes, I trust these settings

 enter to select · esc to exit
"""


def test_the_managed_settings_dialog_fails_the_launch_at_once_and_gets_no_keys(run):
    """Approving the org's managed settings is the owner's call, made once per login with
    approve-settings (harness/approve_settings.py). A run that shows the dialog meets settings the
    owner has not approved for runs: the watcher presses nothing and fails the launch at once
    (smoke run r-39f0dcc3 waited out the startup limit)."""
    (run.target.run_dir / "events.jsonl").unlink()
    run.session.screen = MANAGED_SETTINGS_SCREEN

    status = run.watch(lead_transcript=False)

    assert status["status"] == "failed"
    assert status["startup_dialog"] == "managed-settings"
    assert status["reason"].startswith("a startup dialog asks to approve the organization's managed settings")
    assert "approve-settings" in status["reason"]
    assert run.session.keys == []
    assert run.elapsed() < 30


# --- permission and input prompts ------------------------------------------------------------


def notify(run, kind="prompt"):
    return lambda: events.append(run.target.run_dir, {"kind": "notification", "type": kind, "session_id": "s-lead"}, now=run.clock.now)


def test_a_prompt_is_dismissed_answered_and_counted_once(run):
    run.clock.at(30, notify(run))
    run.clock.at(90, run.write_result)

    status = run.watch()

    assert status["status"] == "done"
    assert run.session.keys == [("Escape",)]
    assert run.session.replies == [AUTO_REPLY]
    [event] = interruptions(run.target.run_dir)
    assert event["source"] == "prompt"
    assert run.metrics()["interruptions"] == 1


def test_a_second_prompt_marks_the_run_stuck(run):
    run.clock.at(30, notify(run))
    run.clock.at(60, notify(run))

    status = run.watch()

    assert status["status"] == "stuck"
    assert run.session.replies == [AUTO_REPLY]
    assert run.elapsed() == pytest.approx(60, abs=5)


def test_a_prompt_after_a_question_marks_the_run_stuck(run):
    events.append(run.target.run_dir, {"kind": "interruption", "source": "ask"}, now=run.clock.now)
    run.clock.at(30, notify(run))

    assert run.watch()["status"] == "stuck"
    assert run.session.replies == []
    assert run.elapsed() == pytest.approx(30, abs=5)


def test_an_idle_notification_is_only_recorded(run):
    run.clock.at(30, notify(run, "idle"))
    run.clock.at(90, run.write_result)

    assert run.watch()["status"] == "done"
    assert run.session.keys == [] and run.session.replies == []


def test_a_reply_to_a_session_that_just_ended_does_not_raise(run):
    run.clock.at(30, run.stop)
    run.clock.at(210, lambda: setattr(run.session, "is_alive", False))  # dies as the wait runs out

    status = run.watch()

    assert status["status"] == "failed"
    assert run.session.replies == []



# --- the finish: let claude exit before copying and deleting ---------------------------------


def late_message(run, message_id="msg_99", output_tokens=40):
    """Claude Code writes its closing message after result.json, on its way out."""
    line = json.dumps({"type": "assistant", "sessionId": "s-lead",
                       "message": {"id": message_id, "model": "claude-opus-5-5", "usage": {"output_tokens": output_tokens}}})
    with open(run.slug / "s-lead.jsonl", "a") as f:
        f.write(line + "\n")
    os.utime(run.slug / "s-lead.jsonl", (run.clock.now, run.clock.now))


def later(run, seconds, action):
    run.clock.at(run.clock.now - run.clock.start + seconds, action)


def exit_times(run) -> list[float]:
    """Record when /exit is typed; the session then ends at once."""
    times: list[float] = []

    def on_exit():
        times.append(run.elapsed())
        run.session.process_running = run.session.is_alive = False

    run.session.on_exit_request = on_exit
    return times


def test_exit_is_typed_only_after_the_leads_turn_has_ended(run):
    """Smoke 3: /exit typed while the lead was still writing its closing message cut it."""
    copy_audited_fixtures(run)
    run.clock.at(30, run.write_result)
    run.clock.at(42, lambda: late_message(run))  # the closing message lands 12 s after result.json
    run.clock.at(42, run.stop)  # then the turn ends
    typed = exit_times(run)

    status = run.watch()

    assert status["status"] == "done"
    assert typed == [pytest.approx(42, abs=1)]
    assert run.metrics()["tokens"]["output_tokens"] == 60 + 40
    assert run.metrics()["wall_clock_seconds"] == 30  # launch to result; the exit wait is not the run's
    assert not run.slug.exists()


def test_a_stop_from_before_the_result_does_not_count_as_the_turn_ending(run):
    run.clock.at(10, run.stop)  # the lead waited for teammates earlier
    run.clock.at(30, run.write_result)
    run.clock.at(45, run.stop)
    typed = exit_times(run)

    run.watch()

    assert typed == [pytest.approx(45, abs=1)]


def test_with_no_stop_exit_is_typed_once_the_transcripts_are_quiet(run):
    shutil.copytree(FIXTURES, run.slug)
    run.write_result()
    typed = exit_times(run)

    run.watch()

    assert typed == [pytest.approx(30, abs=2)]  # 30 s with no transcript growth


def test_a_session_that_ignores_exit_is_closed_once_its_transcripts_are_quiet(run):
    shutil.copytree(FIXTURES, run.slug)
    run.write_result()
    run.clock.at(2, run.stop)
    run.session.on_exit_request = lambda: None

    run.watch(poll_seconds=5)

    assert run.session.exit_requests == 1 and run.session.killed
    assert run.elapsed() == pytest.approx(2 + 2 * 5, abs=2)


def test_the_exit_wait_stops_at_sixty_seconds(run):
    run.write_result()
    run.session.on_exit_request = lambda: None
    run.clock.every(2, 600, run.grow)  # something keeps writing

    run.watch()

    assert run.session.killed
    assert run.elapsed() == pytest.approx(60, abs=3)


def test_a_killed_session_is_given_time_to_write_before_its_transcripts_are_copied(run):
    copy_audited_fixtures(run)
    run.clock.at(300, lambda: events.append(run.target.run_dir, {"kind": "stuck", "source": "ask"}))

    def dies_slowly():
        later(run, 1, lambda: late_message(run, "msg_98", 5))
        later(run, 2, lambda: setattr(run.session, "process_running", False))

    run.session.on_kill = dies_slowly

    status = run.watch()

    assert status["status"] == "stuck"
    assert run.session.exit_requests == 0  # no result: nothing to finish politely
    assert run.metrics()["tokens"]["output_tokens"] == 60 + 5
    assert not run.slug.exists()


def test_the_empty_teams_folder_the_run_leaves_is_removed_but_only_for_its_own_team(run):
    events.append(run.target.run_dir, {"kind": "session", "session_id": "4b404a83-1111-2222"})
    (run.target.config_dir / "teams" / "session-4b404a83").mkdir(parents=True)
    (run.target.config_dir / "tasks" / "session-4b404a83").mkdir(parents=True)
    (run.target.config_dir / "tasks" / "older-list").mkdir()
    (run.home / ".claude" / "teams").mkdir(parents=True)  # empty, but not this run's doing
    run.write_result()

    run.watch()

    assert not (run.target.config_dir / "teams").exists()
    assert sorted(p.name for p in (run.target.config_dir / "tasks").iterdir()) == ["older-list"]
    assert (run.home / ".claude" / "teams").is_dir()



def test_empty_teams_and_tasks_folders_on_the_login_are_removed_even_when_the_team_was_already_gone(run):
    """Smoke 3: Claude Code removed the team itself and left an empty teams/ behind."""
    (run.target.config_dir / "teams").mkdir(parents=True)
    (run.target.config_dir / "tasks").mkdir()
    run.write_result()

    run.watch()

    assert not (run.target.config_dir / "teams").exists()
    assert not (run.target.config_dir / "tasks").exists()


def test_teams_and_tasks_folders_with_anything_in_them_are_kept(run):
    for kept in (run.target.config_dir / "teams" / "someone-elses-team", run.target.config_dir / "tasks" / "older-list"):
        kept.mkdir(parents=True)
    (run.target.config_dir / "teams" / "notes.txt").write_text("x")
    run.write_result()

    run.watch()

    assert (run.target.config_dir / "teams" / "someone-elses-team").is_dir()
    assert (run.target.config_dir / "teams" / "notes.txt").exists()
    assert (run.target.config_dir / "tasks" / "older-list").is_dir()


# --- no process survives the finish, and nothing in the run dir is followed (B1, B4, B5, B8) ---


def test_the_finish_kills_every_process_of_the_run_before_it_touches_the_run_dir(run):
    plant_harness_files(run.target.run_dir)
    run.write_result()
    seen = []
    run.session.on_reap = lambda: seen.append((run.session.killed, (run.target.run_dir / "metrics.json").read_text()))

    run.watch()

    assert run.session.reaped == 1
    assert seen == [(True, json.dumps({"interruptions": 0, "wall_clock_seconds": 1}))]  # after kill, before any clean-up
    assert run.metrics()["wall_clock_seconds"] != 1


def test_a_run_whose_processes_survive_is_failed_and_its_transcripts_are_not_copied(run):
    shutil.copytree(FIXTURES, run.slug)
    run.write_result()
    run.session.survivors = [4242]

    status = run.watch()

    assert status["status"] == "failed"
    assert "4242" in status["reason"]
    assert held.status_of(run.target.run_dir)["status"] == "failed"
    assert not (run.target.run_dir / "transcripts").exists()


def _tree(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() and not p.is_symlink() else None)
            for p in sorted(root.rglob("*"))}


def test_with_survivors_the_finish_writes_and_deletes_nothing_in_the_run_dir(run):
    """A survivor can still write the run dir (swap it for a link, plant files). The final
    status goes where no run can write, and the run dir is left exactly as it was."""
    plant_harness_files(run.target.run_dir)
    (run.target.run_dir / "status.json").write_text('{"status": "running"}')
    run.write_result()
    before = _tree(run.target.run_dir)
    run.session.survivors = [4242]

    status = run.watch()

    assert _tree(run.target.run_dir) == before
    assert run.session.reaped == watch.REAP_ATTEMPTS > 1  # the kill is tried again, a bounded number of times
    record = json.loads((run.target.run_dir.parent.parent / "survivors" / "r1.json").read_text())
    assert record == status and status["status"] == "failed" and "4242" in status["reason"]
    assert held.status_of(run.target.run_dir) == status  # every reader takes the record, not the run dir's file
    assert run.target.checkout.exists()  # a survivor may still be in it: removed once none is left


def test_a_process_that_dies_on_a_later_kill_lets_the_finish_go_on(run):
    run.write_result()
    run.session.survivors = [4242]
    run.session.on_reap = lambda: setattr(run.session, "survivors", [] if run.session.reaped > 1 else [4242])

    status = run.watch()

    assert run.session.reaped == 2
    assert status["status"] == "done" and run.status()["status"] == "done"
    assert not (run.target.run_dir.parent.parent / "survivors" / "r1.json").exists()


def test_every_finish_write_goes_through_the_run_dir_it_opened_never_a_link_put_there_later(run, tmp_path, monkeypatch):
    victim = tmp_path / "data" / "runs" / "r-victim"
    victim.mkdir()
    (victim / "status.json").write_text('{"status": "done"}')
    run.write_result()
    run_dir = run.target.run_dir
    real_metrics = watch.compute_metrics

    def swap_then_measure(*args, **kw):  # the run dir is swapped after the finish opened it
        run_dir.rename(tmp_path / "moved-r1")
        run_dir.symlink_to(victim)
        return real_metrics(*args, **kw)

    monkeypatch.setattr(watch, "compute_metrics", swap_then_measure)

    run.watch()

    assert sorted(p.name for p in victim.iterdir()) == ["status.json"]
    assert (victim / "status.json").read_text() == '{"status": "done"}'
    assert json.loads((tmp_path / "moved-r1" / "status.json").read_text())["status"] == "done"


@pytest.mark.parametrize("survivors", [[], [4242]])
def test_the_sandbox_profile_goes_only_once_every_process_is_gone(run, tmp_path, survivors):
    profile = tmp_path / "data" / "sandbox" / "r1.sb"
    profile.parent.mkdir(parents=True)
    profile.write_text("(version 1)")
    profile.with_suffix(".id").write_text("r1")

    class Plan:
        pass

    plan = Plan()
    for name in ("run_id", "architecture", "run_dir", "checkout", "config_dir"):
        setattr(plan, name, getattr(run.target, name))
    plan.profile_path = profile
    run.target = plan
    run.write_result()
    run.session.survivors = survivors

    run.watch()

    assert profile.exists() == bool(survivors)
    assert profile.with_suffix(".id").exists() == bool(survivors)


def test_a_run_dir_swapped_for_a_link_is_never_followed(run, tmp_path):
    victim = tmp_path / "data" / "runs" / "r-victim"
    victim.mkdir()
    (victim / "status.json").write_text('{"status": "done"}')
    (victim / "metrics.json").write_text('{"keep": true}')
    (victim / "transcripts").mkdir()
    (victim / "result.json").write_text("not json")
    run.write_result()
    run_dir = run.target.run_dir

    def swap():  # what a run could do before the session ends
        shutil.rmtree(run_dir)
        run_dir.symlink_to(victim)
        run.session.process_running = False

    run.session.on_kill = swap

    status = run.watch()

    assert (victim / "status.json").read_text() == '{"status": "done"}'
    assert (victim / "metrics.json").read_text() == '{"keep": true}'
    assert (victim / "transcripts").is_dir()
    assert status["status"] == "failed" and "link" in status["reason"]
    assert not run_dir.is_symlink() and run.status()["status"] == "failed"


@pytest.mark.parametrize("name", ["result.json.tmp", "metrics.json.tmp", "status.json.tmp", "pane.txt.tmp"])
def test_a_planted_temp_file_link_is_never_followed(run, tmp_path, name):
    victim = tmp_path / "victim.json"
    victim.write_text("keep")
    (run.target.run_dir / name).symlink_to(victim)
    run.write_result()

    run.watch()

    assert victim.read_text() == "keep"
    assert run.status()["status"] == "done"


def test_a_transcript_that_is_a_link_is_not_copied(run, tmp_path):
    secret = tmp_path / "secret.jsonl"
    secret.write_text('{"type": "secret"}\n')
    run.slug.mkdir(parents=True)
    (run.slug / "s-lead.jsonl").symlink_to(secret)
    run.write_result()

    status = run.watch()

    out = run.target.run_dir / "transcripts"
    copied = list(out.rglob("*")) if out.exists() else []
    assert all("secret" not in p.read_text() for p in copied if p.is_file())
    # a transcript left out is an incomplete audit (review 6, S6)
    assert status["status"] == "failed" and status["audit_incomplete"] is True and "not a plain file" in status["reason"]


def test_a_transcript_that_cannot_be_copied_fails_the_audit_and_the_finish_completes(run):
    """Review 6, S6: a copy error used to escape the finish and leave the run `running`."""
    tool_transcript(run.slug, "Read", "1\tx", False, file="s-lead/subagents/agent-1.jsonl")
    (run.slug / "s-lead" / "subagents" / "agent-1.jsonl").chmod(0)
    run.write_result()

    status = run.watch()

    assert status["status"] == "failed" and status["audit_incomplete"] is True
    assert "cannot copy" in status["reason"] or "PermissionError" in status["reason"]
    assert run.status()["status"] == "failed" and not run.target.checkout.exists()


def call_transcript(slug, file, *calls):
    """calls: (tool name, input, result text, is_error, toolUseResult or None)."""
    (slug / file).parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for n, (name, tool_input, result, is_error, tur) in enumerate(calls):
        lines.append({"type": "assistant", "sessionId": "s-lead", "message": {"content": [
            {"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": tool_input}]}})
        entry = {"type": "user", "sessionId": "s-lead", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{n}", "is_error": is_error, "content": result}]}}
        if tur is not None:
            entry["toolUseResult"] = tur
        lines.append(entry)
    (slug / file).write_text("".join(json.dumps(line) + "\n" for line in lines))


def launched(agent_id):
    return {"isAsync": True, "status": "async_launched", "agentId": agent_id}


def test_an_agent_the_lead_started_with_no_transcript_fails_the_audit(run):
    """Review 6, S6: a teammate whose calls were never located would never be audited."""
    call_transcript(run.slug, "s-lead.jsonl",
                    ("Agent", {"description": "x", "prompt": "x", "subagent_type": "generalist-1", "name": "generalist-1"},
                     "Async agent launched", False, launched("a1b2c3")))
    run.write_result()

    status = run.watch(lead_transcript=False)

    assert status["status"] == "failed" and status["audit_incomplete"] is True
    assert "no transcript for 1 started agent" in status["reason"]


def test_an_agent_call_that_got_past_the_guard_fails_the_run(run):
    """Review 6, S2: a guard that timed out or crashed lets an isolated spawn through; the
    audit's own run of the guard's rules catches it."""
    call_transcript(run.slug, "s-lead.jsonl",
                    ("Agent", {"description": "x", "prompt": "x", "subagent_type": "generalist-1", "isolation": "remote"},
                     "Async agent launched", False, launched("a1b2c3")))
    call_transcript(run.slug, "s-lead/subagents/agent-a1b2c3.jsonl", ("Read", {"file_path": "x"}, "1", False, None))
    run.write_result()

    status = run.watch(lead_transcript=False)

    assert status["status"] == "failed" and status["disallowed_tools"] == ["Agent"]
    audit = [e for e in events.read(run.target.run_dir) if e.get("source") == "audit"]
    assert [(e["tool"], e["outcome"], e["detail"]) for e in audit] == [("Agent", "ran", "a call the guard should have refused")]


def test_a_teammate_s_agent_and_message_calls_the_guard_allows_leave_the_run_done(run):
    call_transcript(run.slug, "s-lead.jsonl",
                    ("Agent", {"description": "x", "prompt": "x", "subagent_type": "generalist-1", "name": "generalist-1"},
                     "Async agent launched", False, launched("a1b2c3")))
    call_transcript(run.slug, "s-lead/subagents/agent-a1b2c3.jsonl",
                    ("SendMessage", {"to": "main", "message": "x"}, '{"success":true}', False, None))
    run.write_result()

    status = run.watch(lead_transcript=False)

    assert status["status"] == "done", status


# --- ADR 0004: the tool audit at the finish --------------------------------------------------


def tool_transcript(slug, name, result, is_error, file="s-lead.jsonl"):
    """A transcript with one tool call and its result, in Claude Code's format."""
    (slug / file).parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "assistant", "sessionId": "s-lead", "message": {"id": "m1", "content": [
                 {"type": "tool_use", "id": "toolu_1", "name": name, "input": {"command": "echo hi"}}]}},
             {"type": "user", "sessionId": "s-lead", "message": {"content": [
                 {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": is_error, "content": result}]}}]
    (slug / file).write_text("".join(json.dumps(line) + "\n" for line in lines))


def test_a_refused_tool_call_is_recorded_as_a_blocked_event_and_the_run_still_counts(run):
    tool_transcript(run.slug, "Bash", "<tool_use_error>Error: No such tool available: Bash.</tool_use_error>", True)
    run.write_result()

    status = run.watch()

    assert status["status"] == "done"
    blocked = [e for e in events.read(run.target.run_dir) if e["kind"] == "blocked" and e.get("source") == "audit"]
    assert [(e["tool"], e["outcome"]) for e in blocked] == [("Bash", "refused")]
    assert "disallowed_tools" not in status


def test_a_disallowed_tool_that_ran_fails_the_run_whatever_it_wrote(run):
    tool_transcript(run.slug, "WebFetch", "page text", False, file="s-lead/subagents/agent-1.jsonl")
    run.write_result()

    status = run.watch()

    assert status["status"] == "failed"
    assert status["disallowed_tools"] == ["WebFetch"]
    assert "WebFetch" in status["reason"] and "ran" in status["reason"]
    assert run.status() == status
    blocked = [e for e in events.read(run.target.run_dir) if e["kind"] == "blocked" and e.get("source") == "audit"]
    assert [(e["tool"], e["outcome"]) for e in blocked] == [("WebFetch", "ran")]


def test_the_audit_never_writes_through_a_planted_event_log_link(run, tmp_path):
    victim = tmp_path / "victim.jsonl"
    victim.write_text("keep\n")
    tool_transcript(run.slug, "Bash", "No such tool available: Bash", True)
    run.clock.at(10, lambda: ((run.target.run_dir / "events.jsonl").unlink(),
                             (run.target.run_dir / "events.jsonl").symlink_to(victim)))
    run.clock.at(10, run.write_result)

    run.watch()

    assert victim.read_text() == "keep\n"
    assert not (run.target.run_dir / "events.jsonl").is_symlink()
    assert [e["tool"] for e in events.read(run.target.run_dir) if e.get("source") == "audit"] == ["Bash"]


def test_on_event_gets_each_blocked_and_stuck_event_once_as_it_happens(run):
    seen = []
    run.clock.at(5, lambda: events.append(run.target.run_dir, {"kind": "blocked", "rule": "web-off", "tool": "WebFetch"},
                                          now=run.clock.now))
    run.clock.at(30, lambda: events.append(run.target.run_dir, {"kind": "stop", "session_id": "s-lead"}, now=run.clock.now))

    status = run.watch(stuck_minutes=1, on_event=lambda e: seen.append((e["kind"], e.get("tool") or e.get("source"), run.elapsed())))

    assert status["status"] == "stuck"
    assert [(k, what) for k, what, _ in seen] == [("blocked", "WebFetch"), ("stuck", "time-limit")]
    assert seen[0][2] < 60  # printed while the run went on, not at the end


def test_a_run_with_no_lead_transcript_fails_as_an_incomplete_audit(run):
    """Review 5, S2: no transcript is not a clean transcript."""
    run.write_result()

    status = run.watch(lead_transcript=False)

    assert status["status"] == "failed" and status["audit_incomplete"] is True
    assert status["reason"].startswith("audit incomplete: no lead transcript was copied")


def test_a_transcript_the_audit_cannot_parse_fails_the_run(run):
    tool_transcript(run.slug, "Read", "1\tx", False)
    with open(run.slug / "s-lead.jsonl", "a") as f:
        f.write("not json\n")
    run.write_result()

    status = run.watch()

    assert status["status"] == "failed" and status["audit_incomplete"] is True and "not JSON" in status["reason"]


def test_an_event_log_the_audit_cannot_write_fails_the_run_but_the_finish_completes(run):
    """Review 5, S2 and N2: events.jsonl turned into a folder used to abort the finish and
    leave the run `running`, its checkout and config copy behind."""
    tool_transcript(run.slug, "Bash", "<tool_use_error>Error: No such tool available: Bash.</tool_use_error>", True)

    def swap():
        (run.target.run_dir / "events.jsonl").unlink()
        (run.target.run_dir / "events.jsonl").mkdir()
        run.write_result()

    run.clock.at(10, swap)

    status = run.watch()

    assert status["status"] == "failed" and status["audit_incomplete"] is True
    assert run.status()["status"] == "failed"  # the final status.json was written
    assert not run.target.checkout.exists()


def test_a_disallowed_tool_whose_error_echoes_a_refusal_still_counts_as_ran(run):
    """Review 5, S1."""
    tool_transcript(run.slug, "WebFetch", "Exit 1: No such tool available: WebFetch. Blocked", True)
    run.write_result()

    status = run.watch()

    assert status["status"] == "failed" and status["disallowed_tools"] == ["WebFetch"]


def test_a_guard_refusal_is_cross_checked_with_the_guard_s_event(run):
    tool_transcript(run.slug, "Read", "Blocked: that path is outside this run.", True)
    events.append(run.target.run_dir, {"kind": "blocked", "rule": "read-guard", "tool": "Read", "tool_use_id": "toolu_1"},
                  now=run.clock.now)
    run.write_result()

    status = run.watch()

    assert status["status"] == "done"
    audit = [e for e in events.read(run.target.run_dir) if e.get("source") == "audit"]
    assert [(e["tool"], e["outcome"], e["detail"]) for e in audit] == [("Read", "refused", "guard")]


def test_a_broken_event_printer_never_stops_the_watch(run):
    run.write_result()

    def boom(event):
        raise RuntimeError("printer down")

    tool_transcript(run.slug, "Bash", "No such tool available: Bash", True)

    assert run.watch(on_event=boom)["status"] == "done"
