"""A run's cost and behaviour: wall-clock, tokens across every session, quota, interruptions (R7, R2).

Finding transcripts is pluggable. A locator takes the run (anything with `run_dir`,
`checkout` and `config_dir`) and returns transcript files:

  slug_dir_locator       every *.jsonl under <login CLAUDE_CONFIG_DIR>/projects/<slug>/,
                         where <slug> is the checkout path with each character that is not a
                         letter or digit turned into '-'. Every run has its own checkout, so
                         this dir holds only this run's sessions and their subagents/ files.
  session_event_locator  the transcript_path of every session the run's hooks saw, and the
                         <session>/ dir next to it. This catches teammate transcripts if they
                         are written somewhere else.

Tokens are summed once per message id: a streamed message is written as several lines that
repeat its id and usage.

`agents` is the number of transcript files: the lead, each subagent and each teammate has
its own. `sessions` counts distinct session ids, and teammates and subagents carry the
lead's, so `sessions` is 1 for a team run. Use `agents` to compare architectures.

`teammate_messages` counts the `<teammate-message ...>` blocks in the lead's user turns
that carry review content (Claude Code delivers each message a teammate sends the lead that
way; a teammate's own transcript, under `subagents/`, does not count). Review content means
a findings list or the word "finding": the teammates report a JSON list of findings, empty
if they found nothing. Protocol messages do not count: `teammate_id="system"` blocks, JSON
bodies with a `type` (idle_notification, shutdown_approved, teammate_terminated), and plain
acknowledgements such as "confirming shutdown". For a team run (`team=True`),
`team_degenerate` is true when the lead got no teammate message at all: the teammates'
work never reached it, so the run was a solo review, not a team result.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Iterable, Protocol

from harness.hooks import events
from harness.jsonio import read_jsonl

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
SNAPSHOTS_DIR = "quota-snapshots"
"""<data_dir>/quota-snapshots/<run-id>.jsonl: a run's status-line readings. Outside the run
dir, under the data dir the guard denies, so the run's own tools cannot read or write it."""
FUTURE_TOLERANCE_SECONDS = 60  # a snapshot stamped later than now plus this is forged
MAX_RESET_AHEAD = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}  # seconds a window's reset can lie ahead
_TEAMMATE_MESSAGE = re.compile(r"<teammate-message\b([^>]*)>(.*?)(?:</teammate-message>|$)", re.DOTALL)
_SYSTEM_SENDER = re.compile(r"""\bteammate_id=["']system["']""")
_REVIEW_CONTENT = re.compile(r"\[|\bfindings?\b", re.IGNORECASE)


class RunPaths(Protocol):
    run_dir: Path
    checkout: Path
    config_dir: Path


Locator = Callable[[RunPaths], list[Path]]


def project_slug(path: Path) -> str:
    """Claude Code's project dir name for a working directory (observed, not documented)."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(Path(path).resolve()))


def slug_dir_locator(run: RunPaths) -> list[Path]:
    root = Path(run.config_dir) / "projects" / project_slug(run.checkout)
    return sorted(root.rglob("*.jsonl")) if root.is_dir() else []


def session_event_locator(run: RunPaths) -> list[Path]:
    found: list[Path] = []
    for event in events.read(run.run_dir):
        path = event.get("transcript_path") if event.get("kind") == "session" else None
        if not isinstance(path, str) or not path.endswith(".jsonl"):
            continue
        transcript = Path(path)
        if transcript.is_file():
            found.append(transcript)
        side_dir = transcript.with_suffix("")
        if side_dir.is_dir():
            found.extend(sorted(side_dir.rglob("*.jsonl")))
    return found


DEFAULT_LOCATORS: tuple[Locator, ...] = (slug_dir_locator, session_event_locator)


def locate_transcripts(run: RunPaths, locators: Iterable[Locator] = DEFAULT_LOCATORS) -> list[Path]:
    """Every transcript file of the run, each once."""
    seen: dict[Path, Path] = {}
    for locate in locators:
        for path in locate(run):
            seen.setdefault(path.resolve(), path)
    return list(seen.values())


def snapshots_path(run_dir: Path) -> Path:
    """Where the status line of the run at <data_dir>/runs/<run-id> saves its readings."""
    run_dir = Path(run_dir)
    return run_dir.parent.parent / SNAPSHOTS_DIR / f"{run_dir.name}.jsonl"


def compute_metrics(
    run_dir: Path, transcripts: Iterable[Path], *, started_at: float, ended_at: float, team: bool = False,
    snapshots: Path | None = None, now: float | None = None,
) -> dict:
    """`snapshots` defaults to snapshots_path(run_dir); `now` (for checking them) to the
    current time: the status line may still write after `ended_at`, while claude exits."""
    usage_by_id: dict[str, dict[str, int]] = {}
    model_by_id: dict[str, str] = {}
    sessions: set[str] = set()
    files = teammate_messages = 0
    for path in transcripts:
        files += 1
        lead_file = Path(path).parent.name != "subagents"
        for record in read_jsonl(path):
            if isinstance(record.get("sessionId"), str):
                sessions.add(record["sessionId"])
            if lead_file:
                teammate_messages += _teammate_messages(record)
            message = record.get("message")
            if record.get("type") != "assistant" or not isinstance(message, dict):
                continue
            message_id, usage = message.get("id"), message.get("usage")
            if not isinstance(message_id, str) or not isinstance(usage, dict):
                continue
            current = usage_by_id.setdefault(message_id, dict.fromkeys(TOKEN_FIELDS, 0))
            for name in TOKEN_FIELDS:
                value = usage.get(name)
                if isinstance(value, int) and value > current[name]:
                    current[name] = value
            if isinstance(message.get("model"), str):
                model_by_id[message_id] = message["model"]

    run_events = events.read(run_dir)
    return {
        "wall_clock_seconds": round(ended_at - started_at, 3),
        "tokens": {name: sum(u[name] for u in usage_by_id.values()) for name in TOKEN_FIELDS},
        "messages": len(usage_by_id),
        "sessions": len(sessions),
        "agents": files,
        "transcript_files": files,
        "teammate_messages": teammate_messages,
        "team_degenerate": team and teammate_messages == 0,
        "by_model": dict(Counter(model_by_id.values())),
        "interruptions": sum(1 for e in run_events if e.get("kind") == "interruption"),
        "stuck": any(e.get("kind") == "stuck" for e in run_events),
        "blocked_calls": dict(Counter(str(e.get("rule")) for e in run_events if e.get("kind") == "blocked")),
        "quota": quota_delta(snapshots or snapshots_path(run_dir), now=time.time() if now is None else now),
    }


def valid_snapshot(record: dict, *, now: float) -> bool:
    """A status-line record that could be real: stamped no later than now + 60 s, every
    window's used percentage a number from 0 to 100, and its reset time (if any) a number at
    most 5 hours (five_hour) or 7 days (seven_day) after the stamp."""
    ts, limits = record.get("ts"), record.get("rate_limits")
    if not _is_number(ts) or ts > now + FUTURE_TOLERANCE_SECONDS or not isinstance(limits, dict) or not limits:
        return False
    for name, window in limits.items():
        if not isinstance(window, dict):
            return False
        used, resets_at = window.get("used_percentage"), window.get("resets_at")
        if used is not None and not (_is_number(used) and 0 <= used <= 100):
            return False
        if resets_at is not None and not (_is_number(resets_at) and resets_at <= ts + MAX_RESET_AHEAD.get(name, MAX_RESET_AHEAD["seven_day"])):
            return False
    return True


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def quota_delta(path: Path, *, now: float) -> dict | None:
    """Used percentage (0-100) per window at the first and last snapshot, and the change.

    Records that fail valid_snapshot are skipped. A window whose reset time moved during the
    run has no delta (`reset: true`). The first snapshot comes after the run's first model
    call, so the delta misses that one call.
    """
    snapshots = [s for s in read_jsonl(path) if valid_snapshot(s, now=now)]
    if not snapshots:
        return None
    first, last = snapshots[0]["rate_limits"], snapshots[-1]["rate_limits"]
    out = {}
    for window in ("five_hour", "seven_day"):
        a, b = first.get(window), last.get(window)
        if not isinstance(a, dict) or not isinstance(b, dict):
            continue
        start, end = a.get("used_percentage"), b.get("used_percentage")
        entry = {"start": start, "end": end}
        if a.get("resets_at") != b.get("resets_at"):
            entry.update(delta=None, reset=True)
        elif _is_number(start) and _is_number(end):
            entry["delta"] = round(end - start, 4)
        else:
            entry["delta"] = None
        out[window] = entry
    return out or None


def _teammate_messages(record: dict) -> int:
    """How many teammate messages with review content a user turn of the lead holds (one
    turn may carry several)."""
    message = record.get("message")
    if record.get("type") != "user" or not isinstance(message, dict):
        return 0
    content = message.get("content")
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        texts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    else:
        texts = []
    return sum(1 for text in texts for attrs, body in _TEAMMATE_MESSAGE.findall(text) if _is_review_content(attrs, body))


def _is_review_content(attrs: str, body: str) -> bool:
    if _SYSTEM_SENDER.search(attrs):
        return False
    body = body.strip()
    if body.startswith("{"):
        try:
            if isinstance(json.loads(body), dict):
                return False  # a protocol message: idle_notification, shutdown_*, ...
        except json.JSONDecodeError:
            pass
    return bool(_REVIEW_CONTENT.search(body))
