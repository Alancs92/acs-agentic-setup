"""Approve a login's organization-managed settings once, for its runs (owner decision, 2026-12-25).

When a login's organization manages Claude Code's settings (for example, environment variables
that send telemetry to its collector), an interactive session asks to approve them first:
"Managed settings require approval". A run logs in with a setup token, and for a token session
Claude Code keeps the approval with the cached copy of the settings in that config dir
(code.claude.com/docs/en/server-managed-settings, "Approval memory"). The owner's own approval,
made in a claude.ai login session, is kept per organization and a token session does not use it
(smoke runs r-9e607928 and r-359ade03). Every run has a fresh config dir, so every run would ask,
and the watcher never answers (watch.MANAGED_SETTINGS_DIALOG).

`approve-settings --login <name>` opens Claude Code in the owner's terminal on a config dir kept
for that login, <data_dir>/approved-settings/<login>/ (`approval_dir`), logged in with the login's
token as a run is (claude_cli.headless_env), in an empty working dir, with user settings only (the
dir has none), no tools and no MCP servers. The owner reads the dialog, approves it or not, and
exits. The session caches the settings there, and each run's config copy starts from that cache
(launch.APPROVED_CACHE): smoke run smokeh4 on a token login then started without the dialog.
Running it again after the organization changes its settings approves again, in place: what
Claude Code saved in the dir is kept. Only `.claude.json` is seeded, with the onboarding
keys a run's config copy gets (launch.CLAUDE_JSON_KEYS), and only when it is missing.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

from harness.claude_cli import PinError, harness_cwd, headless_env, pin_check
from harness.config import Config
from harness.jsonio import read_json, write_json

APPROVALS = "approved-settings"

EMPTY_MCP = '{"mcpServers": {}}'

INSTRUCTIONS = """Opening Claude Code on login {login}'s approval dir, {dir}.
  1. It opens in an empty folder: trust it (Yes).
  2. If it shows "Managed settings require approval", read the destination it lists. Choose
     "Yes, I trust these settings" only if you recognise it as your organization's.
  3. Type /exit.
"""


def approval_dir(data_dir: Path, login: str) -> Path:
    """Where a login's approval session keeps its config: <data_dir>/approved-settings/<login>/."""
    return Path(data_dir) / APPROVALS / login


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--login", required=True, help="the login whose organization's settings you approve")


def run(config: Config, args: argparse.Namespace, *, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        pinned: Callable[[], None] | None = None) -> int:
    login = config.logins.get(args.login)
    if login is None:
        return _refuse(f"unknown login {args.login!r}; configured: {', '.join(sorted(config.logins)) or 'none'}")
    if login.token_file is None:
        return _refuse(f"login {login.name!r} has no token_file. approve-settings is for token logins; a Keychain "
                       "login is a claude.ai login, which a Team or Enterprise organization's settings do not ask about")
    try:
        (pin_check(config) if pinned is None else pinned)()
    except PinError as exc:
        return _refuse(str(exc))
    try:
        env = headless_env(login)  # the allowlist, DISABLE_AUTOUPDATER and the login's token, read by path
    except (ValueError, OSError) as exc:
        return _refuse(str(exc))
    config_dir = approval_dir(config.data_dir, login.name)
    _prepare(Path(login.config_dir), config_dir)
    env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    argv = [str(config.claude_bin), "--setting-sources", "user", "--tools", "",
            "--strict-mcp-config", "--mcp-config", EMPTY_MCP]
    print(INSTRUCTIONS.format(login=login.name, dir=config_dir), flush=True)
    with harness_cwd(config.data_dir, "approve-") as cwd:
        code = runner(argv, env=env, cwd=cwd).returncode
    cached = sorted(p.name for p in config_dir.iterdir() if p.name.startswith("remote-settings"))
    print(f"approve-settings: {config_dir} holds {', '.join(cached) or 'no cached settings'}")
    return 0 if code == 0 else 1


def _prepare(login_dir: Path, config_dir: Path) -> None:
    from harness.launch import CLAUDE_JSON_KEYS  # launch is heavy; only this command needs it

    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(config_dir, 0o700)
    if not (config_dir / ".claude.json").exists():
        real = read_json(login_dir / ".claude.json")  # a broken file reads as {}: onboarding shows, nothing leaks
        write_json(config_dir / ".claude.json", {**{k: real[k] for k in CLAUDE_JSON_KEYS if k in real}, "autoUpdates": False})


def _refuse(message: str) -> int:
    print(f"approve-settings: refused: {message}", file=sys.stderr)
    return 2
