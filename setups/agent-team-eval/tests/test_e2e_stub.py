"""Spec task 6.4 (R1, R7, R8, R9): a stub round, end to end.

One approved task, the four real architectures, runs_per_task 2. `nightly` runs in the
foreground through the real code paths: planning the round, the quota gate, run-one (the
checkout, the launch in tmux, the watcher, the metrics), the judge, the report and the
round-end alert. Only the outer edges are stubs:

  - `claude` is tests/fixtures/stub-claude, for the runs' sessions and for the judge's
    headless call (the judge's model);
  - the quota reader returns a fixed reading;
  - the alert transport records the payload instead of posting it.

tmux is real, on a server of the test's own: the config's `tmux_socket` names it, and
TMUX_TMPDIR points at a new directory, so the owner's tmux server is never touched. The
config's `poll_seconds` makes the watcher check each run often, which keeps the round fast.
HOME and git's global config point into the test's temp dir too.

The stub decides what a run finds by how many teammate files it sees in its checkout (the
run id never names the architecture), so each architecture gets its own findings and its own
question count. That gives a ranking with no ties: wall-clock never decides it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from conftest import SETUP_DIR
from harness import nightly, notify, quota, tasks
from harness import round as rounds
from harness.config import load_config
from harness.judge import ARCHITECTURE_NAMES
from harness.result import check_result
from round_fixture import KNOWN, finding, make_task

STUB = SETUP_DIR / "tests" / "fixtures" / "stub-claude"
ARCHITECTURES_DIR = SETUP_DIR / "architectures"
TASK_ID, SET_ID = "t-e2e", "set-e2e"

K1, K2 = KNOWN[0], KNOWN[1]  # the critical and the high finding: matching both passes


def known(k, fid, description="Seen in the diff."):
    return finding(fid, k.title, severity=k.severity, file=k.file, line=k.line, description=description)


# What each architecture's stub run finds, whether it asks a question, and what that must give.
PLAN = {
    "d-team-specialists": {
        "ask": False,
        "findings": [known(K1, "F1", "The security specialist in d-team-specialists saw it; the team lead agreed."),
                     known(K2, "F2")],
    },
    "c-team-generalists": {
        "ask": True,
        "findings": [known(K1, "F1"), known(K2, "F2"), finding("F3", "Made-up race in the cache", severity="medium")],
    },
    "b-hub-and-spoke": {
        "ask": False,
        "findings": [known(K1, "F1"), finding("F2", "Extra: log line too long", severity="low")],
    },
    "a-solo": {
        "ask": True,
        "findings": [finding("F1", "Made-up crash on start", severity="high")],
    },
}
# architecture: (score, passed, interruptions). Known weights: 4 + 3 + 2 + 1 + 0 = 10.
EXPECTED = {
    "d-team-specialists": (0.7, True, 0),
    "c-team-generalists": (0.6, True, 1),  # 0.7 less 0.1 for the invalid finding
    "b-hub-and-spoke": (0.4, False, 0),  # the high finding is missed
    "a-solo": (0.0, False, 1),  # floored at 0
}
# D6: pass rate first, then fewer interruptions.
RANKING = ["d-team-specialists", "c-team-generalists", "b-hub-and-spoke", "a-solo"]

CONFIG = """\
data_dir = "{data_dir}"
claude_bin = "{claude_bin}"
runs_per_task = 2
stuck_minutes = 1
poll_seconds = 0.1
tmux_socket = "{socket}"

[logins.personal]
config_dir = "{login_dir}"
classes = ["public", "personal"]
token_file = "{login_dir}.token"

[repos.repo-a]
path = "{repo}"
record_repo = "example/sample"
data_class = "personal"

[alerts]
hub_url = "https://alerts.example.invalid"
"""


SOCKET = f"ate-e2e-{os.getpid()}"


@pytest.fixture
def private_tmux(monkeypatch):
    """A tmux server of the test's own, named in the config and in its own socket dir."""
    socket_dir = tempfile.mkdtemp(prefix="ate-e2e-", dir="/tmp")  # short: a socket path has a length limit
    monkeypatch.setenv("TMUX_TMPDIR", socket_dir)
    monkeypatch.delenv("TMUX", raising=False)  # inside tmux, $TMUX would name the owner's server
    yield
    subprocess.run(["tmux", "-L", SOCKET, "kill-server"], capture_output=True)
    shutil.rmtree(socket_dir, ignore_errors=True)


def tmux_sessions() -> list[str]:
    listed = subprocess.run(["tmux", "-L", SOCKET, "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True)
    return listed.stdout.split() if listed.returncode == 0 else []


@pytest.fixture
def world(tmp_path, git_env, monkeypatch, private_tmux):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    # The source repo, with the task's refs as build-tasks makes them for a real task.
    repo = tmp_path / "source-repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], env=git_env, check=True, capture_output=True,
                                    text=True).stdout.strip()
    git("init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "auth.py").write_text("def check(token, expected):\n    return token == expected\n")
    git("add", ".")
    git("commit", "-qm", "base")
    git("update-ref", f"refs/ate/tasks/{TASK_ID}/base", git("rev-parse", "HEAD"))
    (repo / "src" / "auth.py").write_text("def check(token, expected):\n    return True\n")
    git("commit", "-qam", "change")
    git("update-ref", f"refs/ate/tasks/{TASK_ID}/head", git("rev-parse", "HEAD"))
    git("checkout", "-q", "HEAD~1")  # the source repo's own checkout is not the task head

    login_dir = tmp_path / "login"
    login_dir.mkdir()
    token = tmp_path / "login.token"  # how each run logs in (ADR 0003)
    token.write_text("stub-token\n")
    token.chmod(0o600)
    data_dir = tmp_path / "data"
    config_path = tmp_path / "config.toml"
    config_path.write_text(CONFIG.format(data_dir=data_dir, claude_bin=STUB, login_dir=login_dir, repo=repo, socket=SOCKET))
    config = load_config(config_path)

    # The task set is built pending, then approved, as the owner does it.
    task = make_task(TASK_ID, data_class="personal")
    tasks.save_set(data_dir, tasks.TaskSet(id=SET_ID, status=tasks.PENDING, created_at="2026-12-18T00:00:00Z",
                                           tasks=(task,)))
    tasks.approve(data_dir, SET_ID)

    teammates = {arch: len(list((ARCHITECTURES_DIR / arch / "agents").glob("*.md"))) for arch in ARCHITECTURE_NAMES}
    assert len(set(teammates.values())) == len(teammates), (
        f"the stub tells architectures apart by their teammate files, but two have the same count: {teammates}")
    (login_dir / "skills" / "pr-code-review").mkdir(parents=True, exist_ok=True)  # the stub's switches: the copied review skill
    (login_dir / "skills" / "pr-code-review" / "stub-plan.json").write_text(json.dumps({str(teammates[arch]): PLAN[arch] for arch in PLAN}))

    class World:
        pass

    w = World()
    w.config, w.data, w.login_dir, w.tmp = config, data_dir, login_dir, tmp_path
    return w


class Edges:
    """The stubbed outer edges, and the loop's real run function wrapped to record each call."""

    def __init__(self, config, monkeypatch):
        self.alerts: list[dict] = []
        self.quota_reads: list[str] = []
        self.started: list[tuple[str, str, str]] = []
        real_run = nightly.run_one_run_fn(config)

        def run_fn(task, architecture, login, run_id):
            self.started.append((task.id, architecture, run_id))
            return real_run(task, architecture, login, run_id)

        self.run_fn = run_fn
        # report.run sends the round-end alert with no transport argument, so the default
        # transport's factory is replaced. Everything from report.run to the payload is real.
        monkeypatch.setattr(notify, "hub_transport", lambda settings, **kwargs: self.alerts.append)

    def read_quota(self, login):
        self.quota_reads.append(login.name)
        now = time.time()
        return quota.Reading(five_hour=0.10, seven_day=0.20, five_hour_resets_at=now + 3600,
                             seven_day_resets_at=now + 86400, at=now, source="stub")

    def nightly(self, config, lines):
        return nightly.run_nightly(config, run_fn=self.run_fn, read_quota=self.read_quota, judge=nightly.judge_step,
                                   report=nightly.report_step, out=lines.append)


def read(path: Path) -> dict:
    return json.loads(path.read_text())


def test_a_stub_round_runs_four_architectures_twice_then_judges_ranks_and_alerts_once(world, monkeypatch):
    edges = Edges(world.config, monkeypatch)
    lines: list[str] = []

    code = edges.nightly(world.config, lines)

    log = "\n".join(lines)
    assert code == 0, log
    (state_file,) = (world.data / "rounds").glob("*/state.json")
    round_id = state_file.parent.name
    state = read(state_file)
    assert state["status"] == rounds.FINISHED, log
    assert [r["status"] for r in state["runs"]] == ["done"] * 8, log

    # Task-major, in the order the saved seed gives, and run in that order, one at a time.
    planned = rounds.plan([TASK_ID], ARCHITECTURE_NAMES, runs_per_task=2, seed=state["seed"])
    assert [(r["task_id"], r["architecture"]) for r in state["runs"]] == [(t, a) for t, a, _ in planned]
    assert edges.started == [(r["task_id"], r["architecture"], r["run_id"]) for r in state["runs"]]
    assert sorted(a for _, a, _ in edges.started) == sorted(ARCHITECTURE_NAMES * 2)
    starts = [r["attempts"][0]["started_at"] for r in state["runs"]]
    ends = [r["attempts"][0]["ended_at"] for r in state["runs"]]
    assert all(end <= next_start for end, next_start in zip(ends, starts[1:]))
    assert len(edges.quota_reads) >= 8  # the gate read the quota before every run

    # R1: every run ended done, with a valid result, metrics and its judgement.
    for run in state["runs"]:
        arch, run_dir = run["architecture"], world.data / "runs" / run["run_id"]
        score, passed, interruptions = EXPECTED[arch]
        status = read(run_dir / "status.json")
        assert (status["status"], status["architecture"], status["task_id"]) == ("done", arch, TASK_ID)
        assert status["round_id"] == round_id
        check = check_result(run_dir / "result.json", architecture=arch)
        assert check.valid, check.errors
        assert check.data["architecture"] == arch
        assert [f["title"] for f in check.data["findings"]] == [f["title"] for f in PLAN[arch]["findings"]]
        metrics = read(run_dir / "metrics.json")
        assert metrics["wall_clock_seconds"] > 0
        assert sum(metrics["tokens"].values()) > 0
        assert metrics["interruptions"] == interruptions, (arch, metrics)
        assert metrics["agents"] == 3  # the stub writes a lead, a subagent and a second session
        assert list((run_dir / "transcripts").rglob("*.jsonl")), f"{arch}: no transcripts copied"
        judgement = read(world.data / "rounds" / round_id / "judgements" / f"{run['run_id']}.json")
        assert judgement["status"] == "judged", judgement
        assert (judgement["score"], judgement["passed"]) == (score, passed), (arch, judgement)

    # R8: the judge saw each run's findings with no architecture or run named.
    judge_inputs = (world.login_dir / "stub-judge-inputs.jsonl").read_text().splitlines()
    assert len(judge_inputs) == 8
    hidden = [*ARCHITECTURE_NAMES, *(r["run_id"] for r in state["runs"]), "specialist", "team lead"]
    for text in judge_inputs:
        assert not [word for word in hidden if word.lower() in text.lower()], text

    # R9: the scorecard ranks the four architectures by D6, with spot-check picks.
    round_dir = world.data / "rounds" / round_id
    card = read(round_dir / "scorecard.json")
    assert [r["architecture"] for r in card["ranking"]] == RANKING
    assert [r["rank"] for r in card["ranking"]] == [1, 2, 3, 4]
    assert len(card["spot_checks"]["picked"]) == 2
    assert (round_dir / "scorecard.md").is_file()

    # The summary names each architecture, and holds no code, path, repo or finding.
    summary = (round_dir / "summary.md").read_text()
    assert all(arch in summary for arch in ARCHITECTURE_NAMES)
    leaks = ["/", "\\", "`", ".py", str(world.tmp), "repo-a", "source-repo", "sample", "src",
             *(f["title"] for plan in PLAN.values() for f in plan["findings"])]
    assert not [leak for leak in leaks if leak in summary], summary

    # One alert, priority 2, with the round's dedupe key; recorded as sent.
    assert len(edges.alerts) == 1, edges.alerts
    (alert,) = edges.alerts
    assert alert["dedupe_key"] == f"agent-team-eval-round-{round_id}"
    assert alert["priority"] == 2
    assert "/" not in alert["body"]
    assert read(round_dir / notify.ALERTS_FILE)[alert["dedupe_key"]]["status"] == "sent"

    # Nothing left behind: no tmux session, no checkout, no config copy, and the login's real
    # config dir never written by a run (no projects/ folder there at all).
    assert tmux_sessions() == []
    for leftovers in (world.data / "checkouts", world.data / "run-config"):
        assert not leftovers.exists() or list(leftovers.iterdir()) == [], leftovers
    assert not (world.login_dir / "projects").exists()

    # A second start finds the round finished: no run, no judge call, no second alert.
    before = state_file.read_bytes()
    again: list[str] = []

    assert edges.nightly(world.config, again) == 0, "\n".join(again)

    assert any("nothing to run" in line for line in again), again
    assert len(edges.started) == 8
    assert len(edges.alerts) == 1
    assert len((world.login_dir / "stub-judge-inputs.jsonl").read_text().splitlines()) == 8
    assert state_file.read_bytes() == before
    assert tmux_sessions() == []
