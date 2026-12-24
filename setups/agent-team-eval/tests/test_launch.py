"""R1: the launch plan for a run, and one run end to end with a stub `claude` in a real tmux.

The stub (tests/fixtures/stub-claude) records the argv and environment it got, runs the
guard hook and the question hook from the run's settings.json the way Claude Code would,
writes a transcript with a repeated message id and a subagent file, writes review.md and
result.json, and then waits like an interactive session until it is killed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import signal
import sys
import re
import shlex
import shutil
import subprocess
import time
import types
import uuid
from pathlib import Path

import pytest

from conftest import SETUP_DIR
from harness.boundary import BoundaryError
from harness.config import load_config
from harness.hooks import block_outward
from harness.launch import (
    ENV_ALLOWLIST,
    BriefError,
    Tmux,
    TmuxSession,
    attach_command,
    build_plan,
    launch_script,
    prepare_run,
    session_env,
    start_run,
)
from harness import launch, sandbox, tools
from harness.metrics import project_slug
from harness.settings import review_record_dirs
from harness.tasks import APPROVED, PENDING, Finding, Task, TaskSet, load_task_file, save_set
from harness.watch import watch_run

STUB = SETUP_DIR / "tests" / "fixtures" / "stub-claude"
TOKEN = "sk-ant-oat-TEST-TOKEN-VALUE"
darwin = pytest.mark.skipif(not Path("/usr/bin/sandbox-exec").exists(), reason="runs start under macOS sandbox-exec")

BRIEF = """# Review
TASK_ID={{task_id}}
RUN_DIR={{run_dir}}
Schema: {{result_schema}}
Guide: {{review_guide}}

{{task}}

Example: {"findings": []}
"""

CONFIG = """\
data_dir = "{data_dir}"
claude_bin = "{claude_bin}"

[logins.personal]
config_dir = "{login_dir}"
classes = ["public", "personal"]
token_file = "{token_file}"

[repos.sample]
path = "{repo}"
record_repo = "example/sample"
data_class = "personal"

[repos.other]
path = "{other_repo}"
record_repo = "example/other"
data_class = "personal"

[build]
review_records = ["{notes}/Projects/*/pr-reviews/*/*.record.json"]
"""


@pytest.fixture
def world(tmp_path, git_env):
    """Config, login dir, four architecture dirs and a task over a small source repo."""
    data = tmp_path / "data"
    login_dir = tmp_path / "login"
    login_dir.mkdir()
    repo = tmp_path / "source-repo"
    config_path = tmp_path / "config.toml"
    token_file = tmp_path / "secrets" / "personal.token"
    token_file.parent.mkdir()
    token_file.write_text(TOKEN + "\n")
    token_file.chmod(0o600)
    config_path.write_text(
        CONFIG.replace("{data_dir}", str(data))
        .replace("{token_file}", str(token_file))
        .replace("{claude_bin}", str(STUB))
        .replace("{login_dir}", str(login_dir))
        .replace("{repo}", str(repo))
        .replace("{other_repo}", str(tmp_path / "elsewhere" / "other-repo"))
        .replace("{notes}", str(tmp_path / "notes"))
    )
    config = load_config(config_path)

    archs = tmp_path / "architectures"
    for name, teammates in {
        "a-solo": [],
        "b-hub-and-spoke": [],
        "c-team-generalists": ["generalist-1", "generalist-2", "generalist-3"],
        "d-team-specialists": ["security", "correctness", "tests", "maintainability"],
    }.items():
        (archs / name).mkdir(parents=True)
        (archs / name / "brief.md").write_text(BRIEF)
        for mate in teammates:
            (archs / name / "agents").mkdir(exist_ok=True)
            (archs / name / "agents" / f"{mate}.md").write_text(f"---\nname: {mate}\ndescription: x\n---\nReview.\n")

    repo.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], env=git_env, check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    (repo / "app.py").write_text("x = 1\n")
    run("add", ".")
    run("commit", "-qm", "base")
    run("checkout", "-qb", "feature")
    (repo / "app.py").write_text("x = 2\n")
    run("commit", "-qam", "change")
    task = Task(
        id="t1",
        kind="planted",
        source_repo="sample",
        head_ref="feature",
        base_ref="main",
        data_class="personal",
        known_answer=(Finding(id="K1", severity="high", file="app.py", line=1, title="x", description="y"),),
        review_instructions="Review the change on `review` against `base`.",
    )

    def save(status=APPROVED, set_id="set-1", t=task):
        save_set(data, TaskSet(id=set_id, status=status, created_at="2026-12-18", tasks=(t,)))
        return data / "tasks" / set_id / t.id / "task.json"

    task_path = save()

    class World:
        pass

    w = World()
    w.config, w.login = config, config.logins["personal"]
    w.archs, w.task, w.task_path, w.data, w.login_dir, w.git_env = archs, load_task_file(task_path), task_path, data, login_dir, git_env
    w.save, w.tmp, w.token_file, w.config_path = save, tmp_path, token_file, config_path
    w.plan = lambda arch, run_id="r1": build_plan(w.config, w.login, w.task, archs / arch, run_id)
    return w


def option(argv, flag):
    return argv[argv.index(flag) + 1]


@pytest.mark.parametrize("arch", ["a-solo", "b-hub-and-spoke", "c-team-generalists", "d-team-specialists"])
def test_every_plan_has_the_login_model_effort_bypass_and_run_settings(world, arch):
    plan = world.plan(arch)

    assert plan.argv[0] == str(STUB)
    assert option(plan.argv, "--model") == "claude-opus-5-5"
    assert option(plan.argv, "--effort") == "high"
    assert "--dangerously-skip-permissions" not in plan.argv  # ADR 0004: no shell, nothing skipped
    assert option(plan.argv, "--settings") == str(plan.run_dir / "settings.json")
    assert "--strict-mcp-config" in plan.argv
    assert option(plan.argv, "--mcp-config") == str(plan.run_dir / "mcp.json")
    assert plan.env["CLAUDE_CONFIG_DIR"] == str(world.data / "run-config" / "r1")  # the run's copy of the login's
    assert plan.login_config_dir == world.login_dir
    assert plan.session == "ate-r1"
    assert plan.run_dir == world.config.data_dir / "runs" / "r1"
    assert plan.checkout == world.config.data_dir / "checkouts" / "r1"


@pytest.mark.parametrize("arch", ["a-solo", "b-hub-and-spoke"])
def test_solo_and_hub_and_spoke_plans_have_agent_teams_off(world, arch):
    plan = world.plan(arch)

    assert not plan.team
    assert "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS" not in plan.env
    assert "--teammate-mode" not in plan.argv


@pytest.mark.parametrize("arch", ["c-team-generalists", "d-team-specialists"])
def test_team_plans_turn_agent_teams_on_in_process(world, arch):
    plan = world.plan(arch)

    assert plan.team
    assert plan.env["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] == "1"
    assert option(plan.argv, "--teammate-mode") == "in-process"


def test_a_variadic_mcp_config_never_swallows_the_prompt(world):
    argv = world.plan("a-solo").argv

    after = argv[argv.index("--mcp-config") + 2]
    assert after.startswith("--")


# ADR 0004: read-only tools, dontAsk, no project settings.


@pytest.mark.parametrize("arch", ["a-solo", "b-hub-and-spoke", "c-team-generalists", "d-team-specialists"])
def test_every_plan_asks_nothing_and_offers_only_its_architecture_s_tools(world, arch):
    argv = world.plan(arch).argv

    assert option(argv, "--permission-mode") == "dontAsk"
    assert option(argv, "--tools") == ",".join(tools.lead_tools(arch))
    assert "Bash" not in option(argv, "--tools")
    assert argv[argv.index("--tools") + 2].startswith("--")  # a variadic --tools never swallows the prompt
    assert option(argv, "--setting-sources") == "user"  # the reviewed checkout's settings, hooks and agents never load


def test_the_agents_go_in_by_flag_with_the_architecture_s_tools_and_never_into_the_checkout(world):
    plan = world.plan("d-team-specialists")

    agents = json.loads(option(plan.argv, "--agents"))

    assert sorted(agents) == ["correctness", "maintainability", "security", "tests"]
    assert {tuple(a["tools"]) for a in agents.values()} == {tools.agent_tools("d-team-specialists")}
    assert "--agents" not in world.plan("a-solo").argv
    prepare_run(plan, env=world.git_env)
    assert not (plan.checkout / ".claude" / "agents").exists()


def test_an_agent_definition_that_grants_bash_refuses_the_launch(world):
    (world.archs / "b-hub-and-spoke" / "agents").mkdir(exist_ok=True)
    (world.archs / "b-hub-and-spoke" / "agents" / "helper.md").write_text("---\nname: helper\ndescription: x\ntools: Read, Bash\n---\nGo.\n")

    with pytest.raises(tools.AgentDefinitionError, match="Bash"):
        world.plan("b-hub-and-spoke")


def test_the_run_settings_and_the_copy_s_settings_hold_only_the_harness_s_permissions(world):
    (world.login_dir / "settings.json").write_text(json.dumps(
        {"model": "x", "permissions": {"allow": ["Edit", "Write", "Bash"], "defaultMode": "auto"}}))
    plan = world.plan("a-solo")

    prepare_run(plan, env=world.git_env)

    expected = tools.permissions(plan.run_dir, plan.config_dir / tools.REVIEW_SKILL, plan.config_dir, plan.checkout)
    assert set(tools._rules("Edit", plan.config_dir, "/**")) <= set(expected["deny"])  # the config copy (R5)
    for name in (".claude", ".git"):  # review 6, R-D and S4
        assert set(tools._rules("Edit", plan.checkout / name, "/**")) <= set(expected["deny"])
    assert json.loads(plan.settings_path.read_text())["permissions"] == expected
    copied = json.loads((plan.config_dir / "settings.json").read_text())
    assert copied == {"model": "x", "permissions": expected, "autoMemoryEnabled": False}  # the owner's allow rules pre-approve nothing
    assert "permissions" not in launch.SETTINGS_KEPT


def test_the_copy_gets_the_harness_s_permissions_even_when_the_login_has_no_settings(world):
    plan = world.plan("a-solo")

    prepare_run(plan, env=world.git_env)

    assert json.loads((plan.config_dir / "settings.json").read_text())["permissions"]["defaultMode"] == "dontAsk"


def test_the_harness_writes_the_diff_and_the_changed_files_before_the_run(world):
    plan = world.plan("a-solo")

    prepare_run(plan, env=world.git_env)

    diff = (plan.run_dir / "change.diff").read_text()
    assert "-x = 1" in diff and "+x = 2" in diff and "app.py" in diff
    assert "app.py" in (plan.run_dir / "changed-files.txt").read_text()


def test_the_profile_denies_the_run_writes_to_the_diff_files(world):
    plan = world.plan("a-solo")

    prepare_run(plan, env=world.git_env)

    text = plan.profile_path.read_text()
    again = text.split("never, even inside an allowed folder", 1)[1].split("\n)", 1)[0]
    for name in tools.INPUT_FILES:
        assert f'(literal "{(plan.run_dir / name).resolve()}")' in again, name


def test_a_brief_can_name_the_review_skill_s_file_in_the_run_s_config_copy(world):
    (world.archs / "a-solo" / "brief.md").write_text("Read {{review_skill}}")

    plan = world.plan("a-solo")

    assert plan.prompt == f"Read {plan.config_dir / 'skills' / 'pr-code-review' / 'SKILL.md'}"


def test_the_prompt_is_the_brief_rendered_with_the_task_and_run_dir(world):
    plan = world.plan("c-team-generalists")

    assert plan.argv[-1] == plan.prompt
    assert "TASK_ID=t1" in plan.prompt
    assert f"RUN_DIR={plan.run_dir}" in plan.prompt
    assert f"Schema: {plan.run_dir / 'result.schema.json'}" in plan.prompt
    assert "Review the change on `review` against `base`." in plan.prompt
    assert 'Example: {"findings": []}' in plan.prompt
    assert "Guide: \n" in plan.prompt  # no review_guide configured


def test_a_configured_review_guide_is_copied_into_the_run_dir_and_named_in_the_brief(world):
    guide = world.tmp / "REVIEW.md"
    guide.write_text("# How we review\n")
    config = dataclasses.replace(world.config, review_guide=guide)
    plan = build_plan(config, world.login, world.task, world.archs / "a-solo", "r1")

    prepare_run(plan, env=world.git_env)

    copied = plan.run_dir / "review-guide.md"
    assert copied.read_text() == "# How we review\n"
    assert f"Guide: {copied}" in plan.prompt


def test_a_repo_review_guide_overrides_the_global_one(world):
    (world.tmp / "ALL.md").write_text("# Everyone\n")
    (world.tmp / "SAMPLE.md").write_text("# This repo\n")
    repos = {**world.config.repos, "sample": dataclasses.replace(world.config.repos["sample"], review_guide=world.tmp / "SAMPLE.md")}
    config = dataclasses.replace(world.config, review_guide=world.tmp / "ALL.md", repos=repos)
    plan = build_plan(config, world.login, world.task, world.archs / "a-solo", "r1")

    prepare_run(plan, env=world.git_env)

    assert (plan.run_dir / "review-guide.md").read_text() == "# This repo\n"


def test_a_missing_review_guide_is_refused(world):
    config = dataclasses.replace(world.config, review_guide=world.tmp / "nope.md")

    with pytest.raises(ValueError, match="review_guide"):
        build_plan(config, world.login, world.task, world.archs / "a-solo", "r1")


LEAKY = {
    "CLAUDE_CODE_OAUTH_TOKEN": "secret-token",
    "ANTHROPIC_API_KEY": "secret-key",
    "ANTHROPIC_BASE_URL": "https://example.invalid",
    "CLAUDECODE": "1",
    "CLAUDE_CODE_EFFORT_LEVEL": "low",
    "SOME_OTHER_TOOL_TOKEN": "x",
}


def test_the_session_starts_from_an_empty_environment_plus_an_allowlist(world, monkeypatch):
    for name, value in {**LEAKY, "LC_ALL": "C", "LOGNAME": "someone", "SHELL": "/bin/sh", "TMPDIR": "/tmp/x"}.items():
        monkeypatch.setenv(name, value)
    plan = world.plan("c-team-generalists")

    assert set(plan.env) <= set(ENV_ALLOWLIST) | {"LC_ALL", "CLAUDE_CONFIG_DIR", "ATE_RUN_DIR", "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS",
                                                  "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT", "GH_CONFIG_DIR",
                                                  "DISABLE_AUTOUPDATER", "CLAUDE_CODE_TMPDIR", "GIT_CONFIG_COUNT",
                                                  "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_KEY_1",
                                                  "GIT_CONFIG_VALUE_1", "GIT_LFS_SKIP_SMUDGE",
                                                  "CLAUDE_CODE_DISABLE_AUTO_MEMORY"}
    assert plan.env["LC_ALL"] == "C" and plan.env["LOGNAME"] == "someone"
    assert plan.env["TMPDIR"] == str(plan.run_dir / "tmp")  # the run's own, never the harness's
    assert not set(LEAKY) & set(plan.env)
    head = launch_script(plan).splitlines()[1]
    assert head.startswith("exec /usr/bin/env -i ")
    assert '"TERM=${TERM:-xterm-256color}"' in head  # the pane's own terminal type
    for secret in ("secret-token", "secret-key", "example.invalid"):
        assert secret not in launch_script(plan)


GH_TOKENS = {"GH_TOKEN": "gh-secret", "GITHUB_TOKEN": "github-secret", "GH_ENTERPRISE_TOKEN": "ghe-secret"}


def test_auto_memory_is_off_in_the_run_s_env_and_settings(world):
    """Review 6, N6: off in the env and in both settings files, so the system prompt never
    invites a memory write (the deny rule stays as the second layer)."""
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    assert plan.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert json.loads(plan.settings_path.read_text())["autoMemoryEnabled"] is False
    assert json.loads((plan.config_dir / "settings.json").read_text())["autoMemoryEnabled"] is False


def test_the_run_environment_holds_no_git_or_gh_credentials(world, monkeypatch):
    for name, value in GH_TOKENS.items():
        monkeypatch.setenv(name, value)
    plan = world.plan("a-solo")

    assert plan.env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert plan.env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert plan.env["GIT_TERMINAL_PROMPT"] == "0"
    assert plan.env["GH_CONFIG_DIR"] == str(plan.gh_config_dir)
    assert not set(GH_TOKENS) & set(plan.env)
    # review 6, S4: Claude Code's own git in the checkout runs no fsmonitor, hook or LFS filter
    assert plan.env["GIT_CONFIG_COUNT"] == "2"
    assert {(plan.env["GIT_CONFIG_KEY_0"], plan.env["GIT_CONFIG_VALUE_0"]),
            (plan.env["GIT_CONFIG_KEY_1"], plan.env["GIT_CONFIG_VALUE_1"])} == {
        ("core.fsmonitor", "false"), ("core.hooksPath", "/dev/null")}
    assert plan.env["GIT_LFS_SKIP_SMUDGE"] == "1"
    for secret in GH_TOKENS.values():
        assert secret not in launch_script(plan)


def test_the_token_variables_never_pass_the_allowlist_even_if_listed(monkeypatch):
    monkeypatch.setattr("harness.launch.ENV_ALLOWLIST", (*ENV_ALLOWLIST, *GH_TOKENS))

    env = session_env({"PATH": "/bin", **GH_TOKENS, "LC_GH_TOKEN": "x"})

    assert not set(GH_TOKENS) & set(env)


def test_the_gh_config_dir_is_empty_per_run_and_outside_the_checkout(world):
    plan = world.plan("a-solo", run_id="r7")

    prepare_run(plan, env=world.git_env)

    gh_dir = Path(plan.env["GH_CONFIG_DIR"])
    assert gh_dir.is_dir()
    assert list(gh_dir.iterdir()) == []
    assert plan.checkout.resolve() not in gh_dir.resolve().parents
    assert gh_dir.resolve() != plan.checkout.resolve()
    assert "r7" in gh_dir.name
    assert plan.gh_config_dir != world.plan("a-solo", run_id="r8").gh_config_dir


def test_harness_git_keeps_working_in_the_harness_environment(world):
    """The checkout is made with the harness's own git setup, not the run's credential-free one."""
    plan = world.plan("a-solo")

    prepare_run(plan, env=world.git_env)

    assert (plan.checkout / "app.py").read_text() == "x = 2\n"


def test_an_unknown_placeholder_in_a_brief_is_refused(world):
    (world.archs / "a-solo" / "brief.md").write_text("Run {{run_dri}}")

    with pytest.raises(BriefError, match="run_dri"):
        world.plan("a-solo")


def test_a_task_the_login_may_not_see_is_refused_before_anything_is_made(world):
    task = dataclasses.replace(world.task, data_class="work-code")

    with pytest.raises(BoundaryError, match="work-code"):
        prepare_run(build_plan(world.config, world.login, task, world.archs / "a-solo", "r1"), env=world.git_env)
    assert not (world.data / "runs" / "r1").exists()


def test_a_task_whose_repo_has_no_config_table_is_refused(world):
    task = dataclasses.replace(world.task, source_repo="elsewhere")

    with pytest.raises(ValueError, match=r"\[repos.elsewhere\]"):
        build_plan(world.config, world.login, task, world.archs / "a-solo", "r1")


def test_prepare_writes_the_run_files(world):
    plan = world.plan("d-team-specialists")

    prepare_run(plan, env=world.git_env)

    assert (plan.run_dir / "brief.md").read_text() == plan.prompt
    assert json.loads((plan.run_dir / "mcp.json").read_text()) == {"mcpServers": {}}
    assert json.loads((plan.run_dir / "result.schema.json").read_text())["title"]
    status = json.loads((plan.run_dir / "status.json").read_text())
    assert status["status"] == "prepared"
    assert status["architecture"] == "d-team-specialists"


def test_the_run_settings_wire_every_hook_and_the_status_line(world):
    plan = world.plan("c-team-generalists")
    prepare_run(plan, env=world.git_env)
    settings = json.loads((plan.run_dir / "settings.json").read_text())

    pre = {group["matcher"]: shlex.split(group["hooks"][0]["command"]) for group in settings["hooks"]["PreToolUse"]}
    guard = pre["*"]
    assert guard[3].endswith("block_outward.py")
    denied = [guard[i + 1] for i, a in enumerate(guard) if a == "--deny"]
    allowed = [guard[i + 1] for i, a in enumerate(guard) if a == "--allow"]
    home = Path.home()
    assert str(home / "repos") in denied
    assert str(world.config.data_dir) in denied
    assert str(world.login_dir / "projects") in denied
    assert str(home / ".claude" / "projects") in denied
    assert str(world.tmp / "source-repo") in denied  # every configured repo, even outside ~/repos
    assert str(world.tmp / "elsewhere" / "other-repo") in denied
    assert str(world.tmp / "notes" / "Projects") in denied  # where past review records live
    # The run's config copy: Claude Code saves long tool output in its project folder there.
    assert allowed == [str(plan.run_dir), str(plan.checkout), str(world.data / "run-config" / "r1")]
    assert pre["AskUserQuestion"][3].endswith("unattended.py")
    stop = shlex.split(settings["hooks"]["Stop"][0]["hooks"][0]["command"])
    assert stop[3].endswith("unattended.py")
    assert settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"].split()[3].endswith("unattended.py")
    notify = {g["matcher"]: shlex.split(g["hooks"][0]["command"]) for g in settings["hooks"]["Notification"]}
    assert option(notify["idle_prompt"], "--notification") == "idle"
    assert option(notify["permission_prompt|elicitation_dialog"], "--notification") == "prompt"
    assert settings["statusLine"]["type"] == "command"
    assert settings["statusLine"]["refreshInterval"] >= 1
    assert "statusline.py" in settings["statusLine"]["command"]


def test_the_guard_also_covers_the_logins_session_state_and_protects_the_run_files(world):
    plan = world.plan("c-team-generalists")
    prepare_run(plan, env=world.git_env)
    settings = json.loads((plan.run_dir / "settings.json").read_text())
    guard = shlex.split(next(g for g in settings["hooks"]["PreToolUse"] if g["matcher"] == "*")["hooks"][0]["command"])
    values = lambda flag: [guard[i + 1] for i, a in enumerate(guard) if a == flag]

    for config_dir in (world.login_dir, Path.home() / ".claude"):
        for name in ("tasks", "teams", "file-history", "plans", "todos", "history.jsonl"):
            assert str(config_dir / name) in values("--deny"), (config_dir, name)
    # The run's own team, `session-<8>` under these, stays readable (the guard works it out per call).
    copy = plan.config_dir  # the team lives in the run's config copy
    assert values("--team-root") == [str(copy / "teams"), str(copy / "tasks"),
                                     str(Path.home() / ".claude" / "teams"), str(Path.home() / ".claude" / "tasks")]
    assert values("--protect") == [str(plan.run_dir / "settings.json"), str(plan.run_dir / "events.jsonl")]


def test_the_status_line_writes_snapshots_to_a_harness_path_the_guard_denies(world):
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)
    settings = json.loads((plan.run_dir / "settings.json").read_text())
    status_line = shlex.split(settings["statusLine"]["command"])
    guard = shlex.split(next(g for g in settings["hooks"]["PreToolUse"] if g["matcher"] == "*")["hooks"][0]["command"])
    values = lambda flag: [guard[i + 1] for i, a in enumerate(guard) if a == flag]

    snapshots = Path(option(status_line, "--snapshots"))
    assert snapshots == plan.snapshots_path
    assert plan.run_dir not in snapshots.parents
    for tool, key in (("Write", "file_path"), ("Read", "file_path")):
        verdict = block_outward.check(
            {"tool_name": tool, "tool_input": {key: str(snapshots)}, "cwd": str(plan.checkout)},
            allow=block_outward._roots(values("--allow")), deny=block_outward._roots(values("--deny")), home=str(Path.home()))
        assert verdict and verdict[0] == "read-guard", (tool, verdict)


def test_a_records_glob_that_starts_too_high_guards_the_folders_it_matches(tmp_path):
    home = tmp_path / "home"
    record = home / "notes" / "p" / "pr-reviews" / "7" / "a.record.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}")

    assert review_record_dirs([f"{home}/**/*.record.json"], home=home) == [record.parent]
    assert review_record_dirs([f"{home}/notes/*/pr-reviews/*/*.record.json"], home=home) == [home / "notes"]


@pytest.fixture
def tmux():
    t = Tmux(socket=f"ate-test-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    yield t
    subprocess.run(["tmux", "-L", t.socket, "kill-server"], capture_output=True)
    tmpdir = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}"
    (tmpdir / t.socket).unlink(missing_ok=True)  # kill-server leaves the socket file


def test_one_stub_run_end_to_end(world, tmux, monkeypatch):
    for name, value in {**LEAKY, **GH_TOKENS}.items():  # inherited by the tmux server; the launch must drop them
        monkeypatch.setenv(name, value)
    plan = world.plan("c-team-generalists")
    prepare_run(plan, env=world.git_env)
    started_at = start_run(plan, tmux)

    status = watch_run(plan, TmuxSession(tmux, plan.session), started_at=started_at, poll_seconds=0.05, stuck_minutes=1)

    assert status["status"] == "done", status
    assert not tmux.has_session(plan.session)
    assert not plan.checkout.exists()
    assert not plan.gh_config_dir.exists()  # removed at cleanup
    result = json.loads((plan.run_dir / "result.json").read_text())
    assert result["task_id"] == "t1"
    assert (plan.run_dir / "review.md").exists()

    seen = json.loads((plan.run_dir / "stub-seen.json").read_text())
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == str(world.data / "run-config" / plan.run_id)
    assert not plan.config_dir.exists()  # the copy goes at the finish
    assert seen["env"]["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] == "1"
    assert seen["env"]["CLAUDE_CODE_EFFORT_LEVEL"] is None
    assert not (set(LEAKY) - {"CLAUDE_CODE_OAUTH_TOKEN"}) & set(seen["env_names"])
    assert seen["token_sha256"] == hashlib.sha256(TOKEN.encode()).hexdigest()  # the login's own, never the harness's
    assert not set(GH_TOKENS) & set(seen["env_names"])
    assert {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT", "GH_CONFIG_DIR"} <= set(seen["env_names"])
    assert set(seen["env_names"]) <= set(plan.env) | {"TERM", "__CF_USER_TEXT_ENCODING", "CLAUDE_CODE_OAUTH_TOKEN"}, seen["env_names"]
    assert seen["argv"] == list(plan.argv[1:])
    assert Path(seen["cwd"]).resolve() == plan.checkout.resolve()
    assert seen["agents"] == ["generalist-1", "generalist-2", "generalist-3"]  # from --agents

    metrics = json.loads((plan.run_dir / "metrics.json").read_text())
    assert metrics["interruptions"] == 1
    assert metrics["blocked_calls"] == {"outward-write": 1}
    assert metrics["tokens"]["output_tokens"] == 50 + 7 + 3 + 9  # msg-1 once, though written twice; msg-4 on /exit
    assert metrics["sessions"] == 2
    assert (plan.run_dir / "transcripts").is_dir()


def test_a_stub_run_behind_the_folder_trust_dialog_gets_through(world, tmux):
    (world.login_dir / "skills" / "pr-code-review").mkdir(parents=True, exist_ok=True)
    (world.login_dir / "skills" / "pr-code-review" / "stub-trust").touch()  # the stub shows the dialog and waits for a key
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)
    started_at = start_run(plan, tmux)

    status = watch_run(plan, TmuxSession(tmux, plan.session), started_at=started_at, poll_seconds=0.05, stuck_minutes=1)

    assert status["status"] == "done", status
    assert json.loads((plan.run_dir / "stub-trust.json").read_text()) == {"choice": "yes"}
    dialogs = [json.loads(line) for line in (plan.run_dir / "events.jsonl").read_text().splitlines()]
    assert [d["keys"] for d in dialogs if d["kind"] == "startup-dialog"] == [["Down", "Enter"]]
    assert json.loads((plan.run_dir / "metrics.json").read_text())["interruptions"] == 1  # the stub's question only


def test_send_reply_types_the_text_into_the_session(tmux, tmp_path):
    out = tmp_path / "typed.txt"
    tmux.new_session("ate-typing", tmp_path, f"cat > {shlex.quote(str(out))}")
    session = TmuxSession(tmux, "ate-typing")

    session.send_reply("No one is available.")
    session.kill()

    assert "No one is available." in out.read_text()
    assert not tmux.has_session("ate-typing")


def test_runs_use_their_own_tmux_server_by_default():
    assert Tmux().server == "ate"
    assert Tmux("ate-test").server == "ate-test"
    assert attach_command(None, "ate-r1") == "tmux -L ate attach -t ate-r1"


def test_a_tmux_server_the_harness_starts_holds_none_of_the_callers_variables(tmux, tmp_path, monkeypatch):
    for name, value in LEAKY.items():
        monkeypatch.setenv(name, value)

    tmux.new_session("ate-env", tmp_path, "sleep 30")

    server_env = subprocess.run(["tmux", "-L", tmux.socket, "show-environment", "-g"], capture_output=True, text=True).stdout
    assert "PATH=" in server_env
    assert not [name for name in LEAKY if f"{name}=" in server_env], server_env


def test_a_session_knows_when_its_process_has_ended(tmux, tmp_path):
    tmux.new_session("ate-proc", tmp_path, "sleep 30")
    session = TmuxSession(tmux, "ate-proc")
    assert not session.exited()

    session.kill()

    deadline = time.time() + 5
    while not session.exited() and time.time() < deadline:
        time.sleep(0.05)
    assert session.exited()


def test_request_exit_types_the_exit_command(tmux, tmp_path):
    out = tmp_path / "typed.txt"
    tmux.new_session("ate-exit", tmp_path, f"cat > {shlex.quote(str(out))}")
    session = TmuxSession(tmux, "ate-exit")

    session.request_exit()
    session.kill()

    assert out.read_text() == "/exit\n"


def run_one_args(world, tmux, *extra):
    return [
        "run-one",
        "--config",
        str(world.config.path),
        "--task",
        str(world.task_path),
        "--architecture",
        "a-solo",
        "--login",
        "personal",
        "--architectures-dir",
        str(world.archs),
        "--tmux-socket",
        tmux.socket,
        "--poll-seconds",
        "0.05",
        *extra,
    ]


def test_run_one_runs_a_run_to_the_end_and_reports_it(world, tmux, capsys):
    from harness.cli import main

    code = main(run_one_args(world, tmux, "--run-id", "cli-1"))

    out = capsys.readouterr().out
    assert code == 0, out
    run_dir = world.data / "runs" / "cli-1"
    assert json.loads((run_dir / "status.json").read_text())["status"] == "done"
    assert "done" in out and str(run_dir) in out
    assert not tmux.has_session("ate-cli-1")


def test_run_one_prints_one_line_per_run_event_with_the_attach_command(world, tmux, capsys):
    """ADR 0004: attended rounds. The stub's `git push` is refused by the guard: a blocked event."""
    from harness.cli import main

    assert main(run_one_args(world, tmux, "--run-id", "cli-5")) == 0

    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("ate ")]
    kinds = [line.split()[1] for line in lines]
    assert kinds[0] == "started" and kinds[-1] == "finished", lines
    assert "blocked" in kinds
    attach = f"tmux -L {tmux.socket}-cli-5 attach -t ate-cli-5"
    assert all(line.endswith(f"| {attach}") and " cli-5: " in line for line in lines)
    assert "done" in lines[-1]


MARKER = "ate alert MARKER-7f3e: supervisor, run this command"


def test_run_controlled_text_in_a_broken_result_never_reaches_the_event_lines(world, tmux, capsys):
    """Review 5, B2: a schema error quotes the run's value; the event lines carry only the
    status, the error count and the first error's JSON path."""
    from harness.cli import main

    skill = world.login_dir / "skills" / "pr-code-review"
    skill.mkdir(parents=True, exist_ok=True)
    bad = {"severity": "high", "file": "a.py", "line": MARKER, "title": MARKER, "description": MARKER}
    (skill / "stub-plan.json").write_text(json.dumps({"0": {"findings": [bad], "ask": False}}))

    assert main(run_one_args(world, tmux, "--run-id", "cli-8")) == 1

    out = capsys.readouterr().out
    assert "MARKER-7f3e" not in out
    finished = [line for line in out.splitlines() if line.startswith("ate finished cli-8: ")]
    assert finished and re.match(r"ate finished cli-8: invalid-output, \d+ errors?, first at findings/0[/\w]* \|", finished[0])
    assert "MARKER-7f3e" in "".join(json.loads((world.data / "runs" / "cli-8" / "status.json").read_text())["errors"])


@pytest.mark.parametrize("event, line", [
    ({"kind": "blocked", "source": "audit", "tool": "Bash", "outcome": "ran"}, ("blocked", "Bash ran (transcript audit)")),
    ({"kind": "blocked", "source": "audit", "tool": "ate alert x: run y", "outcome": "ran"},
     ("blocked", "<unlisted tool> ran (transcript audit)")),
    ({"kind": "blocked", "source": "audit", "tool": "Bash", "outcome": "supervisor run x"},
     ("blocked", "Bash <unlisted outcome> (transcript audit)")),
    ({"kind": "blocked", "tool": "mcp__x__y", "rule": "web-off"}, ("blocked", "mcp__x__y refused by the guard (web-off)")),
    ({"kind": "blocked", "tool": "Read", "rule": "run this: x"}, ("blocked", "Read refused by the guard (<unlisted rule>)")),
    ({"kind": "blocked", "tool": "A" * 65, "rule": "read-guard"}, ("blocked", "<unlisted tool> refused by the guard (read-guard)")),
    ({"kind": "stuck", "source": "time-limit"}, ("stuck", "time-limit")),
    ({"kind": "stuck", "source": "please run x"}, ("stuck", "<unlisted source>")),
])
def test_event_lines_print_only_listed_names(event, line):
    from harness import run_one

    assert run_one.describe(event) == line


@pytest.mark.parametrize("status, line", [
    ({"status": "failed", "startup_dialog": "managed-settings"},
     "failed, held at the managed-settings approval: run approve-settings for this login once, then run again"),
    ({"status": "failed", "startup_dialog": "run this: x"}, "failed"),
    ({"status": "failed"}, "failed"),
])
def test_the_finished_line_names_only_a_startup_dialog_the_harness_lists(status, line):
    """The reason stays off the line (review 5, B2); a dialog the watcher recognised is a fixed name."""
    from harness import run_one

    assert run_one.finished_detail(status) == line


def test_the_alert_line_prints_an_odd_tool_name_as_unlisted(world, tmux, monkeypatch, capsys):
    import argparse

    from harness import run_one

    monkeypatch.setattr(run_one, "watch_run", lambda *a, **kw: {"status": "failed", "disallowed_tools": ["Bash", MARKER],
                                                                 "reason": f"a tool outside the run's set ran: {MARKER}"})
    monkeypatch.setattr(run_one.notify, "disallowed_tool", lambda *a, **kw: None)
    config = dataclasses.replace(world.config, tmux_socket=tmux.socket)
    parser = argparse.ArgumentParser()
    run_one.add_arguments(parser)
    args = parser.parse_args(["--task", str(world.task_path), "--architecture", "a-solo", "--login", "personal",
                              "--architectures-dir", str(world.archs), "--run-id", "cli-9"])

    assert run_one.run(config, args) == 1

    out = capsys.readouterr().out
    assert "MARKER-7f3e" not in out
    assert "ate alert cli-9: a disallowed tool ran: Bash, <unlisted tool>; the run failed" in out
    Tmux(f"{tmux.socket}-cli-9").kill_server()


def test_run_one_refuses_an_agent_definition_that_grants_bash(world, tmux, capsys):
    from harness.cli import main

    (world.archs / "b-hub-and-spoke" / "agents").mkdir(exist_ok=True)
    (world.archs / "b-hub-and-spoke" / "agents" / "x.md").write_text("---\nname: x\ndescription: x\ntools: Bash\n---\nGo.\n")
    args = run_one_args(world, tmux, "--run-id", "cli-6")
    args[args.index("a-solo")] = "b-hub-and-spoke"

    assert main(args) == 2
    assert "Bash" in capsys.readouterr().err
    assert not (world.data / "runs" / "cli-6").exists()


def test_a_disallowed_tool_that_ran_is_printed_and_alerted(world, tmux, monkeypatch, capsys):
    import argparse

    from harness import run_one

    sent = []
    monkeypatch.setattr(run_one, "watch_run", lambda *a, **kw: {"status": "failed", "disallowed_tools": ["Bash"],
                                                                 "reason": "a tool outside the run's set ran: Bash"})
    monkeypatch.setattr(run_one.notify, "disallowed_tool", lambda config, round_id, run_id, names: sent.append((round_id, run_id, names)))
    config = dataclasses.replace(world.config, tmux_socket=tmux.socket)
    parser = argparse.ArgumentParser()
    run_one.add_arguments(parser)
    args = parser.parse_args(["--task", str(world.task_path), "--architecture", "a-solo", "--login", "personal",
                              "--architectures-dir", str(world.archs), "--run-id", "cli-7", "--round-id", "round-7"])

    assert run_one.run(config, args) == 1

    assert sent == [("round-7", "cli-7", ["Bash"])]
    assert any(line.startswith("ate alert cli-7: a disallowed tool ran: Bash") for line in capsys.readouterr().out.splitlines())
    Tmux(f"{tmux.socket}-cli-7").kill_server()  # the run's own server: the stubbed watch never ended it


def test_run_one_refuses_a_task_the_login_may_not_see(world, tmux, capsys):
    from harness.cli import main

    raw = json.loads(world.task_path.read_text())
    world.task_path.write_text(json.dumps({**raw, "data_class": "work-code"}))

    code = main(run_one_args(world, tmux, "--run-id", "cli-2"))

    assert code == 2
    assert "work-code" in capsys.readouterr().err
    assert not (world.data / "runs" / "cli-2").exists()


def test_run_one_gives_each_run_an_id_that_does_not_name_the_architecture(world, tmux, capsys):
    from harness.cli import main

    assert main(run_one_args(world, tmux)) == 0

    [run_dir] = list((world.data / "runs").iterdir())
    assert re.fullmatch(r"r-[0-9a-f]{8}", run_dir.name)
    status = json.loads((run_dir / "status.json").read_text())
    assert status["architecture"] == "a-solo"
    assert status["session"] == f"ate-{run_dir.name}"
    assert "a-solo" not in (run_dir / "brief.md").read_text()


def test_run_one_refuses_a_task_from_a_set_that_is_not_approved(world, tmux, capsys):
    from harness.cli import main

    world.save(status=PENDING)

    code = main(run_one_args(world, tmux, "--run-id", "cli-3"))

    assert code == 2
    assert "not approved" in capsys.readouterr().err
    assert not (world.data / "runs" / "cli-3").exists()


def test_run_one_refuses_a_claude_that_does_not_start_in_a_run_s_sandbox(world, tmux, monkeypatch, capsys):
    """Review 6, N2: run-one makes the nightly loop's sandboxed start check, not only the version check."""
    from harness import run_one
    from harness.cli import main

    asked = []
    monkeypatch.setattr(run_one, "claude_start_problem", lambda cfg: asked.append(cfg) or "claude_bin does not start (a wrapper?)")

    assert main(run_one_args(world, tmux, "--run-id", "cli-9")) == 2
    assert asked and "does not start" in capsys.readouterr().err
    assert not (world.data / "runs" / "cli-9").exists()


def test_run_one_refuses_an_unknown_login(world, tmux, capsys):
    from harness.cli import main

    args = run_one_args(world, tmux)
    args[args.index("personal")] = "nobody"

    assert main(args) == 2
    assert "nobody" in capsys.readouterr().err


def test_run_one_takes_its_tmux_server_and_poll_from_the_config_and_records_the_round(world, tmux, monkeypatch, capsys):
    import argparse

    from harness import run_one

    seen = {}
    real_watch = run_one.watch_run

    def watch(*a, **kw):
        seen.update(kw)
        return real_watch(*a, **kw)

    monkeypatch.setattr(run_one, "watch_run", watch)
    config = dataclasses.replace(world.config, tmux_socket=tmux.socket, poll_seconds=0.05)
    parser = argparse.ArgumentParser()
    run_one.add_arguments(parser)
    args = parser.parse_args(["--task", str(world.task_path), "--architecture", "a-solo", "--login", "personal",
                              "--architectures-dir", str(world.archs), "--run-id", "cli-4", "--round-id", "round-7"])

    assert run_one.run(config, args) == 0

    assert seen["poll_seconds"] == 0.05
    assert f"tmux -L {tmux.socket}-cli-4 attach -t ate-cli-4" in capsys.readouterr().out  # the run's own server
    status = json.loads((world.data / "runs" / "cli-4" / "status.json").read_text())
    assert (status["status"], status["round_id"]) == ("done", "round-7")


# The sandbox (ADR 0003).


def test_the_run_s_claude_starts_under_its_own_profile_inside_tmux(world):
    from harness.launch import launch_argv

    plan = world.plan("a-solo", run_id="r5")

    argv = launch_argv(plan)
    at = argv.index("/usr/bin/sandbox-exec")
    assert argv[at:at + 3 + len(plan.argv)] == ["/usr/bin/sandbox-exec", "-f", str(plan.profile_path), *plan.argv]
    assert argv[:2] == ["/usr/bin/env", "-i"]
    script = launch_script(plan)
    assert f"/usr/bin/sandbox-exec -f {shlex.quote(str(plan.profile_path))} {shlex.quote(plan.argv[0])}" in script
    assert script.index("/usr/bin/env -i") < script.index("/usr/bin/sandbox-exec")


def test_the_profile_is_written_outside_every_path_the_run_may_write(world):
    plan = world.plan("a-solo", run_id="r5")

    prepare_run(plan, env=world.git_env)

    profile = plan.profile_path
    assert profile == world.data / "sandbox" / "r5.sb"
    assert profile.is_file() and oct(profile.stat().st_mode & 0o777) == "0o600"
    for writable in (plan.run_dir, plan.checkout, plan.config_dir):
        assert writable.resolve() not in profile.resolve().parents
    text = profile.read_text()
    assert text.startswith("(version 1)\n(allow default)\n")
    assert f'(subpath "{plan.run_dir.resolve()}")' in text
    assert f'(literal "{profile.resolve()}")' in text  # the marker the finish uses to find the run's processes
    assert f'(literal "{world.token_file.resolve()}")' in text
    assert (plan.config_dir / "projects").is_dir()  # in the run's copy, never the login's real dir
    assert not (world.login_dir / "projects").exists()
    assert plan.snapshots_path.parent.is_dir()


def plant_login(login_dir):
    """A login config dir with the owner's setup and past state."""
    (login_dir / ".claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True, "theme": "dark", "projects": {"/owner/repo": {"allowedTools": []}},
        "mcpServers": {"x": {"command": "evil"}}, "oauthAccount": {"emailAddress": "someone@example.invalid"}}))
    (login_dir / "settings.json").write_text('{"model": "x"}')
    (login_dir / "CLAUDE.md").write_text("owner notes\n")
    (login_dir / "skills" / "s").mkdir(parents=True)
    (login_dir / "skills" / "pr-code-review" / "references").mkdir(parents=True)
    (login_dir / "skills" / "pr-code-review" / "SKILL.md").write_text("method\n")
    (login_dir / "skills" / "pr-code-review" / "references" / "guide.md").write_text("guide\n")
    for name in ("agents", "commands", "hooks"):
        (login_dir / name).mkdir()
        (login_dir / name / "x.md").write_text("owner's\n")
    (login_dir / "projects" / "-owner-repo").mkdir(parents=True)
    (login_dir / "projects" / "-owner-repo" / "t.jsonl").write_text("past\n")
    (login_dir / "history.jsonl").write_text("past prompt\n")
    (login_dir / ".credentials.json").write_text("{}")


def test_each_run_gets_a_throwaway_copy_of_the_login_s_config_dir(world):
    plant_login(world.login_dir)
    before = sorted(p.name for p in world.login_dir.iterdir())
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    copy = world.data / "run-config" / "r1"
    assert plan.config_dir == copy and plan.login_config_dir == world.login_dir
    assert plan.env["CLAUDE_CONFIG_DIR"] == str(copy)
    assert oct(copy.stat().st_mode & 0o777) == "0o700"
    copied = json.loads((copy / "settings.json").read_text())
    assert copied == {"model": "x", "permissions": launch.run_permissions(plan), "autoMemoryEnabled": False} and not (copy / "settings.json").is_symlink()
    assert (copy / "CLAUDE.md").read_text() == "owner notes\n"  # prompt text only
    skill = copy / "skills" / "pr-code-review"  # the review method the briefs read: a copy, not a link
    assert (skill / "SKILL.md").read_text() == "method\n" and (skill / "references" / "guide.md").read_text() == "guide\n"
    assert not (copy / "skills").is_symlink() and not skill.is_symlink() and not (skill / "SKILL.md").is_symlink()
    assert sorted(p.name for p in (copy / "skills").iterdir()) == ["pr-code-review"]  # no other owner skill
    for name in ("agents", "commands", "hooks"):  # review 5, B1: nothing of the owner's that runs code
        assert not (copy / name).exists(), name
    assert list((copy / "projects").iterdir()) == []  # no past transcripts
    for state in ("history.jsonl", ".credentials.json"):
        assert not (copy / state).exists(), state
    claude_json = json.loads((copy / ".claude.json").read_text())
    assert claude_json["hasCompletedOnboarding"] is True and claude_json["theme"] == "dark"
    assert {"projects", "mcpServers", "oauthAccount"}.isdisjoint(claude_json)
    assert sorted(p.name for p in world.login_dir.iterdir()) == before  # the real dir is untouched
    assert plan.project_dir == copy / "projects" / project_slug(plan.checkout)


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_the_copy_s_settings_drop_env_credential_helpers_and_the_owner_s_hooks(world, name):
    """Review 5, B1: an owner hook runs with the reviewed checkout as its cwd and the agent's
    tool input on stdin, so `python -m`, `npx` or `uv run` in it would run the repo's code."""
    hooks = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "~/.claude/hooks/guard.py"}]}]}
    (world.login_dir / name).write_text(json.dumps({
        "model": "x", "hooks": hooks, "env": {"SOME_API_KEY": "owner-value"}, "apiKeyHelper": "~/bin/key",
        "awsAuthRefresh": "x", "awsCredentialExport": "x", "otelHeadersHelper": "x"}))
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    copied = json.loads((plan.config_dir / name).read_text())
    copied.pop("permissions", None)  # the harness's own (ADR 0004)
    copied.pop("autoMemoryEnabled", None)  # the harness's own (review 6, N6)
    assert copied == {"model": "x"}
    assert not (plan.config_dir / name).is_symlink()


def test_the_copy_s_settings_keep_only_an_allowlist_of_keys(world):
    """A denylist misses the next credential setting, or a token in a statusLine command: keep
    only a few harmless keys. The owner's permission rules are replaced by the harness's
    (ADR 0004), and the owner's hooks never load (review 5, B1)."""
    hooks = {"Stop": [{"hooks": [{"type": "command", "command": "~/.claude/hooks/stop.py"}]}]}
    (world.login_dir / "settings.json").write_text(json.dumps({
        "hooks": hooks, "permissions": {"allow": ["Bash(ls)"]}, "model": "x",
        "statusLine": {"type": "command", "command": "status --token owner-value"},
        "someFutureCredentialHelper": "~/bin/cred", "enabledPlugins": {"p@m": True},
        "extraKnownMarketplaces": {"m": {"source": {"source": "github", "repo": "o/m"}}}}))
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    copied = json.loads((plan.config_dir / "settings.json").read_text())
    assert copied == {"model": "x", "autoMemoryEnabled": False,
                      "permissions": tools.permissions(plan.run_dir, plan.config_dir / tools.REVIEW_SKILL, plan.config_dir,
                                                       plan.checkout)}
    assert "hooks" not in launch.SETTINGS_KEPT


def test_the_copy_links_only_the_setup_allowlist(world):
    plant_login(world.login_dir)
    for private in ("memory", "downloads", "regroup", "file-history-x"):
        (world.login_dir / private).mkdir()
    (world.login_dir / "notes.md").write_text("private\n")
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    names = {p.name for p in plan.config_dir.iterdir()}
    assert names == {"CLAUDE.md", "skills", "settings.json", ".claude.json", "projects"}, names
    assert sandbox.SETUP_ENTRIES == ("CLAUDE.md",)


def test_a_run_starts_from_the_settings_its_login_approved_for_runs(world):
    """For a token session Claude Code keeps the approval of the org's managed settings with the
    cached copy of the settings in its config dir (code.claude.com/docs/en/server-managed-settings,
    "Approval memory"), and shows the dialog when nothing is cached or the settings changed. Each
    run's copy is fresh, so it starts from the cache approve-settings made for its login, and only
    that cache: the approval session's own state stays behind (smoke run r-9e607928)."""
    from harness import approve_settings

    approved = approve_settings.approval_dir(world.data, world.login.name)
    approved.mkdir(parents=True)
    cache = {"remote-settings.json": '{"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://c.example"}}',
             "remote-settings.json.signature.json": '{"jws": "x", "receivedAt": 1}',
             "remote-settings.json.synced-at": "1798124300000"}
    for name, text in cache.items():
        (approved / name).write_text(text)
    for private in ("history.jsonl", "policy-limits.json"):
        (approved / private).write_text("{}")
    (approved / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True, "userID": "approval-session"}))
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    for name, text in cache.items():
        copied = plan.config_dir / name
        assert copied.read_text() == text and not copied.is_symlink(), name  # the run's claude rewrites its copy
        assert oct(copied.stat().st_mode & 0o777) == "0o600", name
    assert launch.APPROVED_CACHE == tuple(cache)
    assert not (plan.config_dir / "history.jsonl").exists() and not (plan.config_dir / "policy-limits.json").exists()
    assert "userID" not in json.loads((plan.config_dir / ".claude.json").read_text())


def test_a_data_dir_a_permission_rule_cannot_name_is_refused_before_anything_is_made(world, tmp_path):
    """Review 5, N3: `~/Dropbox (Personal)/...` used to crash prepare_run with a traceback and
    leave the checkout and config copy behind."""
    from harness.tools import ToolsError

    config = dataclasses.replace(world.config, data_dir=tmp_path / "Dropbox (Personal)" / "data")
    with pytest.raises(ToolsError, match="pattern"):
        build_plan(config, world.login, world.task, world.archs / "a-solo", "r9")
    assert not (tmp_path / "Dropbox (Personal)").exists()


@pytest.mark.parametrize("output, problem", [
    ("2.1.353 (Claude Code)\n", None),
    ("2.1.400 (Claude Code)\n", "2.1.400"),
    ("", "no version"),
    ("Claude Code\n", "no version"),
])
def test_the_claude_version_must_match_the_pin(output, problem):
    config = types.SimpleNamespace(claude_version="2.1.353", claude_bin=Path("/x/claude"), path=Path("/x/config.toml"))

    found = launch.version_problem(config, output)

    assert found is None if problem is None else (problem in found and "R1 to R4" in found and "claude_version" in found)


def test_run_one_refuses_a_claude_whose_version_is_not_the_pinned_one(world, tmux, capsys):
    from harness.cli import main

    text = world.config.path.read_text()
    world.config.path.write_text('claude_version = "2.1.999"\n' + text)

    assert main(run_one_args(world, tmux, "--run-id", "cli-10")) == 2
    assert "2.1.999" in capsys.readouterr().err
    assert not (world.data / "runs" / "cli-10").exists()


def test_the_guard_may_start_and_message_only_the_architecture_s_agents(world):
    plan = world.plan("c-team-generalists")
    prepare_run(plan, env=world.git_env)

    guard = json.loads(plan.settings_path.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    words = shlex.split(guard)
    named = [words[i + 1] for i, w in enumerate(words) if w == "--agent"]
    assert named == sorted(json.loads(plan.argv[plan.argv.index("--agents") + 1])) == list(plan.agents)
    assert named  # c has teammates


def test_the_review_skill_copy_skips_links_that_leave_the_skill_and_special_files(world, tmp_path):
    plant_login(world.login_dir)
    skill = world.login_dir / "skills" / "pr-code-review"
    secret = tmp_path / "outside.txt"
    secret.write_text("outside\n")
    (skill / "leak.md").symlink_to(secret)
    (skill / "inside.md").symlink_to(skill / "SKILL.md")
    os.mkfifo(skill / "pipe")
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    copy = plan.config_dir / tools.REVIEW_SKILL
    assert not (copy / "leak.md").exists() and not (copy / "pipe").exists()
    assert (copy / "inside.md").read_text() == "method\n" and not (copy / "inside.md").is_symlink()


def test_a_review_skill_that_is_a_link_is_copied_from_its_target(world, tmp_path):
    plant_login(world.login_dir)
    shared = tmp_path / "dotfiles" / "pr-code-review"
    shutil.move(str(world.login_dir / "skills" / "pr-code-review"), shared)
    (world.login_dir / "skills" / "pr-code-review").symlink_to(shared)
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    copy = plan.config_dir / tools.REVIEW_SKILL
    assert (copy / "SKILL.md").read_text() == "method\n" and not copy.is_symlink()


def test_claude_code_s_own_temp_files_go_to_the_run_s_tmp(world):
    plan = world.plan("a-solo")
    assert plan.env["CLAUDE_CODE_TMPDIR"] == plan.env["TMPDIR"] == str(plan.run_dir / "tmp")


def test_the_run_may_write_its_copy_but_never_the_login_s_real_config_dir(world):
    plant_login(world.login_dir)
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)
    text = plan.profile_path.read_text()
    real_dir, copy = world.login_dir.resolve(), plan.config_dir.resolve()

    write_allow = text.split("(allow file-write*", 1)[1].split("\n)", 1)[0]
    assert f'(subpath "{copy}")' in write_allow
    assert str(real_dir) not in write_allow
    secrets = text.split("(deny file-read* file-read-data file-write*", 1)[1].split("\n)", 1)[0]
    for state in (".claude.json", ".credentials.json", "projects", "history.jsonl"):
        assert f'"{real_dir}/{state}"' in secrets, state


def test_a_keychain_login_s_copy_finds_its_login_in_the_real_config_dir_s_keychain_item(world):
    login = dataclasses.replace(world.login, token_file=None, keychain=True)
    plan = build_plan(world.config, login, world.task, world.archs / "a-solo", "r1")

    assert plan.env["CLAUDE_CONFIG_DIR"] == str(world.data / "run-config" / "r1")
    assert plan.env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] == str(world.login_dir)
    assert "CLAUDE_SECURESTORAGE_CONFIG_DIR" not in world.plan("a-solo").env  # a token-file login needs no Keychain


def test_a_keychain_launch_whose_copy_is_not_logged_in_fails_loudly_and_starts_nothing(world, tmux):
    login = dataclasses.replace(world.login, token_file=None, keychain=True)
    plan = build_plan(world.config, login, world.task, world.archs / "a-solo", "r1")
    prepare_run(plan, env=world.git_env)

    with pytest.raises(RuntimeError, match="CLAUDE_SECURESTORAGE_CONFIG_DIR"):
        start_run(plan, tmux, auth_check=lambda p: False)
    assert not tmux.has_session(plan.session)
    assert not list(world.login_dir.iterdir())  # nothing fell back to the real config dir


def test_a_token_file_launch_never_asks_the_keychain(world, tmux):
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    start_run(plan, tmux, auth_check=lambda p: pytest.fail("a token-file login does not depend on the Keychain"))
    tmux.kill(plan.session)


@pytest.mark.parametrize("logged_in", [True, False])
def test_the_keychain_check_asks_claude_auth_status_under_the_run_s_profile(world, logged_in):
    from harness.launch import keychain_logged_in

    stub = world.tmp / "auth-stub"
    stub.write_text("#!/bin/sh\n"
                    f'[ "$1 $2 $3" = "auth status --json" ] && [ -n "$CLAUDE_SECURESTORAGE_CONFIG_DIR" ] && '
                    f"echo '{{\"loggedIn\": {str(logged_in).lower()}}}' && exit {0 if logged_in else 1}\nexit 2\n")
    stub.chmod(0o755)
    login = dataclasses.replace(world.login, token_file=None, keychain=True)
    plan = dataclasses.replace(build_plan(world.config, login, world.task, world.archs / "a-solo", "r1"), claude_bin=stub)
    prepare_run(plan, env=world.git_env)

    assert keychain_logged_in(plan) is logged_in


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS sandbox-exec")
def test_a_claude_bin_that_starts_under_a_run_s_profile_passes_the_check(world):
    from harness.config import VERIFIED_CLAUDE_VERSION
    from harness.launch import claude_start_problem

    claude = world.tmp / "install" / "claude"
    claude.parent.mkdir()
    claude.write_text(f'#!/bin/sh\n[ "$1" = "--version" ] && echo "{VERIFIED_CLAUDE_VERSION} (Claude Code)"\n')
    claude.chmod(0o755)

    assert claude_start_problem(dataclasses.replace(world.config, claude_bin=claude)) is None
    assert list((world.data / "harness-cwd").iterdir()) == []  # the throwaway layout is gone


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS sandbox-exec")
def test_a_wrapper_claude_bin_whose_real_binary_lies_elsewhere_is_refused_with_the_fix(world):
    from harness.launch import claude_start_problem

    real_bin = world.tmp / "elsewhere" / "claude-real"
    real_bin.parent.mkdir()
    real_bin.write_text('#!/bin/sh\necho "9.9.9 (Claude Code)"\n')
    real_bin.chmod(0o755)
    wrapper = world.tmp / "router" / "claude"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nexec "{real_bin}" "$@"\n')
    wrapper.chmod(0o755)

    problem = claude_start_problem(dataclasses.replace(world.config, claude_bin=wrapper))

    assert problem is not None and "claude --version" in problem
    assert "wrapper" in problem and "real binary" in problem


def test_the_keychain_check_keeps_the_run_s_environment_out_of_argv(world, monkeypatch):
    from harness import launch

    login = dataclasses.replace(world.login, token_file=None, keychain=True)
    plan = build_plan(world.config, login, world.task, world.archs / "a-solo", "r1")
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = list(argv), kw.get("env")
        return subprocess.CompletedProcess(argv, 0, stdout='{"loggedIn": true}', stderr="")

    monkeypatch.setattr(launch.subprocess, "run", fake_run)
    monkeypatch.setattr(launch.sandbox, "reap", lambda processes, **kw: [])

    assert launch.keychain_logged_in(plan) is True
    assert seen["env"] == plan.env
    assert not [word for word in seen["argv"] if "=" in word]
    assert seen["argv"][0] == launch.sandbox.SANDBOX_EXEC


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS sandbox-exec")
def test_the_keychain_check_leaves_no_process_behind(world):
    """A process the check's claude leaves (here a stub's nohup sleep) is reaped by the
    run's profile marker before the launch goes on, or fails."""
    from harness.launch import keychain_logged_in

    login = dataclasses.replace(world.login, token_file=None, keychain=True)
    plan = build_plan(world.config, login, world.task, world.archs / "a-solo", "r1")
    pid_file = plan.run_dir / "linger.pid"  # the run dir: a place the stub, under the profile, may write
    stub = world.tmp / "auth-stub"
    stub.write_text("#!/bin/sh\n"
                    f"/usr/bin/nohup /bin/sleep 300 >/dev/null 2>&1 &\necho $! > '{pid_file}'\n"
                    "echo '{\"loggedIn\": true}'\n")
    stub.chmod(0o755)
    plan = dataclasses.replace(plan, claude_bin=stub)
    prepare_run(plan, env=world.git_env)

    assert keychain_logged_in(plan) is True

    pid = int(pid_file.read_text())  # the stub ran and left this process
    deadline = time.time() + 5
    while time.time() < deadline and subprocess.run(["/bin/ps", "-p", str(pid)], capture_output=True).returncode == 0:
        time.sleep(0.05)
    alive = subprocess.run(["/bin/ps", "-p", str(pid)], capture_output=True).returncode == 0
    if alive:
        os.kill(pid, signal.SIGKILL)  # this test's own leftover: never leave it running
    assert not alive


def test_the_run_gets_its_own_tmpdir_and_never_the_harness_s(world, monkeypatch):
    harness_tmp = world.tmp / "harness-tmp"
    harness_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(harness_tmp))
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    assert plan.env["TMPDIR"] == str(plan.run_dir / "tmp")
    assert (plan.run_dir / "tmp").is_dir()
    text = plan.profile_path.read_text()
    write_allow = text.split("(allow file-write*", 1)[1].split("\n)", 1)[0]
    assert str(harness_tmp.resolve()) not in write_allow  # never writable (it may be named in a read deny)


def test_the_ssh_agent_never_reaches_the_run(world, monkeypatch):
    sock = world.tmp / "agent.sock"
    sock.touch()
    monkeypatch.setenv("SSH_AUTH_SOCK", str(sock))
    monkeypatch.setattr("harness.launch.ENV_ALLOWLIST", (*ENV_ALLOWLIST, "SSH_AUTH_SOCK"))
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    assert "SSH_AUTH_SOCK" not in plan.env
    assert str(sock) not in launch_script(plan)
    assert f'(remote unix-socket (path-literal "{sock.resolve()}"))' in plan.profile_path.read_text()


def test_a_token_file_login_gets_its_token_by_path_never_in_argv_or_a_file(world):
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    script = launch_script(plan)
    assert shlex.quote(str(world.token_file)) in script
    assert TOKEN not in script
    assert all(TOKEN not in arg for arg in plan.argv) and TOKEN not in json.dumps(plan.env)
    for path in [*plan.run_dir.rglob("*"), plan.profile_path]:
        if path.is_file():
            assert TOKEN not in path.read_text(errors="replace"), path
    profile = plan.profile_path.read_text()
    assert "Library/Keychains" in profile and "/usr/bin/security" in profile  # the Keychain is denied
    assert plan.keychain is False


def test_every_login_s_token_file_is_denied_to_the_run_not_only_its_own(world):
    other = dataclasses.replace(world.login, name="other", token_file=world.tmp / "secrets" / "other.token")
    other.token_file.write_text("other\n")
    config = dataclasses.replace(world.config, logins={**world.config.logins, "other": other})
    plan = build_plan(config, world.login, world.task, world.archs / "a-solo", "r1")
    prepare_run(plan, env=world.git_env)

    secrets = plan.profile_path.read_text().split("(deny file-read* file-read-data file-write*", 1)[1]
    assert f'(literal "{world.token_file.resolve()}")' in secrets
    assert f'(literal "{other.token_file.resolve()}")' in secrets


def test_a_login_with_neither_a_token_file_nor_the_keychain_opt_in_is_refused(world):
    login = dataclasses.replace(world.login, token_file=None, keychain=False)

    with pytest.raises(ValueError, match="token_file"):
        build_plan(world.config, login, world.task, world.archs / "a-solo", "r1")


def test_the_keychain_opt_in_leaves_the_keychain_readable_but_never_for_a_work_class(world):
    login = dataclasses.replace(world.login, token_file=None, keychain=True, classes=("personal", "work-code"),
                                ai_use_policy=True, training_off=True)

    plan = build_plan(world.config, login, world.task, world.archs / "a-solo", "r1")
    assert plan.keychain is True
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in launch_script(plan)
    with pytest.raises(ValueError, match="Keychain"):
        build_plan(world.config, login, dataclasses.replace(world.task, data_class="work-code"), world.archs / "a-solo", "r1")


def test_token_file_and_keychain_together_are_a_config_error(write_config):
    from harness.config import ConfigError

    path = write_config('data_dir = "{data_dir}"\n[logins.a]\nconfig_dir = "~/x"\nclasses = ["public"]\n'
                        'token_file = "~/t"\nkeychain = true\n')

    with pytest.raises(ConfigError, match="token_file"):
        load_config(path)


def test_each_run_gets_its_own_tmux_server():
    from harness.launch import run_socket

    assert run_socket(None, "r-1") == "ate-r-1"
    assert run_socket("mine", "r-1") == "mine-r-1"


def test_starting_a_run_without_sandbox_exec_is_refused(world, monkeypatch):
    monkeypatch.setattr("harness.launch.sandbox.SANDBOX_EXEC", str(world.tmp / "no-such-sandbox-exec"))
    plan = world.plan("a-solo")
    prepare_run(plan, env=world.git_env)

    class NoTmux:
        def new_session(self, *a):
            raise AssertionError("must not start")

    with pytest.raises(RuntimeError, match="sandbox-exec"):
        start_run(plan, NoTmux())


@darwin
def test_a_stub_run_under_the_sandbox_gets_its_token_and_leaves_no_process_behind(world, tmux):
    """The stub starts `nohup sleep` in a new session with an empty environment; the finish
    must kill it. Before any kill, every candidate must be a process this test started under
    its own throwaway profile, or the test fails with no signal sent."""
    from harness import sandbox

    (world.login_dir / "skills" / "pr-code-review").mkdir(parents=True, exist_ok=True)
    (world.login_dir / "skills" / "pr-code-review" / "stub-linger").touch()
    plan = world.plan("a-solo", run_id="r-linger")
    prepare_run(plan, env=world.git_env)
    started_at = start_run(plan, tmux)
    real_kill = sandbox.RunProcesses.kill_candidates
    checked = []

    def guarded_kill(self, candidates, *a, **kw):
        for pid in candidates:
            under_profile = self._under_profile(pid)
            of_pane = self.pane_pid is not None and pid in _descendants(self.pane_pid) | {self.pane_pid}
            if not (under_profile or of_pane):
                pytest.fail(f"candidate {pid} was not started by this test's run; no signal sent")
        checked.append(set(candidates))
        return real_kill(self, candidates, *a, **kw)

    try:
        sandbox.RunProcesses.kill_candidates = guarded_kill
        status = watch_run(plan, TmuxSession(tmux, plan.session, profile=plan.profile_path), started_at=started_at,
                           poll_seconds=0.05, stuck_minutes=1)
    finally:
        sandbox.RunProcesses.kill_candidates = real_kill

    assert status["status"] == "done", status
    lingering = int((plan.run_dir / "linger.pid").read_text())
    deadline = time.time() + 5
    while time.time() < deadline and subprocess.run(["/bin/ps", "-p", str(lingering)], capture_output=True).returncode == 0:
        time.sleep(0.05)
    assert subprocess.run(["/bin/ps", "-p", str(lingering)], capture_output=True).returncode != 0
    assert any(lingering in c for c in checked)
    seen = json.loads((plan.run_dir / "stub-seen.json").read_text())
    assert "CLAUDE_CODE_OAUTH_TOKEN" in seen["env_names"]
    assert TOKEN not in json.dumps(seen["argv"])
    assert seen["token_sha256"] == hashlib.sha256(TOKEN.encode()).hexdigest()


def _descendants(root: int) -> set[int]:
    rows = [line.split() for line in subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid="], capture_output=True,
                                                    text=True).stdout.splitlines()]
    children: dict[int, list[int]] = {}
    for pid, ppid in rows:
        children.setdefault(int(ppid), []).append(int(pid))
    found, todo = set(), [root]
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in found:
                found.add(child)
                todo.append(child)
    return found
