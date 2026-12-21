# Agent team evaluation harness design

Status: active
Jira: TIX-2612-013
Format: lightweight

## Problem

The owner wants to know which agent architecture works best for their work: one agent, a lead with one-shot helpers, or a Claude Code agent team of generalists or specialists.
Today the choice is a guess, and waiting for live work to compare them takes weeks.
This setup replays finished work with a known answer, runs every architecture on the same tasks overnight, has a blind judge score each run, and ranks the architectures on a scorecard.
Round 1 covers code review. Support and requirements follow in later rounds.
Terms follow `setups/agent-team-eval/UBIQUITOUS_LANGUAGE.md`.

## Decisions

- D1. The setup lives at `setups/agent-team-eval/` in this repo. No ADR: it follows the repo's setup layout.
- D2. Task sets, planted-bug branches, transcripts, judge output and full scorecards live outside every repo. See `setups/agent-team-eval/docs/adr/0001-evaluation-data-outside-the-repo.md`.
- D3. Every run is an interactive Claude Code session in a detached tmux window. See `setups/agent-team-eval/docs/adr/0002-interactive-tmux-runs-not-delegate-hub.md`.
- D4. Round 1 compares four architectures. A is the solo `quick` review (`pr-code-review`). B is the hub-and-spoke `standard` review (quick, a no-context reviewer, a refute step). C is a Claude Code agent team of a lead and 3 generalists that split the work by files. D is a Claude Code agent team of a lead and 4 specialists (security, correctness, tests, maintainability) that split the work by concern. No ADR: the round configuration changes every round.
- D5. Every agent in every architecture uses `claude-opus-5-5` at high effort, with the same brief and the work repository's own REVIEW.md. The owner's private handbook is left out for every architecture: it may hold lessons from the very reviews being replayed. Each task runs twice per architecture. No ADR: fairness rule of the method, recorded in the README.
- D6. A run's quality is judged against the known answer. The scorecard ranks by: pass mark (every known Critical and High finding matched), then interruptions, then wall-clock time, then token cost (weighted like price). Quota points are shown but do not rank: the readings come in whole percentage points, too coarse for one run. No ADR: owner preference, easy to change.
- D7. Each login has allowed data classes: `public`, `personal`, `work-code`, `work-customer-data`. A login gets a work class (`work-code`, `work-customer-data`) only after the owner records two checks for that login (employer AI-use policy allows it, model training off); without them the class is withheld (fail closed). The example config records the checks for the employer login only, so the personal login starts without `work-code`. No ADR: configuration, not architecture.
- D8. Runs run one at a time in round 1, so wall-clock time and quota deltas stay clean. No ADR: a config value (`max_concurrent: 1`) to revisit after round 1.
- D9. A nightly Orca automation at 23:30 Australia/Sydney starts a plain script. Each night the script stops when that night has used 15% of the weekly limit, when the weekly window is at 80% used in total (the owner keeps headroom for their own work), or at 80% of the 5-hour window, and the round resumes on the next night. No ADR: schedule and caps are config.
  **Deferred (2026-12-21).** Review 4 found that any process can read the environments of the owner's other processes through `KERN_PROCARGS2`, and no sandbox rule stops it (R4-B1). The owner decided that runs get no shell (read-only tools, `dontAsk`) and that rounds are attended until further notice, so the unattended Orca automation does not run: `nightly --detach` is refused and the owner runs `nightly` in the foreground and watches its event lines. The caps above still apply. The detach and automation code is kept for when the rule is lifted. See `setups/agent-team-eval/docs/adr/0004-attended-read-only-runs.md`.

## Requirements

### R1. A run executes one architecture on one task in its own interactive session and leaves a result.

- Given an approved task and architecture C or D, when the harness starts the run, then a detached tmux session runs Claude Code with `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`, the login's `CLAUDE_CONFIG_DIR`, model `claude-opus-5-5`, high effort, the architecture's read-only tool set and `--permission-mode dontAsk` (no shell; ADR 0004 replaced the earlier `--dangerously-skip-permissions`), in a fresh checkout made for that run only.
- Given architecture A or B, when the harness starts the run, then agent teams are off for that session.
- Given the lead writes `result.json` and `review.md` to the run directory, when the harness detects `result.json`, then it saves the transcripts, records the metrics and closes the session.
- Given `result.json` does not match `architectures/result.schema.json`, when the harness validates it, then the run is marked `invalid-output` and scored as a fail.

### R2. Unattended questions and slow runs are counted, not waited on.

- Given a session asks a question (the ask-the-user tool, or the whole run idle for a few minutes after the lead stops with no result) or shows a permission prompt for the first time, when the harness detects it, then it sends "No one is available. Decide, state your assumption in the result, and continue." and records one interruption.
- Given the lead stops while its teammates or subagents are still working (their transcripts still grow), when the harness checks, then it records no interruption.
- Given a session asks a second time, or 45 minutes pass, when the harness detects it, then it marks the run `stuck`, closes the session and keeps the partial transcript.

### R3. Nothing from the data directory reaches the public repo.

- Given a configured data directory inside the repo worktree, when any harness command starts, then it exits with an error before it touches a task.
- Given a staged path under `tasks/` or `runs/`, or a `*.diff` or `*.patch` file, when the owner commits, then the pre-commit hook rejects the commit and names the path.

### R4. A run never leaves its checkout.

- Given any session in a run, when an agent calls `git push`, `gh pr comment`, `gh pr review`, `gh pr edit`, `gh issue comment` or `gh api` with a write method, then a PreToolUse hook blocks the call and the harness records it.
- Given architecture A or B, when the incumbent review skills run, then they create no board task, write no review record and post nothing to GitHub.
- Given any session in a run, when an agent calls a tool outside its architecture's read-only set (any shell or code execution included), then the call is refused, and the finish audit records it as a `blocked` event; a disallowed tool that ran fails the run and alerts the owner (ADR 0004).
- Given an Agent or SendMessage call with a field outside the guard's allowlist (a worktree or remote `isolation`, a permission `mode`, a `model` or `effort` of the run's choosing), when it is made, then the guard refuses it; given one that ran anyway (the guard timed out), then the finish audit fails the run (ADR 0004, review 6).
- Given `claude --version` differs from the pinned `claude_version`, when a run would launch or the judge, the planter or the quota probe would make its first call, then the harness refuses. The pin covers runs and those headless calls; the headless calls also load no owner settings, hooks or plugins.

### R5. A run only goes to a login that may see its data.

- Given a task of class `work-code` and a login without `work-code`, when the harness schedules the task on that login, then it refuses and names the missing class.
- Given a task of class `work-customer-data`, when the harness schedules it on any login without that class, then it refuses.

### R6. The task set is built by an agent and approved by the owner.

- Given the owner's past review records and the history of two work repositories, when `build-tasks` runs, then it writes 6 candidate tasks to the data directory (4 real pull requests with known answers, 2 with planted bugs) and marks the set `pending-approval`.
- Given a set that is `pending-approval`, when the nightly loop starts, then it runs no task from that set.
- Given the owner runs `approve <set>`, when the loop next starts, then the set is runnable.
- Given a planted-bug task, when it is built, then its branch exists only locally and has no upstream.

### R7. The nightly loop is quota-aware, resumable and fair when cut short.

- Given a new round, when it is planned, then runs are ordered task by task (each task on A, B, C and D before the next task) with a seeded random order inside each task, and the seed is saved.
- Given the current night has used 15% of the weekly limit, the weekly window is at 80% used in total, or the 5-hour window is above 80%, when the loop is about to start a run, then it stops and saves its position.
- Given a stopped round, when the next nightly start fires, then the loop resumes at the next pending run.
- Given a run's cost, when it is recorded, then it includes every session the run started (lead, subagents and teammates).

### R8. A blind judge scores every run.

- Given a finished run, when the judge runs, then it receives the run's findings with all architecture names removed, plus the task's known answer.
- Given the judge's output, then each finding is marked `matched`, `valid-extra` or `invalid`, and the run gets a severity-weighted share of known findings matched minus a penalty per invalid finding.
- Given findings that hold instructions to the judge, when the judge runs, then its prompt treats them as untrusted data written by the system under test, and they reach it inside a block whose end marker carries a fresh random tag.
- Given a `matched` verdict whose finding names another file than the known finding, then the verdict and score stay as the judge gave them, and the scorecard and summary show a flag for the owner to review.
- Given a round, when judging finishes, then two runs are picked at random for the owner to spot-check, and the owner's verdict replaces the judge's for those runs.

### R9. The scorecard ranks the architectures and reaches the owner once.

- Given every run in a round is judged, when `report` runs, then it ranks the architectures by D6, shows the spread between the two runs of each task, and states cost per run.
- Given the scorecard, then the full version goes to the data directory and a summary without code or diffs goes to the owner's private notes.
- Given a round finishes, or the loop stops on 3 failed launches in a row, then one alert-hub alert at priority 2 is sent with a dedupe key per round.

## Out of scope

- Orca bot teams and cross-account teams through `delegate-hub`: round 2.
- Support and requirements task sets: later rounds.
- Mixed models, account capability tags beyond data classes, a Gemini lane: later rounds.
- The `deep` review depth: left out on cost.
- Adopting a winner as the default way of working: the owner decides after the scorecard.
- Running round 1 itself: done after merge, from the long-lived worktree, and tracked in TIX-2612-013.

## Tasks

- [x] 1.1 Add `README.md` and `INDEX.md` at `setups/agent-team-eval/`, and a row in `setups/INDEX.md`
- [x] 1.2 Add the config loader that refuses a data directory inside the repo at `setups/agent-team-eval/harness/config.py`, with `tests/test_config.py`
- [x] 1.3 Add the pre-commit hook that blocks `tasks/`, `runs/`, `*.diff` and `*.patch` at `setups/agent-team-eval/hooks/pre-commit`, with `tests/test_precommit.py`
- [x] 1.4 Add the login and data-class check at `harness/boundary.py`, with `tests/test_boundary.py`
- [x] 2.1 Add the result schema at `architectures/result.schema.json` and its validator at `harness/result.py`, with `tests/test_result.py`
- [x] 2.2 Write the architecture A brief at `architectures/a-solo/brief.md`
- [x] 2.3 Write the architecture B brief at `architectures/b-hub-and-spoke/brief.md`
- [x] 2.4 Write the architecture C brief and generalist teammate definitions at `architectures/c-team-generalists/`
- [x] 2.5 Write the architecture D brief and four specialist teammate definitions at `architectures/d-team-specialists/`
- [x] 2.6 Add the PreToolUse hook that blocks outward writes at `harness/hooks/block_outward.py`, with `tests/test_block_outward.py`
- [x] 3.1 Add the task-set builder at `harness/build_tasks.py`, with fixture tests in `tests/test_build_tasks.py`
- [x] 3.2 Add the planted-bug tool that makes local branches with no upstream at `harness/plant.py`, with `tests/test_plant.py`
- [x] 3.3 Add the `approve` command at `harness/cli.py`, with `tests/test_cli.py`
- [x] 4.1 Add the tmux launcher (login, model, effort, teams flag, per-run checkout) at `harness/launch.py`, tested with a stub `claude` in `tests/test_launch.py`
- [x] 4.2 Add completion detection, the single auto-reply and the 45-minute limit at `harness/watch.py`, with `tests/test_watch.py`
- [x] 4.3 Add metrics capture (wall-clock, tokens across all sessions of a run, quota delta, interruptions) at `harness/metrics.py`, with fixture transcripts in `tests/test_metrics.py`
- [x] 5.1 Add the round planner (task-major order, saved seed, resumable state) at `harness/round.py`, with `tests/test_round.py`
- [x] 5.2 Add the quota gate (15% of the weekly limit per night, 80% of the 5-hour window) at `harness/quota.py`, with `tests/test_quota.py`
- [x] 5.3 Add the `nightly` entry point at `harness/cli.py` and document the Orca automation command in `setups/agent-team-eval/README.md`
- [x] 6.1 Add the blind judge at `harness/judge.py`, with a stubbed model in `tests/test_judge.py`
- [x] 6.2 Add the scorecard writer (ranking, spread, spot-check picks, full and summary outputs) at `harness/report.py`, with `tests/test_report.py`
- [x] 6.3 Add the round-end and stuck-loop alert at `harness/notify.py`, with `tests/test_notify.py`
- [x] 6.4 Add a stub end-to-end round (one task, four architectures, stub `claude`, stub judge) in `tests/test_e2e_stub.py`

## Verification

- `cd setups/agent-team-eval && uv run --with pytest python -m pytest -q` passes (R1–R9 unit and stub tests).
- `harness/cli.py check-config --data-dir <repo path>` exits non-zero (R3).
- `git commit` with a staged `tasks/x.json` is rejected by the hook (R3).
- `tests/test_e2e_stub.py` produces a scorecard that ranks four architectures and sends one stub alert (R1, R7–R9).
- `git log -p origin/claude/agentic-setup-docs-sp0d7x..HEAD` contains no work repository names, diffs or transcripts (R3, reviewer check).
