"""Tell the owner once: one alert-hub alert when a round ends, one when the loop stops (R9),
and one for each run whose processes could not be killed (a held run, harness/held.py).

All alerts are priority 2 (one push, never chased):

  round_end     dedupe key agent-team-eval-round-<round-id>; the body is the round's summary
  loop_stopped  dedupe key agent-team-eval-loop-<round-id>; the body says why it stopped
  run_held      dedupe key agent-team-eval-held-<run-id>; the body names the live pids
  disallowed_tool  dedupe key agent-team-eval-tool-<run-id>; a tool outside the run's set
                ran (ADR 0004); the body names the tools

`dedupe_key(kind, round_id)` gives the key as it is sent and recorded (a long one is cut
to the hub's 100 characters plus a hash). Use it to look an alert up; never rebuild it.

Each alert is recorded in rounds/<round-id>/alerts.json with its status. A `sent` alert is
never sent again, so running `report --alert` or the loop again is safe. With no [alerts]
hub_url in the config, nothing is sent: the alert is recorded as `skipped` (reason "not
configured"), which counts as done, so the round can finish. A configured send that fails
never raises and never stops the round: it is recorded as `unsent` with the error, and the
next run tries again. Bodies never hold a path: any word with a `/` in it is replaced.

The transport is pluggable: any callable that takes the alert payload and raises
NotifyError when it cannot send. The default, `hub_transport`, posts JSON to
`<hub_url>/api/alerts`. Its headers (the hub token) come from a helper command's standard
output; they are never logged, never written to a file and never put on a command line.

Settings come from the config's `[alerts]` table (harness.config.Alerts): hub_url (https
only, no default), category and sub (default Personal, Develop), and headers_command.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Literal

from harness.config import Alerts, Config
from harness.jsonio import read_json, write_json
from harness.tasks import ID_PATTERN

PRIORITY = 2
SOURCE = "agent-team-eval"
USER_AGENT = "agent-team-eval/1.0"  # the hub's CDN refuses urllib's default user agent
ALERTS_FILE = "alerts.json"
TITLE_MAX, BODY_MAX, KEY_MAX = 80, 500, 100

Transport = Callable[[dict], None]
"""Send one alert payload. Raise NotifyError if it was not sent."""

Outcome = Literal["sent", "already-sent", "skipped", "unsent"]
DONE = ("sent", "skipped")
"""Recorded statuses that need no further send: sent, or skipped because [alerts] is not configured."""


def dedupe_key(kind: Literal["round", "loop", "held", "tool"], round_id: str) -> str:
    """The dedupe key of a round's round-end (`round`) or loop-stopped (`loop`) alert, or of a
    held run's alert (`held`, keyed by the run id), as sent and as recorded in alerts.json."""
    return _fit_key(f"{SOURCE}-{kind}-{round_id}")


class NotifyError(Exception):
    """The alert was not sent. The message never holds the hub's headers."""


def round_end(config: Config, round_id: str, summary: str, *, transport: Transport | None = None) -> Outcome:
    """Send the round-end alert once. Never raises; see the module doc for the outcomes."""
    title = f"Agent team eval round {round_id} done"
    body = "\n".join(line for line in summary.splitlines() if line.strip() and not line.startswith("#"))
    return _send_once(config, round_id, dedupe_key("round", round_id), title, body, transport)


def loop_stopped(config: Config, round_id: str, reason: str, *, transport: Transport | None = None) -> Outcome:
    """Send the stopped-loop alert once (for example after 3 failed launches in a row). Never raises."""
    title = f"Agent team eval loop stopped, round {round_id}"
    body = f"The nightly loop stopped: {reason}. Check the round before the next night."
    return _send_once(config, round_id, dedupe_key("loop", round_id), title, body, transport)


def run_held(config: Config, round_id: str, run_id: str, reason: str, *, transport: Transport | None = None) -> Outcome:
    """Send the held-run alert once per run: processes of the run outlived its finish and
    could not be killed (harness/held.py). Recorded in the run's round. Never raises."""
    title = f"Agent team eval run {run_id} has live processes"
    body = (f"Run {run_id} of round {round_id} is held: {reason}. The loop tries the kill again after every "
            "run; check the processes if this alert repeats or the loop is not running.")
    return _send_once(config, round_id, dedupe_key("held", run_id), title, body, transport)


def disallowed_tool(config: Config, round_id: str, run_id: str, tools: list[str], *,
                    transport: Transport | None = None) -> Outcome:
    """Send the disallowed-tool alert once per run: a tool outside the run's set ran, so
    the run failed (harness/tools.py, ADR 0004). Recorded in the run's round. Never raises."""
    title = f"Agent team eval run {run_id} used a disallowed tool"
    body = (f"Run {run_id} of round {round_id} ran {', '.join(tools)}, which runs may not use. The run failed. "
            "Check its transcripts and how the tool got through before the next round.")
    return _send_once(config, round_id, dedupe_key("tool", run_id), title, body, transport)


def audit_incomplete(config: Config, round_id: str, run_id: str, *, transport: Transport | None = None) -> Outcome:
    """Send the incomplete-audit alert once per run: the finish could not read every
    transcript, so it cannot say no disallowed tool ran, and the run failed (review 5, S2)."""
    title = f"Agent team eval run {run_id}: the tool audit was incomplete"
    body = (f"The finish of run {run_id} in round {round_id} could not audit the run's tool calls, so the run "
            "failed. Check its transcripts by hand before the next round.")
    return _send_once(config, round_id, dedupe_key("audit", run_id), title, body, transport)


def hub_transport(settings: Alerts, *, urlopen=urllib.request.urlopen, timeout: float = 20) -> Transport:
    """POST each alert to `<hub_url>/api/alerts` with the helper's headers and a User-Agent."""
    if not settings.hub_url.startswith("https://"):
        raise NotifyError("set [alerts] hub_url to the hub's https URL in your config to send alerts")
    url = settings.hub_url + "/api/alerts"

    def send(payload: dict) -> None:
        headers = _helper_headers(settings.headers_command, timeout)
        headers["Content-Type"] = "application/json"
        headers["User-Agent"] = USER_AGENT
        request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            urlopen(request, timeout=timeout).read()
        except urllib.error.HTTPError as exc:
            detail = exc.read(200).decode(errors="replace") if exc.fp else ""
            raise NotifyError(f"alert-hub answered {exc.code}: {detail}") from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            raise NotifyError(f"cannot reach alert-hub: {type(exc).__name__}: {getattr(exc, 'reason', exc)}"[:300]) from None

    return send


def _helper_headers(command: Path, timeout: float) -> dict[str, str]:
    try:
        result = subprocess.run([str(command)], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotifyError(f"the alert headers helper {command} could not run: {type(exc).__name__}") from None
    if result.returncode != 0:
        raise NotifyError(f"the alert headers helper {command} exited with {result.returncode}")
    try:
        headers = json.loads(result.stdout)
    except json.JSONDecodeError:
        headers = None
    if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
        raise NotifyError(f"the alert headers helper {command} did not print a JSON object of strings")
    return headers


def _send_once(
    config: Config, round_id: str, dedupe_key: str, title: str, body: str, transport: Transport | None
) -> Outcome:
    if not ID_PATTERN.match(round_id or ""):
        return "unsent"  # not a round id the planner makes, so there is no round dir to record it in
    record_path = Path(config.data_dir) / "rounds" / round_id / ALERTS_FILE
    records = read_json(record_path)
    key = _fit_key(dedupe_key)
    if records.get(key, {}).get("status") == "sent":
        return "already-sent"
    payload = {
        "title": _fit(title, TITLE_MAX),
        "body": _fit(_no_paths(body), BODY_MAX),
        "priority": PRIORITY,
        "dedupe_key": key,
        "category": config.alerts.category,
        "sub": config.alerts.sub,
        "source": SOURCE,
    }
    entry = {"at": time.time(), "title": payload["title"], "priority": PRIORITY}
    if transport is None and not config.alerts.hub_url:
        entry.update(status="skipped", reason="not configured")
        records[key] = entry
        write_json(record_path, records)
        return "skipped"
    try:
        (transport or hub_transport(config.alerts))(payload)
    except NotifyError as exc:  # its messages never hold the hub's headers
        entry.update(status="unsent", error=str(exc)[:300])
    except Exception as exc:  # a broken transport must not stop the round; keep only its type
        entry.update(status="unsent", error=f"the transport failed: {type(exc).__name__}")
    else:
        entry["status"] = "sent"
    records[key] = entry
    write_json(record_path, records)
    return entry["status"]


def _no_paths(text: str) -> str:
    return re.sub(r"\S*/\S*", "[path]", text)


def _fit(text: str, limit: int) -> str:
    text = " ".join(text.split()) if limit == TITLE_MAX else text.strip()
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _fit_key(key: str) -> str:
    """Keys over the hub's 100 characters keep their start plus a hash, so they stay stable and distinct."""
    if len(key) <= KEY_MAX:
        return key
    digest = hashlib.sha256(key.encode()).hexdigest()[:10]
    return f"{key[: KEY_MAX - 11]}-{digest}"

