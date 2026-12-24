"""R6: build-tasks turns review records and two work repositories into a pending task set.

Every review record, repository and pull request here is synthetic, made in a temp dir.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
import re
import shutil
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import REPO_ROOT, SETUP_DIR
from fixture_repo import add_pull_request, clone_work_repo, git, git_ok, isolated_git, isolation, make_upstream  # noqa: F401
from harness.build_tasks import BuildError, BugPlan, PlantRequest, build_task_set, claude_planter
from harness.cli import main
from harness import launch
from harness.config import VERIFIED_CLAUDE_VERSION, ConfigError, load_config
from harness.plant import run_git
from harness.tasks import Finding, load_set, runnable_sets

# (repo key, pr) -> pass -> list of (record severity, summary, outcome or None[, label])
# The label is the reviewer's own word; it defaults to the record severity.
RECORDS = {
    ("alpha", 11): {1: [("important", "A11 one", None), ("important", "A11 two", None), ("important", "A11 three", None, "Medium"),
                        ("nit", "A11 nit", None), ("important", "A11 wrong claim", "wrong"),
                        ("important", "A11 by design", "intentional")]},
    ("alpha", 12): {1: [("important", "A12 one", None), ("nit", "A12 nit a", None), ("nit", "A12 nit b", None)]},
    ("alpha", 13): {1: [("nit", "A13 nit", None)]},
    ("alpha", 14): {1: [("important", "A14 one", None), ("important", "A14 two", None)],
                    2: [("important", f"A14 later {i}", None) for i in range(5)]},
    ("beta", 21): {1: [("important", "B21 one", None), ("important", "B21 two", None), ("pre-existing", "B21 old", None)]},
    ("beta", 22): {1: [("nit", "B22 nit", None)]},
    ("beta", 23): {1: [("important", "B23 one", None, "Critical")]},
}
RECORD_REPO = {"alpha": "example-owner/alpha", "beta": "example-owner/beta"}


def pr_source(n: int) -> str:
    return f"def f{n}(x):\n    return x + {n}\n"


def write_record(notes: Path, repo: str, pr: int, pass_no: int, head: str, base: str, findings) -> None:
    record = {
        "schema": "review-record/1", "kind": "others", "repo": repo, "pr": pr,
        "pr_url": f"https://example.invalid/{repo}/pull/{pr}", "pass": pass_no,
        "head_sha": head, "base_sha": base, "session_id": "s-1", "task_id": None,
        "started_at": "2026-11-01T00:00:00Z", "ended_at": "2026-11-01T01:00:00Z",
        "depth": "standard", "layers": [], "skills": [], "rounds": 1, "process_version": "baseline",
        "review_md_version": None, "flags": [],
        "findings": [
            {"id": f"F{i}", "label": (item[3] if len(item) > 3 else item[0]), "severity": item[0], "class": "logic-error",
             "rule": None, "value_change": False, "file": f"src/pr{pr}.py", "line": 2, "line_end": None, "summary": item[1]}
            for i, item in enumerate(findings, start=1)
        ],
        "outcomes": {f"F{i}": {"outcome": item[2], "source": "confirmed", "at": "2026-11-02T00:00:00Z"}
                     for i, item in enumerate(findings, start=1) if item[2]},
    }
    path = notes / "proj" / "pr-reviews" / str(pr) / f"2026-11-0{pass_no}-p{pass_no}.record.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))


def isolate_git(mp: pytest.MonkeyPatch, home: Path) -> None:
    """Make every git call in the process ignore the user's git config, for a module-scoped fixture."""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        mp.delenv(key)
    for key, value in isolation(home).items():
        mp.setenv(key, value)


@pytest.fixture(scope="module")
def world_template(tmp_path_factory):
    """Built once per module (git is slow); each test gets its own copy through `world`."""
    root = tmp_path_factory.mktemp("world")
    heads: dict[str, tuple[str, int]] = {}
    with pytest.MonkeyPatch.context() as mp:
        isolate_git(mp, root / "home")
        for key in ("alpha", "beta"):
            upstream = make_upstream(root / f"upstream-{key}")
            prs = sorted(pr for (k, pr) in RECORDS if k == key)
            shas = {pr: add_pull_request(upstream, pr, {f"src/pr{pr}.py": pr_source(pr)}) for pr in prs}
            repo = clone_work_repo(upstream, root / f"{key}.git")
            for pr, (base, head) in shas.items():
                if key == "alpha":  # alpha has its PR heads locally; beta must fetch them
                    git(repo, "fetch", "-q", "origin", f"refs/pull/{pr}/head:refs/keep/{pr}")
                heads[head] = (key, pr)
                for pass_no, findings in RECORDS[(key, pr)].items():
                    # A later pass reviews a later head; only the first pass's head is real here.
                    record_head = head if pass_no == 1 else "f" * 40
                    write_record(root / "notes", RECORD_REPO[key], pr, pass_no, record_head, base, findings)
    write_record(root / "notes", "example-owner/gamma", 99, 1, "e" * 40, "d" * 40, [("important", "G", None)] * 9)
    return root, heads


@pytest.fixture
def world(world_template, tmp_path, isolated_git):
    """Two work repos, the review records and a config, copied fresh for each test."""
    return copy_world(world_template, tmp_path)


def copy_world(world_template, tmp_path: Path):
    template, heads = world_template
    for name in ("alpha.git", "beta.git", "notes"):
        shutil.copytree(template / name, tmp_path / name, symlinks=True)
    notes = tmp_path / "notes"
    repos = {key: tmp_path / f"{key}.git" for key in ("alpha", "beta")}

    config_path = tmp_path / "config.toml"
    config_path.write_text(f"""\
data_dir = "{tmp_path / 'data'}"
claude_bin = "{tmp_path / 'bin' / 'claude'}"

[build]
review_records = "{notes}/*/pr-reviews/*/*.record.json"

[repos.alpha]
path = "{repos['alpha']}"
record_repo = "example-owner/alpha"
data_class = "work-code"

[repos.beta]
path = "{repos['beta']}"
record_repo = "example-owner/beta"
data_class = "personal"

[logins.personal]
config_dir = "{tmp_path / 'login-personal'}"
classes = ["public", "personal", "work-code"]

[logins.work]
config_dir = "{tmp_path / 'login-work'}"
classes = ["public", "work-code"]

[logins.work.checks]
ai_use_policy = true
training_off = true
""")
    return load_config(config_path), repos, heads


def stub_planter(requests: list):
    """Turns the change's `return x + N` into `return x - N` and reports that as the finding."""

    def planter(request: PlantRequest) -> BugPlan:
        requests.append(request)
        path = re.search(r"^\+\+\+ b/(\S+)", request.change, re.M).group(1)
        n = re.search(r"return x \+ (\d+)", request.change).group(1)
        patch = (
            f"--- a/{path}\n+++ b/{path}\n@@ -1,2 +1,2 @@\n def f{n}(x):\n"
            f"-    return x + {n}\n+    return x - {n}\n"
        )
        finding = Finding(id="P1", severity="high", file=path, line=2, title="Wrong operator", description="Subtracts.")
        return BugPlan(patch=patch, finding=finding)

    return planter


@pytest.fixture(scope="module")
def shared_build(world_template, tmp_path_factory):
    """One default build (git is slow), for the tests that only read what it made. It records
    the planter's requests, the git fetches and the printed summary. Tests that change the
    inputs, the planter or the result build their own set from `world`."""
    root = tmp_path_factory.mktemp("built")
    requests: list[PlantRequest] = []
    fetches: list[tuple[str, tuple[str, ...]]] = []
    lines: list[str] = []

    def recording_git(repo, *args, **kwargs):
        if args[0] == "fetch":
            fetches.append((Path(repo).name, args[-2:]))
        return run_git(repo, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        isolate_git(mp, root / "home")
        config, repos, heads = copy_world(world_template, root)
        task_set = build_task_set(config, planter=stub_planter(requests), git=recording_git, out=lines.append)
    return SimpleNamespace(config=config, repos=repos, heads=heads, task_set=task_set,
                           requests=requests, fetches=fetches, lines=lines)


@pytest.fixture
def built(shared_build, isolated_git):
    """The shared build, read with the same git isolation as every other test."""
    return shared_build


def task_pr(repos, heads, task) -> tuple[str, int]:
    """Which synthetic PR a task came from, found through the refs build-tasks wrote."""
    return heads[git(repos[task.source_repo], "rev-parse", f"refs/ate/tasks/{task.id}/head")]


def test_records_become_four_real_candidates_ranked_by_known_high_findings_with_their_data_class(built):
    repos, heads, task_set = built.repos, built.heads, built.task_set

    real = [t for t in task_set.tasks if t.kind == "real"]
    # Ranked by known critical, then high findings, taken in turn from each work repo;
    # gamma is not configured.
    assert [task_pr(repos, heads, t) for t in real] == [("beta", 23), ("alpha", 11), ("beta", 21), ("alpha", 14)]
    assert [t.data_class for t in real] == ["personal", "work-code", "personal", "work-code"]
    assert {f.title: f.severity for f in real[0].known_answer} == {"B23 one": "critical"}  # from the label
    known = {f.title: f.severity for f in real[1].known_answer}
    # The label beats the coarse severity; `wrong` and `intentional` findings are dropped.
    assert known == {"A11 one": "high", "A11 two": "high", "A11 three": "medium", "A11 nit": "low"}
    assert {f.title: f.severity for f in real[2].known_answer}["B21 old"] == "medium"
    assert sorted(f.title for f in real[3].known_answer) == ["A14 one", "A14 two"]  # first pass only
    first = real[1].known_answer[0]
    assert (first.id, first.file, first.line) == ("F1", "src/pr11.py", 2)


def test_two_planted_tasks_are_local_branches_with_the_bug_and_the_planted_finding(built):
    repos, task_set, requests = built.repos, built.task_set, built.requests

    planted = [t for t in task_set.tasks if t.kind == "planted"]
    assert len(planted) == 2
    # The cleanest remaining pull request of each repo gets the bug.
    assert [r.data_class for r in requests] == ["work-code", "personal"]
    assert "return x + 13" in requests[0].change and "return x + 22" in requests[1].change
    for task, n, own in zip(planted, (13, 22), ("A13 nit", "B22 nit")):
        repo = repos[task.source_repo]
        branch = f"eval/{task.id}"
        assert task.head_ref == f"refs/heads/{branch}"
        assert not git_ok(repo, "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}")
        assert f"+    return x - {n}" in git(repo, "diff", task.base_ref, task.head_ref)
        # The PR's own known findings stay in the known answer, next to the planted one.
        assert [(f.id, f.severity, f.title) for f in task.known_answer] == [("F1", "low", own), ("P1", "high", "Wrong operator")]


def test_the_set_is_pending_in_the_data_dir_and_task_files_never_name_the_repo(built):
    config, repos, task_set = built.config, built.repos, built.task_set

    assert load_set(config.data_dir, task_set.id) == task_set
    assert task_set.status == "pending-approval"
    assert len(task_set.tasks) == 6
    assert len({t.review_instructions for t in task_set.tasks}) == 1  # real and planted look alike
    for task in task_set.tasks:
        repo = repos[task.source_repo]
        assert git_ok(repo, "rev-parse", "--verify", "-q", task.head_ref)
        assert git_ok(repo, "rev-parse", "--verify", "-q", task.base_ref)
        text = (config.data_dir / "tasks" / task_set.id / task.id / "task.json").read_text()
        assert "example-owner" not in text and str(repo) not in text and "upstream" not in text


def test_a_head_missing_locally_is_fetched_from_its_pull_request_ref_and_a_local_one_is_not(built):
    assert sorted(built.fetches) == [
        ("beta.git", ("origin", "pull/21/head")),
        ("beta.git", ("origin", "pull/22/head")),
        ("beta.git", ("origin", "pull/23/head")),
    ]


def test_too_few_usable_pull_requests_is_an_error_that_leaves_nothing_behind(world, tmp_path):
    config, repos, heads = world
    for record in (tmp_path / "notes").rglob("*.record.json"):
        if json.loads(record.read_text())["pr"] in (12, 13, 14, 22):
            record.unlink()

    with pytest.raises(BuildError, match="4 real"):
        build_task_set(config, planter=stub_planter([]), out=lambda line: None)

    assert not (config.data_dir / "tasks").exists()
    for repo in repos.values():
        assert git(repo, "for-each-ref", "refs/ate/", "refs/heads/eval/") == ""


def test_a_failed_plant_tries_the_next_pull_request(world):
    config, repos, heads = world
    requests: list[PlantRequest] = []
    good = stub_planter(requests)

    def flaky(request):
        plan = good(request)
        return BugPlan(patch="not a patch", finding=plan.finding) if len(requests) == 1 else plan

    task_set = build_task_set(config, planter=flaky, out=lambda line: None)

    assert len([t for t in task_set.tasks if t.kind == "planted"]) == 2
    assert len(requests) == 3
    # alpha's first try left no branch behind; its second try planted one.
    assert len(git(repos["alpha"], "for-each-ref", "--format=%(refname)", "refs/heads/eval/").splitlines()) == 1


@pytest.mark.parametrize(
    "change",
    [{"severity": "medium"}, {"file": "src/elsewhere.py"}, {"line": 40}, {"line": None}],
    ids=["not-critical-or-high", "file-not-in-patch", "line-outside-patch", "no-line"],
)
def test_a_planted_finding_that_is_not_serious_or_not_in_the_patch_is_refused(world, change):
    config, repos, heads = world
    requests: list[PlantRequest] = []
    good = stub_planter(requests)

    def off_target(request):
        plan = good(request)
        return BugPlan(patch=plan.patch, finding=replace(plan.finding, **change)) if len(requests) == 1 else plan

    task_set = build_task_set(config, planter=off_target, out=lambda line: None)

    planted = [t for t in task_set.tasks if t.kind == "planted"]
    assert len(requests) == 3  # the first plan was refused, so a third pull request was asked for
    assert [task_pr_of_planted(repos, heads, t) for t in planted] == [("beta", 22), ("alpha", 12)]


def task_pr_of_planted(repos, heads, task) -> tuple[str, int]:
    """A planted commit's tree is its PR head's tree plus the bug; find the PR by its file."""
    names = git(repos[task.source_repo], "diff", "--name-only", task.base_ref, task.head_ref)
    return task.source_repo, int(names.removeprefix("src/pr").removesuffix(".py"))


def test_a_build_that_plants_only_one_bug_deletes_the_branch_and_refs_it_made(world):
    config, repos, heads = world
    requests: list[PlantRequest] = []
    good = stub_planter(requests)

    def first_only(request):
        plan = good(request)
        return plan if len(requests) == 1 else BugPlan(patch="not a patch", finding=plan.finding)

    with pytest.raises(BuildError, match="planted 1 of 2"):
        build_task_set(config, planter=first_only, out=lambda line: None)

    assert not (config.data_dir / "tasks").exists()
    for repo in repos.values():
        assert git(repo, "for-each-ref", "refs/ate/", "refs/heads/eval/") == ""


def test_the_summary_names_the_set_and_holds_no_code(built):
    task_set = built.task_set

    text = "\n".join(built.lines)
    assert task_set.id in text and "pending-approval" in text and f"approve {task_set.id}" in text
    assert "src/" not in text and "return x" not in text and "A11 one" not in text


# The default planter: headless `claude -p` on a login allowed for the class.

STUB_CLAUDE = f"""#!/bin/sh
if [ "$1" = --version ]; then echo "{VERIFIED_CLAUDE_VERSION} (Claude Code)"; exit 0; fi  # the pin check (S5)
printf '%s\\n' "$@" > "$ATE_STUB_DIR/args"
printf '%s' "$CLAUDE_CONFIG_DIR" > "$ATE_STUB_DIR/config_dir"
env > "$ATE_STUB_DIR/env"
cat > "$ATE_STUB_DIR/stdin"
cat "$ATE_STUB_DIR/reply"
"""


@pytest.fixture
def stub_claude(world, tmp_path, monkeypatch):
    config, _, _ = world
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    config.claude_bin.parent.mkdir(parents=True, exist_ok=True)
    config.claude_bin.write_text(STUB_CLAUDE.replace("$ATE_STUB_DIR", str(stub_dir)))  # no env var reaches it
    config.claude_bin.chmod(config.claude_bin.stat().st_mode | stat.S_IXUSR)
    plan = {"patch": "--- a/x\n+++ b/x\n", "finding": {"severity": "critical", "file": "x", "line": 3,
                                                        "title": "Auth skipped", "description": "d"}}
    reply = {"type": "result", "subtype": "success", "is_error": False, "result": "```json\n" + json.dumps(plan) + "\n```"}
    (stub_dir / "reply").write_text(json.dumps(reply))
    return config, stub_dir


def test_the_default_planter_asks_claude_headless_on_a_login_allowed_for_the_class(stub_claude):
    config, stub_dir = stub_claude

    plan = claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-code", change="+++ b/x\n+new line\n"))

    assert plan.patch == "--- a/x\n+++ b/x\n"
    assert plan.finding == Finding(id="P1", severity="critical", file="x", line=3, title="Auth skipped", description="d")
    # personal lists work-code but lacks both checks, so the work login runs it (D7).
    assert (stub_dir / "config_dir").read_text() == str(config.logins["work"].config_dir)
    args = (stub_dir / "args").read_text().split("\n")
    for flag in ("-p", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in args
    assert args[args.index("--model") + 1] == "claude-opus-5-5"
    assert args[args.index("--output-format") + 1] == "json"
    assert args[args.index("--tools") + 1] == ""
    assert (stub_dir / "stdin").read_text() == "+++ b/x\n+new line\n"


def test_the_default_planter_loads_no_owner_settings_and_checks_the_pin_first(stub_claude, monkeypatch):
    """Review 6, S5."""
    config, stub_dir = stub_claude
    claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-code", change=""))
    args = (stub_dir / "args").read_text().split("\n")
    assert args[args.index("--setting-sources") + 1] == ""

    (stub_dir / "args").unlink()
    monkeypatch.setattr(launch, "claude_version_problem", lambda c: "claude_bin reports 9.9.9")
    with pytest.raises(BuildError, match="cannot run: claude_bin reports 9.9.9"):
        claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-code", change=""))
    assert not (stub_dir / "args").exists()


def test_a_token_file_login_s_planter_gets_its_token_and_a_keychain_login_s_gets_none(stub_claude, monkeypatch, tmp_path):
    """Both login modes keep working with the owner's settings off: env only, no Keychain."""
    config, stub_dir = stub_claude
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the-harness-s-own")
    claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-code", change=""))
    env = dict(line.split("=", 1) for line in (stub_dir / "env").read_text().splitlines() if "=" in line)
    login = config.logins["work"]
    if login.token_file is None:
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
        token = tmp_path / "work.token"
        token.write_text("login-token-for-test\n")
        token.chmod(0o600)
        config.logins["work"] = replace(login, token_file=token)
        claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-code", change=""))
        env = dict(line.split("=", 1) for line in (stub_dir / "env").read_text().splitlines() if "=" in line)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "login-token-for-test"
    assert env["CLAUDE_CONFIG_DIR"] == str(login.config_dir)


def test_the_default_planter_passes_only_the_allowlist(stub_claude, monkeypatch):
    """An API key would bypass the login's data-class check (R5) and an effort variable would
    beat --effort; any other harness variable is not the planter's either."""
    config, stub_dir = stub_claude
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "low")
    monkeypatch.setenv("ATE_NOT_THE_PLANTER_S", "yes")
    for name in ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_PLUGIN_DIRS", "CLAUDE_CODE_MESSAGING_TOKEN"):
        monkeypatch.setenv(name, "set-in-the-harness-s-environment")

    claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-code", change=""))

    names = {line.split("=", 1)[0] for line in (stub_dir / "env").read_text().splitlines() if "=" in line}
    assert not {"ANTHROPIC_API_KEY", "CLAUDE_CODE_EFFORT_LEVEL", "ATE_NOT_THE_PLANTER_S", *("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_PLUGIN_DIRS", "CLAUDE_CODE_MESSAGING_TOKEN")} & names
    assert {"CLAUDE_CONFIG_DIR", "DISABLE_AUTOUPDATER"} <= names


def test_the_default_planter_refuses_a_class_no_login_may_see(stub_claude):
    config, stub_dir = stub_claude

    with pytest.raises(BuildError, match="work-customer-data"):
        claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-customer-data", change=""))
    assert not (stub_dir / "args").exists()


def test_the_default_planter_rejects_a_reply_without_a_patch(stub_claude):
    config, stub_dir = stub_claude
    (stub_dir / "reply").write_text(json.dumps({"type": "result", "is_error": False, "result": "I could not do it."}))

    with pytest.raises(BuildError, match="JSON"):
        claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-code", change=""))


def test_the_default_planter_takes_the_last_result_of_a_list_shaped_reply(stub_claude):
    config, stub_dir = stub_claude
    reply = json.loads((stub_dir / "reply").read_text())
    events = [{"type": "system", "subtype": "init"}, {**reply, "result": "an earlier answer"}, reply]
    (stub_dir / "reply").write_text(json.dumps(events))

    plan = claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-code", change=""))

    assert plan.finding.title == "Auth skipped"


def test_the_default_planter_reports_an_error_reply(stub_claude):
    config, stub_dir = stub_claude
    (stub_dir / "reply").write_text(json.dumps({"type": "result", "is_error": True, "result": "usage limit"}))

    with pytest.raises(BuildError, match="error: usage limit"):
        claude_planter(config)(PlantRequest(task_id="t-1", data_class="work-code", change=""))


# Config: the work repos and the review record glob.


def test_work_repos_and_the_record_glob_come_from_the_config(world, tmp_path):
    config, repos, _ = world

    assert config.repos["alpha"].path == repos["alpha"]
    assert config.repos["beta"].data_class == "personal"
    assert config.repos["beta"].record_repo == "example-owner/beta"
    assert config.build.review_records == (f"{tmp_path / 'notes'}/*/pr-reviews/*/*.record.json",)


@pytest.mark.parametrize(
    "table, message",
    [
        ('[repos.a]\npath = "~/x"\nrecord_repo = "o/a"\ndata_class = "secret"\n', "data class"),
        ('[repos."a/b"]\npath = "~/x"\nrecord_repo = "o/a"\ndata_class = "public"\n', "plain word"),
        ('[repos.a]\nrecord_repo = "o/a"\ndata_class = "public"\n', "path"),
    ],
)
def test_a_bad_repo_table_is_refused(write_config, table, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write_config('data_dir = "{data_dir}"\n' + table))


def test_the_example_config_has_placeholder_repos_and_record_glob(tmp_path):
    config = load_config(SETUP_DIR / "config.example.toml", data_dir=tmp_path / "data")

    assert config.build.review_records
    assert config.repos and all(r.data_class == "work-code" for r in config.repos.values())
    text = (SETUP_DIR / "config.example.toml").read_text()
    assert "path/to" in text and os.path.expanduser("~") not in text


# The command, end to end, with a stub `claude` as the planter.

PLANTING_CLAUDE = r"""#!PYTHON
import json, re, sys
if sys.argv[1:] == ["--version"]:
    sys.exit(print("VERSION (Claude Code)"))
change = sys.stdin.read()
path = re.search(r"^\+\+\+ b/(\S+)", change, re.M).group(1)
n = re.search(r"return x \+ (\d+)", change).group(1)
patch = f"--- a/{path}\n+++ b/{path}\n@@ -1,2 +1,2 @@\n def f{n}(x):\n-    return x + {n}\n+    return x - {n}\n"
plan = {"patch": patch, "finding": {"severity": "high", "file": path, "line": 2, "title": "Wrong operator", "description": "d"}}
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(plan)}))
"""


def test_the_build_tasks_command_writes_six_pending_candidates_and_nothing_to_the_repo(world, capsys):
    config, repos, heads = world
    config.claude_bin.parent.mkdir(parents=True, exist_ok=True)
    config.claude_bin.write_text(PLANTING_CLAUDE.replace("PYTHON", sys.executable, 1).replace("VERSION", VERIFIED_CLAUDE_VERSION, 1))
    config.claude_bin.chmod(0o755)
    before = git(REPO_ROOT, "status", "--porcelain", "--untracked-files=all")

    code = main(["build-tasks", "--config", str(config.path)])

    assert code == 0, capsys.readouterr().err
    (set_dir,) = (config.data_dir / "tasks").iterdir()
    task_set = load_set(config.data_dir, set_dir.name)
    assert task_set.status == "pending-approval"
    assert sorted(t.kind for t in task_set.tasks) == ["planted"] * 2 + ["real"] * 4
    assert runnable_sets(config.data_dir) == []
    after = git(REPO_ROOT, "status", "--porcelain", "--untracked-files=all")
    new_paths = set(after.splitlines()) - set(before.splitlines())
    assert not [p for p in new_paths if re.search(r"(^|/)(tasks|runs)/|\.(diff|patch)$|set\.json|task\.json", p)]
