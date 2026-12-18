"""R7: the quota reader (status-line snapshots, a headless probe) and the gate before every run."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from harness import quota
from harness.config import Login, Quota, load_config

CAPS = Quota(weekly_night_cap=0.15, five_hour_cap=0.80)
LOGIN = Login(name="personal", config_dir=Path("/nonexistent/personal"), classes=("public",),
              ai_use_policy=False, training_off=False)
WEEK_END = 2_000_000.0


def reading(seven_day: float, five_hour: float = 0.10, *, week_resets: float = WEEK_END, at: float = 1000.0):
    return quota.Reading(five_hour=five_hour, seven_day=seven_day, five_hour_resets_at=at + 3600,
                         seven_day_resets_at=week_resets, at=at, source="test")


def write_snapshots(data_dir, run_id, login, *snapshots):
    run_dir = data_dir / "runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "status.json").write_text(json.dumps({"run_id": run_id, "login": login}))
    lines = [json.dumps({"ts": ts, "session_id": "s", "rate_limits": {
        "five_hour": {"used_percentage": five, "resets_at": 5000},
        "seven_day": {"used_percentage": seven, "resets_at": 9000}}}) for ts, five, seven in snapshots]
    (run_dir / "quota-snapshots.jsonl").write_text("\n".join(lines) + "\n")


# The reader: status-line snapshots.


def test_the_newest_snapshot_of_the_login_is_read_as_fractions_with_its_age(tmp_path):
    write_snapshots(tmp_path, "r-1", "personal", (100.0, 10.0, 40.0), (200.0, 12.0, 41.0))
    write_snapshots(tmp_path, "r-2", "personal", (300.0, 20.0, 45.0))
    write_snapshots(tmp_path, "r-3", "work", (400.0, 90.0, 90.0))

    snap = quota.newest_snapshot(tmp_path, "personal", now=350.0)

    assert snap.reading.five_hour == pytest.approx(0.20)
    assert snap.reading.seven_day == pytest.approx(0.45)
    assert snap.reading.seven_day_resets_at == 9000
    assert snap.reading.source == "statusline"
    assert snap.age == pytest.approx(50.0)


def test_a_half_written_or_broken_snapshot_line_is_skipped(tmp_path):
    write_snapshots(tmp_path, "r-1", "personal", (100.0, 10.0, 40.0))
    with (tmp_path / "runs" / "r-1" / "quota-snapshots.jsonl").open("a") as out:
        out.write('[1, 2]\n{"ts": 900.0, "rate_limits": {"five_hour": {"used_perc')

    assert quota.newest_snapshot(tmp_path, "personal", now=150.0).reading.at == 100.0


def test_no_snapshot_reads_as_none(tmp_path):
    write_snapshots(tmp_path, "r-3", "work", (400.0, 90.0, 90.0))

    assert quota.newest_snapshot(tmp_path, "personal", now=500.0) is None


def test_a_fresh_snapshot_is_used_without_a_probe(tmp_path):
    write_snapshots(tmp_path, "r-1", "personal", (1000.0, 30.0, 50.0))

    got = quota.current_reading(tmp_path, LOGIN, probe=_no_probe, now=1060.0)

    assert got.seven_day == pytest.approx(0.50)


@pytest.mark.parametrize("now", [1000.0 + quota.MAX_SNAPSHOT_AGE_SECONDS + 1, 5001.0])
def test_an_old_snapshot_or_one_past_its_reset_is_unknown_so_the_probe_answers(tmp_path, now):
    write_snapshots(tmp_path, "r-1", "personal", (1000.0, 30.0, 50.0))
    probed = []

    got = quota.current_reading(tmp_path, LOGIN, probe=lambda login: probed.append(login) or reading(0.61), now=now)

    assert probed == [LOGIN]
    assert got.seven_day == 0.61


def test_no_snapshot_and_a_failed_probe_is_an_error(tmp_path):
    def broken(login):
        raise quota.QuotaError("probe exited with 1")

    with pytest.raises(quota.QuotaError, match="exited with 1"):
        quota.current_reading(tmp_path, LOGIN, probe=broken, now=10.0)


# The probe: headless `claude -p` with stream-json, against a stub claude.

STREAM = [
    {"type": "system", "subtype": "init", "session_id": "s"},
    {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "ok"}]}},
    {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "five_hour", "resetsAt": 1800,
        "unifiedWindows": {"five_hour": {"utilization": 0.24, "resetsAt": 1800, "status": "allowed"},
                           "seven_day": {"utilization": 0.74, "resetsAt": 9000, "status": "allowed"}}}},
    {"type": "result", "subtype": "success", "is_error": False},
]


def stub_claude(tmp_path, lines, *, exit_code=0):
    seen = tmp_path / "seen.json"
    script = tmp_path / "claude"
    body = "\n".join(json.dumps(line) for line in lines)
    script.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\n"
        f"json.dump({{'argv': sys.argv[1:], 'config_dir': os.environ.get('CLAUDE_CONFIG_DIR'),"
        f" 'claudecode': os.environ.get('CLAUDECODE')}}, open({str(seen)!r}, 'w'))\n"
        f"print({body!r})\nsys.exit({exit_code})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script, seen


def probe_config(write_config, tmp_path, claude):
    return load_config(write_config(
        f'claude_bin = "{claude}"\ndata_dir = "{{data_dir}}"\n\n[logins.personal]\n'
        f'config_dir = "{tmp_path / "cfg-personal"}"\nclasses = ["public"]\n'))


def test_the_probe_reads_both_windows_from_the_rate_limit_event(write_config, tmp_path, monkeypatch):
    claude, seen = stub_claude(tmp_path, STREAM)
    config = probe_config(write_config, tmp_path, claude)
    monkeypatch.setenv("CLAUDECODE", "1")

    got = quota.claude_probe(config)(config.logins["personal"])

    assert (got.five_hour, got.seven_day) == (0.24, 0.74)
    assert (got.five_hour_resets_at, got.seven_day_resets_at) == (1800, 9000)
    assert got.source == "probe"
    call = json.loads(seen.read_text())
    assert call["argv"][:3] == ["-p", "ok", "--model"]
    assert call["argv"][3] == "haiku"
    assert "--output-format" in call["argv"] and call["argv"][call["argv"].index("--output-format") + 1] == "stream-json"
    assert "--verbose" in call["argv"]
    assert call["config_dir"] == str(tmp_path / "cfg-personal")
    assert call["claudecode"] is None


@pytest.mark.parametrize("lines, exit_code, message", [
    ([STREAM[0], STREAM[3]], 0, "rate_limit_event"),
    (STREAM, 1, "exited with 1"),
])
def test_a_probe_with_no_reading_fails(write_config, tmp_path, lines, exit_code, message):
    claude, _ = stub_claude(tmp_path, lines, exit_code=exit_code)
    config = probe_config(write_config, tmp_path, claude)

    with pytest.raises(quota.QuotaError, match=message):
        quota.claude_probe(config)(config.logins["personal"])


# The gate.


def gate_with(*readings):
    """One gate is one night; `night` is that night's quota log, as state.json keeps it."""
    queue, night = list(readings), {}
    return quota.QuotaGate(CAPS, night, lambda login: queue.pop(0)), night


def test_the_gate_allows_runs_below_both_caps():
    gate, _ = gate_with(reading(0.50), reading(0.60, five_hour=0.79))

    assert gate.check(LOGIN).go
    second = gate.check(LOGIN)
    assert second.go
    assert second.night_weekly == pytest.approx(0.10)


def test_the_gate_stops_when_the_night_has_used_the_weekly_cap():
    gate, _ = gate_with(reading(0.50), reading(0.64), reading(0.65))

    assert gate.check(LOGIN).go
    assert gate.check(LOGIN).go
    stop = gate.check(LOGIN)
    assert not stop.go
    assert stop.kind == "weekly-cap"
    assert "15%" in stop.reason


def test_the_gate_stops_when_the_five_hour_window_reaches_its_cap():
    gate, _ = gate_with(reading(0.50, five_hour=0.80))

    stop = gate.check(LOGIN)

    assert not stop.go
    assert stop.kind == "five-hour-cap"


def test_the_gate_stops_when_the_weekly_limit_is_at_the_absolute_ceiling():
    """The night cap limits one night's spend; weekly_max keeps the owner's last weekly headroom."""
    gate, night = gate_with(reading(0.79), reading(0.7999999))

    assert gate.check(LOGIN).go
    stop = gate.check(LOGIN)

    assert not stop.go
    assert stop.kind == "weekly-max"
    assert "80%" in stop.reason and "personal" in stop.reason and "weekly" in stop.reason
    assert night["personal"]["last_reading"]["seven_day"] == 0.7999999  # the reading is still logged


def test_the_absolute_weekly_ceiling_comes_before_the_night_cap():
    caps = Quota(weekly_night_cap=0.15, five_hour_cap=0.80, weekly_max=0.60)
    queue = [reading(0.50), reading(0.94, five_hour=0.95)]
    gate = quota.QuotaGate(caps, {}, lambda login: queue.pop(0))

    assert gate.check(LOGIN).go
    stop = gate.check(LOGIN)

    assert stop.kind == "weekly-max"
    assert "94%" in stop.reason and "60%" in stop.reason


def test_an_unknown_reading_stops_the_gate_and_says_why():
    def unknown(login):
        raise quota.QuotaError("no rate_limit_event in the probe output")

    stop = quota.QuotaGate(CAPS, {}, unknown).check(LOGIN)

    assert not stop.go
    assert stop.kind == "quota-unknown"
    assert "rate_limit_event" in stop.reason


def test_a_weekly_reset_during_a_night_sums_both_segments():
    # 0.50 -> 0.58 in the old week, then the week resets and the round uses 0.05 of the new one.
    gate, night = gate_with(reading(0.50), reading(0.58), reading(0.05, week_resets=WEEK_END + 7 * 86400))

    gate.check(LOGIN), gate.check(LOGIN)
    third = gate.check(LOGIN)

    assert third.night_weekly == pytest.approx(0.13)
    assert len(night["personal"]["segments"]) == 2
    assert night["personal"]["weekly_used"] == pytest.approx(0.13)


@pytest.mark.parametrize("after, segments", [(0.55, 1), (0.54, 2)])
def test_only_a_drop_of_more_than_five_points_in_the_same_week_counts_as_a_reset(after, segments):
    gate, night = gate_with(reading(0.50), reading(0.60), reading(after))

    gate.check(LOGIN), gate.check(LOGIN), gate.check(LOGIN)

    assert len(night["personal"]["segments"]) == segments


def test_each_night_takes_its_own_baseline_so_a_new_night_may_run_again():
    night_one, log_one = gate_with(reading(0.30), reading(0.46))
    night_one.check(LOGIN)
    assert not night_one.check(LOGIN).go  # night one spent 16%

    # The owner used 0.20 during the day. Night two starts from its own baseline
    # (and stays below the absolute weekly ceiling, weekly_max).
    night_two, log_two = gate_with(reading(0.66), reading(0.70))
    assert night_two.check(LOGIN).go
    last = night_two.check(LOGIN)

    assert last.go
    assert last.night_weekly == pytest.approx(0.04)
    assert (log_one["personal"]["weekly_used"], log_two["personal"]["weekly_used"]) == pytest.approx((0.16, 0.04))


def _no_probe(login):
    raise AssertionError("the probe must not run when a fresh snapshot exists")
