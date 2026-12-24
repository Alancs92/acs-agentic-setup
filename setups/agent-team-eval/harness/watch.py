"""Watch one running run until it ends, then close it and save what it left (R1, R2).

The watcher decides from files in the run dir. It reads the screen for one thing only:
the startup dialogs (folder trust, managed settings). Each poll, in this order:

  1. A `stuck` event (a second interruption): the run is `stuck`.
  2. result.json valid against the schema: `done`. Not valid, and still not valid after
     `settle_seconds` (the agent may be mid-write): `invalid-output`.
  3. Startup: until the first hook fires, for at most `dialog_seconds` (90), capture the
     screen. If it shows the folder trust dialog ("Yes, I trust this folder"; the default
     is "No, exit"), move to "Yes" and press Enter, and record a `startup-dialog` event.
     Every run gets this dialog (each checkout is a new folder), so it is not an
     interruption. If the dialog is still there 15 s later, try again. If the screen shows
     the managed settings dialog instead ("Managed settings require approval"), press
     nothing: the run is `failed` at once, with `startup_dialog` and a reason that says to
     approve the settings with `approve-settings` for the login (MANAGED_SETTINGS_DIALOG).
  4. A `prompt` notification (a permission or input prompt) not yet handled: press Escape,
     type the auto-reply and Enter, and record an interruption (source prompt). If the run
     already had one: `stuck`. `idle` notifications are only recorded.
  5. Waiting for a person: the last `stop` event's session has made no tool call and got no
     prompt since that stop, and no transcript of the run (lead, subagents, teammates) has
     grown for `idle_minutes`. A lead that stops while its teammates work is not waiting:
     their transcripts grow. The first time, type the auto-reply and Enter into the
     session and record an interruption (source stop). If the run already had one: `stuck`.
     Teammates share the lead's session id in hook payloads, so `activity/<session>` mixes
     the lead and its teammates. That is fine here; it cannot tell who made a call.
  6. `stuck_minutes` since launch: record stuck (source time-limit); the run is `stuck`.
  7. The session has ended with no result: `failed`.
  8. No hook has fired `startup_minutes` after launch: `failed` (a startup dialog the
     watcher does not know holds the session; see pane.txt).

Interruptions are counted in one place, `events.count_interruption`, shared with the hooks.
A key press or reply to a session that has just ended is dropped; the next poll sees it end.

Then it finishes, in this order:

  1. Captures the screen unless done.
  2. If result.json appeared (done or invalid-output), types `/exit` and waits until the
     claude process has ended, or no transcript has grown for 2 x poll_seconds (at least
     1 s), or 60 s have passed. Claude Code writes its closing message after result.json.
  3. Kills the session and waits, at most 10 s, for the claude process to end: it still
     writes on its way out. Then kills every process of the run (its own tmux server, the
     pane's descendants and process group, and every process under the run's sandbox
     profile; see sandbox.RunProcesses) and confirms they are gone, up to REAP_ATTEMPTS
     times. If any survive, the run is `failed` and held (harness/held.py): its final status
     goes to <data_dir>/survivors/<run-id>.json, nothing in the run dir is written or
     deleted (a survivor could still swap it for a link), and the checkout, config copy and
     profile stay until a loop start can kill them. The finish ends there.
     Otherwise it opens the run dir once, without following a link, and does every write and
     delete below relative to that fd. If the run dir is no longer a real folder (the run
     swapped it for a link), the link is removed, never followed, and the run is `failed`.
     Only now is a valid result.json rewritten (with `architecture`).
  4. Deletes every HARNESS_FILES entry the run left in its run dir (judgement.json,
     metrics.json, pane.txt, transcripts/, ...): the run can write its run dir, and nothing
     it wrote may pass for the harness's own. Then saves the screen (pane.txt).
  5. Copies the transcripts into <run dir>/transcripts/ and deletes the run's own project
     folder under the login's projects/. A write after the delete would make the folder
     again and drop the last message from the token count.
  6. Writes metrics.json, deletes the checkout, the run's gh config dir, config copy,
     sandbox profile, $TMPDIR (<run dir>/tmp) and agent-team state (and the login's teams/
     and tasks/ folders if they are empty), and writes
     status.json whole: run_id, task_id, architecture, login, round_id and seed come from
     the harness (the plan and `identity`), never from the status.json on disk.
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping, Protocol

from harness import held, sandbox, tools
from harness.checkout import remove_checkout
from harness.hooks import events
from harness.jsonio import exists_at, make_dir_at, open_dir, remove_at, write_bytes_at, write_json_at
from harness.launch import RUN_TMP, TEAM_ARCHITECTURES
from harness.metrics import DEFAULT_LOCATORS, Locator, compute_metrics, locate_transcripts, project_slug
from harness.result import check_result


@dataclass(frozen=True)
class RunTarget:
    """What the watcher needs to know about a run. A LaunchPlan has the same fields."""

    run_id: str
    architecture: str
    run_dir: Path
    checkout: Path
    config_dir: Path
    agents: tuple[str, ...] = ()  # the architecture's agent names: the audit's guard re-check


class Session(Protocol):
    def alive(self) -> bool: ...  # the tmux session is there
    def exited(self) -> bool: ...  # the claude process in its pane has ended
    def send_reply(self, text: str) -> None: ...  # type the text, then Enter
    def press(self, *keys: str) -> None: ...  # named keys, such as Down, Enter, Escape
    def request_exit(self) -> None: ...  # type /exit, then Enter
    def capture(self) -> str: ...
    def kill(self) -> None: ...
    def reap(self) -> list[int]: ...  # kill every process of the run; return the pids still alive


TRUST_DIALOG = "Yes, I trust this folder"
"""Text of the folder trust dialog's accept option (Claude Code 2.1.352, seen in the smoke test)."""
MANAGED_SETTINGS_DIALOG = "Managed settings require approval"
"""Title of the dialog that asks to approve the organization's managed settings (env that
redirects telemetry). It shows when the config dir holds no approval of their current values
(Claude Code 2.1.354, smoke run r-39f0dcc3). The owner approves once per login with
`approve-settings` (harness/approve_settings.py). The watcher never answers it: the run fails at
once and says so."""
MANAGED_SETTINGS = "managed-settings"  # status.json's startup_dialog for it (run_one.finished_detail names it)
MANAGED_SETTINGS_REASON = ("a startup dialog asks to approve the organization's managed settings: runs on this login "
                           "have no approval of their current values; run approve-settings for the login once and "
                           "approve them, then run again (see pane.txt)")
_CURSOR = "❯"
STARTUP_DIALOG = "startup-dialog"
_DIALOG_RETRY_SECONDS = 15
EXIT_WAIT_SECONDS = 60  # longest wait for claude to exit after result.json
EXIT_IDLE_SECONDS = 30  # with no Stop event, the lead's turn counts as over after this long with no transcript growth
KILL_WAIT_SECONDS = 10  # longest wait for claude to end after the session is killed
REAP_ATTEMPTS = 3  # kills of every process of the run (each confirms for up to 5 s) before the run is held
TRANSCRIPTS = "transcripts"

HARNESS_FILES = ("judgement.json", "metrics.json", "pane.txt", "transcripts",
                 "metrics.json.tmp", "pane.txt.tmp", "status.json.tmp", "result.json.tmp")
"""Run-dir entries only the harness writes after a run (and the temporary names its atomic
writes use). The finish deletes each one the run may have left before writing its own, so
nothing the run planted is taken for the harness's. status.json is not deleted: it is
rewritten whole from the run's identity (see `_finish`)."""


def watch_run(
    run: RunTarget,
    session: Session,
    *,
    started_at: float,
    poll_seconds: float = 5.0,
    stuck_minutes: float = 45,
    startup_minutes: float = 5,
    idle_minutes: float = 3,
    settle_seconds: float = 10.0,
    dialog_seconds: float = 90,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    locators: Iterable[Locator] = DEFAULT_LOCATORS,
    home: Path | None = None,
    identity: Mapping[str, object] | None = None,
    on_event: Callable[[dict], None] | None = None,
) -> dict:
    """Poll until the run ends; finish it; return its status.json content.

    `identity` holds the round plan's own values for the run (run_id, task_id,
    architecture, login, round_id, seed); the finish writes them into status.json over
    whatever the run left there. `on_event` (attended rounds) gets each `blocked` and
    `stuck` event once, as the watcher first sees it, and the audit's events at the finish."""
    run_dir = Path(run.run_dir)
    result_path = run_dir / "result.json"
    invalid_since: float | None = None
    reported = 0  # events already passed to on_event

    def report(run_events: list[dict]) -> None:
        nonlocal reported
        if on_event is not None:
            for event in run_events[reported:]:
                if event.get("kind") in REPORTED_EVENTS:
                    _call_quietly(on_event, event)
        reported = max(reported, len(run_events))

    def finish(status: str, now: float, result_at: float | None = None, result: dict | None = None, **fields) -> dict:
        report(events.read(run_dir))
        final = _finish(run, session, status, started_at=started_at, ended_at=now, locators=locators, home=home,
                        poll_seconds=poll_seconds, clock=clock, sleep=sleep, result_at=result_at,
                        identity=identity, result=result, **fields)
        if on_event is not None:  # the audit's events (the log may have been replaced: match by source)
            for event in events.read(run_dir):
                if event.get("source") == "audit":
                    _call_quietly(on_event, event)
        return final

    while True:
        now = clock()
        run_events = events.read(run_dir)
        report(run_events)

        stuck = next((e for e in run_events if e.get("kind") == "stuck"), None)
        if stuck:
            return finish("stuck", now, reason=f"stuck: {stuck.get('source', 'unknown')}")

        if result_path.exists():
            check = check_result(result_path, architecture=run.architecture)
            if check.valid:
                written_at = _mtime(result_path, now)  # before the finish rewrites it
                return finish("done", now, result_at=written_at, result=check.data)
            invalid_since = now if invalid_since is None else invalid_since
            if now - invalid_since >= settle_seconds:
                return finish("invalid-output", now, errors=check.errors, error_paths=check.error_paths)

        hooks_fired = any(e.get("kind") != STARTUP_DIALOG for e in run_events)
        if not hooks_fired and now - started_at < dialog_seconds:
            if _accept_trust_dialog(run_dir, run_events, session, now) == MANAGED_SETTINGS:
                return finish("failed", now, startup_dialog=MANAGED_SETTINGS, reason=MANAGED_SETTINGS_REASON)

        for prompt in _unhandled_prompts(run_events):
            outcome = events.count_interruption(run_dir, "prompt", prompt.get("session_id"), ref=prompt.get("ts"), now=now)
            if outcome != "interruption":
                return finish("stuck", now, reason="stuck: a permission or input prompt after an earlier interruption")
            _deliver(session, "Escape", reply=True)

        quiet_since = _waiting_since(run, run_events, locators)
        if quiet_since is not None and now - quiet_since >= idle_minutes * 60:
            last_stop = [e for e in run_events if e.get("kind") == "stop"][-1]
            outcome = events.count_interruption(run_dir, "stop", last_stop.get("session_id"), ref=last_stop.get("ts"), now=now)
            if outcome != "interruption":
                return finish("stuck", now, reason="stuck: waited for someone a second time")
            _deliver(session, reply=True)
            continue

        elapsed = now - started_at
        if elapsed >= stuck_minutes * 60:
            events.append(run_dir, {"kind": "stuck", "source": "time-limit"}, now=now)
            return finish("stuck", now, reason=f"stuck: no result after {stuck_minutes:g} minutes")

        if not session.alive():
            if result_path.exists():  # possibly written just before the session ended; no one will fix it now
                check = check_result(result_path, architecture=run.architecture)
                if check.valid:
                    return finish("done", now, result=check.data)
                return finish("invalid-output", now, errors=check.errors, error_paths=check.error_paths)
            return finish("failed", now, reason="the session ended without a result")

        if not hooks_fired and elapsed >= startup_minutes * 60:
            return finish(
                "failed",
                now,
                reason=f"no hook fired in the first {startup_minutes:g} minutes: a startup dialog may hold "
                "the session (see pane.txt)",
            )
        sleep(poll_seconds)


REPORTED_EVENTS = ("blocked", "stuck")
"""Event kinds an attended round prints as they happen (`on_event`)."""


def _call_quietly(callback: Callable[[dict], None], event: dict) -> None:
    """A broken printer must not stop the watch."""
    try:
        callback(event)
    except Exception:
        pass


def _waiting_since(run, run_events: list[dict], locators) -> float | None:
    """If the run looks like it waits for a person, return when it went quiet; else None."""
    stops = [e for e in run_events if e.get("kind") == "stop" and isinstance(e.get("ts"), (int, float))]
    if not stops:
        return None
    last_stop = stops[-1]
    resumed = events.activity_at(run.run_dir, last_stop.get("session_id"))
    if resumed is not None and resumed > last_stop["ts"]:
        return None  # the session made a tool call or got a prompt after it stopped
    marks = [last_stop["ts"]]
    marks += [e["ts"] for e in run_events if e.get("kind") == "interruption" and e.get("source") == "stop"]
    for path in locate_transcripts(run, locators):
        try:
            marks.append(path.stat().st_mtime)
        except FileNotFoundError:
            pass
    return max(marks)


def _accept_trust_dialog(run_dir: Path, run_events: list[dict], session: Session, now: float) -> str | None:
    """If the screen shows the folder trust dialog, choose "Yes" and record it. Returns the
    startup dialog seen: "trust", MANAGED_SETTINGS (answered by no one: no key is pressed) or None."""
    last = max((e["ts"] for e in run_events if e.get("kind") == STARTUP_DIALOG and isinstance(e.get("ts"), (int, float))), default=None)
    if last is not None and now - last < _DIALOG_RETRY_SECONDS:
        return None
    try:
        screen = session.capture()
    except Exception:  # the screen is a hint; a failed capture just means no dialog seen
        return None
    if MANAGED_SETTINGS_DIALOG in screen:
        return MANAGED_SETTINGS
    lines = [line for line in screen.splitlines() if TRUST_DIALOG in line]
    if not lines:
        return None
    keys = ("Enter",) if _CURSOR in lines[0] else ("Down", "Enter")
    if _deliver(session, *keys):
        events.append(run_dir, {"kind": STARTUP_DIALOG, "dialog": "trust", "keys": list(keys)}, now=now)
    return "trust"


def _unhandled_prompts(run_events: list[dict]) -> list[dict]:
    """`prompt` notifications no interruption or stuck event refers to yet."""
    handled = {e.get("ref") for e in run_events if e.get("kind") in ("interruption", "stuck") and e.get("source") == "prompt"}
    return [e for e in run_events if e.get("kind") == "notification" and e.get("type") == "prompt" and e.get("ts") not in handled]


def _deliver(session: Session, *keys: str, reply: bool = False) -> bool:
    """Press `keys`, then type the auto-reply if `reply`. False if the session has gone."""
    try:
        if keys:
            session.press(*keys)
        if reply:
            session.send_reply(events.AUTO_REPLY)
    except (RuntimeError, OSError):  # tmux failed: the session ended between polls; the next poll sees it
        return False
    return True


def _finish(run, session: Session, status: str, *, started_at, ended_at, locators, home, poll_seconds,
            clock, sleep, result_at: float | None = None, identity: Mapping[str, object] | None = None,
            result: dict | None = None, **fields) -> dict:
    run_dir = Path(run.run_dir)
    screen = None
    if status != "done":
        try:
            screen = session.capture()
        except Exception as exc:  # the screen is a diagnostic; never fail the finish on it
            screen = f"(could not capture the screen: {exc})\n"
    step = min(poll_seconds, 1.0)
    if (run_dir / "result.json").exists():
        if result_at is None:
            result_at = _mtime(run_dir / "result.json", clock())
        _let_claude_exit(run, session, locators, result_at=result_at, quiet_seconds=max(2 * poll_seconds, 1.0),
                         step=step, clock=clock, sleep=sleep)
    session.kill()
    deadline = clock() + KILL_WAIT_SECONDS
    while not session.exited() and clock() < deadline:
        sleep(step)
    survivors = session.reap()  # every process of the run, wherever it went
    for _ in range(REAP_ATTEMPTS - 1):
        if not survivors:
            break
        sleep(step)
        survivors = session.reap()
    if survivors:
        # A survivor can still write the run dir: write and delete nothing there, and keep the
        # checkout, config copy and profile (it marks them) for the next loop start (held.py).
        final = dict(sorted({
            **run_identity(run, identity), **fields, "status": "failed", "started_at": started_at,
            "ended_at": ended_at, "review_md": False,
            "reason": f"processes of the run survived {REAP_ATTEMPTS} kills (pids {', '.join(map(str, survivors))}); "
                      "the run dir was left as it was, and each loop start tries the kill again",
        }.items()))
        held.hold(run_dir.parent.parent, run.run_id, final)
        return final

    # No process of the run is left. Every write and delete below is relative to one fd on
    # the run dir, opened without following a link (jsonio.open_dir).
    try:
        run_fd = open_dir(run_dir)
    except OSError:
        _replace_link(run_dir)
        status, result = "failed", None
        fields = {**fields, "reason": "the run dir was replaced by a link or another file; nothing in it was followed"}
        run_fd = open_dir(run_dir)
    try:
        _remove_harness_files(run_fd)
        if result is not None:
            write_json_at(run_fd, "result.json", result)
        if screen is not None:
            write_bytes_at(run_fd, "pane.txt", screen.encode())
        files, ran, incomplete = _audit_tools(run, locators, run_fd, now=ended_at)
        if incomplete:  # the audit cannot vouch for the run: it fails (review 5, S2)
            status = "failed"
            audit = f"{incomplete} (ADR 0004); check the transcripts by hand"
            # After the reason the run ended with, never in its place: a launch a startup dialog
            # held has no transcript, and the dialog is the cause (smoke run r-39f0dcc3).
            fields = {**fields, "audit_incomplete": True,
                      "reason": f"{fields['reason']}; {audit}" if fields.get("reason") else audit}
        if ran:  # a tool outside the run's set ran: the run fails, whatever it wrote (ADR 0004)
            status = "failed"
            ran = list(dict.fromkeys(tools.safe_tool(name) for name in ran))  # the model names tools (review 5, B2)
            fields = {**fields, "disallowed_tools": ran,
                      "reason": f"a tool call outside the run's limits ran: {', '.join(ran)} (ADR 0004); check the transcripts"}
        _remove_project_folder(run)
        metrics = {
            "run_id": run.run_id,
            "architecture": run.architecture,
            **compute_metrics(run_dir, files, started_at=started_at, ended_at=ended_at,
                              team=run.architecture in TEAM_ARCHITECTURES),
        }
        write_json_at(run_fd, "metrics.json", dict(sorted(metrics.items())))

        remove_checkout(run.checkout)
        gh_config_dir = getattr(run, "gh_config_dir", None)  # a LaunchPlan has one; a bare RunTarget does not
        if gh_config_dir is not None:
            shutil.rmtree(gh_config_dir, ignore_errors=True)
        profile = getattr(run, "profile_path", None)
        if profile is not None:
            sandbox.remove_profile(profile)
        _remove_team_state(run)
        login_config_dir = getattr(run, "login_config_dir", None)  # a LaunchPlan's config_dir is the run's copy
        if login_config_dir is not None and Path(run.config_dir) != Path(login_config_dir):
            shutil.rmtree(run.config_dir, ignore_errors=True)
        final = {
            **run_identity(run, identity),
            **fields,
            "status": status,
            "started_at": started_at,
            "ended_at": ended_at,
            "review_md": exists_at(run_fd, "review.md"),
        }
        final = dict(sorted(final.items()))
        remove_at(run_fd, RUN_TMP)  # the run's $TMPDIR
        write_json_at(run_fd, "status.json", final)  # whole: nothing is merged from the file on disk
    finally:
        os.close(run_fd)
    return final


def settle_held_run(run_dir: Path, final: dict) -> None:
    """Finish the run dir of a held run once none of its processes is left: delete the
    harness's files and the $TMPDIR a survivor may have left, and write `final` as its
    status.json. Relative to one fd on the run dir, never through a link."""
    try:
        run_fd = open_dir(run_dir)
    except OSError:
        _replace_link(Path(run_dir))
        run_fd = open_dir(run_dir)
    try:
        _remove_harness_files(run_fd)
        remove_at(run_fd, RUN_TMP)
        write_json_at(run_fd, "status.json", final)
    finally:
        os.close(run_fd)


def run_identity(run, identity: Mapping[str, object] | None = None) -> dict:
    """Who the run is, from the harness's own values: the run's plan (run_id, architecture,
    and a LaunchPlan's task_id, login and session), then `identity` on top (round_id, seed)."""
    found: dict[str, object] = {"run_id": run.run_id, "architecture": run.architecture}
    task = getattr(run, "task", None)
    if task is not None:
        found["task_id"] = task.id
    for name in ("login", "session"):
        if isinstance(getattr(run, name, None), str):
            found[name] = getattr(run, name)
    found.update({k: v for k, v in (identity or {}).items() if v is not None})
    return found


def _replace_link(path: Path) -> None:
    """Remove whatever is at `path` without following it, and make a new empty folder."""
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            os.unlink(path)
    except FileNotFoundError:
        pass
    path.mkdir(parents=True, exist_ok=True)


def _remove_harness_files(run_fd: int) -> None:
    """Delete every HARNESS_FILES entry the run left in its run dir (an fd). A link is
    removed, never followed."""
    for name in HARNESS_FILES:
        remove_at(run_fd, name)


def _let_claude_exit(run, session: Session, locators, *, result_at: float, quiet_seconds: float, step: float,
                     clock, sleep) -> str:
    """Let claude end on its own, within EXIT_WAIT_SECONDS. Return why the wait stopped:
    exited | quiet | cap.

    1. Wait for the lead's turn to end: a `stop` event at or after result.json was written,
       or EXIT_IDLE_SECONDS with no transcript growth. /exit typed while the lead is still
       answering cuts its closing message (smoke 3). A teammate shares the lead's session id,
       so any `stop` counts.
    2. Type /exit, then wait for the process to end, or for quiet_seconds with no transcript
       growth (claude writes its last lines on the way out).
    At the cap the wait stops; the caller then kills the session.
    """
    deadline = clock() + EXIT_WAIT_SECONDS
    waiting_from = clock()
    while not (_stopped_since(run, result_at) or clock() - _last_growth(run, locators, waiting_from) >= EXIT_IDLE_SECONDS):
        if session.exited():
            return "exited"
        if clock() >= deadline:
            return "cap"
        sleep(step)
    if session.exited():
        return "exited"
    try:
        session.request_exit()
    except (RuntimeError, OSError):  # the session ended meanwhile
        return "exited"
    asked = clock()
    while True:
        if session.exited():
            return "exited"
        now = clock()
        if now >= deadline:
            return "cap"
        if now - _last_growth(run, locators, asked) >= quiet_seconds:
            return "quiet"
        sleep(step)


def _stopped_since(run, since: float) -> bool:
    """True if a `stop` event (a turn ended) was logged at or after `since`."""
    return any(
        e.get("kind") == "stop" and isinstance(e.get("ts"), (int, float)) and e["ts"] >= since
        for e in events.read(run.run_dir)
    )


def _last_growth(run, locators, floor: float) -> float:
    """The latest transcript write, or `floor` if none is later."""
    marks = [floor]
    for path in locate_transcripts(run, locators):
        try:
            marks.append(path.stat().st_mtime)
        except FileNotFoundError:
            pass
    return max(marks)


def _mtime(path: Path, default: float) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return default


def _copy_transcripts(run, files: list[Path], run_fd: int, copies: list[Path] | None = None) -> list[Path]:
    """Copy each file under <run dir>/transcripts/, keeping its place under the run's project
    dir. Written relative to the run dir's fd; returns the copies' paths (for reading), and
    appends each to `copies` as it goes. A source that is a link or anything but a plain file
    is never followed, and raises AuditError: a transcript left out is an audit left
    incomplete (review 6, S6)."""
    slug_root = (Path(run.config_dir) / "projects" / project_slug(run.checkout)).resolve()
    copies = [] if copies is None else copies
    for source in files:
        try:
            plain = stat.S_ISREG(os.lstat(source).st_mode)
        except OSError as exc:
            raise tools.AuditError(f"cannot copy transcript {source.name}: {type(exc).__name__}") from None
        if not plain:
            raise tools.AuditError(f"transcript {source.name} is not a plain file; it was not followed")
        resolved = source.resolve()
        if slug_root in resolved.parents:
            parts = resolved.relative_to(slug_root).parts
        else:
            parts = ("elsewhere", resolved.parent.name, resolved.name)
        folder_fd = make_dir_at(run_fd, TRANSCRIPTS)
        try:
            for name in parts[:-1]:
                inner = make_dir_at(folder_fd, name)
                os.close(folder_fd)
                folder_fd = inner
            write_bytes_at(folder_fd, parts[-1], source.read_bytes())
        finally:
            os.close(folder_fd)
        copies.append(Path(run.run_dir, TRANSCRIPTS, *parts))
    return copies


def _audit_tools(run, locators, run_fd: int, *, now: float) -> tuple[list[Path], list[str], str | None]:
    """Copy the run's transcripts into the run dir, then record each tool call outside what
    its transcript was offered, refused, a write outside the result files, or an Agent or
    SendMessage call the guard should have refused, as a `blocked` event (harness/tools.py
    `audit`). Return (the copies, the disallowed tools that ran, why the audit is incomplete
    or None). An architecture with no tool list allows nothing, so every call counts.

    It fails closed (review 5, S2; review 6, S6): an error while the transcripts are found or
    copied, a source that is not a plain file, no lead transcript, an agent the lead started
    with no transcript of its own, a transcript it cannot read, or any error while it writes
    its events makes the audit incomplete, and the run fails. A "Blocked" result counts as
    refused only when the guard's own event names the call."""
    try:
        lead_allowed = tools.offered(run.architecture, lead=True)
        agent_allowed = tools.offered(run.architecture, lead=False)
    except tools.ToolsError:
        lead_allowed = agent_allowed = frozenset()
    ran: list[str] = []
    files: list[Path] = []
    try:
        _copy_transcripts(run, locate_transcripts(run, locators), run_fd, files)
        if not any(Path(f).parent.name != "subagents" for f in files):
            raise tools.AuditError("no lead transcript was copied")
        missing = tools.missing_agent_transcripts(files)
        if missing:
            raise tools.AuditError(f"no transcript for {len(missing)} started agent(s)")
        guard = {e["tool_use_id"] for e in events.read_at(run_fd)
                 if e.get("kind") == "blocked" and e.get("source") != "audit" and isinstance(e.get("tool_use_id"), str)}
        found = tools.audit(files, lead_allowed, agent_allowed=agent_allowed, guard_refused=guard,
                            writable=tools.result_paths(Path(run.run_dir)),
                            guard_check=tools.guard_check(getattr(run, "agents", ())))
        ran = sorted({f["tool"] for f in found if f["outcome"] == "ran"})
        run_dir = Path(run.run_dir)
        for finding in found:
            where = Path(finding["file"])
            events.append_at(run_fd, {
                "kind": "blocked", "source": "audit", "rule": f"audit-{finding['outcome']}",
                "tool": tools.safe_tool(finding["tool"]), "outcome": finding["outcome"],
                "tool_use_id": finding["tool_use_id"], "detail": finding["detail"],
                "transcript": str(where.relative_to(run_dir)) if run_dir in where.parents else where.name,
            }, now=now)
    except Exception as exc:  # noqa: BLE001 - any failure here means the audit cannot vouch for the run
        why = str(exc) if isinstance(exc, tools.AuditError) else f"{type(exc).__name__} while copying or auditing"
        return files, ran, f"audit incomplete: {why}"
    return files, ran, None


def _remove_project_folder(run) -> None:
    """Delete the run's own folder under the login's projects/ (its transcripts are copied).
    Only that exact slug: the checkout path is unique to the run."""
    projects = Path(run.config_dir) / "projects"
    folder = projects / project_slug(run.checkout)
    if folder.parent == projects and len(folder.name) > 1:
        shutil.rmtree(folder, ignore_errors=True)


def _remove_team_state(run) -> None:
    """Delete the run's agent-team state under its own config dir (its throwaway copy).

    Claude Code names a team after the lead's session, `session-<first 8 characters>`, and
    keeps it in teams/ and tasks/. The lead's session id comes from the `session` events.
    Then the login's teams/ and tasks/ folders are removed if they are empty (Claude Code may
    have removed the team itself and left an empty teams/). A folder with anything in it is
    never touched.
    """
    names = {
        f"session-{e['session_id'][:8]}"
        for e in events.read(run.run_dir)
        if e.get("kind") == "session" and isinstance(e.get("session_id"), str) and e["session_id"]
    }
    # Only the run's own config dir: the names come from the run-written events.jsonl, so the
    # unsandboxed harness never deletes by them anywhere else (not in the owner's ~/.claude).
    root = Path(run.config_dir)
    for kind in ("teams", "tasks"):
        for name in names:
            folder = root / kind / name
            if "/" in name or name in (".", "..") or not folder.exists():
                continue
            shutil.rmtree(folder, ignore_errors=True)
    for kind in ("teams", "tasks"):  # Claude Code leaves these empty; rmdir never removes content
        try:
            (Path(run.config_dir) / kind).rmdir()
        except OSError:
            pass
