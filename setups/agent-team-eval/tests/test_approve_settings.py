"""approve-settings: the owner approves a login's organization-managed settings once, in a
config dir kept for that login, logged in with the login's token as a run is (owner decision,
2026-12-25). Smoke runs r-39f0dcc3, r-9e607928 and r-359ade03 showed a token session never
uses the owner's own claude.ai approval."""

from __future__ import annotations

import argparse
import json
import subprocess
import types

import pytest

from harness import approve_settings
from harness.cli import build_parser
from harness.config import Login


@pytest.fixture
def setup(tmp_path):
    login_dir = tmp_path / "login"
    login_dir.mkdir()
    (login_dir / ".claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True, "theme": "dark", "oauthAccount": {"emailAddress": "owner@example.com"},
        "projects": {"/owner/repo": {}}, "userID": "u-1"}))
    token = tmp_path / "work.token"
    token.write_text("the-login-s-token\n")
    token.chmod(0o600)
    logins = {
        "work": Login(name="work", config_dir=login_dir, classes=("public", "work-code"), ai_use_policy=True,
                      training_off=True, token_file=token, keychain=False),
        "kc": Login(name="kc", config_dir=tmp_path / "kc", classes=("public",), ai_use_policy=False,
                    training_off=False, token_file=None, keychain=True),
    }
    config = types.SimpleNamespace(data_dir=tmp_path / "data", claude_bin=tmp_path / "bin" / "claude", logins=logins)
    calls = []

    def runner(argv, **kw):
        cwd = kw["cwd"]
        calls.append({"argv": argv, "env": kw["env"], "cwd": cwd, "cwd_entries": sorted(p.name for p in cwd.iterdir())})
        return subprocess.CompletedProcess(argv, 0)

    def run(login, **kw):
        options = dict(runner=runner, pinned=lambda: None)
        options.update(kw)
        return approve_settings.run(config, argparse.Namespace(login=login), **options)

    return types.SimpleNamespace(config=config, calls=calls, run=run, token=token, login_dir=login_dir)


def test_the_session_runs_the_pinned_claude_on_the_login_s_approval_dir_with_its_token(setup, capsys):
    assert setup.run("work") == 0

    [call] = setup.calls
    approvals = setup.config.data_dir / "approved-settings" / "work"
    assert approve_settings.approval_dir(setup.config.data_dir, "work") == approvals
    assert call["env"]["CLAUDE_CONFIG_DIR"] == str(approvals)
    assert oct(approvals.stat().st_mode & 0o777) == "0o700"
    assert call["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "the-login-s-token"
    assert call["env"]["DISABLE_AUTOUPDATER"] == "1"
    assert not any("the-login-s-token" in a for a in call["argv"])  # the token is never in an argv
    assert call["argv"][0] == str(setup.config.claude_bin)
    # As a run: user settings only (the approval dir has none), and no tools or MCP servers.
    argv = call["argv"]
    assert argv[argv.index("--setting-sources") + 1] == "user"
    assert argv[argv.index("--tools") + 1] == "" and "--strict-mcp-config" in argv
    assert call["cwd_entries"] == [] and str(call["cwd"]).startswith(str(setup.config.data_dir))
    assert "Managed settings require approval" in capsys.readouterr().out  # the owner is told what to look for


def test_the_approval_dir_starts_with_the_onboarding_keys_only(setup):
    setup.run("work")

    seeded = json.loads((setup.config.data_dir / "approved-settings" / "work" / ".claude.json").read_text())
    assert seeded == {"hasCompletedOnboarding": True, "theme": "dark", "autoUpdates": False}


def test_approving_again_keeps_what_claude_code_saved_in_the_approval_dir(setup):
    """After the organization changes its settings the owner approves again, in place."""
    approvals = setup.config.data_dir / "approved-settings" / "work"
    approvals.mkdir(parents=True)
    (approvals / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True, "saved": "by claude"}))
    (approvals / "remote-settings.json").write_text("{}")

    assert setup.run("work") == 0

    assert json.loads((approvals / ".claude.json").read_text())["saved"] == "by claude"
    assert (approvals / "remote-settings.json").exists()


@pytest.mark.parametrize("login, says", [
    ("kc", "token_file"),  # a Keychain login is a claude.ai login: the docs say its org's settings do not ask
    ("nobody", "unknown login"),
])
def test_a_login_without_a_token_file_or_unknown_is_refused_before_anything_is_made(setup, capsys, login, says):
    assert setup.run(login) == 2

    assert setup.calls == []
    assert says in capsys.readouterr().err
    assert not (setup.config.data_dir / "approved-settings").exists()


def test_an_empty_token_file_is_refused_by_path(setup, capsys):
    setup.token.write_text(" \n")

    assert setup.run("work") == 2

    assert setup.calls == [] and str(setup.token) in capsys.readouterr().err


def test_a_claude_that_is_not_the_pinned_version_is_refused(setup, capsys):
    from harness.claude_cli import PinError

    def pinned():
        raise PinError("claude is 2.1.400, the config pins 2.1.354")

    assert setup.run("work", pinned=pinned) == 2

    assert setup.calls == [] and "2.1.400" in capsys.readouterr().err


def test_a_session_that_fails_fails_the_command(setup):
    def runner(argv, **kw):
        return subprocess.CompletedProcess(argv, 1)

    assert setup.run("work", runner=runner) == 1


def test_the_command_is_on_the_cli():
    args = build_parser().parse_args(["approve-settings", "--login", "work"])

    assert args.login == "work" and args._run is approve_settings.run
