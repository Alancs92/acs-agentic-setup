# setups/agent-team-eval/

A harness that runs four agent architectures on the same tasks with a known answer, has a
blind judge score every run, and ranks the architectures on a scorecard. Task sets, runs and
full scorecards live outside the repo in `~/.local/share/agent-team-eval/`, because they hold
work content. `tests/test_docs.py` fails when a module or test file below has no row.

## Docs and setup

| File | What it covers |
|---|---|
| [`README.md`](README.md) | The setup: what it is and its commands, the safety boundary, install, every config key, task sets, architectures, running a round, the nightly loop, judging and the scorecard, status. |
| [`UBIQUITOUS_LANGUAGE.md`](UBIQUITOUS_LANGUAGE.md) | The glossary: run, round, night, task, task set, architecture, judge, finding and more. |
| [`docs/adr/`](docs/adr) | ADR 0001 (evaluation data outside the repo), ADR 0002 (interactive tmux runs), ADR 0003 (`sandbox-exec` run isolation) and ADR 0004 (attended, read-only runs). |
| [`config.example.toml`](config.example.toml) | Every config key with its default and a comment, placeholders only. Copy it to `~/.config/agent-team-eval/config.toml`. |
| [`pyproject.toml`](pyproject.toml), [`uv.lock`](uv.lock) | Python 3.11+, the one runtime dependency (`jsonschema`) and the pytest settings. |
| [`.gitignore`](.gitignore) | Ignores `.venv/`, `__pycache__/` and, as defence in depth next to the hook, evaluation data paths. |
| [`hooks/pre-commit`](hooks/pre-commit) | Rejects staged `tasks`/`runs` paths anywhere, `checkouts`/`rounds` paths in this setup, and any `*.diff` or `*.patch`. |
| [`hooks/install.sh`](hooks/install.sh) | Installs a shim for the hook; never overwrites a different hook. |

## Architectures

| File | What it covers |
|---|---|
| [`architectures/`](architectures) | The four architectures (D4): `a-solo`, `b-hub-and-spoke`, `c-team-generalists` and `d-team-specialists`. Each has a `brief.md` (the lead's prompt); B, C and D add `agents/*.md` helper or teammate definitions. |
| [`architectures/result.schema.json`](architectures/result.schema.json) | The `result.json` contract every run writes. |

## Harness modules

| File | What it covers |
|---|---|
| [`harness/cli.py`](harness/cli.py) | The command line and its command registry. Loads the config for every command. |
| [`harness/config.py`](harness/config.py) | The config loader. Refuses a data directory or notes directory inside any worktree of this repo. |
| [`harness/boundary.py`](harness/boundary.py) | Which data classes a login may see now, and the refusal that names the missing class. |
| [`harness/jsonio.py`](harness/jsonio.py) | JSON and JSON-lines reads that never raise (and one strict read), atomic writes, and writes relative to a folder fd opened without following a link. |
| [`harness/claude_cli.py`](harness/claude_cli.py) | Shared by the headless `claude -p` callers: `pick_login` (the first login allowed for a class), `reply_text` (the answer in either JSON reply shape), `SETTINGS_OFF` (no owner settings) and `pin_check` (the pinned version, before the first call). |
| [`harness/tasks.py`](harness/tasks.py) | Tasks and task sets in the data dir; `approve` and `list-sets`. Only approved sets are runnable. |
| [`harness/build_tasks.py`](harness/build_tasks.py) | `build-tasks`: 4 real tasks from past review records, 2 planted ones, saved as `pending-approval`. |
| [`harness/plant.py`](harness/plant.py) | Plants a bug as one squashed commit on a local `eval/<task-id>` branch with no upstream. |
| [`harness/result.py`](harness/result.py) | Checks a `result.json` against the schema. |
| [`harness/run_one.py`](harness/run_one.py) | `run-one`: one architecture on one task, from checkout to metrics. The nightly loop uses it too. |
| [`harness/approve_settings.py`](harness/approve_settings.py) | `approve-settings`: the owner approves a token login's organization-managed settings once, in a config dir kept for that login. |
| [`harness/launch.py`](harness/launch.py) | The launch plan (brief, argv, `env -i` allowlist), the run dir, and the tmux session. |
| [`harness/sandbox.py`](harness/sandbox.py) | The per-run `sandbox-exec` profile, the checks on the harness inputs, and the reaper that kills and confirms every process a run left. |
| [`harness/tools.py`](harness/tools.py) | What a run may use (ADR 0004): each architecture's tools, the deny list and permission rules, the agent definition check, and the transcript audit at the finish. |
| [`harness/held.py`](harness/held.py) | Held runs: a run whose processes outlived the finish. Its status is recorded in the data dir, not the run dir, and every status reader asks `status_of` first. |
| [`harness/checkout.py`](harness/checkout.py) | The per-run checkout: only the task's head and base, no remote. |
| [`harness/settings.py`](harness/settings.py) | The run's `settings.json`: its hooks, the status line, and the paths the guard covers. |
| [`harness/watch.py`](harness/watch.py) | Watches a run until it ends: result, startup dialogs, prompts, idle waits, time limit; then cleans up. |
| [`harness/metrics.py`](harness/metrics.py) | A run's cost: wall-clock, tokens per message id, agents, teammate messages, quota change. Finds transcripts. |
| [`harness/round.py`](harness/round.py) | The round plan (task by task, seeded) and its resumable state. |
| [`harness/quota.py`](harness/quota.py) | Quota readings (status-line snapshots, a probe) and the per-night gate before each run. |
| [`harness/nightly.py`](harness/nightly.py) | `nightly`: the round loop, its lock, failed-launch handling, then judge, report and alert. |
| [`harness/judge.py`](harness/judge.py) | `judge`: the blind judge and the score. Its prompt is [`harness/prompts/judge.md`](harness/prompts/judge.md). |
| [`harness/report.py`](harness/report.py) | `report`: the ranking, spread, cost, spot-checks, the team warning, the summary and its copy to the notes dir. |
| [`harness/notify.py`](harness/notify.py) | The round-end and stopped-loop alerts, once each per round, through a pluggable transport. |

## Run hooks

| File | What it covers |
|---|---|
| [`harness/hooks/block_outward.py`](harness/hooks/block_outward.py) | The PreToolUse guard: outward writes, answer leaks, the read guard, MCP and web tools. |
| [`harness/hooks/unattended.py`](harness/hooks/unattended.py) | Questions, prompts and stops: the fixed reply and the interruption count (R2). |
| [`harness/hooks/statusline.py`](harness/hooks/statusline.py) | Writes the status line's quota readings to a harness-owned file outside the run dir. |
| [`harness/hooks/events.py`](harness/hooks/events.py) | The run's event log (`events.jsonl`) and its lock. |

## Tests

| File | What it covers |
|---|---|
| [`tests/conftest.py`](tests/conftest.py) | Shared fixtures: the repo root, a config writer, an isolated git environment. |
| [`tests/fixture_repo.py`](tests/fixture_repo.py) | Synthetic work repositories with pull request refs, for the task-set tests. |
| [`tests/round_fixture.py`](tests/round_fixture.py) | A synthetic round in a temp data dir: tasks, round state, finished runs, judgements. |
| [`tests/hook_runner.py`](tests/hook_runner.py) | Runs a hook script the way Claude Code does, in process or as a real process. |
| [`tests/fixtures/tool-schemas-2.1.354.json`](tests/fixtures/tool-schemas-2.1.354.json) | The Agent and SendMessage schemas claude 2.1.353 and 2.1.354 offer the B lead, the C lead and a C teammate (review 6, R-A); `test_tool_limits.py` compares against it. |
| [`tests/fixtures/stub-claude`](tests/fixtures/stub-claude) | The stub `claude`: fires the hooks, writes transcripts and a result, shows the trust dialog, and plays the judge model. |
| [`tests/test_config.py`](tests/test_config.py) | R3: the data and notes directory guard, `check-config`, every config default and refusal. |
| [`tests/test_precommit.py`](tests/test_precommit.py) | R3: the pre-commit hook in a temporary repository. |
| [`tests/test_boundary.py`](tests/test_boundary.py) | R5, D7: data classes per login and the two checks. |
| [`tests/test_jsonio.py`](tests/test_jsonio.py) | The JSON and JSON-lines helpers. |
| [`tests/test_claude_cli.py`](tests/test_claude_cli.py) | Picking a login, and reading both `claude -p` reply shapes. |
| [`tests/test_tasks.py`](tests/test_tasks.py) | R6: tasks and sets, approval, broken files. |
| [`tests/test_cli.py`](tests/test_cli.py) | R6: `approve` and `list-sets`. |
| [`tests/test_build_tasks.py`](tests/test_build_tasks.py) | R6: `build-tasks` over fixture records and repositories, and the default planter. |
| [`tests/test_plant.py`](tests/test_plant.py) | R6: a planted bug's local branch. |
| [`tests/test_result.py`](tests/test_result.py) | R1: the result schema. |
| [`tests/test_architectures.py`](tests/test_architectures.py) | D4, D5, R4: the four briefs, their shared sections and the agent definitions. |
| [`tests/test_block_outward.py`](tests/test_block_outward.py) | R4: the guard hook. |
| [`tests/test_unattended.py`](tests/test_unattended.py) | R2: the unattended hook. |
| [`tests/test_checkout.py`](tests/test_checkout.py) | R1: the per-run checkout with no future history and no remote. |
| [`tests/test_launch.py`](tests/test_launch.py) | R1: the launch plan, and one run with a stub `claude` in a real tmux. |
| [`tests/test_sandbox.py`](tests/test_sandbox.py) | R4: the profile text, the input checks, the reaper with a stub, and on macOS the real sandbox and kill. |
| [`tests/test_tools.py`](tests/test_tools.py) | ADR 0004: the tools per architecture, the permission rules, the agent definition check and the transcript audit. |
| [`tests/test_tool_limits.py`](tests/test_tool_limits.py) | ADR 0004 against the real claude and a fake API (no model call): no shell for the lead, a subagent or a teammate, writes to the two result files only, the guard's agent and message rules, the owner's setup and a planted checkout never loading (also interactively in tmux), and the review 5 checks R1 to R8, each with its control. |
| [`tests/test_events.py`](tests/test_events.py) | Review 5, N1: the event log and result reads never follow a link or wait on a FIFO. |
| [`tests/fake_api.py`](tests/fake_api.py) | A scriptable fake Messages API on 127.0.0.1 for those tests. |
| [`tests/test_watch.py`](tests/test_watch.py) | R1, R2: the watcher's state transitions. |
| [`tests/test_metrics.py`](tests/test_metrics.py) | R7: tokens over every session of a run, deduped; teammate messages. |
| [`tests/test_round.py`](tests/test_round.py) | R7: the round plan, its seed and resumable state. |
| [`tests/test_quota.py`](tests/test_quota.py) | R7: the quota reader and the per-night gate. |
| [`tests/test_nightly.py`](tests/test_nightly.py) | R7, R9: the nightly loop: caps, resume, failed launches, detached start. |
| [`tests/test_approve_settings.py`](tests/test_approve_settings.py) | `approve-settings`: the approval session's config dir, token, flags and refusals. |
| [`tests/test_judge.py`](tests/test_judge.py) | R8: the blind judge input, verdicts and score. |
| [`tests/test_report.py`](tests/test_report.py) | R8, R9: ranking, spread, cost, spot-checks, the team warning and the notes copy. |
| [`tests/test_notify.py`](tests/test_notify.py) | R9: one alert per round end and per stopped loop. |
| [`tests/test_e2e_stub.py`](tests/test_e2e_stub.py) | A whole stub round: four architectures to a scorecard and one alert. |
| [`tests/test_docs.py`](tests/test_docs.py) | The README config table against the code, and this index against the files. |

Design: [spec](../../docs/specs/hai-agentic-dev-2026-12-18-agent-team-eval-design.md) and
[plan](../../docs/plans/hai-agentic-dev-2026-12-18-agent-team-eval.md).
