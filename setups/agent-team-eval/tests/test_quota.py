"""R7: the quota reader (status-line snapshots, a headless probe) and the gate before every run."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

from harness import launch, quota
from harness.config import VERIFIED_CLAUDE_VERSION, Login, Quota, load_config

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


# The reader: always the probe. A run can write status-line snapshots, so they never decide the gate.


def forge_low_snapshots(data_dir, run_id="r-1", *, ts=1000.0):
    """A run that writes snapshots showing almost no use, in its run dir and the harness path."""
    write_snapshots(data_dir, run_id, "personal", (ts, 1.0, 1.0))
    harness_copy = data_dir / "quota-snapshots" / f"{run_id}.jsonl"
    harness_copy.parent.mkdir(parents=True, exist_ok=True)
    harness_copy.write_text((data_dir / "runs" / run_id / "quota-snapshots.jsonl").read_text())


def test_a_forged_low_snapshot_does_not_open_the_gate_when_the_probe_shows_high_use(tmp_path):
    forge_low_snapshots(tmp_path)
    probed = []

    def high(login):
        probed.append(login)
        return reading(0.95, five_hour=0.95, at=1060.0)

    gate = quota.QuotaGate(CAPS, {}, lambda login: quota.current_reading(tmp_path, login, probe=high, now=1060.0))
    stop = gate.check(LOGIN)

    assert probed == [LOGIN]
    assert not stop.go
    assert stop.kind == "weekly-max"


def test_a_failed_probe_stops_the_gate_even_with_a_fresh_snapshot(tmp_path):
    forge_low_snapshots(tmp_path)

    def broken(login):
        raise quota.QuotaError("probe exited with 1")

    gate = quota.QuotaGate(CAPS, {}, lambda login: quota.current_reading(tmp_path, login, probe=broken, now=1060.0))
    stop = gate.check(LOGIN)

    assert not stop.go
    assert stop.kind == "quota-unknown"


def test_the_reader_is_the_probe(tmp_path):
    got = quota.current_reading(tmp_path, LOGIN, probe=lambda login: reading(0.61), now=10.0)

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
        f"#!{sys.executable}\nimport json, os, sys\n"
        f"if sys.argv[1:] == ['--version']:\n    print('{VERIFIED_CLAUDE_VERSION} (Claude Code)'); sys.exit(0)\n"
        f"json.dump({{'argv': sys.argv[1:], 'config_dir': os.environ.get('CLAUDE_CONFIG_DIR'),"
        f" 'claudecode': os.environ.get('CLAUDECODE'), 'cwd': os.path.realpath(os.getcwd()),"
        f" 'token': os.environ.get('CLAUDE_CODE_OAUTH_TOKEN'), 'env_names': sorted(os.environ)}},"
        f" open({str(seen)!r}, 'w'))\n"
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


def test_the_probe_loads_no_owner_settings_and_checks_the_pin_first(write_config, tmp_path, monkeypatch):
    """Review 6, S5."""
    claude, seen = stub_claude(tmp_path, STREAM)
    config = probe_config(write_config, tmp_path, claude)

    quota.claude_probe(config)(config.logins["personal"])
    argv = json.loads(seen.read_text())["argv"]
    assert argv[argv.index("--setting-sources") + 1] == ""

    seen.unlink()
    monkeypatch.setattr(launch, "claude_version_problem", lambda c: "claude_bin reports 9.9.9")
    with pytest.raises(quota.QuotaError, match="cannot run: claude_bin reports 9.9.9"):
        quota.claude_probe(config)(config.logins["personal"])
    assert not seen.exists()


def test_the_probe_works_in_a_harness_only_folder_no_run_can_write(write_config, tmp_path):
    claude, seen = stub_claude(tmp_path, STREAM)
    config = probe_config(write_config, tmp_path, claude)

    quota.claude_probe(config)(config.logins["personal"])

    cwd = Path(json.loads(seen.read_text())["cwd"])
    assert cwd.parent == (config.data_dir / "harness-cwd").resolve()
    assert not cwd.exists()


def test_a_token_file_login_s_probe_logs_in_with_its_token_not_the_harness_s(write_config, tmp_path, monkeypatch):
    """A setup-token login has no Keychain item: the probe must hand claude its token."""
    claude, seen = stub_claude(tmp_path, STREAM)
    token = tmp_path / "personal.token"
    token.write_text("login-token-for-test\n")
    token.chmod(0o600)
    config = load_config(write_config(
        f'claude_bin = "{claude}"\ndata_dir = "{{data_dir}}"\n\n[logins.personal]\n'
        f'config_dir = "{tmp_path / "cfg-personal"}"\nclasses = ["public"]\ntoken_file = "{token}"\n'))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the-harness-s-own")

    quota.claude_probe(config)(config.logins["personal"])

    assert json.loads(seen.read_text())["token"] == "login-token-for-test"


def test_the_probe_passes_claude_no_anthropic_provider_or_parent_session_variable(write_config, tmp_path,
                                                                                       monkeypatch):
    claude, seen = stub_claude(tmp_path, STREAM)
    config = probe_config(write_config, tmp_path, claude)
    for name in ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_PLUGIN_DIRS", "CLAUDE_CODE_MESSAGING_TOKEN"):
        monkeypatch.setenv(name, "set-in-the-harness-s-environment")

    quota.claude_probe(config)(config.logins["personal"])

    names = set(json.loads(seen.read_text())["env_names"])
    assert not set(("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_PLUGIN_DIRS", "CLAUDE_CODE_MESSAGING_TOKEN")) & names
    assert {"CLAUDE_CONFIG_DIR", "DISABLE_AUTOUPDATER"} <= names


def test_a_keychain_login_s_probe_gets_no_token(write_config, tmp_path, monkeypatch):
    claude, seen = stub_claude(tmp_path, STREAM)
    config = probe_config(write_config, tmp_path, claude)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the-harness-s-own")

    quota.claude_probe(config)(config.logins["personal"])

    assert json.loads(seen.read_text())["token"] is None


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


# N1: a reading that cannot be real never opens the gate.


@pytest.mark.parametrize("five, seven", [("NaN", "NaN"), ("0.1", "-5"), ("0.1", "1.5"), ("Infinity", "0.1")])
def test_a_reading_outside_0_to_1_is_no_reading(five, seven):
    line = ('{"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {'
            f'"five_hour": {{"utilization": {five}}}, "seven_day": {{"utilization": {seven}}}}}}}}}')

    with pytest.raises(quota.QuotaError, match="0 to 1"):
        quota.parse_probe_output(line, at=1.0)


def test_any_error_from_the_probe_stops_the_gate_as_quota_unknown():
    def broken(login):
        raise UnicodeDecodeError("utf-8", b"x", 0, 1, "bad byte")

    stop = quota.QuotaGate(CAPS, {}, broken).check(LOGIN)

    assert (stop.go, stop.kind) == (False, "quota-unknown")
    assert "UnicodeDecodeError" in stop.reason


# A login billed by spend (an Enterprise org) reports no usage windows, only its overage
# status and when that period resets. The probe tells the two kinds apart from the event,
# so a login never says which it is.

OVERAGE_INFO = {"isUsingOverage": False, "overageInUse": True, "overageResetsAt": 1798761600,
                "overageStatus": "allowed", "rateLimitType": "overage", "resetsAt": 1798761600,
                "status": "allowed", "usageScopes": {"others": {}}}  # as an Enterprise login sent it (2.1.354)


def overage_event(status="allowed", **changes):
    return {"type": "rate_limit_event", "rate_limit_info": {**OVERAGE_INFO, "status": status, **changes}}


def overage(status: str, *, at: float = 1000.0):
    return quota.Reading(five_hour=None, seven_day=None, five_hour_resets_at=None, seven_day_resets_at=None,
                         at=at, source="test", kind="overage", status=status, resets_at=1798761600)


def test_the_probe_reads_an_overage_event_as_the_login_s_status_and_reset(write_config, tmp_path):
    claude, _ = stub_claude(tmp_path, [STREAM[0], overage_event(), STREAM[3]])
    config = probe_config(write_config, tmp_path, claude)

    got = quota.claude_probe(config)(config.logins["personal"])

    assert (got.kind, got.status, got.resets_at, got.source) == ("overage", "allowed", 1798761600, "probe")
    assert (got.five_hour, got.seven_day) == (None, None)


def test_a_windowed_reading_says_its_kind():
    got = quota.parse_probe_output("\n".join(json.dumps(line) for line in STREAM), at=1.0)

    assert (got.kind, got.five_hour, got.seven_day) == ("windows", 0.24, 0.74)


def test_usage_windows_win_over_an_overage_event_in_the_same_output():
    """A plan with windows that also has extra usage on: the windows carry every cap's numbers."""
    lines = [overage_event(), *STREAM]

    got = quota.parse_probe_output("\n".join(json.dumps(line) for line in lines), at=1.0)

    assert got.kind == "windows"


@pytest.mark.parametrize("event", [
    overage_event("blocked"),  # a status the gate does not know
    overage_event(None),
    {"type": "rate_limit_event", "rate_limit_info": {**OVERAGE_INFO, "rateLimitType": "seven_day"}},  # no windows, not overage
    {"type": "rate_limit_event", "rate_limit_info": "allowed"},
])
def test_an_overage_event_the_gate_cannot_judge_is_no_reading(event):
    with pytest.raises(quota.QuotaError, match="rate_limit_event"):
        quota.parse_probe_output(json.dumps(event), at=1.0)


@pytest.mark.parametrize("later", [
    overage_event("blocked"),
    {"type": "rate_limit_event", "rate_limit_info": {**OVERAGE_INFO, "rateLimitType": "seven_day", "status": "rejected"}},
])
def test_the_last_rate_limit_event_decides_an_overage_reading(later):
    """An allowed event followed by one the gate cannot judge is no reading, not the stale allowed."""
    lines = [overage_event(), later]

    with pytest.raises(quota.QuotaError, match="rate_limit_event"):
        quota.parse_probe_output("\n".join(json.dumps(line) for line in lines), at=1.0)


@pytest.mark.parametrize("info", [
    {**OVERAGE_INFO, "isUsingOverage": True},
    {key: value for key, value in OVERAGE_INFO.items() if key != "isUsingOverage"},
])
def test_an_overage_event_that_may_be_a_plan_spending_extra_usage_is_no_reading(info):
    """A plan with windows that is past its limit and spends extra usage may send an overage
    event with no windows. Read as billed by spend, it would skip every cap."""
    event = {"type": "rate_limit_event", "rate_limit_info": info}

    with pytest.raises(quota.QuotaError, match="isUsingOverage"):
        quota.parse_probe_output(json.dumps(event), at=1.0)


@pytest.mark.parametrize("first, then", [
    (reading(0.50), overage("allowed", at=2000.0)),
    (overage("allowed"), reading(0.50, at=2000.0)),
])
def test_a_login_whose_kind_changes_during_a_night_stops_the_gate(first, then):
    gate, night = gate_with(first, then)

    assert gate.check(LOGIN).go
    stop = gate.check(LOGIN)

    assert (stop.go, stop.kind) == (False, "quota-unknown")
    assert "earlier tonight" in stop.reason
    assert night["personal"]["last_reading"]["at"] == 1000.0  # the changed reading is not recorded


def test_the_gate_lets_an_overage_login_run_while_its_status_is_allowed():
    gate, night = gate_with(overage("allowed"), overage("allowed", at=2000.0))

    first, second = gate.check(LOGIN), gate.check(LOGIN)

    assert (first.go, first.kind, second.go) == (True, "ok", True)
    assert "spend" in first.reason
    assert (first.night_weekly, first.five_hour) == (None, None)
    assert night["personal"]["limit"] == "overage" and night["personal"]["status"] == "allowed"
    assert "weekly_used" not in night["personal"]  # the report sums only real weekly use
    assert night["personal"]["last_reading"]["at"] == 2000.0


@pytest.mark.parametrize("status, kind, words", [
    ("allowed_warning", "overage-warning", "near"),
    ("rejected", "overage-rejected", "reached"),
])
def test_the_gate_stops_an_overage_login_at_a_warning_or_a_rejection(status, kind, words):
    gate, _ = gate_with(overage(status))

    stop = gate.check(LOGIN)

    assert (stop.go, stop.kind) == (False, kind)
    assert words in stop.reason and "2027-01-01" in stop.reason  # when the spend period resets


def test_one_night_gates_a_windowed_login_and_an_overage_login_side_by_side():
    team = Login(name="team", config_dir=Path("/nonexistent/team"), classes=("public",),
                 ai_use_policy=False, training_off=False)
    enterprise = Login(name="enterprise", config_dir=Path("/nonexistent/enterprise"), classes=("public",),
                       ai_use_policy=False, training_off=False)
    by_login = {"team": [reading(0.50), reading(0.66)], "enterprise": [overage("allowed"), overage("allowed")]}
    night: dict = {}
    gate = quota.QuotaGate(CAPS, night, lambda login: by_login[login.name].pop(0))

    assert gate.check(team).go and gate.check(enterprise).go
    assert gate.check(enterprise).go
    stop = gate.check(team)

    assert (stop.go, stop.kind) == (False, "weekly-cap")
    assert night["team"]["weekly_used"] == pytest.approx(0.16)
    assert night["enterprise"]["limit"] == "overage"


def test_a_spend_limit_stop_ends_the_night_like_a_cap():
    from harness import nightly

    assert {"overage-warning", "overage-rejected"} <= set(nightly.CAP_STOPS)
