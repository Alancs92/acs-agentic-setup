"""Shared helpers for the harness's headless `claude -p` calls (the judge and the planter),
and for picking the login a task runs on (the round planner too).

`pick_login` returns the first login in the config that may see a data class now (R5,
D7). `reply_text` reads the answer out of what `claude -p --output-format json` prints.
That is one result object on most versions, and a list of every event on some (and with
`--verbose`), where the answer is the last item of type `result`. Both raise an error whose
message the caller wraps in its own.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping

from harness.boundary import effective_classes
from harness.config import Config, Login

ERROR_TEXT_LIMIT = 300  # characters of a reported error kept in the message

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"

HARNESS_CWD = "harness-cwd"
"""<data_dir>/harness-cwd/: where the judge, the quota probe and the planter work. Claude Code
reads CLAUDE.md (and settings) from its working dir and the folders above it, so that dir
must be one no run can write: the data dir is denied to every run's sandbox (ADR 0003)."""


@contextmanager
def harness_cwd(data_dir: Path, prefix: str) -> Iterator[Path]:
    """A fresh, empty, owner-only working dir under <data_dir>/harness-cwd/, removed after."""
    root = Path(data_dir) / HARNESS_CWD
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def headless_env(login: Login, unset: tuple[str, ...], source: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of a headless call on `login`: the harness's own, less `unset`, with
    the login's CLAUDE_CONFIG_DIR, and for a token_file login its token (a setup-token login
    has no Keychain item to fall back on). The token is never logged; an empty file is
    refused by path only."""
    source = os.environ if source is None else source
    env = {key: value for key, value in source.items() if key not in unset}
    env["CLAUDE_CONFIG_DIR"] = str(login.config_dir)
    if login.token_file is not None:
        token = Path(login.token_file).read_text().strip()
        if not token:
            raise ValueError(f"login {login.name!r}: token_file {login.token_file} is empty")
        env[TOKEN_ENV] = token
    return env


class NoLoginError(Exception):
    """No login in the config may see a data class. The message names the class."""


class ReplyError(Exception):
    """A `claude -p` reply has no usable answer. The message says why."""


def pick_login(config: Config, data_class: str) -> Login:
    """The first login in the config that may see `data_class` now: listed, and for a work
    class, with both checks recorded. Raises NoLoginError otherwise."""
    for login in config.logins.values():
        if data_class in effective_classes(login):
            return login
    raise NoLoginError(
        f"no login may see {data_class!r} data; list the class on a login "
        "(work classes also need ai_use_policy and training_off both true)"
    )


def reply_text(stdout: str) -> str:
    """The answer text of a `claude -p --output-format json` reply, in either shape.
    Raises ReplyError when the output is not that JSON, has no result, or reports an error."""
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        raise ReplyError("the output is not the JSON `--output-format json` gives") from None
    if isinstance(envelope, list):
        results = [item for item in envelope if isinstance(item, dict) and item.get("type") == "result"]
        if not results:
            raise ReplyError("the JSON output has no `result` item")
        envelope = results[-1]
    if not isinstance(envelope, dict):
        raise ReplyError("the output is not the JSON `--output-format json` gives")
    if envelope.get("is_error"):
        raise ReplyError(f"it reported an error: {str(envelope.get('result'))[:ERROR_TEXT_LIMIT]}")
    return str(envelope.get("result") or "")
