"""R9: one priority-2 alert per round end, one per stuck loop, never sent twice.

The transport is a stub, except in the hub transport tests, which replace `urlopen` and use
a stub headers helper. No network. The token below is made up.
"""

from __future__ import annotations

import http.client
import io
import json
import stat
import urllib.error

import pytest

from harness import report
from harness.cli import build_parser, main
from harness.config import ConfigError, load_config
from harness.notify import NotifyError, disallowed_tool, hub_transport, loop_stopped, round_end
from round_fixture import make_task, save_tasks, write_judgement, write_round, write_run

TOKEN = "tok-synthetic-123"

CONFIG = """\
data_dir = "{data_dir}"

[logins.personal]
config_dir = "~/claude-personal"
classes = ["public", "personal"]

[alerts]
hub_url = "https://alerts.example.invalid"
category = "Personal"
sub = "Develop"
headers_command = "{helper}"
"""


@pytest.fixture
def config(tmp_path):
    helper = tmp_path / "bin" / "headers"
    helper.parent.mkdir()
    helper.write_text(f"#!/bin/sh\nprintf '%s' '{{\"Authorization\": \"Bearer {TOKEN}\"}}'\n")
    helper.chmod(helper.stat().st_mode | stat.S_IXUSR)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.replace("{data_dir}", str(tmp_path / "data")).replace("{helper}", str(helper)))
    return load_config(path)


class StubTransport:
    def __init__(self, fail: bool = False):
        self.sent = []
        self.fail = fail

    def __call__(self, payload):
        if self.fail:
            raise self.fail if isinstance(self.fail, Exception) else NotifyError("hub down")
        self.sent.append(payload)


SUMMARY = "# Agent team eval: round round-1\n\n8 runs on 1 task.\n\n1. a-solo: passed 2 of 2 (100%).\n"


def test_a_round_end_sends_one_priority_2_alert_with_a_stable_dedupe_key(config):
    transport = StubTransport()

    assert round_end(config, "round-1", SUMMARY, transport=transport) == "sent"
    assert round_end(config, "round-1", SUMMARY, transport=transport) == "already-sent"  # a re-run does not resend

    [alert] = transport.sent
    assert alert["priority"] == 2
    assert alert["dedupe_key"] == "agent-team-eval-round-round-1"
    assert alert["category"] == "Personal" and alert["sub"] == "Develop"
    assert alert["source"] == "agent-team-eval"
    assert "round-1" in alert["title"]
    assert "a-solo: passed 2 of 2" in alert["body"]
    sent = json.loads((config.data_dir / "rounds" / "round-1" / "alerts.json").read_text())
    assert list(sent) == ["agent-team-eval-round-round-1"]
    assert sent["agent-team-eval-round-round-1"]["status"] == "sent"


def test_a_stuck_loop_sends_one_alert_of_its_own(config):
    transport = StubTransport()

    assert loop_stopped(config, "round-1", "3 failed launches in a row", transport=transport) == "sent"
    assert loop_stopped(config, "round-1", "3 failed launches in a row", transport=transport) == "already-sent"
    assert round_end(config, "round-1", SUMMARY, transport=transport) == "sent"

    assert [a["dedupe_key"] for a in transport.sent] == ["agent-team-eval-loop-round-1", "agent-team-eval-round-round-1"]
    assert transport.sent[0]["priority"] == 2
    assert "3 failed launches" in transport.sent[0]["body"]


def test_a_disallowed_tool_that_ran_sends_one_alert_per_run(config):
    transport = StubTransport()

    assert disallowed_tool(config, "round-1", "r-1", ["Bash"], transport=transport) == "sent"
    assert disallowed_tool(config, "round-1", "r-1", ["Bash"], transport=transport) == "already-sent"

    [alert] = transport.sent
    assert alert["dedupe_key"] == "agent-team-eval-tool-r-1"
    assert "r-1" in alert["title"] and "Bash" in alert["body"]


def test_the_alert_fits_the_hub_limits_and_carries_no_paths(config):
    transport = StubTransport()
    round_id = "round-" + "x" * 90
    reason = "launch failed: tmux could not start in /Users/someone/.local/share/agent-team-eval/runs/r-1 " + "y " * 400

    loop_stopped(config, round_id, reason, transport=transport)

    [alert] = transport.sent
    assert len(alert["title"]) <= 80
    assert len(alert["body"]) <= 500
    assert "/" not in alert["body"]
    assert len(alert["dedupe_key"]) <= 100


@pytest.mark.parametrize("error", [NotifyError("hub down"), http.client.RemoteDisconnected("closed"),
                                   RuntimeError("a transport bug")])
def test_a_failed_send_never_raises_and_is_recorded_as_unsent_so_a_rerun_tries_again(config, error):
    record = config.data_dir / "rounds" / "round-1" / "alerts.json"

    assert round_end(config, "round-1", SUMMARY, transport=StubTransport(fail=error)) == "unsent"

    assert json.loads(record.read_text())["agent-team-eval-round-round-1"]["status"] == "unsent"
    transport = StubTransport()
    assert round_end(config, "round-1", SUMMARY, transport=transport) == "sent"
    assert len(transport.sent) == 1
    assert json.loads(record.read_text())["agent-team-eval-round-round-1"]["status"] == "sent"


# The default transport: POST to the hub with headers from the helper script.


class FakeUrlopen:
    def __init__(self, error: Exception | None = None):
        self.requests = []
        self.error = error

    def __call__(self, request, timeout):
        self.requests.append(request)
        if self.error:
            raise self.error
        return io.BytesIO(b'{"created": true}')


def test_the_hub_transport_posts_json_with_the_helpers_headers_and_a_user_agent(config):
    fake = FakeUrlopen()

    round_end(config, "round-1", SUMMARY, transport=hub_transport(config.alerts, urlopen=fake))

    [request] = fake.requests
    assert request.full_url == "https://alerts.example.invalid/api/alerts"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == f"Bearer {TOKEN}"
    assert request.get_header("User-agent") == "agent-team-eval/1.0"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data)["dedupe_key"] == "agent-team-eval-round-round-1"
    assert TOKEN not in (config.data_dir / "rounds" / "round-1" / "alerts.json").read_text()


def test_a_hub_error_names_the_status_but_never_the_token(config):
    error = urllib.error.HTTPError("https://alerts.example.invalid/api/alerts", 400, "Bad Request", {},
                                   io.BytesIO(b'{"error": "unknown_category"}'))
    transport = hub_transport(config.alerts, urlopen=FakeUrlopen(error))

    with pytest.raises(NotifyError) as caught:
        transport({"title": "t"})

    assert "400" in str(caught.value) and "unknown_category" in str(caught.value)
    assert TOKEN not in str(caught.value)


def test_a_broken_http_reply_is_a_notify_error(config):
    transport = hub_transport(config.alerts, urlopen=FakeUrlopen(http.client.IncompleteRead(b"par")))

    with pytest.raises(NotifyError, match="alert-hub"):
        transport({"title": "t"})

    assert round_end(config, "round-1", SUMMARY, transport=transport) == "unsent"
    assert TOKEN not in (config.data_dir / "rounds" / "round-1" / "alerts.json").read_text()


def test_a_failing_headers_helper_stops_the_send_without_echoing_its_output(config, tmp_path):
    helper = tmp_path / "bin" / "headers"
    helper.write_text(f"#!/bin/sh\necho 'Bearer {TOKEN}'\nexit 1\n")
    fake = FakeUrlopen()

    with pytest.raises(NotifyError) as caught:
        hub_transport(config.alerts, urlopen=fake)({"title": "t"})

    assert TOKEN not in str(caught.value)
    assert fake.requests == []


def test_the_alert_settings_come_from_the_config(config, tmp_path):
    assert config.alerts.hub_url == "https://alerts.example.invalid"
    assert (config.alerts.category, config.alerts.sub) == ("Personal", "Develop")
    assert config.alerts.headers_command == tmp_path / "bin" / "headers"


def test_without_alert_settings_the_alert_is_skipped_not_left_unsent(config):
    """Smoke 3: with no [alerts], an `unsent` alert kept the round open and the loop exited 1
    every night. Not configured is a choice, not a failure."""
    config.path.write_text(config.path.read_text().split("[alerts]")[0])
    bare = load_config(config.path)

    assert bare.alerts.hub_url == ""
    assert (bare.alerts.category, bare.alerts.sub) == ("Personal", "Develop")
    with pytest.raises(NotifyError, match="hub_url"):
        hub_transport(bare.alerts)
    assert round_end(bare, "round-1", SUMMARY) == "skipped"
    assert loop_stopped(bare, "round-1", "why") == "skipped"
    record = json.loads((bare.data_dir / "rounds" / "round-1" / "alerts.json").read_text())
    assert record["agent-team-eval-round-round-1"]["status"] == "skipped"
    assert record["agent-team-eval-round-round-1"]["reason"] == "not configured"


def test_a_plain_http_hub_url_is_refused_when_the_config_loads(config):
    config.path.write_text(config.path.read_text().replace("https://alerts", "http://alerts"))

    with pytest.raises(ConfigError, match="hub_url"):
        load_config(config.path)


def one_judged_round(config):
    data = config.data_dir
    save_tasks(data, make_task("t-1"))
    write_judgement(write_run(data, "r-1", findings=[]), score=1.0, passed=True)
    write_round(data, "round-1", ["r-1"])


def report_args(config, *extra):
    return build_parser().parse_args(["report", "round-1", "--config", str(config.path), *extra])


def test_report_with_alert_sends_the_round_end_alert_once_through_the_given_transport(config, capsys):
    one_judged_round(config)
    transport = StubTransport()

    assert report.run(config, report_args(config, "--alert"), transport=transport) == 0
    assert report.run(config, report_args(config, "--alert"), transport=transport) == 0

    assert [a["dedupe_key"] for a in transport.sent] == ["agent-team-eval-round-round-1"]
    assert "already sent" in capsys.readouterr().out


def test_report_without_alert_never_uses_the_transport(config):
    one_judged_round(config)
    transport = StubTransport()

    assert report.run(config, report_args(config), transport=transport) == 0

    assert transport.sent == []


def test_report_with_alert_still_succeeds_when_the_alert_cannot_be_sent(config, capsys):
    one_judged_round(config)

    assert report.run(config, report_args(config, "--alert"), transport=StubTransport(fail=True)) == 0

    assert "not sent" in capsys.readouterr().err
    assert (config.data_dir / "rounds" / "round-1" / "scorecard.json").is_file()


def test_the_report_command_keeps_the_default_hub_transport(config, capsys):
    (config.alerts.headers_command).unlink()  # configured, but its headers helper is gone: the default cannot send
    one_judged_round(config)

    assert main(["report", "round-1", "--alert", "--config", str(config.path)]) == 0

    assert "headers helper" in capsys.readouterr().err
    record = json.loads((config.data_dir / "rounds" / "round-1" / "alerts.json").read_text())
    assert record["agent-team-eval-round-round-1"]["status"] == "unsent"


def test_the_report_command_says_when_the_alert_is_skipped(config, capsys):
    config.path.write_text(config.path.read_text().split("[alerts]")[0])
    one_judged_round(config)

    assert main(["report", "round-1", "--alert", "--config", str(config.path)]) == 0

    out = capsys.readouterr()
    assert "skipped" in out.out and "not configured" in out.out
    assert "not sent" not in out.err


def test_one_helper_gives_each_alert_its_dedupe_key_even_for_a_long_round_id(config):
    from harness import notify

    transport = StubTransport()
    long_id = "round-" + "x" * 120

    round_end(config, long_id, "Done.", transport=transport)
    loop_stopped(config, long_id, "Stopped.", transport=transport)

    assert [a["dedupe_key"] for a in transport.sent] == [notify.dedupe_key("round", long_id), notify.dedupe_key("loop", long_id)]
    assert notify.dedupe_key("round", "round-1") == "agent-team-eval-round-round-1"
    assert notify.dedupe_key("loop", "round-1") == "agent-team-eval-loop-round-1"
    assert len(notify.dedupe_key("round", long_id)) <= 100
