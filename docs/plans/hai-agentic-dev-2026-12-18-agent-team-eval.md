# Agent team evaluation harness

Jira: TIX-2612-013 (personal TIX flow, no Jira)
Spec: docs/specs/hai-agentic-dev-2026-12-18-agent-team-eval-design.md
Order: 1 -> 2 -> 3 -> 4 -> 5 -> 6 (3 and 4 can run in parallel after 2)

Every group is test-first. Tests are local only: the repo has no CI. Each group runs its own tests; the full suite runs at the end of each group and before the owner sees the diff. Nothing is committed until the owner has seen the diff.

## Work group 1: Safe skeleton
Blocked by: none
Delivers: The owner can configure the setup and cannot leak evaluation data into the public repo. A data directory inside the repo is refused before any task is touched. A commit that stages task or run data, a diff or a patch is rejected with the path named. A login is refused for a task whose data class it lacks.
Seams: the `check-config` command and its exit code; the config loader; the pre-commit hook run against a temporary git repository; the boundary check (login, task class) and its refusal message.
Tasks:
1. Test: a data directory inside the repo worktree makes `check-config` exit non-zero, and a directory outside passes. Then: config loader with the example config.
2. Test: a temporary repository with the hook installed rejects staged `tasks/`, `runs/`, `*.diff`, `*.patch` paths and accepts others. Then: the hook and its install note.
3. Test: `work-code` on the personal login is refused with the class named; `work-customer-data` is refused on every login without it. Then: the boundary check.
4. Then: README, INDEX and the row in the setups index.
Acceptance: the two R3 verification commands from the spec behave as stated.

## Work group 2: One run, end to end, with a stub `claude`
Blocked by: 1
Delivers: One architecture runs on one task in a detached tmux session in its own fresh checkout, with the right login, model, effort and teams flag. Outward writes are blocked. The first question gets the fixed auto-reply and counts as one interruption. A second question or 45 minutes marks the run stuck. A `result.json` that matches the schema ends the run, and the transcripts and metrics are saved. A mismatch marks the run `invalid-output`.
Seams: the launch plan (command, environment, settings) built for a run; the outward-write hook as a script that reads a hook event on stdin; the watcher's state transitions driven by files in the run directory; the metrics reader over transcript fixtures; the result validator.
Tasks:
1. Test: the hook blocks `git push`, `gh pr comment|review|edit`, `gh issue comment` and `gh api` writes, allows reads, and appends a record. Then: the hook.
2. Test: launch plans for A and B have no teams flag; C and D have it; all have the login's config dir, the model, high effort, bypass mode and the per-run settings. Then: the launcher, run against a stub `claude` in a real tmux session.
3. Test: the watcher sees `result.json` and finishes; sees a first question and replies once; sees a second question or the time limit and marks the run stuck. Then: the watcher.
4. Test: metrics over fixture transcripts count every session in the run once (lead, subagents, teammates) and dedupe streamed messages. Then: the metrics reader and the result validator.
Acceptance: a stub run produces a run directory with a valid result, metrics and an interruption count, and the tmux session is gone.

## Work group 3: The four architectures
Blocked by: 2
Delivers: Briefs for A (solo quick review), B (hub and spoke standard review), C (lead and 3 generalists split by files) and D (lead and 4 specialists split by concern). Every brief asks for the same `result.json` and `review.md`, uses the same model and effort, and turns off the incumbent skills' side effects.
Seams: the launch plan reads the architecture directory; a test checks each brief names the result contract and each team architecture defines its teammates.
Tasks:
1. Test: every architecture directory has a brief that names the result files and the no-side-effects rule; C defines 3 teammates and D defines 4. Then: the four briefs and the teammate definitions.
Acceptance: the launch plan for each architecture carries its brief and, for C and D, its teammates.

## Work group 4: The task set
Blocked by: 1
Delivers: `build-tasks` turns the owner's past review records and two work repositories' history into 6 candidates (4 real, 2 planted) marked `pending-approval`. Planted branches are local with no upstream. `approve <set>` makes a set runnable; the loop never runs a pending set.
Seams: the builder over fixture review records and a fixture repository; the planting tool over a temporary repository; the `approve` command.
Tasks:
1. Test: fixture records produce 4 real candidates ranked by known Critical and High findings, with their data class. Then: the builder.
2. Test: planting makes a local branch with the bug commit and no upstream, and records the known finding. Then: the planting tool.
3. Test: a new set is `pending-approval`; `approve` flips it; an unknown set is refused. Then: the command.
Acceptance: a fixture build writes 6 candidates to the data directory and nothing to the repo.

## Work group 5: The nightly loop
Blocked by: 2, 4
Delivers: `nightly` plans a round task by task with a saved seed, checks the quota before every run, stops at 15% of the weekly limit used by the round or 80% of the 5-hour window, saves its position and resumes on the next start. Three failed launches in a row stop the loop. One run at a time.
Seams: the round planner and its state file; the quota gate over a quota reader that tests replace; the `nightly` command against a stub `claude` and a stub quota reader.
Tasks:
1. Test: the plan is task-major, the seed is saved, and replanning with the same seed gives the same order. Then: the planner and state.
2. Test: the gate stops at each cap and allows below them; the reader parses the limit events of a short probe. Then: the gate and the reader.
3. Test: a stub round stops at the cap, resumes at the next pending run, and stops after 3 failed launches. Then: `nightly` and the Orca automation command in the README.
Acceptance: two stub `nightly` starts complete a round that was cut in the middle, without rerunning a finished run.

## Work group 6: Judge, scorecard and alert
Blocked by: 5
Delivers: A blind judge marks each finding `matched`, `valid-extra` or `invalid`; each run gets a severity-weighted score minus an invalid penalty. Two runs are picked for the owner's spot-check, and the owner's verdict wins. The scorecard ranks the architectures by pass mark, interruptions, wall-clock and token cost (quota points shown), shows the spread and cost per run, and writes a full version and a summary without code. One priority-2 alert goes out per round, or when the loop stops on failed launches.
Seams: the judge input builder (no architecture names) and its output parser, with the model stubbed; the scorer; the report writer; the alert sender with a stub transport.
Tasks:
1. Test: the judge input has no architecture names and the parsed verdicts score as specified. Then: the judge.
2. Test: the ranking follows the order of D6, the spread and cost appear, the spot-check picks are seeded and the owner verdict overrides; the summary has no code. Then: the report.
3. Test: one alert per round with a stable dedupe key; a stuck loop sends one alert. Then: the notifier.
4. Test: a stub round of one task and four architectures ends with a scorecard and one alert. Then: the end-to-end stub.
Acceptance: the spec's verification list passes.
