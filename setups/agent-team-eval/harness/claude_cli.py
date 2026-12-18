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

from harness.boundary import effective_classes
from harness.config import Config, Login

ERROR_TEXT_LIMIT = 300  # characters of a reported error kept in the message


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
