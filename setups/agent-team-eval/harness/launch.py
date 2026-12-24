"""Start one run: one architecture on one task, in its own checkout and detached tmux session (R1).

Three steps, so tests and the round loop can stop after any of them:

  build_plan   check the login may see the task (R5), render the architecture's brief, and
               work out the command, environment and paths. No side effects.
  prepare_run  make the run dir (brief.md, settings.json, mcp.json, result.schema.json,
               launch.sh, status.json), the run's empty gh config dir, the checkout and
               the run's config copy, and write change.diff and changed-files.txt into
               the run dir (as the owner, before the sandbox starts).
  start_run    start `sh <run dir>/launch.sh` in a detached tmux session `ate-<run-id>`.

Every tmux call (runs and the nightly loop) goes through `Tmux`: a named server, `ate` by
default (config `tmux_socket`), started with a clean environment, so the server itself
never holds the caller's variables (such as CLAUDECODE from a parent Claude Code session).

The command is the real claude binary (config `claude_bin`), never a PATH wrapper:

  claude --mcp-config <run>/mcp.json --strict-mcp-config --settings <run>/settings.json
         --setting-sources user --model <model> --effort <effort>
         [--teammate-mode in-process] --tools <architecture's set>
         --permission-mode dontAsk [--agents <architecture's agents as JSON>] "<brief>"

No shell and no code (ADR 0004): `--tools` offers only the architecture's set
(harness/tools.py), dontAsk refuses everything not allowed, settings.json allows Write to
review.md and result.json only and denies the shell, web and skill tools, and
`--setting-sources user` keeps the checkout's project settings, hooks and agents from
loading. The architecture's agent definitions go in by `--agents`; one that grants a tool
outside the set is refused before launch (tools.AgentDefinitionError).

started by `env -i`: the session gets an empty environment plus ENV_ALLOWLIST (taken from
the harness's environment; TERM from the tmux pane), CLAUDE_CONFIG_DIR set to the login's
dir, ATE_RUN_DIR, and CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1 only for the team
architectures. Nothing else gets through: no token or API key (CLAUDE_CODE_OAUTH_TOKEN,
ANTHROPIC_*, and never GH_TOKEN, GITHUB_TOKEN or GH_ENTERPRISE_TOKEN), no parent Claude Code
session's markers (CLAUDECODE), no effort or model override. A tmux session would otherwise
inherit the tmux server's environment.

The run holds no git or gh credentials: GIT_CONFIG_GLOBAL=/dev/null and
GIT_CONFIG_NOSYSTEM=1 hide git's config files (and any credential helper in them),
GIT_TERMINAL_PROMPT=0 stops git asking for a password, and GH_CONFIG_DIR points at an empty
per-run dir, <data_dir>/gh-config/<run-id>, so gh finds no login. The harness's own git
(making the checkout) runs in the harness's environment and keeps working.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from harness import boundary, sandbox, settings, tools
from harness.approve_settings import approval_dir
from harness.checkout import make_checkout, write_change
from harness.config import Config, Login
from harness.jsonio import read_json, write_json
from harness.metrics import project_slug, snapshots_path
from harness.tasks import Task
from harness.result import SCHEMA_PATH

TEAM_ARCHITECTURES = frozenset({"c-team-generalists", "d-team-specialists"})
"""Architectures that run as a Claude Code agent team (D4). Change with the round's architectures."""

ENV_ALLOWLIST = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TERM", "TMPDIR", "SHELL")
"""The harness variables a run's session gets, with every LC_* variable. TERM comes from the
tmux pane, not the harness. A headless call (the judge, the quota probe, the planter) gets the
same, through session_env (claude_cli.headless_env)."""

NEVER_PASSED = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK", "CLAUDE_CODE_OAUTH_TOKEN")
"""GitHub tokens, the SSH agent and a login token: never in a run's environment from the
harness, even if ENV_ALLOWLIST grows to name them. (A token-file login's token is read by
launch.sh from the file, by path; see `launch_script`.)"""

NEVER_PASSED_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_")
"""An API key, base URL, custom header or model, and the switches to another provider (Bedrock,
Vertex, Foundry): any of them would send a call around the login, and with it the login's
data-class check (R5). Taken out like NEVER_PASSED, even if ENV_ALLOWLIST grows to name one."""

WORK_CLASSES = ("work-code", "work-customer-data")
"""Data classes no run may see on a Keychain login (the Keychain hands out other logins' tokens)."""

RUN_CONFIG_DIRS = "run-config"
"""<data_dir>/run-config/<run-id>: the run's throwaway copy of the login's config dir, its
CLAUDE_CONFIG_DIR. Made by prepare_run, removed at the finish. No run writes the real one,
which the unsandboxed judge and quota probe read (ADR 0003)."""

CLAUDE_JSON_KEYS = ("hasCompletedOnboarding", "lastOnboardingVersion", "lastReleaseNotesSeen", "theme",
                    "bypassPermissionsModeAccepted", "installMethod", "migrationVersion")
"""What the copy's .claude.json keeps from the login's: only what spares the startup dialogs.
Never projects (the owner's paths and per-project settings), mcpServers or account details."""

APPROVED_CACHE = ("remote-settings.json", "remote-settings.json.signature.json", "remote-settings.json.synced-at")
"""What a run's config copy takes from its login's approval dir (harness/approve_settings.py): the
cached organization-managed settings. For a token session Claude Code keeps the approval of those
settings with this cache (code.claude.com/docs/en/server-managed-settings, "Approval memory") and
asks again ("Managed settings require approval", which the watcher never answers) when nothing is
cached or the settings changed. Copied, never linked: the run's claude rewrites its copy. Nothing
else of the approval session (its history, projects, ids) reaches a run. A run's claude fetches
and caches these same settings at every start, so the copy hands the run nothing new."""

SECURESTORAGE_ENV = "CLAUDE_SECURESTORAGE_CONFIG_DIR"
"""Keychain logins only: names the real config dir, whose Keychain item holds the login, while
CLAUDE_CONFIG_DIR is the copy. Undocumented; found in and verified on claude 2.1.353. If a
claude update drops it, `keychain_logged_in` refuses the launch (ADR 0003)."""

RUN_TMP = "tmp"
"""<run dir>/tmp: the run's $TMPDIR. Removed at the finish."""

CLAUDE_TMP_ENV = "CLAUDE_CODE_TMPDIR"
"""Where Claude Code puts its own temp files (otherwise /private/tmp/claude-<uid>/, whatever
$TMPDIR says). Undocumented; found in and verified on claude 2.1.353. If a claude update
drops it, those writes are denied by the sandbox and the run fails: closed, not open."""

GH_CONFIG_DIRS = "gh-config"
"""<data_dir>/gh-config/<run-id>: the empty gh config dir each run gets, so gh finds no login."""


AUTO_MEMORY_OFF_ENV = "CLAUDE_CODE_DISABLE_AUTO_MEMORY"
AUTO_MEMORY_SETTING = "autoMemoryEnabled"
"""Auto memory is off in a run's env and in both settings files (review 6, N6): with either,
claude 2.1.353 drops the memory section from the system prompt (tests/test_tool_limits.py),
so the model is never invited to write there. The deny rule on the memory folder
(tools.permissions) and the audit stay as the second layer."""


def credential_env(gh_config_dir: Path) -> dict[str, str]:
    """What a run's session gets so git and gh hold no credentials: no global or system git
    config (where a credential helper lives), no git password prompt, and an empty gh config.
    And so Claude Code's own git calls in the checkout run no code (review 6, S4): no
    fsmonitor, no hooks, no LFS smudge filter, set as command-line config that a repo's
    .git/config cannot override."""
    return {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "core.hooksPath",
        "GIT_CONFIG_VALUE_1": "/dev/null",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GH_CONFIG_DIR": str(gh_config_dir),
    }

PLACEHOLDERS = ("task_id", "task", "run_id", "run_dir", "checkout", "result_schema", "review_guide", "review_skill")
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_]+)\s*\}\}")
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")


class BriefError(Exception):
    """An architecture's brief cannot be rendered."""


@dataclass(frozen=True)
class LaunchPlan:
    run_id: str
    architecture: str
    architecture_dir: Path
    team: bool
    task: Task
    repo: Path
    login: str
    config_dir: Path
    data_dir: Path
    run_dir: Path
    checkout: Path
    session: str
    argv: tuple[str, ...]
    env: dict[str, str]
    prompt: str
    allow: tuple[Path, ...] = field(default=())
    deny: tuple[Path, ...] = field(default=())
    review_guide_source: Path | None = None
    config_file: Path | None = None
    claude_bin: Path | None = None
    token_file: Path | None = None
    keychain: bool = False
    tmux_socket: str | None = None
    secrets: tuple[Path, ...] = field(default=())
    """Every configured login's token_file: the run may read none of them."""
    login_dirs: tuple[Path, ...] = field(default=())
    """Every configured login's real config dir: no setup link of the run may open one."""
    login_config_dir: Path | None = None
    """The login's real config dir. `config_dir` is the run's copy of it."""
    agents: tuple[str, ...] = field(default=())
    """The architecture's agent names (its --agents): the only agents the run may start or
    message (the guard's agent-scope and message-scope rules)."""

    @property
    def profile_path(self) -> Path:
        """<data_dir>/sandbox/<run-id>.sb: outside every path the run may write."""
        return sandbox.profile_path(self.data_dir, self.run_id)

    @property
    def project_dir(self) -> Path:
        return self.config_dir / "projects" / project_slug(self.checkout)

    @property
    def settings_path(self) -> Path:
        return self.run_dir / "settings.json"

    @property
    def gh_config_dir(self) -> Path:
        """Outside the run dir and the checkout; made by prepare_run, removed at the finish."""
        return self.data_dir / GH_CONFIG_DIRS / self.run_id

    @property
    def snapshots_path(self) -> Path:
        """The status line's quota readings: harness-owned, outside the run dir."""
        return snapshots_path(self.run_dir)


def build_plan(config: Config, login: Login, task: Task, architecture_dir: str | Path, run_id: str) -> LaunchPlan:
    """Work out everything about the run without touching disk.

    Refuses a login that may not see the task's data class (R5), and a task whose
    `source_repo` has no `[repos.<key>]` table in the config.
    """
    boundary.check(login, task.data_class)
    if login.token_file is None and not login.keychain:
        raise ValueError(
            f"login {login.name!r} has no token_file: run `claude setup-token` with its CLAUDE_CONFIG_DIR, save the "
            f"token to a file only you can read, and set token_file in [logins.{login.name}] (ADR 0003)"
        )
    if login.token_file is None and task.data_class in WORK_CLASSES:
        raise ValueError(
            f"login {login.name!r} opts in to the Keychain, which a run could use to read other logins' tokens; "
            f"a {task.data_class} task needs a token_file login (ADR 0003)"
        )
    repo = config.repos.get(task.source_repo)
    if repo is None:
        raise ValueError(
            f"task {task.id!r} names repo {task.source_repo!r}, which has no [repos.{task.source_repo}] table in {config.path}"
        )
    if not _RUN_ID.match(run_id):
        raise ValueError(f"run id {run_id!r} must be letters, digits, '-' or '_'")
    architecture_dir = Path(architecture_dir)
    architecture = architecture_dir.name
    team = architecture in TEAM_ARCHITECTURES
    run_dir = config.data_dir / "runs" / run_id
    checkout = config.data_dir / "checkouts" / run_id
    config_copy = config.data_dir / RUN_CONFIG_DIRS / run_id
    session = f"ate-{run_id}"
    guide_source = repo.review_guide or config.review_guide  # a repo's own guide wins
    if guide_source is not None and not guide_source.is_file():
        raise ValueError(f"review_guide {guide_source} in {config.path} is not a file")
    review_guide = run_dir / "review-guide.md" if guide_source is not None else None

    # The shell drops trailing newlines when launch.sh reads brief.md back, so drop them here too.
    prompt = render_brief(
        architecture_dir / "brief.md",
        {
            "task_id": task.id,
            "task": task.review_instructions,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "checkout": str(checkout),
            "result_schema": str(run_dir / "result.schema.json"),
            "review_guide": str(review_guide) if review_guide else "",
            "review_skill": str(config_copy / tools.REVIEW_SKILL / "SKILL.md"),
        },
    ).rstrip("\n")
    lead = tools.lead_tools(architecture)  # an architecture with no tool list is refused
    agents = tools.agent_definitions(architecture_dir)  # one that grants more than its tools is refused
    tools.permissions(run_dir, config_copy / tools.REVIEW_SKILL, config_copy, checkout)  # a path no rule can name: refused now (N3)
    argv = [
        str(config.claude_bin),
        "--mcp-config",
        str(run_dir / "mcp.json"),
        "--strict-mcp-config",
        "--settings",
        str(run_dir / "settings.json"),
        "--setting-sources",
        "user",  # the run's config copy only: nothing project-scoped from the reviewed checkout loads
        "--model",
        config.model,
        "--effort",
        config.effort,
    ]
    if team:
        argv += ["--teammate-mode", "in-process"]
    argv += ["--tools", ",".join(lead), "--permission-mode", "dontAsk"]  # --tools is variadic: never last
    if agents:
        argv += ["--agents", json.dumps(agents, sort_keys=True)]
    argv.append(prompt)

    env = session_env(os.environ)
    env.update({"CLAUDE_CONFIG_DIR": str(config_copy), "ATE_RUN_DIR": str(run_dir)})
    if login.keychain:
        env[SECURESTORAGE_ENV] = str(login.config_dir)
    env.update(credential_env(config.data_dir / GH_CONFIG_DIRS / run_id))
    env["DISABLE_AUTOUPDATER"] = "1"  # claude_bin is not the run's to replace; the sandbox denies it anyway
    env[AUTO_MEMORY_OFF_ENV] = "1"  # review 6, N6: with autoMemoryEnabled false in the settings
    env["TMPDIR"] = str(run_dir / RUN_TMP)  # the run's own; the harness's $TMPDIR is not the run's to write
    env[CLAUDE_TMP_ENV] = env["TMPDIR"]
    if team:
        env["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] = "1"
    deny = settings.guarded_roots(
        home=Path.home(),
        data_dir=config.data_dir,
        login_config_dir=login.config_dir,
        repos=[r.path for r in config.repos.values()],
        review_records=config.build.review_records,
    )
    # The run's own config copy (its project dir holds long tool output the agent is asked to read).
    allow = (run_dir, checkout, config_copy)
    return LaunchPlan(
        run_id=run_id,
        architecture=architecture,
        architecture_dir=architecture_dir,
        team=team,
        task=task,
        repo=repo.path,
        login=login.name,
        config_dir=config_copy,
        login_config_dir=login.config_dir,
        agents=tuple(sorted(agents)),
        data_dir=config.data_dir,
        run_dir=run_dir,
        checkout=checkout,
        session=session,
        argv=tuple(argv),
        env=env,
        prompt=prompt,
        allow=allow,
        deny=tuple(deny),
        review_guide_source=guide_source,
        config_file=config.path,
        claude_bin=config.claude_bin,
        token_file=login.token_file,
        keychain=login.keychain,
        tmux_socket=run_socket(config.tmux_socket, run_id),
        secrets=tuple(sorted({l.token_file for l in config.logins.values() if l.token_file is not None})),
        login_dirs=tuple(dict.fromkeys(l.config_dir for l in config.logins.values())),
    )


def sandbox_paths(plan: LaunchPlan, *, environ: Mapping[str, str] | None = None) -> sandbox.SandboxPaths:
    """What the run's profile names (harness/sandbox.py)."""
    environ = os.environ if environ is None else environ
    return sandbox.SandboxPaths(
        home=Path.home(),
        run_dir=plan.run_dir,
        checkout=plan.checkout,
        config_dir=plan.config_dir,
        project_dir=plan.project_dir,
        data_dir=plan.data_dir,
        config_file=plan.config_file or Path.home() / ".config" / "agent-team-eval" / "config.toml",
        claude_bin=plan.claude_bin or Path(plan.argv[0]),
        guarded=plan.deny,
        snapshots=plan.snapshots_path,
        ssh_auth_sock=environ.get("SSH_AUTH_SOCK"),
        tmux_tmpdir=environ.get("TMUX_TMPDIR"),
        readable=sandbox.hooks_python_paths(),
        keychain=plan.keychain,
        token_file=plan.token_file,
        marker=plan.profile_path,
        secrets=plan.secrets,
        login_config_dir=plan.login_config_dir,
        login_dirs=plan.login_dirs,
        read_only=tuple(plan.run_dir / name for name in tools.INPUT_FILES),
    )


def session_env(source: Mapping[str, str]) -> dict[str, str]:
    """ENV_ALLOWLIST and LC_* from `source` (TERM excepted: the pane sets it), with defaults
    for PATH and HOME."""
    env = {name: source[name] for name in ENV_ALLOWLIST if name != "TERM" and source.get(name)}
    env.update({name: value for name, value in source.items() if name.startswith("LC_") and value})
    env.setdefault("PATH", "/usr/bin:/bin")
    env.setdefault("HOME", str(Path.home()))
    for name in NEVER_PASSED:
        env.pop(name, None)
    return {name: value for name, value in env.items() if not name.startswith(NEVER_PASSED_PREFIXES)}


def render_brief(path: Path, values: Mapping[str, str]) -> str:
    """Replace each `{{name}}` with its value. An unknown name is an error; other braces are left alone."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise BriefError(f"architecture has no brief at {path}") from None
    unknown = sorted({m.group(1) for m in _PLACEHOLDER.finditer(text)} - set(values))
    if unknown:
        raise BriefError(f"{path} uses unknown placeholders {unknown}; known: {', '.join(PLACEHOLDERS)}")
    return _PLACEHOLDER.sub(lambda m: values[m.group(1)], text)


def prepare_run(plan: LaunchPlan, *, env: Mapping[str, str] | None = None, now: float | None = None) -> None:
    """Make the run dir and the checkout. `env` is for git (tests isolate it)."""
    plan.run_dir.mkdir(parents=True, exist_ok=False)
    (plan.run_dir / RUN_TMP).mkdir(mode=0o700)
    shutil.rmtree(plan.gh_config_dir, ignore_errors=True)  # empty, whatever an earlier attempt left
    plan.gh_config_dir.mkdir(mode=0o700, parents=True)
    make_checkout(plan.repo, plan.task.head_ref, plan.task.base_ref, plan.checkout, env=env)
    # The change, as the owner and before the run starts: the run has no git (ADR 0004).
    write_change(plan.checkout, plan.run_dir, env=env)

    (plan.run_dir / "brief.md").write_text(plan.prompt)
    if plan.review_guide_source is not None:
        shutil.copyfile(plan.review_guide_source, plan.run_dir / "review-guide.md")
    shutil.copyfile(SCHEMA_PATH, plan.run_dir / "result.schema.json")
    (plan.run_dir / "mcp.json").write_text(json.dumps({"mcpServers": {}}))
    run_settings = settings.build_settings(
        run_dir=plan.run_dir,
        allow=list(plan.allow),
        deny=list(plan.deny),
        teams=settings.team_roots(plan.config_dir, home=Path.home()),
        snapshots=plan.snapshots_path,
        agents=plan.agents,
    )
    make_config_copy(plan.login_config_dir or plan.config_dir, plan.config_dir, approval_dir(plan.data_dir, plan.login))
    permissions = run_permissions(plan)  # after the copy: the skill rule names the folder its link ends in
    run_settings["permissions"] = permissions
    run_settings[AUTO_MEMORY_SETTING] = False
    plan.settings_path.write_text(json.dumps(run_settings, indent=2))
    if plan.login_config_dir is not None and plan.config_dir != plan.login_config_dir:  # never the real dir
        copy_settings = plan.config_dir / "settings.json"
        write_json(copy_settings, {**read_json(copy_settings), "permissions": permissions, AUTO_MEMORY_SETTING: False})
    plan.snapshots_path.parent.mkdir(parents=True, exist_ok=True)
    sandbox.write_profile(plan.profile_path, sandbox.profile_text(sandbox_paths(plan)))
    (plan.run_dir / "launch.sh").write_text(launch_script(plan))
    write_status(
        plan.run_dir,
        run_id=plan.run_id,
        architecture=plan.architecture,
        task_id=plan.task.id,
        login=plan.login,
        session=plan.session,
        status="prepared",
        prepared_at=time.time() if now is None else now,
    )


SETTINGS_KEPT = ("model", "skillOverrides", "theme")
"""The only settings a run's config copy keeps: a few that hand out nothing and run nothing.
An allowlist: `hooks` (an owner hook runs with the reviewed checkout as its cwd and the
agent's tool input on stdin, so a `python -m`, `npx` or `uv run` in it runs the repo's code:
review 5, B1), `env` (owners keep tokens there), the credential helpers (apiKeyHelper,
awsAuthRefresh, ...), statusLine (the harness sets its own), plugins and marketplaces, and any
setting added later never reach a run. The harness's own hooks come from --settings.
`permissions` is the harness's own (`run_permissions`): an owner's `allow: ["Write"]` or
`defaultMode` would pre-approve writes anywhere the sandbox allows (probed; ADR 0004)."""


def run_permissions(plan: LaunchPlan) -> dict:
    """The run's permission rules (harness/tools.py), in its --settings file and its copy's settings.json."""
    return tools.permissions(plan.run_dir, plan.config_dir / tools.REVIEW_SKILL, plan.config_dir, plan.checkout)


def make_config_copy(login_dir: Path, copy: Path, approved: Path | None = None) -> None:
    """The run's throwaway config dir: settings files with SETTINGS_KEPT keys only, a fresh .claude.json with
    CLAUDE_JSON_KEYS only, an empty projects/, a link to the login's CLAUDE.md (sandbox.SETUP_ENTRIES:
    prompt text, which the sandbox lets the run read but not write), the APPROVED_CACHE files from the
    login's approval dir (`approved`) if it has them, and a copy of the review
    skill the briefs read (`copy_review_skill`). The owner's agents, commands, hooks and other
    skills are neither copied nor linked (review 5, B1), nor is anything else of the login
    (transcripts, history, memory, credentials). A copy left by an earlier attempt is replaced."""
    if login_dir == copy:
        copy.mkdir(parents=True, exist_ok=True)
        return
    shutil.rmtree(copy, ignore_errors=True)
    copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    copy.mkdir(mode=0o700)
    (copy / "projects").mkdir()
    real_json = read_json(login_dir / ".claude.json")
    fresh = {key: real_json[key] for key in CLAUDE_JSON_KEYS if key in real_json}
    fresh["autoUpdates"] = False
    write_json(copy / ".claude.json", fresh)
    for name in APPROVED_CACHE if approved is not None else ():
        if (approved / name).is_file():
            shutil.copyfile(approved / name, copy / name)
            os.chmod(copy / name, 0o600)
    if not login_dir.is_dir():
        return
    for name in sandbox.CONFIG_PROTECTED:
        if (login_dir / name).is_file():
            settings = read_json(login_dir / name)  # a broken file reads as {}: no setting gets through
            write_json(copy / name, {k: v for k, v in settings.items() if k in SETTINGS_KEPT})
    for name in sandbox.SETUP_ENTRIES:
        entry = login_dir / name
        if name not in sandbox.CONFIG_PROTECTED and name not in sandbox.LOGIN_STATE and entry.exists():
            (copy / name).symlink_to(entry)
    copy_review_skill(login_dir / tools.REVIEW_SKILL, copy / tools.REVIEW_SKILL)


def copy_review_skill(source: Path, dest: Path) -> None:
    """Copy the review skill's folder (SKILL.md and its references) into the config copy, as
    the owner, before the run starts, so `{{review_skill}}` resolves without the run reading
    the owner's skills. Only regular files and folders are copied, following a link only when
    it stays inside the skill's own (real) folder; any other link, a FIFO or a device is
    skipped. Nothing happens when the login has no such skill."""
    if not source.is_dir():
        return
    root = source.resolve()

    def inside(path: Path) -> bool:
        target = path.resolve()
        return target == root or root in target.parents

    seen: set[Path] = set()

    def walk(src: Path, dst: Path) -> None:
        seen.add(src.resolve())
        dst.mkdir(mode=0o700, parents=True, exist_ok=True)
        for item in sorted(src.iterdir()):
            if item.is_symlink() and not inside(item):
                continue
            mode = item.stat().st_mode
            if stat.S_ISDIR(mode):
                if item.resolve() not in seen:  # a link back up would loop
                    walk(item, dst / item.name)
            elif stat.S_ISREG(mode):
                shutil.copyfile(item, dst / item.name)

    walk(root, dest)


TOKEN_STEP ='CLAUDE_CODE_OAUTH_TOKEN="$(cat "$1")" && [ -n "$CLAUDE_CODE_OAUTH_TOKEN" ] || exit 78; export CLAUDE_CODE_OAUTH_TOKEN; shift; exec /usr/bin/env -u PWD -u OLDPWD -u SHLVL -u _ "$@"'
"""Run by /bin/sh before the sandbox starts: read the login's token from its file (by path,
so the token is never in an argv, launch.sh or a log) into the environment, then exec the
sandboxed claude. The profile then denies the token file to the run."""


def launch_argv(plan: LaunchPlan) -> list[str]:
    """The full command launch.sh execs, the prompt last: `env -i` with the run's
    environment, (for a token-file login) the token step, then sandbox-exec and claude."""
    argv = ["/usr/bin/env", "-i", "TERM=${TERM:-xterm-256color}", *[f"{k}={v}" for k, v in plan.env.items()]]
    if plan.token_file is not None:
        argv += ["/bin/sh", "-c", TOKEN_STEP, "sh", str(plan.token_file)]
    return argv + sandbox.command(plan.profile_path) + list(plan.argv)


def launch_script(plan: LaunchPlan) -> str:
    """The shell script tmux runs. The prompt is read from brief.md, so no command line limit
    applies. `env -i` drops everything the tmux server holds; TERM is the pane's own."""
    argv = launch_argv(plan)[:-1]
    words = ['"TERM=${TERM:-xterm-256color}"' if word.startswith("TERM=${") else shlex.quote(word) for word in argv]
    brief = shlex.quote(str(plan.run_dir / "brief.md"))
    return f'#!/bin/sh\nexec {" ".join(words)} "$(cat {brief})"\n'


_VERSION_IN_OUTPUT = re.compile(r"\b(\d+\.\d+\.\d+)\b")


def version_problem(config: Config, output: str) -> str | None:
    """Why `claude --version` output is not the pinned `claude_version`, or None.

    The tool limits (deny rules, the guard's rules, what the tool schemas accept) were checked
    against one Claude Code version (tests/test_tool_limits.py, R1 to R4). A different version
    may offer new tools or new fields, so a launch refuses it until the checks are re-run."""
    match = _VERSION_IN_OUTPUT.search(output or "")
    found = match.group(1) if match else None
    if found == config.claude_version:
        return None
    seen = f"version {found}" if found else "no version"
    return (f"claude_bin {config.claude_bin} reports {seen}, but claude_version in "
            f"{getattr(config, 'path', 'the config')} pins {config.claude_version}. Re-run the tool-limit "
            "checks R1 to R4 (tests/test_tool_limits.py) against this version, then set claude_version "
            "to it (README, Updating Claude Code).")


def claude_version_problem(config: Config, *, timeout: float = 60) -> str | None:
    """`claude --version` outside any sandbox (no model call), checked against the pin."""
    claude_bin = Path(config.claude_bin).expanduser()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "DISABLE_AUTOUPDATER": "1"}
    try:
        result = subprocess.run([str(claude_bin), "--version"], capture_output=True, text=True, timeout=timeout,
                                env=env, stdin=subprocess.DEVNULL, start_new_session=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"claude_bin {claude_bin}: `claude --version` failed ({type(exc).__name__})"
    if result.returncode != 0:
        return f"claude_bin {claude_bin}: `claude --version` gave {result.returncode}"
    return version_problem(config, result.stdout)


CLAUDE_CHECK_DIR = "harness-cwd"
"""<data_dir>/harness-cwd/: where the start check makes its throwaway run layout."""


def claude_start_problem(config: Config, *, timeout: float = 60) -> str | None:
    """Why claude_bin cannot start in a run, or None. `claude --version` (no model call) runs
    under a throwaway profile built like a run's: the same read allowlist (claude_bin, the
    folder its link chain ends in), home and temp denies. A wrapper script whose real binary
    lives elsewhere in the home fails here, not in the night's first run."""
    claude_bin = Path(config.claude_bin).expanduser()
    root_parent = Path(config.data_dir) / CLAUDE_CHECK_DIR
    root_parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="claude-check-", dir=root_parent))
    run_dir, checkout, cfg = root / "run", root / "checkout", root / "config"
    for folder in (run_dir / RUN_TMP, checkout, cfg / "projects"):
        folder.mkdir(parents=True)
    profile = root / "check.sb"
    login_dir = next(iter(config.logins.values())).config_dir if config.logins else Path.home() / ".claude"
    paths = sandbox.SandboxPaths(
        home=Path.home(), run_dir=run_dir, checkout=checkout, config_dir=cfg, project_dir=cfg / "projects" / "check",
        data_dir=config.data_dir, config_file=getattr(config, "path", None) or Path.home() / ".config" / "agent-team-eval" / "config.toml",
        claude_bin=claude_bin,
        guarded=tuple(settings.guarded_roots(home=Path.home(), data_dir=config.data_dir, login_config_dir=login_dir,
                                             repos=[r.path for r in config.repos.values()],
                                             review_records=config.build.review_records)),
        readable=sandbox.hooks_python_paths(), marker=profile, login_config_dir=login_dir,
        login_dirs=tuple(dict.fromkeys(l.config_dir for l in config.logins.values())),
    )
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "CLAUDE_CONFIG_DIR": str(cfg),
           "TMPDIR": str(run_dir / RUN_TMP), CLAUDE_TMP_ENV: str(run_dir / RUN_TMP), "DISABLE_AUTOUPDATER": "1"}
    try:
        sandbox.write_profile(profile, sandbox.profile_text(paths))
        result = subprocess.run([*sandbox.command(profile), str(claude_bin), "--version"], capture_output=True,
                                text=True, timeout=timeout, cwd=checkout, env=env, stdin=subprocess.DEVNULL,
                                start_new_session=True)
        code: object = result.returncode
    except sandbox.ProfileError as exc:
        return f"claude_bin {claude_bin}: a run's profile cannot be built: {exc}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        code = type(exc).__name__
    finally:
        sandbox.reap(sandbox.RunProcesses(marker=profile))
        sandbox.remove_profile(profile)
        shutil.rmtree(root, ignore_errors=True)
    if code == 0:
        return version_problem(config, result.stdout)
    script =claude_bin.is_file() and Path(os.path.realpath(claude_bin)).read_bytes()[:2] == b"#!"
    return (f"claude_bin {claude_bin} does not start under a run's sandbox (`claude --version` gave {code}). "
            + ("It is a script: if it is a wrapper, " if script else "If it is a wrapper, ")
            + "its real binary lies outside what a run may read. Point claude_bin at the real binary "
              "(the file `~/.local/bin/claude` links to), never a wrapper script (ADR 0003).")


def keychain_logged_in(plan: LaunchPlan, *, timeout: float = 60) -> bool:
    """True if claude, started as the run will be (its environment, its profile, its config
    copy), finds its Keychain login: `claude auth status --json` says loggedIn. No model call.

    The environment is passed as the process environment, never in an argv (any user process
    can read argvs). Afterwards every process under the run's profile is reaped, so nothing
    the check started outlives it, whether it ended, failed or timed out."""
    argv = [*sandbox.command(plan.profile_path), str(plan.claude_bin or plan.argv[0]), "auth", "status", "--json"]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=plan.checkout,
                                stdin=subprocess.DEVNULL, env=dict(plan.env), start_new_session=True)
        return json.loads(result.stdout or "{}").get("loggedIn") is True
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return False
    finally:
        survivors = sandbox.reap(sandbox.RunProcesses(marker=plan.profile_path))
        if survivors:
            raise RuntimeError(f"the Keychain check left processes that would not die (pids {survivors})")


def start_run(plan: LaunchPlan, tmux: "Tmux", *, clock=time.time, auth_check=keychain_logged_in) -> float:
    """Start the prepared run in its detached tmux session. Return the start time.

    A Keychain login is checked first: its copy finds the login only through the undocumented
    CLAUDE_SECURESTORAGE_CONFIG_DIR. If that stops working, the launch fails here, with the
    reason, instead of a session stuck at a login screen."""
    if not Path(sandbox.SANDBOX_EXEC).exists():
        raise RuntimeError(f"{sandbox.SANDBOX_EXEC} is missing: a run starts only inside its sandbox (macOS)")
    if plan.keychain and not auth_check(plan):
        raise RuntimeError(
            f"login {plan.login!r} (keychain = true): claude under the run's profile is not logged in with its config "
            f"copy. Keychain mode depends on the undocumented {SECURESTORAGE_ENV} (verified on claude 2.1.353), "
            "which this claude may no longer honour. Use token_file instead (ADR 0003)."
        )
    started_at = clock()
    tmux.new_session(plan.session, plan.checkout, shlex.join(["sh", str(plan.run_dir / "launch.sh")]))
    write_status(plan.run_dir, status="running", started_at=started_at)
    return started_at


def write_status(run_dir: Path, **fields) -> dict:
    """Merge `fields` into <run dir>/status.json, keeping fields written earlier. The file is
    replaced whole, so a reader (the nightly loop, judge) never sees half of it."""
    path = Path(run_dir) / "status.json"
    current = read_json(path)
    current.update(fields)
    current = dict(sorted(current.items()))
    write_json(path, current)
    return current


DEFAULT_TMUX_SOCKET = "ate"
"""The tmux server (`tmux -L ate`) runs and the nightly loop use when the config names none."""


def run_socket(base: str | None, run_id: str) -> str:
    """The run's own tmux server (`tmux -L <base>-<run-id>`): killing it at the finish ends
    every pane of the run, and no other run or loop shares it."""
    return f"{base or DEFAULT_TMUX_SOCKET}-{run_id}"


def attach_command(socket: str | None, name: str) -> str:
    """The command that shows session `name` on the harness's tmux server."""
    return f"tmux -L {socket or DEFAULT_TMUX_SOCKET} attach -t {name}"


@dataclass(frozen=True)
class Tmux:
    """tmux on the harness's own server (`-L <socket>`, default `ate`).

    Every call runs with ENV_ALLOWLIST and LC_* only (plus TMUX_TMPDIR, so the client finds
    the server). A server this starts holds nothing else in its global environment; the
    run's own session is cleaned again by `env -i` in launch.sh.
    """

    socket: str | None = None

    @property
    def server(self) -> str:
        return self.socket or DEFAULT_TMUX_SOCKET

    def _run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = session_env(os.environ)
        if os.environ.get("TMUX_TMPDIR"):
            env["TMUX_TMPDIR"] = os.environ["TMUX_TMPDIR"]
        proc = subprocess.run(["tmux", "-L", self.server, *args], capture_output=True, text=True, env=env)
        if check and proc.returncode != 0:
            raise RuntimeError(f"tmux {args[0]} failed: {proc.stderr.strip()}")
        return proc

    def new_session(self, name: str, cwd: Path, command: str) -> None:
        self._run("new-session", "-d", "-s", name, "-c", str(cwd), "-x", "200", "-y", "50", command)

    def has_session(self, name: str) -> bool:
        return self._run("has-session", "-t", f"={name}", check=False).returncode == 0

    def kill(self, name: str) -> None:
        self._run("kill-session", "-t", f"={name}", check=False)

    def kill_server(self) -> None:
        self._run("kill-server", check=False)

    def send_keys(self, name: str, *keys: str, literal: bool = False) -> None:
        self._run("send-keys", "-t", f"={name}:", *(["-l"] if literal else []), *keys)

    def capture(self, name: str) -> str:
        return self._run("capture-pane", "-p", "-t", f"={name}:", check=False).stdout

    def pane_pid(self, name: str) -> int | None:
        """The pid of the process in the session's pane (claude, after launch.sh's execs)."""
        out = self._run("display-message", "-p", "-t", f"={name}:", "#{pane_pid}", check=False).stdout.strip()
        return int(out) if out.isdigit() else None


class TmuxSession:
    """The watcher's handle on one run's session and the claude process in it."""

    def __init__(self, tmux: Tmux, name: str, *, profile: Path | None = None):
        self.tmux, self.name, self.profile = tmux, name, profile
        self._pid: int | None = None

    def alive(self) -> bool:
        return self.tmux.has_session(self.name)

    def _process(self) -> int | None:
        """The pane's pid, read once while the session is up and kept."""
        if self._pid is None:
            self._pid = self.tmux.pane_pid(self.name)
        return self._pid

    def exited(self) -> bool:
        """True once the claude process has ended (it can outlive its tmux session briefly)."""
        pid = self._process()
        if pid is None:
            return not self.alive()
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    def send_reply(self, text: str) -> None:
        """Type the reply into the lead's input and press Enter."""
        self.tmux.send_keys(self.name, text, literal=True)
        time.sleep(0.2)
        self.tmux.send_keys(self.name, "Enter")

    def request_exit(self) -> None:
        """Type /exit and Enter, so claude finishes its turn, writes its transcript and quits."""
        self._process()
        self.send_reply("/exit")

    def press(self, *keys: str) -> None:
        """Press named keys (Down, Enter, Escape), with a short pause after each."""
        for key in keys:
            self.tmux.send_keys(self.name, key)
            time.sleep(0.2)

    def capture(self) -> str:
        return self.tmux.capture(self.name)

    def kill(self) -> None:
        self._process()
        self.tmux.kill(self.name)

    def reap(self) -> list[int]:
        """Kill the run's tmux server and every process of the run (the pane's descendants
        and process group, and every process under the run's profile); return any still
        alive. See sandbox.RunProcesses."""
        self._process()
        if self.profile is not None:  # a run's own server; a bare session shares its server
            self.tmux.kill_server()
        return sandbox.reap(sandbox.RunProcesses(marker=self.profile, pane_pid=self._pid))
