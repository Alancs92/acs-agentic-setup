"""Command line for the agent-team-eval harness.

Run it from setups/agent-team-eval/ as `python -m harness.cli <command>` or
`python harness/cli.py <command>`.

Every command gets `--config` and `--data-dir`, and `main` loads the config through
`load_config` before the command runs. So no command can start with a data directory
inside the repository (R3).

To add a command: write `add_arguments(parser)` (optional) and `run(config, args) -> int`
in its own module, then add one `Command(...)` line to COMMANDS below.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

if __package__ in (None, ""):  # run as a script: make `harness` importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from harness.boundary import effective_classes, missing_checks
from harness.config import CONFIG_ENV, DEFAULT_CONFIG_PATH, Config, ConfigError, load_config
from harness import build_tasks, tasks
from harness import run_one
from harness import judge, report
from harness import nightly
from harness import approve_settings

PROG = "agent-team-eval"


@dataclass(frozen=True)
class Command:
    name: str
    help: str
    run: Callable[[Config, argparse.Namespace], int]
    add_arguments: Callable[[argparse.ArgumentParser], None] | None = None


def check_config(config: Config, args: argparse.Namespace) -> int:
    print(f"config:   {config.path}")
    print(f"data dir: {config.data_dir} (outside the repository)")
    print(f"claude:   {config.claude_bin}  model {config.model}, effort {config.effort}")
    if not config.logins:
        print("logins:   none configured, so no task can run")
    for login in config.logins.values():
        may_see = effective_classes(login)
        allowed = ", ".join(c for c in login.classes if c in may_see) or "none"
        withheld = [c for c in login.classes if c not in may_see]
        note = f"; withheld: {', '.join(withheld)} (needs {' and '.join(missing_checks(login))})" if withheld else ""
        print(f"login {login.name}: {login.config_dir}; data classes: {allowed}{note}")
    return 0


COMMANDS: list[Command] = [
    Command("check-config", "Load the config, check the data directory and show each login's data classes.", check_config),
    Command("build-tasks", "Build a code-review task set (4 real, 2 planted) and save it as pending-approval.",
            build_tasks.run, build_tasks.add_arguments),
    Command("approve", "Approve a task set so rounds may run it.", tasks.run_approve, tasks.approve_arguments),
    Command("list-sets", "List the task sets in the data directory and their status.", tasks.run_list_sets),
    Command("run-one", "Run one architecture on one task in tmux, watch it to the end and save its metrics.",
            run_one.run, run_one.add_arguments),
    Command("judge", "Judge every run of a round blind against its task's known answer.", judge.run, judge.add_arguments),
    Command("report", "Write a round's scorecard and print its summary.", report.run, report.add_arguments),
    Command("nightly", "Run the next runs of a round until a quota cap, then judge and report when it ends.",
            nightly.run, nightly.add_arguments),
    Command("approve-settings", "Approve a token login's organization-managed settings once, for its runs.",
            approve_settings.run, approve_settings.add_arguments),
]


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        help=f"config file (default: ${CONFIG_ENV}, then {DEFAULT_CONFIG_PATH})",
    )
    common.add_argument("--data-dir", help="data directory; overrides data_dir in the config")

    parser = argparse.ArgumentParser(prog=PROG, description="Evaluate agent architectures on tasks with a known answer.")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    for command in COMMANDS:
        p = sub.add_parser(command.name, help=command.help, description=command.help, parents=[common])
        if command.add_arguments:
            command.add_arguments(p)
        p.set_defaults(_run=command.run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config, data_dir=args.data_dir)
    except ConfigError as exc:
        print(f"{PROG}: refused: {exc}", file=sys.stderr)
        return 2
    return args._run(config, args)


if __name__ == "__main__":
    sys.exit(main())
