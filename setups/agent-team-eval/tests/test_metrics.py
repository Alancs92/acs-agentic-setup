"""R7 (cost): a run's metrics count every session it started once, and dedupe streamed messages.

Fixtures in tests/fixtures/transcripts/ are synthetic: a lead session with a repeated message
id and a cut-off last line, a subagent file under s-lead/subagents/, and a teammate session.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest

from conftest import SETUP_DIR
from harness.hooks import events
from harness.metrics import (
    compute_metrics,
    locate_transcripts,
    project_slug,
    quota_delta,
    session_event_locator,
    slug_dir_locator,
    snapshots_path,
    valid_snapshot,
)
from hook_runner import run_hook

FIXTURES = SETUP_DIR / "tests" / "fixtures" / "transcripts"


@dataclass(frozen=True)
class Target:
    run_id: str
    architecture: str
    run_dir: Path
    checkout: Path
    config_dir: Path


@pytest.fixture
def target(tmp_path):
    t = Target("r1", "c-team-generalists", tmp_path / "data" / "runs" / "r1", tmp_path / "data" / "checkouts" / "r1", tmp_path / "login")
    t.run_dir.mkdir(parents=True)
    t.checkout.mkdir(parents=True)
    return t


def slug_dir(target) -> Path:
    return target.config_dir / "projects" / project_slug(target.checkout)


def test_the_project_slug_turns_every_other_character_into_a_dash():
    assert project_slug(Path("/Users/a.b@c.d/x_y")) == "-Users-a-b-c-d-x-y"


def test_tokens_count_every_session_once_and_each_message_once(target):
    shutil.copytree(FIXTURES, slug_dir(target))

    files = locate_transcripts(target)
    metrics = compute_metrics(target.run_dir, files, started_at=100.0, ended_at=700.0)

    assert len(files) == 3
    assert metrics["tokens"] == {
        "input_tokens": 116,
        "output_tokens": 60,
        "cache_creation_input_tokens": 1200,
        "cache_read_input_tokens": 11300,
    }
    assert metrics["messages"] == 4
    assert metrics["sessions"] == 2
    assert metrics["agents"] == 3  # one per transcript file: lead, its subagent, the other session
    assert metrics["by_model"] == {"claude-opus-5-5": 4}
    assert metrics["wall_clock_seconds"] == 600.0


def test_a_streamed_message_counts_at_its_largest_usage(target, tmp_path):
    path = tmp_path / "s.jsonl"
    lines = [
        {"type": "assistant", "sessionId": "s", "message": {"id": "m", "usage": {"input_tokens": 9, "output_tokens": 1}}},
        {"type": "assistant", "sessionId": "s", "message": {"id": "m", "usage": {"input_tokens": 9, "output_tokens": 40}}},
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))

    metrics = compute_metrics(target.run_dir, [path], started_at=0, ended_at=1)

    assert metrics["tokens"]["output_tokens"] == 40
    assert metrics["tokens"]["input_tokens"] == 9


def test_the_slug_locator_ignores_other_projects(target):
    shutil.copytree(FIXTURES, slug_dir(target))
    other = target.config_dir / "projects" / "-some-other-project"
    other.mkdir(parents=True)
    (other / "x.jsonl").write_text("{}\n")

    assert all(slug_dir(target) in f.parents for f in slug_dir_locator(target))


def test_sessions_recorded_by_hooks_are_found_outside_the_slug_dir(target, tmp_path):
    elsewhere = tmp_path / "elsewhere" / "projects" / "-x"
    shutil.copytree(FIXTURES, elsewhere)
    events.append(target.run_dir, {"kind": "session", "session_id": "s-lead", "transcript_path": str(elsewhere / "s-lead.jsonl")})

    found = session_event_locator(target)

    assert sorted(p.name for p in found) == ["agent-a1.jsonl", "s-lead.jsonl"]


def test_locators_together_never_count_a_file_twice(target):
    shutil.copytree(FIXTURES, slug_dir(target))
    events.append(target.run_dir, {"kind": "session", "session_id": "s-lead", "transcript_path": str(slug_dir(target) / "s-lead.jsonl")})

    assert len(locate_transcripts(target)) == 3


def test_interruptions_blocked_calls_and_stuck_come_from_the_events(target):
    for event in (
        {"kind": "interruption", "source": "ask"},
        {"kind": "blocked", "rule": "outward-write"},
        {"kind": "blocked", "rule": "read-guard"},
        {"kind": "blocked", "rule": "read-guard"},
        {"kind": "lead-idle"},
    ):
        events.append(target.run_dir, event)

    metrics = compute_metrics(target.run_dir, [], started_at=0, ended_at=1)

    assert metrics["interruptions"] == 1
    assert metrics["blocked_calls"] == {"outward-write": 1, "read-guard": 2}
    assert metrics["stuck"] is False


def statusline(target, payload: dict) -> str:
    code, out = run_hook("statusline.py", ["--run-dir", str(target.run_dir), "--snapshots", str(snapshots_path(target.run_dir))],
                         json.dumps(payload))
    assert code == 0
    return out


def windows(five: float, seven: float, five_reset: int = 2000) -> dict:
    return {
        "five_hour": {"used_percentage": five, "resets_at": five_reset},
        "seven_day": {"used_percentage": seven, "resets_at": 9000},
    }


def test_the_status_line_saves_rate_limit_snapshots_only_when_they_change(target):
    statusline(target, {"session_id": "s-lead", "model": {"id": "x"}})
    out = statusline(target, {"session_id": "s-lead", "rate_limits": windows(10, 40)})
    statusline(target, {"session_id": "s-lead", "rate_limits": windows(10, 40)})
    statusline(target, {"session_id": "s-lead", "rate_limits": windows(14, 41)})

    lines = snapshots_path(target.run_dir).read_text().splitlines()
    assert [json.loads(line)["rate_limits"]["five_hour"]["used_percentage"] for line in lines] == [10, 14]
    assert out.strip()


def test_snapshots_live_outside_the_run_dir_in_a_harness_path(target):
    statusline(target, {"rate_limits": windows(10, 40)})

    path = snapshots_path(target.run_dir)
    assert path == target.run_dir.parent.parent / "quota-snapshots" / "r1.jsonl"
    assert path.is_file()
    assert sorted(p.name for p in target.run_dir.iterdir()) == []  # nothing in the run dir


def test_a_snapshot_planted_in_the_run_dir_is_not_read(target):
    (target.run_dir / "quota-snapshots.jsonl").write_text(json.dumps({"ts": 100.0, "rate_limits": windows(0, 0)}) + "\n")

    assert compute_metrics(target.run_dir, [], started_at=0, ended_at=1)["quota"] is None


NOW = 1_800_000_000.0
HOUR, DAY = 3600.0, 86400.0


def record(ts=NOW, five=10.0, seven=40.0, five_reset=NOW + HOUR, seven_reset=NOW + DAY):
    return {"ts": ts, "rate_limits": {"five_hour": {"used_percentage": five, "resets_at": five_reset},
                                      "seven_day": {"used_percentage": seven, "resets_at": seven_reset}}}


def test_a_plausible_snapshot_is_valid():
    assert valid_snapshot(record(), now=NOW)
    assert valid_snapshot(record(ts=NOW + 59), now=NOW)
    assert valid_snapshot(record(five=0, seven=100, five_reset=NOW + 5 * HOUR, seven_reset=NOW + 7 * DAY), now=NOW)


@pytest.mark.parametrize("bad", [
    record(ts=NOW + 61),  # written in the future
    record(ts="soon"),
    record(seven_reset=NOW + 7 * DAY + 1),  # the weekly window never resets more than 7 days ahead
    record(five_reset=NOW + 5 * HOUR + 1),  # the 5-hour window never resets more than 5 hours ahead
    record(five=-1),
    record(seven=100.5),
    record(five=True),
    {"ts": NOW, "rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": "later"}}},
    {"ts": NOW, "rate_limits": "low"},
])
def test_a_future_or_impossible_snapshot_is_rejected(bad):
    assert not valid_snapshot(bad, now=NOW)


def test_the_quota_delta_skips_rejected_snapshots(tmp_path):
    path = tmp_path / "s.jsonl"
    lines = [record(five=10, seven=40), record(ts=NOW + 10 * DAY, five=0, seven=0), record(five=12, seven=200),
             record(ts=NOW + 30, five=14, seven=41)]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))

    quota = quota_delta(path, now=NOW + 40)

    assert quota["five_hour"] == {"start": 10, "end": 14, "delta": 4}
    assert quota["seven_day"] == {"start": 40, "end": 41, "delta": 1}


def test_the_quota_delta_is_last_snapshot_minus_first(target):
    statusline(target, {"rate_limits": windows(10, 40)})
    statusline(target, {"rate_limits": windows(14, 41.5)})

    quota = compute_metrics(target.run_dir, [], started_at=0, ended_at=1)["quota"]

    assert quota["five_hour"] == {"start": 10, "end": 14, "delta": 4}
    assert quota["seven_day"] == {"start": 40, "end": 41.5, "delta": 1.5}


def test_a_window_that_reset_during_the_run_has_no_delta(target):
    statusline(target, {"rate_limits": windows(70, 40, five_reset=2000)})
    statusline(target, {"rate_limits": windows(3, 41, five_reset=20000)})

    quota = compute_metrics(target.run_dir, [], started_at=0, ended_at=1)["quota"]

    assert quota["five_hour"]["delta"] is None
    assert quota["five_hour"]["reset"] is True
    assert quota["seven_day"]["delta"] == 1


def test_no_snapshots_means_no_quota_reading(target):
    assert compute_metrics(target.run_dir, [], started_at=0, ended_at=1)["quota"] is None


# --- team runs: did the teammates' work reach the lead? --------------------------------------


def user_line(content) -> str:
    return json.dumps({"type": "user", "sessionId": "s-lead", "message": {"role": "user", "content": content}}) + "\n"


def teammate(name: str, body: str, summary: str | None = None) -> str:
    """A teammate message block as Claude Code puts it in the lead's user turn (smoke 3 shape)."""
    attrs = f'teammate_id="{name}"' + ("" if name == "system" else ' color="blue"') + (f' summary="{summary}"' if summary else "")
    return f"<teammate-message {attrs}>\n{body}\n</teammate-message>"


FINDINGS = teammate("security", 'Security review of the change. Findings as JSON:\n\n[\n  {"severity": "high", "title": "x"}\n]',
                    summary="Security review findings")
NO_FINDINGS = teammate("generalist-1", "generalist-1 report. Findings: none. The new file is empty.", summary="No findings")
IDLE = teammate("tests", '{"type":"idle_notification","from":"tests","idleReason":"available","result":"I sent my findings."}')
TERMINATED = teammate("system", '{"type":"teammate_terminated","message":"security has shut down."}')
SHUTDOWN_OK = teammate("security", '{"type":"shutdown_approved","requestId":"shutdown-1@security","from":"security"}')
CONFIRMING = teammate("generalist-2", "generalist-2 confirming shutdown. No further work.", summary="Shutdown confirmed")
ACK = teammate("correctness", "Got it. Starting on the files now.", summary="Ack")


def write_team_run(tmp_path, lead_lines: list[str]) -> list[Path]:
    """A lead transcript and one teammate transcript, laid out as Claude Code writes them."""
    lead = tmp_path / "t" / "s-lead.jsonl"
    mate = tmp_path / "t" / "s-lead" / "subagents" / "agent-asecurity-0f.jsonl"
    mate.parent.mkdir(parents=True)
    lead.write_text("".join(lead_lines))
    # A peer message in a teammate's own transcript is not a message to the lead.
    mate.write_text(user_line("Another Claude session sent a message:\n" + FINDINGS))
    return [lead, mate]


def test_only_teammate_messages_with_review_content_are_counted(target, tmp_path):
    """Smoke 3: D's count of 10 was 4 findings plus 4 idle notices, a `teammate_terminated`
    and a `shutdown_approved`. Only the findings carry the teammates' work."""
    files = write_team_run(tmp_path, [
        user_line("Review the change."),
        user_line("Another Claude session sent a message:\n" + FINDINGS + "\n" + IDLE),
        user_line([{"type": "text", "text": "Another Claude session sent a message:\n" + NO_FINDINGS}]),
        user_line("Another Claude session sent a message:\n" + ACK),
        user_line("Another Claude session sent a message:\n" + TERMINATED + "\n" + SHUTDOWN_OK + "\n" + CONFIRMING),
        json.dumps({"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": FINDINGS}],
                                                     "usage": {"output_tokens": 1}}}) + "\n",
        json.dumps({"type": "last-prompt", "lastPrompt": FINDINGS}) + "\n",
    ])

    metrics = compute_metrics(target.run_dir, files, started_at=0, ended_at=1, team=True)

    assert metrics["teammate_messages"] == 2
    assert metrics["team_degenerate"] is False


def test_a_lead_that_got_only_idle_notices_and_shutdowns_is_degenerate(target, tmp_path):
    files = write_team_run(tmp_path, [
        user_line("Review the change."),
        user_line("Another Claude session sent a message:\n" + IDLE + "\n" + TERMINATED + "\n" + SHUTDOWN_OK),
        user_line("Another Claude session sent a message:\n" + CONFIRMING + "\n" + ACK),
    ])

    metrics = compute_metrics(target.run_dir, files, started_at=0, ended_at=1, team=True)

    assert (metrics["teammate_messages"], metrics["team_degenerate"]) == (0, True)


def test_a_team_run_whose_lead_heard_from_no_teammate_is_degenerate(target, tmp_path):
    """Smoke 2: four specialists sent their findings, but the lead slept in a shell, never
    ended its turn, got none of them and reviewed alone."""
    files = write_team_run(tmp_path, [user_line("Review the change.")])

    metrics = compute_metrics(target.run_dir, files, started_at=0, ended_at=1, team=True)

    assert (metrics["teammate_messages"], metrics["team_degenerate"]) == (0, True)


def test_a_run_that_is_not_a_team_is_never_degenerate(target, tmp_path):
    files = write_team_run(tmp_path, [user_line("Review the change.")])

    metrics = compute_metrics(target.run_dir, files, started_at=0, ended_at=1)

    assert (metrics["teammate_messages"], metrics["team_degenerate"]) == (0, False)
