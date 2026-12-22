"""The shared helpers for headless `claude -p` calls: the login a call runs on (R5) and the
answer in its `--output-format json` reply. The judge, the planter and the round planner
use them."""

from __future__ import annotations

import json

import pytest

from harness.claude_cli import NoLoginError, ReplyError, headless_env, pick_login, reply_text
from harness.config import Login, load_config

TWO_LOGINS = """\
data_dir = "{data_dir}"

[logins.personal]
config_dir = "~/claude-personal"
classes = ["public", "personal", "work-code"]

[logins.work]
config_dir = "~/claude-work"
classes = ["public", "work-code"]

[logins.work.checks]
ai_use_policy = true
training_off = true
"""


def test_a_dict_shaped_reply_gives_its_result():
    assert reply_text(json.dumps({"type": "result", "is_error": False, "result": "the answer"})) == "the answer"


def test_a_list_shaped_reply_gives_the_last_result():
    events = [
        {"type": "system", "subtype": "init"},
        {"type": "result", "is_error": False, "result": "an earlier answer"},
        {"type": "assistant", "message": {}},
        {"type": "result", "is_error": False, "result": "the answer"},
        {"type": "system", "subtype": "after"},
    ]

    assert reply_text(json.dumps(events)) == "the answer"


def test_a_result_with_no_text_reads_as_empty():
    assert reply_text(json.dumps({"type": "result", "is_error": False, "result": None})) == ""


@pytest.mark.parametrize(
    "stdout, message",
    [
        ("not json", "--output-format json"),
        ('"a string"', "--output-format json"),
        (json.dumps([{"type": "system"}, "noise"]), "no `result`"),
        (json.dumps([]), "no `result`"),
    ],
)
def test_a_reply_that_is_not_the_json_envelope_is_refused(stdout, message):
    with pytest.raises(ReplyError, match=message):
        reply_text(stdout)


@pytest.mark.parametrize("shape", ["dict", "list"])
def test_an_error_reply_is_refused_with_its_text(shape):
    error = {"type": "result", "is_error": True, "result": "usage limit reached " + "x" * 500}
    stdout = json.dumps(error if shape == "dict" else [{"type": "system"}, error])

    with pytest.raises(ReplyError, match="reported an error: usage limit reached") as refused:
        reply_text(stdout)
    assert len(str(refused.value)) < 400


def test_the_first_login_that_may_see_the_class_is_picked(write_config):
    config = load_config(write_config(TWO_LOGINS))

    assert pick_login(config, "public").name == "personal"
    # personal lists work-code but lacks both checks, so the work login is picked (D7).
    assert pick_login(config, "work-code").name == "work"


@pytest.mark.parametrize("data_class", ["work-customer-data", "secret"])
def test_no_login_for_the_class_is_refused_with_the_class_named(write_config, data_class):
    config = load_config(write_config(TWO_LOGINS))

    with pytest.raises(NoLoginError, match=f"'{data_class}'") as refused:
        pick_login(config, data_class)
    assert "ai_use_policy" in str(refused.value)


def _login(tmp_path, token_text=None):
    token = None
    if token_text is not None:
        token = tmp_path / "login.token"
        token.write_text(token_text)
        token.chmod(0o600)
    return Login(name="l", config_dir=tmp_path / "cfg", classes=("public",), ai_use_policy=False,
                 training_off=False, token_file=token, keychain=token is None)


def test_a_headless_call_on_a_token_file_login_gets_that_login_s_token(tmp_path):
    env = headless_env(_login(tmp_path, "the-login-s\n"), ("CLAUDE_CODE_OAUTH_TOKEN",),
                       {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "the-harness-s"})

    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "the-login-s"
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg") and env["PATH"] == "/bin"


def test_a_headless_call_on_a_keychain_login_gets_no_token(tmp_path):
    env = headless_env(_login(tmp_path), ("CLAUDE_CODE_OAUTH_TOKEN",), {"CLAUDE_CODE_OAUTH_TOKEN": "the-harness-s"})

    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env


def test_an_empty_token_file_is_refused_without_its_value(tmp_path):
    with pytest.raises(ValueError, match="is empty") as refused:
        headless_env(_login(tmp_path, " \n"), (), {})
    assert str(tmp_path / "login.token") in str(refused.value)
