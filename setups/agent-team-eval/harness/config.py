"""Load the harness config and refuse a data or notes directory inside the repository (R3).

Every command loads its config through `load_config`, so no command can touch a task
before the data directory has been checked.
"""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
import zoneinfo
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

DEFAULT_CONFIG_PATH = "~/.config/agent-team-eval/config.toml"
CONFIG_ENV = "AGENT_TEAM_EVAL_CONFIG"
DEFAULT_DATA_DIR = "~/.local/share/agent-team-eval"

DATA_CLASSES = ("public", "personal", "work-code", "work-customer-data")

HARNESS_DIR = Path(__file__).resolve().parent


VERIFIED_CLAUDE_VERSION = "2.1.353"
"""The Claude Code the tool limits were checked against (tests/test_tool_limits.py, R1 to R4).
The default `claude_version` pin: a launch refuses any other version (review 5)."""
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")


class ConfigError(Exception):
    """The config cannot be used. The message says why and what to change."""


@dataclass(frozen=True)
class Quota:
    weekly_night_cap: float  # share of the weekly limit one night may use, more than 0 and at most 1
    five_hour_cap: float  # share of the 5-hour window, more than 0 and at most 1
    night_timezone: str = "Australia/Sydney"  # a night runs noon to noon in this IANA zone
    weekly_max: float = 0.80  # no run starts once the login's 7-day utilization is this high; more than 0, at most 1


@dataclass(frozen=True)
class Login:
    name: str
    config_dir: Path
    classes: tuple[str, ...]
    ai_use_policy: bool
    training_off: bool
    token_file: Path | None = None  # a `claude setup-token` token: how a run logs in (ADR 0003)
    keychain: bool = False  # opt-in: the run reads the login from the Keychain (unsafe; never for work classes)


# A repo key is the only repo name a task file holds, so it is a plain word, never a path.
REPO_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


@dataclass(frozen=True)
class Repo:
    """A work repository build-tasks takes pull requests from (`[repos.<key>]`)."""

    key: str
    path: Path  # local clone; build-tasks adds refs/ate/tasks/* and eval/* branches here
    record_repo: str  # the repo as review records name it, OWNER/NAME
    data_class: str
    review_guide: Path | None = None  # overrides the top-level review_guide for this repo's tasks


@dataclass(frozen=True)
class Build:
    """How build-tasks finds the owner's past review records (`[build]`)."""

    review_records: tuple[str, ...] = ()  # globs; `~` and `**` allowed


DEFAULT_HEADERS_COMMAND = "~/.local/bin/alert-hub-mcp-headers"


@dataclass(frozen=True)
class Alerts:
    """Where round-end and stopped-loop alerts go (`[alerts]`). See harness/notify.py."""

    hub_url: str = ""  # https only; empty means alerts are off: each is recorded as skipped and the round still finishes
    category: str = "Personal"
    sub: str = "Develop"
    headers_command: Path = field(default_factory=lambda: _expand(DEFAULT_HEADERS_COMMAND))


@dataclass(frozen=True)
class Report:
    """Where `report` copies the round summary (`[report]`). See harness/report.py."""

    notes_dir: Path | None = None  # the owner's private notes; outside every worktree of this repo (R9)


@dataclass(frozen=True)
class Config:
    path: Path
    data_dir: Path
    claude_bin: Path
    model: str
    effort: str
    runs_per_task: int
    max_concurrent: int
    stuck_minutes: int
    quota: Quota
    logins: dict[str, Login]
    repos: dict[str, Repo] = field(default_factory=dict)
    build: Build = field(default_factory=Build)
    alerts: Alerts = field(default_factory=Alerts)
    report: Report = field(default_factory=Report)
    idle_minutes: int = 3  # a run whose lead stopped and whose transcripts are this quiet is waiting (R2)
    review_guide: Path | None = None  # copied into each run dir as review-guide.md
    poll_seconds: float = 5  # how often the watcher checks a run
    tmux_socket: str | None = None  # the tmux server (`tmux -L`) for runs and the loop; None is `ate` (launch.DEFAULT_TMUX_SOCKET)
    claude_version: str = VERIFIED_CLAUDE_VERSION  # the pinned Claude Code; a launch refuses any other


def load_config(
    path: str | Path | None = None,
    *,
    data_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_anchor: Path = HARNESS_DIR,
) -> Config:
    """Load the config. `path` beats `$AGENT_TEAM_EVAL_CONFIG` beats the default path.

    `data_dir` overrides the file's `data_dir`. An override is checked before the file is
    read, so a bad data directory is refused even when the config file is missing.
    `repo_anchor` is any path inside the repository to protect (the harness by default).
    """
    env = os.environ if env is None else env
    if data_dir is not None:
        data_dir = _checked_data_dir(data_dir, repo_anchor)

    config_path = _expand(path or env.get(CONFIG_ENV) or DEFAULT_CONFIG_PATH)
    try:
        raw = tomllib.loads(config_path.read_text())
    except FileNotFoundError:
        raise ConfigError(
            f"no config file at {config_path}. Copy config.example.toml there, "
            f"or pass --config or set {CONFIG_ENV}."
        ) from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{config_path} is not valid TOML: {exc}") from None

    if data_dir is None:
        data_dir = _checked_data_dir(raw.get("data_dir", DEFAULT_DATA_DIR), repo_anchor)

    quota = raw.get("quota", {})
    if "weekly_round_cap" in quota:
        raise ConfigError(
            "[quota] weekly_round_cap is now weekly_night_cap: the cap is per night, not per round. "
            f"Rename it in {config_path}."
        )
    return Config(
        path=config_path,
        data_dir=data_dir,
        claude_bin=_expand(raw.get("claude_bin", "~/.local/bin/claude")),
        model=str(raw.get("model", "claude-opus-5-5")),
        effort=str(raw.get("effort", "high")),
        runs_per_task=_number(raw, "runs_per_task", 2, int),
        max_concurrent=_number(raw, "max_concurrent", 1, int),
        stuck_minutes=_number(raw, "stuck_minutes", 45, int),
        quota=Quota(
            weekly_night_cap=_cap(quota, "weekly_night_cap", 0.15),
            five_hour_cap=_cap(quota, "five_hour_cap", 0.80),
            night_timezone=_timezone(quota.get("night_timezone", Quota.night_timezone)),
            weekly_max=_cap(quota, "weekly_max", Quota.weekly_max),
        ),
        logins={name: _login(name, body) for name, body in raw.get("logins", {}).items()},
        repos={key: _repo(key, body) for key, body in raw.get("repos", {}).items()},
        build=_build(raw.get("build", {})),
        alerts=_alerts(raw.get("alerts", {})),
        report=_report(raw.get("report", {}), repo_anchor),
        idle_minutes=_number(raw, "idle_minutes", 3, int),
        review_guide=_expand(raw["review_guide"]) if raw.get("review_guide") else None,
        poll_seconds=_positive(raw, "poll_seconds", 5),
        tmux_socket=_socket(raw.get("tmux_socket")),
        claude_version=_claude_version(raw.get("claude_version", VERIFIED_CLAUDE_VERSION)),
    )


def _claude_version(value: object) -> str:
    text = str(value)
    if not _VERSION.match(text):
        raise ConfigError(
            f"claude_version {text!r} is not a version like {VERIFIED_CLAUDE_VERSION}. Pin the exact "
            "Claude Code version you re-ran the tool-limit checks (R1 to R4) against."
        )
    return text


def _checked_data_dir(value: str | Path, repo_anchor: Path) -> Path:
    text = str(value)
    if not text.strip():
        raise ConfigError(f"data_dir is empty; set it to a path outside the repo, such as {DEFAULT_DATA_DIR}")
    if "$" in text:
        raise ConfigError(
            f"data_dir {text!r} contains '$', but environment variables are not expanded; use ~ or an absolute path"
        )
    return ensure_outside_repo(_expand(text), repo_anchor)


def ensure_outside_repo(data_dir: Path, repo_anchor: Path = HARNESS_DIR, *, what: str = "data directory") -> Path:
    """Return `data_dir` resolved, or raise if it lies inside the harness's own repository.
    `what` names the setting in the message (the data directory, or `[report] notes_dir`).

    "Inside" means inside any worktree of the repository that holds `repo_anchor`: the
    current worktree (`git rev-parse --show-toplevel`) and its sibling worktrees
    (`git worktree list`), because a file in any of them can be committed and pushed.
    Other git repositories are not checked: they are not this public repo, and the
    default data directory is outside all of them.

    Symlinks are resolved, and the nearest existing folder of `data_dir` is compared with
    each worktree by file identity, so a link or a change of letter case on a
    case-insensitive file system cannot slip past. git runs without any inherited GIT_*
    variable, and if it cannot name the repository the check fails closed.
    """
    resolved = data_dir.resolve()
    for root in _worktree_roots(repo_anchor):
        if _is_inside(resolved, root):
            hint = f", such as {DEFAULT_DATA_DIR}" if what == "data directory" else ""
            raise ConfigError(
                f"{what} {data_dir} is inside the repository at {root}. "
                f"Evaluation data must stay out of every repo (ADR 0001); "
                f"use a path outside it{hint}."
            )
    return resolved


def _is_inside(path: Path, root: Path) -> bool:
    if path == root or root in path.parents:
        return True
    if not root.exists():
        return False
    nearest = next(p for p in (path, *path.parents) if p.exists())
    return any(os.path.samefile(p, root) for p in (nearest, *nearest.parents))


def _worktree_roots(anchor: Path) -> list[Path]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def git(*args: str) -> str:
        try:
            result = subprocess.run(["git", "-C", str(anchor), *args], capture_output=True, text=True, env=env)
        except FileNotFoundError:
            raise ConfigError("git is not installed, so the data directory cannot be checked") from None
        if result.returncode != 0:
            raise ConfigError(
                f"cannot check that the data directory is outside the repository: "
                f"`git {' '.join(args)}` failed in {anchor}: {result.stderr.strip()}"
            )
        return result.stdout

    roots = [Path(git("rev-parse", "--show-toplevel").strip()).resolve()]
    for line in git("worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            roots.append(Path(line.removeprefix("worktree ")).resolve())
    return roots


def _login(name: str, body: dict) -> Login:
    if "config_dir" not in body:
        raise ConfigError(f"login {name!r} has no config_dir")
    classes = tuple(body.get("classes", ()))
    unknown = [c for c in classes if c not in DATA_CLASSES]
    if unknown:
        raise ConfigError(
            f"login {name!r} lists unknown data classes {unknown}; known classes: {', '.join(DATA_CLASSES)}"
        )
    checks = body.get("checks", {})
    keychain = body.get("keychain", False)
    if not isinstance(keychain, bool):
        raise ConfigError(f"login {name!r}: keychain must be true or false")
    if body.get("token_file") and keychain:
        raise ConfigError(f"login {name!r} sets both token_file and keychain = true; a run logs in one way: keep token_file")
    return Login(
        name=name,
        config_dir=_expand(body["config_dir"]),
        classes=classes,
        ai_use_policy=checks.get("ai_use_policy") is True,
        training_off=checks.get("training_off") is True,
        token_file=_expand(body["token_file"]) if body.get("token_file") else None,
        keychain=keychain,
    )


def _repo(key: str, body: dict) -> Repo:
    if not REPO_KEY.match(key):
        raise ConfigError(f"repo key {key!r} must be a plain word: letters, digits, '-' or '_'")
    missing = [name for name in ("path", "record_repo", "data_class") if not body.get(name)]
    if missing:
        raise ConfigError(f"repo {key!r} has no {', '.join(missing)}")
    if body["data_class"] not in DATA_CLASSES:
        raise ConfigError(
            f"repo {key!r} has unknown data class {body['data_class']!r}; known classes: {', '.join(DATA_CLASSES)}"
        )
    return Repo(
        key=key,
        path=_expand(body["path"]),
        record_repo=str(body["record_repo"]),
        data_class=body["data_class"],
        review_guide=_expand(body["review_guide"]) if body.get("review_guide") else None,
    )


def _positive(table: dict, key: str, default) -> float:
    value = _number(table, key, default, float)
    if value <= 0:
        raise ConfigError(f"{key} must be above 0, not {value!r}")
    return value


def _socket(value) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not REPO_KEY.match(value):
        raise ConfigError(f"tmux_socket must be a plain word (letters, digits, '-' or '_'), not {value!r}")
    return value


def _build(body: dict) -> Build:
    globs = body.get("review_records", ())
    return Build(review_records=(globs,) if isinstance(globs, str) else tuple(str(g) for g in globs))


def _alerts(body: dict) -> Alerts:
    hub_url = str(body.get("hub_url") or "").rstrip("/")
    if hub_url and not hub_url.startswith("https://"):
        raise ConfigError(f"[alerts] hub_url {hub_url!r} must start with https://")
    return Alerts(
        hub_url=hub_url,
        category=str(body.get("category") or Alerts.category),
        sub=str(body.get("sub") or Alerts.sub),
        headers_command=_expand(str(body.get("headers_command") or DEFAULT_HEADERS_COMMAND)),
    )


def _report(body: dict, repo_anchor: Path) -> Report:
    text = str(body.get("notes_dir") or "")
    if not text.strip():
        return Report()
    if "$" in text:
        raise ConfigError(
            f"[report] notes_dir {text!r} contains '$', but environment variables are not expanded; "
            "use ~ or an absolute path"
        )
    return Report(notes_dir=ensure_outside_repo(_expand(text), repo_anchor, what="[report] notes_dir"))


def _cap(table: dict, key: str, default: float) -> float:
    value = _number(table, key, default, float)
    if not 0 < value <= 1:
        raise ConfigError(f"[quota] {key} is {value:g}; use a share of the limit, more than 0 and at most 1 (0.15 is 15%)")
    return value


def _timezone(name) -> str:
    try:
        zoneinfo.ZoneInfo(str(name))
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"[quota] night_timezone {name!r} is not an IANA time zone, such as Australia/Sydney") from None
    return str(name)


def _number(table: dict, key: str, default, kind):
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{key} must be a number, not {value!r}")
    return kind(value)


def _expand(value: str | Path) -> Path:
    """Expand `~` and make the path absolute. Symlinks are kept: `claude_bin` is usually a
    link to a versioned file that updates replace. The data directory guard resolves them."""
    return Path(value).expanduser().absolute()
