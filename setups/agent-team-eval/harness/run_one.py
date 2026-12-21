"""`run-one`: run one architecture on one task, start to finish, in the foreground.

It checks the login may see the task, makes the checkout and run dir, starts the session
in tmux, watches it until it ends, and prints where the run dir is. Use it for a smoke test
before a round; the nightly loop uses the same steps.

Rounds are attended (ADR 0004): it prints one line per run event as it happens (`event_line`:
started, blocked, stuck, held, finished, and alert when a disallowed tool ran), each with
the tmux command that attaches to the run, so the owner, or a supervising session's
Monitor on this output, sees the round live.
"""

from __future__ import annotations

import argparse
import dataclasses
import secrets
import shutil
import sys
from pathlib import Path

from harness import held, notify, sandbox
from harness.boundary import BoundaryError
from harness.tools import ToolsError
from harness.checkout import CheckoutError
from harness.config import Config
from harness.jsonio import read_json
from harness.tasks import ID_PATTERN, TaskError, load_task_file
from harness.launch import (
    BriefError,
    Tmux,
    TmuxSession,
    attach_command,
    build_plan,
    run_socket,
    prepare_run,
    start_run,
    write_status,
)
from harness.watch import watch_run

ARCHITECTURES_DIR = Path(__file__).resolve().parent.parent / "architectures"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--task", required=True, help="path to a task.json")
    parser.add_argument("--architecture", required=True, help="architecture dir name, such as a-solo")
    parser.add_argument("--login", required=True, help="a login name from the config")
    parser.add_argument("--run-id", help="default: r-<8 random hex digits>")
    parser.add_argument("--architectures-dir", default=str(ARCHITECTURES_DIR), help=argparse.SUPPRESS)
    parser.add_argument("--tmux-socket", help="run on a separate tmux server (tmux -L NAME); default: config tmux_socket")
    parser.add_argument("--poll-seconds", type=float, help="how often the watcher checks the run dir; default: config poll_seconds")
    parser.add_argument("--round-id", help="the round this run belongs to, written into status.json (the nightly loop sets it)")


def run(config: Config, args: argparse.Namespace) -> int:
    login = config.logins.get(args.login)
    if login is None:
        return _refuse(f"no login {args.login!r} in {config.path}; logins: {', '.join(config.logins) or 'none'}")
    try:
        task = load_task_file(args.task)
    except (OSError, ValueError, TaskError) as exc:
        return _refuse(f"cannot read task {args.task}: {exc}")
    architecture_dir = Path(args.architectures_dir) / args.architecture
    if not architecture_dir.is_dir():
        return _refuse(f"no architecture {args.architecture!r} in {args.architectures_dir}")
    run_id = args.run_id or new_run_id()

    try:
        plan = build_plan(config, login, task, architecture_dir, run_id)
    except (BoundaryError, BriefError, ToolsError, ValueError) as exc:  # ToolsError: an agent that grants Bash
        return _refuse(str(exc))
    socket = run_socket(args.tmux_socket or config.tmux_socket, run_id)  # the run's own tmux server
    plan = dataclasses.replace(plan, tmux_socket=socket)
    poll_seconds = args.poll_seconds if args.poll_seconds is not None else config.poll_seconds
    try:
        prepare_run(plan)
        if args.round_id:
            write_status(plan.run_dir, round_id=args.round_id)
    except (CheckoutError, FileExistsError) as exc:
        if plan.run_dir.is_dir() and not isinstance(exc, FileExistsError):
            write_status(plan.run_dir, run_id=run_id, status="failed", reason=f"could not prepare: {exc}")
        if not isinstance(exc, FileExistsError):  # an existing run dir is another run's: leave its files alone
            cleanup_launch(plan)
        print(f"run {run_id}: could not prepare: {exc}", file=sys.stderr)
        return 1

    tmux = Tmux(socket)
    try:
        started_at = start_run(plan, tmux)
    except RuntimeError as exc:
        write_status(plan.run_dir, status="failed", reason=f"launch failed: {exc}")
        cleanup_launch(plan)
        print(f"run {run_id}: launch failed: {exc}", file=sys.stderr)
        return 1
    attach = attach_command(socket, plan.session)
    say = lambda kind, detail: print(event_line(kind, run_id, detail, attach), flush=True)  # noqa: E731
    say("started", f"{plan.architecture} on task {task.id}, login {login.name}")

    status = watch_run(
        plan,
        TmuxSession(tmux, plan.session, profile=plan.profile_path),
        started_at=started_at,
        poll_seconds=poll_seconds,
        stuck_minutes=config.stuck_minutes,
        idle_minutes=config.idle_minutes,
        identity=run_identity(config, plan, args.round_id),
        on_event=lambda event: say(*describe(event)),
    )
    detail = status.get("reason") or "; ".join(status.get("errors", [])[:3])
    if run_id in held.held(config.data_dir):
        say("held", detail)
    say("finished", f"{status['status']}{': ' + detail if detail else ''}")
    if status.get("disallowed_tools"):
        say("alert", f"a disallowed tool ran: {', '.join(status['disallowed_tools'])}; the run failed")
        if args.round_id:
            notify.disallowed_tool(config, args.round_id, run_id, list(status["disallowed_tools"]))
    print(f"run dir: {plan.run_dir}")
    return 0 if status["status"] == "done" else 1


def event_line(kind: str, run_id: str, detail: str, attach: str) -> str:
    """One line per run event, for the owner watching an attended round (or a Monitor on its
    output): `ate <kind> <run id>: <detail> | <tmux attach command>`. Kinds: started,
    blocked, stuck, held, finished, alert."""
    detail = " ".join(str(detail).split())[:300]
    return f"ate {kind} {run_id}: {detail} | {attach}"


def describe(event: dict) -> tuple[str, str]:
    """(kind, detail) of a watcher event for `event_line`."""
    kind = str(event.get("kind"))
    if kind == "blocked":
        if event.get("source") == "audit":
            return kind, f"{event.get('tool')} {event.get('outcome')} (transcript audit)"
        return kind, f"{event.get('tool')} refused by the guard ({event.get('rule')})"
    return kind, str(event.get("source") or "")


def run_identity(config: Config, plan, round_id: str | None) -> dict:
    """The values the finish writes into status.json, from the harness, never from the run
    dir: the plan's run_id, task_id, architecture and login, and the round's id and seed
    (from rounds/<round-id>/state.json, which no run can write)."""
    identity = {"run_id": plan.run_id, "task_id": plan.task.id, "architecture": plan.architecture, "login": plan.login}
    if round_id:
        identity["round_id"] = round_id
        if ID_PATTERN.match(round_id):
            seed = read_json(Path(config.data_dir) / "rounds" / round_id / "state.json").get("seed")
            if seed is not None:
                identity["seed"] = seed
    return identity


def cleanup_launch(plan) -> None:
    """What prepare_run made outside the run dir, for a run that never started."""
    shutil.rmtree(plan.gh_config_dir, ignore_errors=True)
    if plan.login_config_dir is not None and plan.config_dir != plan.login_config_dir:
        shutil.rmtree(plan.config_dir, ignore_errors=True)  # the run's config copy
    sandbox.remove_profile(plan.profile_path)


def new_run_id() -> str:
    """An opaque run id. The architecture never appears in a path or name a run can see."""
    return f"r-{secrets.token_hex(4)}"


def _refuse(message: str) -> int:
    print(f"run-one: refused: {message}", file=sys.stderr)
    return 2
