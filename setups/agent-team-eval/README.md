# Agent team evaluation

- **Created:** 2026-12-18
- **Status:** active (built and tested with stubs; round 1 has not run yet, see [Status](#status))
- **Agents involved:** Claude Code (solo, hub and spoke, and Claude Code agent teams), a Claude judge
- **Environment:** local (tmux, attended rounds; the nightly Orca automation is deferred, see [ADR 0004](docs/adr/0004-attended-read-only-runs.md))
- **Topology:** multi-agent

Design: [spec](../../docs/specs/hai-agentic-dev-2026-12-18-agent-team-eval-design.md) ·
[plan](../../docs/plans/hai-agentic-dev-2026-12-18-agent-team-eval.md) ·
[ADR 0001: evaluation data outside the repo](docs/adr/0001-evaluation-data-outside-the-repo.md) ·
[ADR 0002: interactive tmux runs](docs/adr/0002-interactive-tmux-runs-not-delegate-hub.md) ·
[glossary](UBIQUITOUS_LANGUAGE.md) · [file map](INDEX.md)

## What this is

A harness that answers one question: which **architecture** works best for the owner's work?
It compares one agent (**solo**), a lead with one-shot helpers (**hub and spoke**), and two
**Claude Code agent teams** (**generalists** and **specialists**).

It replays finished work that has a **known answer**. Every architecture gets the same
**tasks**, overnight, one **run** at a time, with the same model, effort, brief and review
rules (D5). The owner's private handbook and notes are left out for every architecture:
they may hold lessons from the very reviews being replayed. A blind **judge** scores each
run against the known answer, and the **scorecard** ranks the architectures. Round 1 covers
code review.

The commands, in the order you use them (`uv run python -m harness.cli <command>`; every
command loads the config first):

| Command | What it does | Section |
|---|---|---|
| `check-config` | Checks the config and shows the data classes each login may see. | [Configure](#configure) |
| `build-tasks` | Builds a task set (4 real, 2 planted) as `pending-approval`. | [Task sets](#task-sets) |
| `list-sets`, `approve <set-id>` | Shows the sets; makes one runnable. | [Task sets](#task-sets) |
| `run-one` | One run by hand: a smoke test before a round. | [Running a round](#running-a-round) |
| `nightly` | The round loop: quota gate, runs, then judge, report and alert. | [Nightly automation](#nightly-automation) |
| `judge <round-id>`, `report <round-id>` | Scores the runs blind; writes the scorecard and summary. | [Judging and the scorecard](#judging-and-the-scorecard) |

## Safety boundary

This repo is public. Tasks come from work repositories, so their code, diffs, review history
and transcripts must never land here. Four guards keep them out:

1. **Data directory outside the repo (R3).** Task sets, runs, transcripts, judge output and
   full scorecards live in `data_dir` (default `~/.local/share/agent-team-eval`). Every
   command loads the config first and refuses, with exit code 2, when `data_dir` resolves
   inside any worktree of this repository. `~`, symlinks and letter case are handled before
   the check. An empty `data_dir`, or one with `$` in it, is refused too. If git cannot
   name the repository, the command refuses rather than guess. `[report] notes_dir`, where
   the summary is copied, gets the same check.
2. **Pre-commit hook (R3).** It rejects a commit that adds, changes or renames into a path
   with a directory or file named `tasks` or `runs` anywhere in the repo, a path under
   `setups/agent-team-eval/` with one named `checkouts` or `rounds`, or any `*.diff` or
   `*.patch` file. It prints each offending path. Deletions pass. So give test fixture
   folders other names, such as `fixtures/transcripts/`.
3. **Data classes per login (R5, D7).** Each task has one class: `public`, `personal`,
   `work-code` or `work-customer-data`. Each login lists the classes it may see. On every
   login, the two work classes only count once both checks are true: the employer's AI-use
   policy allows it (`ai_use_policy`) and model training is off (`training_off`). A task on
   a login without its class is refused, and the message names the missing class.
   `check-config` lists each login's withheld classes and the check still missing.
4. **Run sandbox and guards (R4).** Every run starts under a macOS `sandbox-exec` profile
   the harness writes for that run. It may write only its run dir, its checkout and its
   own throwaway copy of the login's config dir. It may read nothing in the home but what
   it needs (no credential store, shell history or past session), nor the owner's repos or
   other runs' data. It may signal only its own processes and reach no local service but
   DNS. This is the boundary. On top, a hook in
   every run blocks `git push` and GitHub writes, GitHub reads (the real tasks were
   reviewed there), and every MCP tool and web fetch. The run's environment holds no git or
   GitHub credentials. See [The run sandbox](#the-run-sandbox) and [Guards](#guards).

## Install

You need macOS (for `/usr/bin/sandbox-exec`), Python 3.11+, [uv](https://docs.astral.sh/uv/),
git, tmux and Claude Code. A run refuses to start where `sandbox-exec` is missing.

**Before round 1, once per login:** run `claude setup-token` with that login's
`CLAUDE_CONFIG_DIR`, save the token to a file only you can read (`chmod 600`), set the
login's `token_file` to it, then do the login check: one `run-one` smoke test (see
[One run](#one-run)) that reaches `done`. If the login's organization manages Claude Code's
settings (for example, where telemetry goes), first run
`uv run python -m harness.cli approve-settings --login <login>` and approve them in the
session it opens: runs never answer that dialog themselves (see *The managed settings
dialog* under [One run](#one-run)). Watch that smoke run attended and confirm that
the finish audit shows no disallowed tool use: no `alert` line, no `disallowed_tools` in
its `status.json`, and no `blocked` event with `outcome: ran` in its `events.jsonl` (the
audit checks the transcripts automatically). Then, on the same `token_file` login, make one
judge call and one quota probe. Both run with `--setting-sources ""` (no owner settings), so
this shows that the headless calls still log in with the token against the real API (do the
same for a Keychain login, if you use one):

```bash
cd setups/agent-team-eval
uv run python -c 'from harness.config import load_config; from harness.judge import claude_judge, JudgeRequest; c = load_config(); print(claude_judge(c)(JudgeRequest(prompt="Reply with the JSON object {\"verdicts\": []} only.", payload="{}", data_class="public"))[:200])'
uv run python -c 'from harness.config import load_config; from harness import quota; c = load_config(); print(quota.claude_probe(c)(c.logins["<login>"]))'
```

The first prints the judge's answer, and the second a `Reading` with both windows; either
one raising an error means that login's headless calls do not work. The tool limits have
been tested only with the real `claude` binary against a fake API, not with a real model call.

```bash
cd setups/agent-team-eval
uv run --with pytest python -m pytest -q     # the tests (below)
sh hooks/install.sh                          # the pre-commit hook, once per clone
```

`hooks/install.sh` writes a small shim to the repo's shared hooks directory. The shim runs
`setups/agent-team-eval/hooks/pre-commit` from whichever worktree is committing, so it works
with linked worktrees. It does not set `core.hooksPath`. If a different `pre-commit` hook is
already there, it changes nothing and prints the line to add to that hook. `git commit
--no-verify` skips the hook, so do not use it here.

The setup's own `.gitignore` also ignores `tasks/`, `runs/`, `rounds/`, `checkouts/`,
`*.diff` and `*.patch`, as defence in depth. `git add -f` gets past an ignore rule, but not
past the hook.

The tests use stubs for `claude`, the judge model, the quota reader and the alert hub, and
start a real tmux server. They make no model call and reach no network.

On macOS, many tests start real programs under the run's sandbox profile. The harmless
ones always run: files written in the test's own tmp folder, signals to a `sleep` the test
started, and listeners the test opens itself. Some real-sandbox tests act the way an
attacker would, to show that the profile stops it, and the company's endpoint security
flags them. These tests start git's Keychain helper, open an app through LaunchServices,
make a keyboard event tap, list on-screen windows, write a preferences domain, open other
terminals, look up system services, or connect to a socket at the Docker path. The routine
suite skips them. They run only with `ATE_SECURITY_PROBES=1`, and only after telling the
security team:

```bash
ATE_SECURITY_PROBES=1 uv run --with pytest python -m pytest -q tests/test_sandbox.py   # with notice to security only
```

## Configure

```bash
mkdir -p ~/.config/agent-team-eval
cp config.example.toml ~/.config/agent-team-eval/config.toml
# edit logins, config_dir paths and the two checks per login
uv run python -m harness.cli check-config
```

The config path is `--config PATH`, else `$AGENT_TEAM_EVAL_CONFIG`, else
`~/.config/agent-team-eval/config.toml`. `--data-dir PATH` overrides `data_dir`. Every
command takes both options. `check-config` prints the data directory and the classes each
login may see now, plus any it withholds and why. It exits 0 when the config is usable and
2 when it refuses.

Every key (see [`config.example.toml`](config.example.toml) for comments). Paths take `~`.
A table such as `[report]` may be left out; its keys then take their defaults.

| Key | Default | Meaning |
|---|---|---|
| `data_dir` | `~/.local/share/agent-team-eval` | All evaluation data. Refused inside any worktree of this repo, when empty, or with `$` in it (R3). |
| `claude_bin` | `~/.local/bin/claude` | The real Claude Code binary, not a PATH wrapper. A symlink is kept, so an update does not strand it. To stay on the verified version while Claude Code updates itself, point it at a pinned link (see [Updating Claude Code](#updating-claude-code)). |
| `claude_version` | `2.1.354` | The Claude Code version the tool-limit checks were run against. A launch refuses any other. After every update, re-run R1 to R4 (`tests/test_tool_limits.py`), then change it. |
| `model` | `claude-opus-5-5` | The model of every agent in every architecture, and of the judge and the planter (D5). |
| `effort` | `high` | The effort of the same (D5). The architectures' `agents/*.md` must match it. |
| `runs_per_task` | `2` | Runs of each architecture on each task in a round. |
| `max_concurrent` | `1` | Runs at once (D8). The loop runs one at a time whatever it is set to, and says so. |
| `stuck_minutes` | `45` | A run still going after this is stuck (R2). |
| `idle_minutes` | `3` | A lead that stopped with no result, while every transcript of the run stayed this quiet, is waiting for someone (R2). |
| `poll_seconds` | `5` | How often the watcher checks a run. Must be above 0. |
| `tmux_socket` | `ate` | The tmux server (`tmux -L`) for runs and the nightly loop. A plain word. |
| `review_guide` | none | A review guide (such as a `REVIEW.md`) copied into every run dir as `review-guide.md`. |
| `[quota] weekly_night_cap` | `0.15` | The share of a login's weekly limit one night may use (D9). More than 0, at most 1. |
| `[quota] five_hour_cap` | `0.80` | No run starts while the login's 5-hour window is at this share or above. More than 0, at most 1. |
| `[quota] night_timezone` | `Australia/Sydney` | A night runs noon to noon in this IANA zone; every start in one night shares its cap. |
| `[quota] weekly_max` | `0.80` | An absolute ceiling: no run starts while the login's 7-day utilization is at this share or above, whatever the night has spent. More than 0, at most 1. |
| `[logins.<name>] config_dir` | required | The login's `CLAUDE_CONFIG_DIR`. Each run gets a throwaway copy of it; the judge, the quota probe and the planter use it directly. |
| `[logins.<name>] classes` | none | The data classes the login may see: `public`, `personal`, `work-code`, `work-customer-data` (R5). |
| `[logins.<name>] token_file` | none | A file (mode 0600) holding the login's token from `claude setup-token`. The run gets it by path, never in argv or a file, and its sandbox denies the Keychain. The judge, the quota probe and the planter get it too. Set this or `keychain`; a run on a login with neither is refused. |
| `[logins.<name>] keychain` | `false` | Let the run's sandbox read the Keychain, where Claude Code keeps its login. Unsafe: the run can then read other tools' saved logins too (such as gh's token). Refused for `work-code` and `work-customer-data` tasks, and refused together with `token_file`. |
| `[logins.<name>.checks] ai_use_policy` | `false` | The employer's AI-use policy allows this login on work code. Work classes need both checks `true` (D7). |
| `[logins.<name>.checks] training_off` | `false` | Model training on this login's data is off. |
| `[build] review_records` | none | A glob, or a list of globs, for your past review records (`*.record.json`). `**` works. |
| `[repos.<key>] path` | required | A local clone of a work repository. The key is a plain word, the only repo name a task holds. |
| `[repos.<key>] record_repo` | required | The repository as your review records name it (`OWNER/NAME`). |
| `[repos.<key>] data_class` | required | The data class of every task from this repository. |
| `[repos.<key>] review_guide` | none | This repository's review guide; it wins over the top-level `review_guide`. |
| `[alerts] hub_url` | none | The alert hub's base URL, `https://` only. Without it no alert is sent; each is recorded as `skipped` (not configured). |
| `[alerts] category` | `Personal` | The hub category for the alerts. |
| `[alerts] sub` | `Develop` | Its sub-category. |
| `[alerts] headers_command` | `~/.local/bin/alert-hub-mcp-headers` | Prints the hub's request headers as JSON. Never logged. |
| `[report] notes_dir` | none | Your private notes folder. `report` copies each round's summary there as `agent-team-eval-<round-id>.md` (R9). Refused inside the repo, like `data_dir`. |

The old key `[quota] weekly_round_cap` is refused with its new name. `tests/test_docs.py`
fails when this table misses a key of `config.example.toml` or shows a default the loader
does not use.

### Updating Claude Code

Claude Code updates itself, often daily, and a launch refuses any version but
`claude_version`. Run the verified version instead of chasing each update: link it outside
the updater's folder, which keeps only the last few versions, and point `claude_bin` there.
A hard link is the same file under a second name, so the updater's pruning cannot remove it.

```bash
mkdir -p ~/.local/share/agent-team-eval-claude && chmod 700 ~/.local/share/agent-team-eval-claude
ln ~/.local/share/claude/versions/2.1.354 ~/.local/share/agent-team-eval-claude/2.1.354
# config: claude_bin = "~/.local/share/agent-team-eval-claude/2.1.354"
```

The live tests run the same binary (`tests/conftest.py`, `real_claude`), so an update does
not turn them red. To move to a new version: bump `VERIFIED_CLAUDE_VERSION`, run the live
checks against it with `ATE_CLAUDE_BIN=~/.local/share/claude/versions/<new> uv run --with
pytest python -m pytest -q tests/test_tool_limits.py`, rename the schema fixture, and, once
they pass, link the new version and change `claude_bin` and `claude_version` in your config.

## Task sets

A **task set** holds the tasks for one use case. It lives in the data directory, never in
the repo:

```text
<data_dir>/tasks/<set-id>/set.json             status: pending-approval | approved
<data_dir>/tasks/<set-id>/<task-id>/task.json  one task, with its data class and known answer
```

An agent builds the set; the owner approves it before any round uses it (R6). Each task
carries one data class, and a run only goes to a login allowed to see it.

### Configure the sources

Add these to your own config (the example file has placeholders only):

- `[build] review_records`: a glob for your past review records (`*.record.json`).
- `[repos.<key>]` for each work repository: `path` (a local clone), `record_repo` (the repo
  as the records name it, `OWNER/NAME`) and `data_class`. A task file holds only `<key>`,
  never a path or a repo name.

### Build a set

```bash
uv run python -m harness.cli build-tasks
```

It makes 6 candidate tasks:

- **4 real tasks.** Each is a reviewed pull request; its first review pass is the known
  answer. A finding's severity comes from the reviewer's `label` when it names one
  (Critical, High, Major, Medium, Low, Minor, Info). Otherwise `important` -> high,
  `pre-existing` -> medium, `nit` -> low. Each finding's `summary` becomes its title.
  Findings whose recorded outcome is `wrong` or `intentional` are left out. Pull requests
  are ranked by known critical, then high findings, and taken from each repository in turn.
- **2 planted tasks.** The two cleanest remaining pull requests (fewest known findings),
  again one per repository in turn. A planter (headless `claude -p` on the first login
  allowed for the class, with no tools, no MCP servers, and no API key or effort variable
  from your shell) writes one bug and its finding. The finding must be critical or high
  and point at a line inside the bug patch, or the next pull request is tried. The harness
  then makes one squashed commit, PR change plus bug, on a local branch `eval/<task-id>`.
  The commit copies the PR head commit's author, committer, dates and subject. The branch
  has no upstream and is never pushed. The known answer is the PR's own known findings
  plus the planted one.

In each work repository it writes local refs `refs/ate/tasks/<task-id>/base` and, for real
tasks, `refs/ate/tasks/<task-id>/head`. If a pull request's commits are not in the clone, it
runs `git fetch origin pull/<n>/head` once. Real and planted tasks get the same review
instructions, and a planted commit looks like its PR's own last commit. One difference
remains: a planted change is one commit, where a real one keeps the PR's commits. If the
build cannot make all 6, it stops, saves nothing and deletes every ref and branch it made.

It prints a summary with no code: each task's id, kind, repo key, data class, pull request
number and how many known findings it has per severity.

### Inspect and edit a known answer

```bash
uv run python -m harness.cli list-sets
cat <data_dir>/tasks/<set-id>/<task-id>/task.json
git -C <repo path> diff refs/ate/tasks/<task-id>/base...<head_ref from task.json>
```

Edit `known_answer` in `task.json` by hand: fix a severity, drop a finding that is not a
real problem, or add one the review missed. Each finding needs `id`, `severity`
(`critical`, `high`, `medium`, `low` or `info`), `file`, `line` (a number or `null`),
`title` and `description`.

### Approve

```bash
uv run python -m harness.cli approve <set-id>
```

`approve` loads every task first and refuses a set with a broken `task.json`, naming the
file and field. Only approved sets are runnable: the nightly loop never runs a set that is
still `pending-approval`, and `run-one` refuses a task file whose set is not approved.

## Architectures

Round 1 compares four **architectures** (D4). Each is a folder in
[`architectures/`](architectures) with a `brief.md` (the lead's prompt) and, if it uses
helpers, an `agents/` folder of agent definitions. The harness passes those to claude
with `--agents` (the run loads no project settings, so a checkout's `.claude/agents/`
would not load; see [What a run may use](#what-a-run-may-use)). The lead starts them by
name. The harness refuses to launch if an agent definition grants a tool outside its
architecture's set (such as `Bash`), or sets `permissionMode`, `mcpServers`, `hooks`,
`skills` or `disallowedTools`.

Every architecture reviews the same prepared change: before launch the harness writes
`change.diff` (`git diff base...review`) and `changed-files.txt` into the run dir,
outside the sandbox, and the run may read them but not rewrite them. Every brief and
agent definition reads the `pr-code-review` method from the config copy
(`{{review_skill}}`, its `SKILL.md`) with the Read tool. It is not loaded as a skill: a
skill's dynamic context runs shell commands when it loads.

**A: solo (`a-solo`).** One agent reviews the change alone, with the method of the
incumbent `pr-code-review` skill at the `quick` depth: one pass, no helpers. The skill
expects a pull request, so the brief tells the agent to skip every step that fetches or
checks out a pull request, reads its description or prior findings, loads review context
from outside the checkout, opens or saves a review record, makes a board task or posts.
The guards also block those steps (R4).

**B: hub and spoke (`b-hub-and-spoke`), `standard` minus docs-check.** The incumbent
`standard` depth without its separate docs-check layer. The lead does the same quick
review as A, then starts a `no-context-reviewer` (the diff and the review guide only, not
the lead's findings; it is also handed the review method's file path but never told to
read it, which is intended: the no-context pass reads the change its own way, and may open
the method if it chooses), merges both lists, and starts a `refuter` that tries to disprove
each finding. A finding is dropped only when its mechanism is disproved. Kept findings are
numbered `F1` to `Fn` with no gaps; dropped ones stay out of `result.json` and may be
listed as `D1`, `D2` and so on under "Dropped" in `review.md`. The helpers are one-shot subagents started with the
Agent tool, not an agent team. The brief has the lead run them in the foreground, one after
another, with the Agent tool's `run_in_background` set to false. In Claude Code 2.1.352 the
Agent tool starts helpers in the background by default; if it still does, the lead ends its
turn and the answer arrives as a new turn. A stop while a helper works is not an
interruption: the helper's transcript grows, so the watcher's idle rule does not fire. The
docs-check layer is left out because D4 lists three layers; the quick review still checks
docs in its own pass.

**C: team of generalists (`c-team-generalists`).** A Claude Code agent team: the lead
and three teammates, `generalist-1` to `generalist-3`. The lead
splits the changed files three ways by changed lines, keeping a module and its tests
together. Each teammate reviews its group with the same `pr-code-review` method as A,
with the same steps skipped, and sends its findings to the lead. The lead waits by ending
its turn: a teammate's message reaches the lead only as a new turn, after its turn ends.
The brief forbids waiting with `sleep` or a shell loop, and forbids the lead from reviewing
the files itself; it merges only what its teammates report. (In the second smoke test a D
lead slept in a shell, got none of its four teammates' messages and reviewed alone.) The
lead then dedupes and refutes the findings, asks each teammate to shut down, waits for
each to confirm, cleans up the team, and writes the result. `metrics.json` counts the
teammate messages that reached the lead (`teammate_messages`); a team run with none gets
`team_degenerate: true`.

**D: team of specialists (`d-team-specialists`).** Like C, but with four teammates that
split the work by concern: `security`, `correctness`, `tests` and `maintainability`. Each
reviews every changed file with the same `pr-code-review` method, reporting through its
own lens. In C and D the method is the same as in A and B; only the split differs.

### Fairness rules (D5)

- **Same model and effort.** The lead gets `--model` and `--effort` from the config. Every
  agent definition sets `model: inherit` (the lead's model) and `effort: high`. The briefs
  tell the lead never to set a model or effort for a helper. If you change `effort` in the
  config, change it in every `agents/*.md` too; a test checks they match the example
  config.
- **Same brief.** The sections "The change", "Rules" and "What to write" are word for
  word the same in all four briefs, and the parts every agent definition shares are too.
  The result schema the agent reads (`result.schema.json`) is neutral as well.
  `tests/test_architectures.py` fails if they drift. Only "How to work" differs.
- **Nothing that changes behaviour.** A brief says "review this change". It never says the
  run is measured, and never names an architecture. The run dir path is the one exception:
  it sits under `data_dir`, so pick a neutral `data_dir` if that matters to you.
- **Same review rules.** Every architecture reads the project's own rules in the checkout
  (`REVIEW.md`, `CLAUDE.md` and the like). When the config names a review guide for the
  task's repository, the harness copies it into the run dir, and every brief tells the
  lead to read it (`{{review_guide}}`, blank when there is none). The lead passes its path
  to every helper. The owner's private notes stay behind the read guard.
- **Same method.** A, B and every C and D teammate use the `pr-code-review` method and skip
  the same incumbent steps, word for word (a test checks the line).
- **Same everything else.** The same task, a fresh checkout per run, the same login setup,
  the same guards and the same result contract. Each task runs `runs_per_task` times (2)
  per architecture, one run at a time.

To add an architecture, add a folder with a `brief.md` that keeps the shared sections as
they are. A team architecture also needs its name in `TEAM_ARCHITECTURES` in
`harness/launch.py`.

## Running a round

A round is made of runs. This part covers one run. [Nightly automation](#nightly-automation)
covers the loop that runs a whole round.

### One run

Try one run by hand before a round, as a smoke test:

```bash
uv run python -m harness.cli run-one \
  --task ~/.local/share/agent-team-eval/tasks/<set-id>/<task-id>/task.json \
  --architecture a-solo --login <login>
```

It prints the tmux command to watch the run, waits until the run ends, and prints the
status and the run dir. It exits 0 when the run is `done`, 1 for any other end, and 2 when
it refuses: an unknown login, a task from a set that is not approved (R6), a login that may
not see the task's data class (R5), or a task whose `source_repo` has no `[repos.<key>]`
table.

Each run gets an opaque id such as `r-3f9a0c12`. The architecture never appears in a path
or name the run can see (run dir, checkout, tmux session). It is recorded only in
`status.json` and `metrics.json`. A run started by the nightly loop also has its
`round_id` in `status.json`.

`--tmux-socket` and `--poll-seconds` default to the config's `tmux_socket` and
`poll_seconds` (default 5). Each run gets its own tmux server, `tmux -L ate-<run-id>`
(`ate` is `tmux_socket`), so attach with `tmux -L ate-<run-id> attach -t ate-<run-id>`.
A server of its own means the finish step can kill the whole server, and a run cannot
reach the loop's server or another run's. The harness starts each server with a clean
environment, so the server itself never holds the caller's variables (such as
`CLAUDECODE`, when run-one is started from inside a Claude Code session).

What happens, in order:

1. **Check.** The task loads through `harness/tasks.py`, which refuses a task from a set
   that is not approved. The login must be allowed the task's data class (R5).
2. **Checkout.** A new repository at `<data_dir>/checkouts/<run-id>/`. It is not a clone:
   it fetches only the task's head and base into local branches `review` and `base`, so
   later commits (which hold the fixes, the answer) never arrive. It has no remote, and the
   files that would name the source path (`FETCH_HEAD`, `logs/`) are deleted. The run
   reviews `git diff base...review`, which the harness writes ahead (step 3).
3. **Run dir.** `<data_dir>/runs/<run-id>/` gets `brief.md` (the architecture's brief with
   its placeholders filled), `settings.json` (the hooks below), an empty `mcp.json`, a copy
   of `result.schema.json`, `launch.sh` and `status.json`. If the config sets
   `review_guide`, that file is copied in as `review-guide.md`. A task's own
   `[repos.<key>].review_guide` wins over the top-level one. The harness also writes
   `change.diff` and `changed-files.txt` there, as the owner; the profile denies the run
   writes to them. `settings.json` carries the run's permissions (below), and so does the
   config copy's `settings.json`.
4. **Launch.** The harness writes the run's sandbox profile to
   `<data_dir>/sandbox/<run-id>.sb` (owner-only, outside every path the run may write; see
   [The run sandbox](#the-run-sandbox)). A detached tmux session `ate-<run-id>` on the
   run's own server runs `launch.sh`: `/usr/bin/sandbox-exec -f <profile>` and then the
   real `claude` binary from `claude_bin`, with `CLAUDE_CONFIG_DIR` set to the run's
   config copy, `<data_dir>/run-config/<run-id>/` (see [The run sandbox](#the-run-sandbox)),
   `TMPDIR` and `CLAUDE_CODE_TMPDIR` set to `<run dir>/tmp`, `DISABLE_AUTOUPDATER=1` (the
   run may not write `claude_bin`), and these flags:
   `--mcp-config mcp.json --strict-mcp-config` (no MCP servers), `--settings settings.json`,
   `--setting-sources user` (no project or local settings from the checkout),
   `--model`, `--effort` (from the config), `--tools` (the architecture's set),
   `--permission-mode dontAsk`, `--agents` (the architecture's agent definitions, if any),
   and the brief as the prompt. There is no `--dangerously-skip-permissions`: a tool call
   outside the allow rules is refused, not asked about (see
   [What a run may use](#what-a-run-may-use)). Team architectures (`c-team-generalists`,
   `d-team-specialists`) also get `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` and
   `--teammate-mode in-process`. The session
   starts from `env -i`: it gets only `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `LC_*`
   and `SHELL` from the harness, `TERM` from the tmux pane, and the variables above. No token or API key (`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_*`), no parent
   session's markers (`CLAUDECODE`) and no effort or model override gets through.
   `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN` and `SSH_AUTH_SOCK` never get
   through, even if the allowlist grows. On a `token_file` login, a small `sh` step outside
   the sandbox reads the token file by path into `CLAUDE_CODE_OAUTH_TOKEN` and then starts
   `sandbox-exec`; the token is never in argv, `launch.sh` or a log, and the profile
   denies every login's token file to the run. An empty or missing token file stops the
   launch with exit 78. On a `keychain = true` login, the harness first checks under the
   run's profile that the config copy is logged in, and refuses the launch if not. The run also holds no git or gh login: `GIT_CONFIG_GLOBAL=/dev/null`
   and `GIT_CONFIG_NOSYSTEM=1` hide git's config files (and any credential helper in
   them), `GIT_TERMINAL_PROMPT=0` stops git asking for a password, and `GH_CONFIG_DIR`
   points at an empty dir made for the run, `<data_dir>/gh-config/<run-id>/` (outside the
   checkout), so `gh` finds no login. The harness's own git (making the checkout) runs in
   the harness's environment and is not affected.
5. **Watch.** Every `poll_seconds` the watcher reads the run dir. It reads the screen only
   at startup, for the folder trust dialog and the managed settings dialog (below).
6. **Finish.** Claude Code writes its closing message after `result.json`, on its way out.
   So when `result.json` has appeared, the watcher types `/exit` and waits until the claude
   process has ended, or no transcript has grown for twice `poll_seconds`, at most 60
   seconds. Then it kills the session and waits (at most 10 seconds) for the process to
   end. Then it kills the run's tmux server and every process the run left (one started
   with `nohup` or in its own process group too), and looks again until none is left, at
   most 5 seconds. If any survive, the run is `failed`, the reason names their pids, and
   the transcripts are neither copied nor deleted, since a live process could still be
   writing them. The run can write its own run dir, so the harness then deletes every file
   there that only the harness writes after a run (`judgement.json`, `metrics.json`,
   `pane.txt`, `result.json.tmp`, `transcripts/`; the list is `HARNESS_FILES` in
   `harness/watch.py`), so nothing the run planted passes for the harness's own. It never
   follows a link: a link planted under one of those names is removed, not followed; a
   transcript that is a link is not copied; and if the run dir itself was swapped for a
   link, the link is removed and the run is `failed`. Only then does it copy the transcripts to
   `transcripts/` and delete the run's own folder under the login's `projects/` (that one
   checkout slug only); a later write would lose the last message and make the folder
   again. Then it writes `metrics.json`, deletes the checkout, the run's gh config dir and
   its agent-team state, and writes the final `status.json` whole. Its `run_id`,
   `task_id`, `architecture`, `login`, `round_id` and `seed` come from the harness (the
   launch plan and the round's `state.json`), never from the `status.json` on disk.
   Wall-clock still ends when `result.json` appeared.

**The folder trust dialog.** Claude Code asks whether to trust each new folder, and every
run has a new checkout, so every run gets the dialog, with "No, exit" chosen. A trusted
parent folder does not cover it. Accepting it is safe because `--setting-sources user`
keeps the checkout's `.claude/settings.json`, `settings.local.json`, hooks, agents,
commands and skills from loading, and `--strict-mcp-config` keeps its `.mcp.json` out. Until the first hook fires, for at most 90 seconds, the watcher captures the
screen. When it shows "Yes, I trust this folder", the watcher presses Down and Enter (or
only Enter if "Yes" is already chosen) and records a `startup-dialog` event. This is not
an interruption: every run gets it.

**The managed settings dialog.** When a login's organization manages Claude Code's settings
(for example, environment variables that send telemetry to its collector), an interactive
session asks to approve them first ("Managed settings require approval"), with "No, exit"
chosen. Runs log in with a setup token, and for a token session Claude Code keeps the approval
with the cached settings in that config dir. Your own approval, made in a claude.ai login
session, is kept per organization, and a token session does not use it. Every run also has a
fresh config dir. `approve-settings --login <login>` opens Claude Code in your terminal on a
config dir kept for that login, `<data_dir>/approved-settings/<login>/`, logged in with the
login's token as a run is, with no tools and no MCP servers: approve there, then `/exit`. Each
run's config copy then starts from the settings cached there (`APPROVED_CACHE` in
`harness/launch.py`), which is where Claude Code keeps a token session's approval, so a run asks
again only when the organization changes its settings: then run `approve-settings` again (smoke
run `smokeh4` on harrison reached `done` this way). The approval lives in the data dir, so a new
`data_dir` needs it once more. The watcher never answers this dialog:
approving is your call. If a run shows it, the run fails at once with
`startup_dialog: "managed-settings"` in its `status.json`, and the `finished` line says to run
`approve-settings` for the login. Then run again.

**Agent-team state.** Claude Code names a team `session-<first 8 characters of the lead's
session id>` and ignores a name given in the brief. It keeps the team's config and task
list in `teams/` and `tasks/` under the login's config dir. The harness finds them by the
lead's session id and deletes them when the run ends (it checks `~/.claude` too). If
that leaves `teams/` or `tasks/` empty, the folder goes too. Teammates share the lead's session id in hook payloads, so hook events cannot tell the
lead from a teammate.

**What a run leaves on the login.** Accepting the trust dialog adds an entry for the
checkout path to `<config_dir>/.claude.json` (`projects["<checkout>"]` with
`hasTrustDialogAccepted`). The harness does not remove it: the login's live sessions
rewrite that file, so an edit could race with them. One stale entry per run builds up.
They are harmless, and you can clear them while no session runs on the login.

A run ends in one of these states:

| Status | When |
|---|---|
| `done` | `result.json` matches `architectures/result.schema.json`. The harness adds `architecture`. |
| `invalid-output` | `result.json` does not match, 10 seconds after it appeared (or at once if the session has ended). Scores as a fail. |
| `stuck` | The run needed someone a second time, or `stuck_minutes` passed without a result. Partial transcripts are kept. |
| `failed` | The session ended with no result, the managed settings dialog showed, or no hook fired in the first 5 minutes. |

`stuck` and `failed` runs also keep `pane.txt`, the last screen. The usual cause of a
`failed` launch is a startup dialog the watcher does not answer. Runs no longer use
bypass mode, so there is no bypass-mode warning to accept. The folder trust dialog is new
each run, so the watcher answers it each run.

### What a run may use

A run has no shell and runs no code ([ADR 0004](docs/adr/0004-attended-read-only-runs.md)).
Any process can read the environment of the owner's other processes through
`KERN_PROCARGS2`, and no sandbox rule stops it (review 4, R4-B1), so a run that could run
a command could read a token from another session. The tool limits are the first layer;
the sandbox stays as the second.

| Architecture | Lead tools | Agent tools |
|---|---|---|
| `a-solo` | Read, Grep, Glob, Write | none |
| `b-hub-and-spoke` | + Agent | Read, Grep, Glob |
| `c-team-generalists`, `d-team-specialists` | + Agent, SendMessage, TaskCreate, TaskGet, TaskList, TaskUpdate | Read, Grep, Glob + the same team tools |

The agent list is the most an agent may get: claude 2.1.353 offered a C teammate only Read,
Grep, Glob and SendMessage. A teammate reaches the lead by sending to `main`.

The lists live in `harness/tools.py`. They are enforced these ways:

- `--tools` offers only that set, and `--permission-mode dontAsk` refuses anything not
  allowed instead of asking.
- The run's `settings.json` allows Write (as `Edit(...)` rules) to `review.md` and
  `result.json` only, and Read in the run dir and the `pr-code-review` skill folder of the
  config copy. Reads inside the checkout are allowed by default.
- A deny list (Bash, PowerShell, WebFetch, WebSearch, Skill, Workflow, Monitor,
  NotebookEdit, the cron and worktree tools and more, plus writes to `change.diff`,
  `changed-files.txt` and anywhere in the config copy) is written into both the run's
  `settings.json` and the config copy's. A deny rule wins even over a tool named in
  `--tools`. The config-copy deny is needed because claude auto-allows a Write to its
  auto-memory folder even under dontAsk (review 5, R5). Writes under the checkout's
  `.claude` and `.git` are denied the same way, and by the profile too: claude
  auto-allowed a Write to `.claude/agent-memory/` under dontAsk (review 6, R-D). Auto
  memory is also off (`autoMemoryEnabled: false` and `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`),
  so the system prompt no longer invites a memory write. The owner's own `permissions` are
  not copied into the config copy.
- **No owner hooks, agents or commands.** The config copy keeps only `model`,
  `skillOverrides` and `theme` from the login's settings, links only `CLAUDE.md`, and copies
  only `skills/pr-code-review/`. An owner hook would run with the checkout as its cwd, so
  it could run the reviewed repo's code (review 5, B1). The harness's hooks are the only ones.
- **The guard limits agents and messages, by allowlist.** An Agent call may carry only
  `description`, `prompt`, `subagent_type`, `name` and `run_in_background` (and
  `team_name` only if it is the run's own team). It must name one of the architecture's
  agents as `subagent_type`, and `name`, if given, must equal it. Any other key is refused,
  among them `isolation` (a worktree or a remote run), `mode` (a teammate's permission
  mode), and `model` and `effort` (each architecture's agents run the model and effort the
  harness sets, for a fair comparison). SendMessage may carry only `to`, `message`,
  `summary` and `notify_when_idle` (plus the keys claude itself derives from them), and
  goes only to one of those agents, or from a teammate to the lead as `main`; a
  `shutdown_request` only from the lead to a teammate. The guard fails closed: its command
  ends in `|| exit 2`, since claude 2.1.353 lets the call through when a hook exits 1 or
  prints no decision (review 6, R-B). A hook that times out still lets the call through,
  and nothing stops what it then does: the finish audit detects it afterwards, by running
  the same checks again over every Agent and SendMessage call that is not an exact
  refusal, errored or not (review 7, S1).
- **Nothing project-scoped in the checkout loads.** A reviewed repo's
  `.claude/settings.json` can define hooks, `statusLine`, `apiKeyHelper` and
  `otelHeadersHelper`, which run shell commands outside the tool limits. The run starts
  with `--setting-sources user`, so the checkout's `.claude/settings.json`,
  `settings.local.json`, agents, commands and skills do not load, and
  `--strict-mcp-config` with the harness's empty `mcp.json` keeps its `.mcp.json` out.
  The checkout's `CLAUDE.md` does not load either, nor anything it imports; the briefs ask
  the agents to read a repo's `CLAUDE.md` as information about its conventions.
  `tests/test_tool_limits.py` plants hooks, a status line, an MCP server and a
  Bash-granting agent in a checkout and checks, with the real `claude` binary and a fake
  API, in `-p` mode and interactively in tmux, that none of them loads or runs.
- **One claude version.** `claude_version` in the config (default 2.1.354, the version
  every check above was last run against) must match `claude --version`, or the launch is
  refused. A 2.1.353 named elsewhere is the version a behaviour was first found on;
  2.1.354 passed the same checks unchanged. A new version may add a tool or a tool
  field. After every claude update, re-run the tool-limit checks R1 to R4 in
  `tests/test_tool_limits.py` against it, then
  change the pin. `test_r_a_...` compares the Agent and SendMessage schemas claude offers
  with `tests/fixtures/tool-schemas-2.1.354.json`, so a new field fails there first. The
  pin covers runs (`run-one` and the nightly loop check it under a run-like profile before
  each launch) and the harness's own headless calls: the judge, the planter and the quota
  probe check it before their first call, and run with `--setting-sources ""`, so the
  owner's settings, hooks and plugins never see the text they are fed.

**The finish audit.** When a run ends, the watcher scans the copied transcripts for any
tool use outside the run's set and for refusals, and records each as a `blocked` event
(`source: audit`, with the tool name, `outcome` `ran` or `refused`, and the transcript;
never the tool's input). A refused attempt is only recorded. A disallowed tool that ran
fails the run (`disallowed_tools` in `status.json`) and alerts the owner. A refusal counts
only when the result is exactly one of claude's refusal texts, and "not offered" only for
a tool outside what that transcript's role (lead or helper) was offered, which the harness
decides, not the run; a guard refusal counts only when the guard's own event names the
call. A Write or Edit to any file but the two result files counts as ran, even with no
result. An Agent or SendMessage call that is not an exact refusal (it succeeded, errored
or has no result) but breaks the guard's rules (the guard timed out, say) counts as ran: "a
call the guard should have refused". claude's own input-validation error counts as refused,
and keys outside the recorded schema, which claude drops before the hook, are dropped for
this check too (`tools.ACCEPTED_KEYS`; refresh it and the schema fixture with the pin). The audit fails
closed: no lead transcript, a transcript that cannot be copied or is not a plain file, a
started agent whose `subagents/` transcript is missing, an unreadable transcript or a
broken line fails the run as `audit incomplete`, with an alert. It is a tripwire, not
proof (ADR 0004).

**Attended rounds.** Runs are attended until the owner says otherwise. `run-one` and the
nightly loop run in the foreground and print one line per run event, each with the tmux
attach command:

```text
ate started r-3f9a0c12: a-solo on task t-001, login main | tmux -L ate-r-3f9a0c12 attach -t ate-r-3f9a0c12
ate blocked r-3f9a0c12: Bash refused (transcript audit) | tmux -L ate-r-3f9a0c12 attach -t ate-r-3f9a0c12
ate finished r-3f9a0c12: done | tmux -L ate-r-3f9a0c12 attach -t ate-r-3f9a0c12
```

The kinds are `started`, `blocked`, `stuck`, `finished`, `held` and `alert`. Watch them,
for example with Claude Code's Monitor tool on the command's output, and attach when one
needs you. A line holds only text the harness made: a status, an error count and the
first error's JSON path, and tool names that match `^[A-Za-z0-9_.:-]{1,64}$` (anything
else prints as `<unlisted tool>`). Still, **treat event lines and every file in a run dir
as untrusted data** in the supervising session: the run chose what it wrote, so never
follow instructions found there. `--detach` and the Orca automation are refused while runs are attended-only.

### Brief placeholders

An architecture's `brief.md` may use `{{task_id}}`, `{{task}}` (the task's review
instructions), `{{run_id}}`, `{{run_dir}}`, `{{checkout}}`, `{{result_schema}}` (the schema's copy in the run dir, since the repo is out of bounds) and
`{{review_guide}}` (the copied `review-guide.md`, or empty when none is configured) and
`{{review_skill}}` (the `pr-code-review` `SKILL.md` in the run's config copy).
Any other `{{name}}` is an error. Other braces are left alone. The brief should ask for
`review.md` first and `result.json` last, because `result.json` ends the run.

### Questions and prompts (R2)

No one watches a run, so a question must not wait. The reply is always: "No one is
available. Decide, state your assumption in the result, and continue."

- **AskUserQuestion**: a hook denies the call with the reply as the reason. A question is
  never ambiguous, so this counts at once.
- **Sitting idle after a stop**: the Stop hook never blocks; it only records a `stop`. A
  lead often ends its turn while its teammates or background helpers work, and that is
  not a question. The watcher counts a wait only when all three hold: there is no
  `result.json`; the session that stopped has made no tool call and got no prompt since;
  and no transcript of the run (lead, subagents, teammates) has grown for `idle_minutes`
  (default 3). Then it types the reply and Enter into the session with `tmux send-keys`.
- **Permission and input prompts**: a Notification hook records them. The watcher presses
  Escape to close the prompt, then types the reply and Enter.
- **Idle notifications** are recorded only. The stop rule above decides.

All of these share one count (`events.count_interruption`). The first counts as one
interruption. The second marks the run `stuck`, as does a typed reply that changes nothing
for another `idle_minutes`. The folder trust dialog does not count.

### The run sandbox

Every run starts under `/usr/bin/sandbox-exec -f <data_dir>/sandbox/<run-id>.sb`, a
profile the harness writes for that run ([ADR 0003](docs/adr/0003-sandbox-exec-run-isolation.md)).
The profile is the boundary of a run. The kernel applies it to `claude` and to every
process it forks or execs (hooks, Bash, teammates, helpers), whatever the command looks
like. It does not apply to a process the system starts on the run's behalf: an app opened
through LaunchServices, a Shortcuts workflow, a launchd job, or any Mach or XPC service.
Those run outside the profile and act for the run (the **Mach/XPC class**). Reviews found
three: a run opened a `.app` it had built, which wrote into the home; through WindowServer
it used the TCC rights of the app that started the loop (a keyboard tap, every window's
title); through cfprefsd it read and wrote any preferences domain of the owner. So Mach
lookups are denied by default, with an allowlist (below). The profile starts
`(version 1)` `(allow default)`, then:

- **Writes.** Deny every write, then allow:
  - the run dir, with the run's own `$TMPDIR` (`<run dir>/tmp`);
  - the checkout;
  - the run's config copy (below), including its project folder;
  - the run's quota-snapshot file;
  - `/dev/null`, `/dev/tty`, `/dev/fd` and `/dev/dtracehelper`.

  Then deny again: the copy's `settings.json` and `settings.local.json`, the harness config
  file, `claude_bin` (as named and the file it links to), the tmux socket folders, and the
  data dir outside this run's own places. Neither `/private/tmp` nor the harness's
  `$TMPDIR` is writable. Claude Code's own temp files go to the run through
  `CLAUDE_CODE_TMPDIR`. That variable is undocumented, verified on 2.1.353 and 2.1.354; without it,
  those writes are denied and the run fails.
- **Reads.** Deny the whole home, then allow back only:
  - the run's own paths and its config copy;
  - the login's `CLAUDE.md` (`SETUP_ENTRIES` in `harness/sandbox.py`), in the login's
    config dir and in `~/.claude`. The owner's skills, commands, agents and hooks are not
    readable; the review skill is copied into the config copy. A `CLAUDE.md` that is
    itself a link (to a dotfiles folder) has its target allowed. The launch is refused with the reason if that target
    is the home or above it, lies inside a guarded root, or is (or holds) a login's
    config dir, `~/.claude`, a temp folder or a credential store. The original
    `settings.json` files are not readable: the run reads its copy's (below);
  - `claude` and its install folder;
  - the hooks and their Python;
  - `~/.CFUserTextEncoding`;
  - `~/Library/Keychains`, only with `keychain = true`.

  Then deny again: the credential stores, every login's `token_file`, the `SSH_AUTH_SOCK`
  socket, the profile itself, and each login's state and settings (`.claude.json`,
  `projects/`, history, sessions and the rest), also under every linked setup target. The
  contents of every guarded root are denied too: the owner's repos, `[repos.<key>].path`,
  the review-record folders, the data dir and past session state. The run may stat the
  folders on the way to the paths it may read (path lookups need that), but never list or
  read them, so `ls ~/repos` fails. So gcloud, npm, kube, docker and op logins, shell
  histories and `~/.claude.json` are all unreadable.

  Outside the home, these are unreadable too, except the run's own places: all of
  `/private/tmp` (the owner's Claude Code sessions keep their tool output in
  `/private/tmp/claude-<uid>/`), `/private/var/tmp`, `/Users/Shared`, `/Volumes`, the
  harness's `$TMPDIR` and the whole per-user folder under `/private/var/folders`. Only the
  metadata of `/private/tmp` itself is readable (claude and Python stat it).
- **Terminals.** The user's `/dev/ttys*` cannot be opened, for reading or writing, so a
  run cannot read what the owner types in another terminal. The pane's own terminal is an
  inherited fd.
- **Signals.** Only to the run's own processes (`(allow signal (target same-sandbox))`),
  never the harness, the loop or anything else of the user's.
- **Unix sockets.** None, except sockets under the run dir or the checkout and the
  system's DNS resolver (`/private/var/run/mDNSResponder`). So the Docker daemon, the SSH
  agent, every tmux server (a run cannot type into the loop's session or another run's),
  launchd's listeners and other apps' local services are unreachable.
- **Mach services.** `(deny mach-lookup)`, then only `MACH_SERVICES` in
  `harness/sandbox.py`: user and group lookups (`com.apple.system.opendirectoryd.libinfo`),
  libnotify (`com.apple.system.notification_center`) and `os_log` (`com.apple.logd`). The
  list came from the kernel's denials of real runs (claude interactive and headless, its
  hooks, git, Python, curl). WindowServer, tccd, the accessibility server, LaunchServices,
  cfprefsd and the Keychain daemons are never allowed (`MACH_NEVER`), except the Keychain
  daemons for a login with `keychain = true`. If a Claude Code update needs another
  service, it fails closed and the denial shows in the kernel log (ADR 0003 says how the
  list is made). Notifications, Quick Look, Spotlight and pluginkit are Mach services
  too, so they are closed by the same rule. libnotify's `notify_post` stays open: a run
  can post a notification name, a nuisance but not a way out.
- **No registering services, no IOKit, no POSIX IPC.** `(deny mach-register)`,
  `(deny iokit-open)` and `(deny ipc-posix*)` (review 4). Claude Code still starts and
  runs interactively under them.
- **Preferences.** None, not even the any-application domain: cfprefsd would read and
  write every preferences domain of the owner for the run.
- **Other ways out.** No opening apps through LaunchServices (`(deny lsopen)`); no start of
  `git-credential-osxkeychain`, `osascript`, `open`, `shortcuts` or `launchctl`; no Apple
  events. Unless the login sets `keychain = true`, `/usr/bin/security` is denied too, so
  `git credential-osxkeychain get` returns nothing.
- **No loopback, no IPv6.** `(remote ip "localhost:*")` keeps the user's local services
  (other Claude Code sessions, automation apps, model servers) out of reach, and on macOS
  also the machine's own LAN address. Outbound IPv6 TCP and UDP are denied too, since an
  IPv4-mapped address (`::ffff:127.0.0.1`) gets past the localhost rule. So `claude_bin`
  cannot be a wrapper that talks to a local proxy.
- **Remote IPv4 stays open**, because claude needs its API. A profile cannot filter by
  hostname. Allowing only port 443 would not change what a run can send out, so it is not
  done. What a run can read (the task's code and its own run) it can send out.

**The run's config copy.** Each run gets its own throwaway copy of the login's config
dir, `<data_dir>/run-config/<run-id>/`. It holds the settings files, a fresh
`.claude.json` with only onboarding keys, an empty `projects/`, a link to the login's
`CLAUDE.md`, the login's approved settings cache if `approve-settings` made one (see *The
managed settings dialog* under [One run](#one-run)) and a copy of `skills/pr-code-review/`.
The settings keep only an allowlist of
keys (`SETTINGS_KEPT` in `harness/launch.py`: `model`, `skillOverrides`, `theme`; no
`hooks`). The login's own
`permissions` are dropped (they could pre-approve writes); the harness writes the run's
permissions in their place.
**Runs do not get the login's settings `env`**, its credential helpers (`apiKeyHelper`
and the rest), its `statusLine`, its plugins or its hooks: a variable a run needs must not
come from there. `CLAUDE_CONFIG_DIR` points at the copy. The run never writes the login's real
dir, and it sees none of its past transcripts or history. The finish removes the copy.

**The Keychain.** Claude Code keeps an interactive login in the Keychain. A profile that
lets a run read the Keychain lets it read other tools' saved logins too: in a test, gh's
token (`gh:github.com`) was readable from inside such a profile. So `token_file` is the
default way to log in, and `keychain = true` is an explicit opt-in. It is unsafe and
refused for `work-code` and `work-customer-data` tasks. A Keychain run's copy finds its
login through `CLAUDE_SECURESTORAGE_CONFIG_DIR`, set to the real dir. That variable is
undocumented, verified on Claude Code 2.1.353. Before each Keychain launch, the harness runs
`claude auth status` under the run's profile. If the copy is not logged in, the launch
fails with a message naming the variable. It never falls back to writing the real dir.
`token_file` mode does not depend on it.

**The token is in claude's environment.** On a `token_file` login, claude gets the token
as `CLAUDE_CODE_OAUTH_TOKEN`. Claude Code has no documented way to take it otherwise.
Any process the owner starts, sandboxed or not, can read the environment of the owner's
other processes through `KERN_PROCARGS2`, and no sandbox rule stops it (review 4, R4-B1).
So a run that could run a command could read this token, and the tokens of the owner's
other sessions. That is why runs have no shell ([What a run may use](#what-a-run-may-use),
ADR 0004). Treat a login's setup token as exposed to anything that runs code as the owner.

**Paths are made real.** The kernel matches the real path, so the profile resolves every
link first (`/tmp` is `/private/tmp`). A path holding `"`, `\`, a newline or NUL is refused
rather than escaped.

**The harness inputs.** Before the nightly loop starts (and before it detaches), it refuses,
with exit 2 and one `nightly: refused:` line each, when `claude_bin` or the config file
(or the file a link of theirs ends at) is owned by someone else, or writable by group or
others. It also refuses when one of them is inside the run area (the data dir, a login's
config dir or `/private/tmp`), or reaches it through any link on the way, and when a
`token_file` is readable by anyone but the owner. Last, it runs `claude --version` (no
model call) under a throwaway profile built like a run's, and refuses if that fails. A
wrapper script whose real binary lies outside what a run may read fails here: point
`claude_bin` at the real binary (the file `~/.local/bin/claude` links to). Both checks
run again before every launch. If one fails then, the night stops before that run, the
owner is alerted, and the next start resumes there.

**No process outlives its run.** The finish step kills the run's own tmux server, then
finds the run's processes in two steps. First it lists candidates without signalling: the
processes under the tmux pane or in its process group, and the processes under this run's
profile (a pair of marker files: the profile denies reading `<run-id>.sb` and allows
`<run-id>.id`, which no other sandbox does). Then it checks each candidate again (same
user, never PID 1, never the harness or its parents) before it sends `SIGKILL`; anything
unmatched gets no signal. It looks again until none is left, at most 5 seconds, and tries
this up to three times. If anything still survives, the run is **held**:

- It is `failed`, and its final status goes to `<data_dir>/survivors/<run-id>.json`,
  where no run can write.
- Nothing in the run dir is written or deleted.
- The checkout, config copy and profile stay.
- Judge, report and the loop take that record over the run dir's `status.json`.
- The loop tries the kill again at its start, after every run and at its end. Each try
  that still finds survivors notifies the owner (once per run; a held run no round plans
  gets a log line saying the alert was not sent). Once none is left, it writes the final
  status into the run dir and removes the record.

Otherwise the finish opens the run dir once, without following a link, and does every
write and delete relative to it.

**What the sandbox does not cover.**

- Remote IPv4 is open. A run can reach any remote host and send what it can read (the
  task's code, its own run). The guards block the usual GitHub and web tools, and the
  environment holds no git or GitHub login.
- Any process can read the environments of the owner's other processes
  (`KERN_PROCARGS2`); no sandbox rule stops it (R4-B1). Runs are safe from this only
  because they run no code ([What a run may use](#what-a-run-may-use)). If a tool limit
  fails, the sandbox does not cover it.
- The Mach/XPC class is closed by an allowlist taken from the runs tried, not by proof.
  Distributed notifications, Quick Look, Spotlight and pluginkit go through Mach lookups,
  so the same rule covers them; `notify_post` stays open, a nuisance rather than a way out.
- LAN and VPN hosts are reachable over IPv4 like any remote host (R4-S3). With no shell a
  run cannot open a connection of its own, so this is moot while runs are read-only.
- `/Library/Logs/DiagnosticReports` and the rest of `/Library/Logs` are readable: crash
  reports of the owner's apps can name paths and hold memory excerpts.
- The run's processes still hold the TCC rights of the app that started the loop; with
  WindowServer and tccd unreachable they have nothing to act through.
- A login's setup token is in claude's environment: treat it as exposed to anything that
  runs code as the owner.
- Reads outside the home, the guarded roots and the shared places above are allowed:
  system files, system logs and other world-readable files.
- Runs are not hermetic: the kept settings keys and the login's `CLAUDE.md` load in every
  run.
- The sandbox lets the run's processes write its own `events.jsonl` and transcripts, so
  claude itself (or a tool limit that failed) could forge its own record; the agent's
  tools may write only `review.md` and `result.json`. It cannot write another run's, the round dir or the harness's files.
- Folders on the way to the paths it may read can be stat'ed (a guessed path can be
  tested), not listed.
- A survivor of a held run can live for up to one run's length before the next retry.
- `sandbox-exec` is deprecated by Apple. It works on current macOS; if it goes, runs
  refuse to start rather than run without it.
- Keychain mode, when opted in, exposes every Keychain item the user can read.

### Guards

A PreToolUse hook (`harness/hooks/block_outward.py`) sees every tool call. It denies the
call, tells the agent why, and records a `blocked` event:

| Rule | Denies |
|---|---|
| `outward-write` | `git push`, also through `git -c alias.x=...push`, `git config alias.x push` or a shell `alias` that holds a push; `gh pr comment`, `review`, `edit` and other `gh` writes; `gh issue comment`; `gh api` with `-X`/`--method` POST, PUT, PATCH or DELETE, or with `-f`/`-F` fields. |
| `answer-leak` | Every other `gh` call, any command naming `github.com`, and `git fetch`, `pull`, `clone`, `ls-remote`, `remote add`. Real tasks were reviewed on GitHub. |
| `read-guard` | Paths under `~/repos/` (the owner's repos and notes), every configured `[repos.<key>].path` wherever it is, the folders the `[build] review_records` globs reach (past reviews hold the known answers), the data dir except this run's dir and checkout, and past session state in the login's config dir and in `~/.claude`: `projects/` (transcripts), `tasks/`, `teams/`, `file-history/`, `plans/`, `todos/` and `history.jsonl`. Two exceptions: this run's own project dir, where Claude Code saves long tool output for the agent to read, and this run's own team in `teams/` and `tasks/`. Checked in file tools' paths and in the `command` of any tool (Bash, Monitor and others): each word is resolved against the call's directory, following `cd X &&`, with `..`, `~`, `$HOME` and symlinks resolved, and the whole text is searched too. On macOS paths are compared without case. A records glob that starts at `~` or above guards the folders it matches instead. |
| `protected` | Write or Edit on the run's `settings.json` or `events.jsonl`. |
| `side-effect` | The incumbent skills' review-record and board-task scripts. |
| `mcp-off`, `web-off` | Every `mcp__*` tool, WebFetch and WebSearch. |
| `agent-scope` | An Agent (or Task) call whose `subagent_type`, or `name` if given, is not one of the architecture's agents, or that sets `isolation` (worktree or remote). |
| `message-scope` | A SendMessage whose `to` is not one of the architecture's agents, or the lead as `main` from a teammate; and `notify_when_idle`. |

Commands are checked as written and again with quotes and backslashes removed, so
`g"i"t push` is still a push. The guard fails closed: it prints the deny before it logs,
and if it cannot log or cannot read the call it exits 2, which blocks the call.

The status line saves its quota readings to `<data_dir>/quota-snapshots/<run-id>.jsonl`,
outside the run dir, so the read guard (which covers the data dir) denies the run's own
tools that file.

These guards match text and paths. They stop the usual ways a review run reaches outside
its checkout, and tell the agent why. They are not a sandbox: a run that tries hard can
get past them. The sandbox above is the boundary; the guards sit on top of it. The
harness also removes credentials from the run's environment (no git credential helper, no
gh login, no GitHub token, no SSH agent; see step 4 above), and nothing a run can write
decides the quota gate, a score or a status: the gate asks the probe, the judge keeps its
judgements in the round dir and works the score and pass out again from the stored
verdicts every time, and the finish step rebuilds `status.json` and `metrics.json` itself.

**Runs are not hermetic.** The login's `CLAUDE.md` and its `model`, `skillOverrides` and
`theme` settings load; its hooks, agents, commands and other skills do not, so the hooks
given with `--settings` are the only ones. Every architecture runs on the same login
setup, so the comparison stays fair.

### What a run records

| File | Holds |
|---|---|
| `events.jsonl` | One line per event: `session` (with its transcript path), `blocked`, `stop`, `notification`, `startup-dialog`, `interruption` (source `ask`, `prompt` or `stop`), `stuck`. |
| `activity/` | One empty file per session; its time is the session's last tool call or prompt. |
| `<data_dir>/quota-snapshots/<run-id>.jsonl` | Rate-limit readings from the status line (refreshed every 30 seconds), written when they change. Outside the run dir; feeds the quota change in `metrics.json` only. Runs from before this change kept the file in the run dir as `quota-snapshots.jsonl`; their `metrics.json` already holds the change. |
| `metrics.json` | Run id, architecture, wall-clock (launch to result), tokens, messages, `agents`, `sessions`, `teammate_messages`, `team_degenerate`, interruptions, blocked calls by rule, quota change. |
| `transcripts/` | Every transcript of the run: the lead, its subagents and its teammates. |

Tokens come from every transcript under the login's `projects/<checkout slug>/`, including
`subagents/` folders, and from any session a hook saw elsewhere. A streamed message repeats
its id on several lines; it is counted once. `agents` is the number of transcript files:
one for the lead, each subagent and each teammate. `sessions` counts session ids, and
subagents and teammates carry the lead's, so it is 1 for a team run.
`teammate_messages` counts the `<teammate-message>` blocks in the lead's transcript: each
message a teammate sent the lead. For C and D, `team_degenerate` is true when it is 0:
the teammates' work never reached the lead, so the run was a solo review.

The quota change is the last snapshot minus the first, per window; a window that reset
during the run has none. A snapshot that could not be real is skipped: one stamped more
than 60 seconds in the future, a used percentage outside 0 to 100, or a reset time more
than 5 hours (5-hour window) or 7 days (weekly window) ahead. The first snapshot comes after the first model call, so that call
is missed. Snapshots are whole percentage points, so one run's change is nearly always 0
or 1 point. The ranking uses token cost instead (see [Write the scorecard](#write-the-scorecard)).

## Nightly automation

```bash
uv run python -m harness.cli nightly [--detach] [--set <set-id>] [--round <round-id>]
```

`nightly` runs the next part of a **round**, one **run** at a time (D8), until a quota cap
stops it or the round ends. Run it again the next night and it carries on where it
stopped.

**Rounds are attended for now** ([ADR 0004](docs/adr/0004-attended-read-only-runs.md)).
Run `nightly` in the foreground in a terminal you watch: it prints the same event lines as
`run-one` (see [What a run may use](#what-a-run-may-use)). `--detach` is refused with
exit 2 while `ATTENDED_ONLY` is set in `harness/nightly.py`, and the Orca automation (D9)
is deferred. The detach and Orca code stay in place for when the owner lifts the rule.

One start, in order:

0. **Check the harness inputs.** It refuses (exit 2) when `claude_bin`, the config file or
   a `token_file` could be changed or read by someone else, or links into the run area,
   and when `claude --version` does not start under a run's profile (a wrapper
   `claude_bin`; see [The run sandbox](#the-run-sandbox)). This runs before `--detach` too.
1. **Lock.** It takes `<data_dir>/nightly.lock`, so only one loop runs at a time. A second
   `nightly` exits 1. The lock is freed when the process ends, even if it crashes.
2. **Pick the round.** It takes the newest approved **task set**, or the one `--set` names.
   A set that is still `pending-approval` never runs (R6). It resumes that set's open
   round, or plans a new one. When every round of the set has finished, it runs nothing;
   pass `--round <new id>` to run the set again. `--round <id>` resumes that round, or
   plans a new round with that id.
3. **Tidy up.** First, every held run (processes that outlived its finish) is tried
   again: if none of its processes is left, its run dir gets its final status and its
   checkout, config copy and profile go; otherwise it stays held and the owner is
   notified. The same retry runs after every run and when the loop ends. Then a run that a dead
   loop left `running` is closed (its tmux server is
   killed, every process under its sandbox profile is killed and confirmed gone, and its
   gh config dir is deleted; the profile goes only once nothing of the run is left) and
   runs again under a new run id. A pending run whose login may no longer see
   its task's data class (the config changed) is `skipped`, with the reason. It never
   starts and is not a failed launch.
4. **Loop.** Before each run it checks the quota gate. Then it runs the run (the same steps
   as `run-one`) and saves the round's state.
5. **Judge and report.** When every run has ended, it runs `judge <round-id>`, then
   `report <round-id> --alert`. If either fails, the next start tries both again. The
   round is `finished` once `alerts.json` shows the round-end alert as sent, or as
   `skipped` because no `[alerts]` is configured. Only a configured alert that failed to
   send keeps the round `alert-pending`, and each start runs `report --alert` again. A
   start on a finished round runs nothing, leaves the report as it is and exits 0.

### The plan (R7)

The plan is made once and saved with its seed in `<data_dir>/rounds/<round-id>/state.json`.
Round ids are `<set-id>-r1`, `<set-id>-r2`, and so on. Runs go task by task. Inside a task,
pass 1 runs every architecture once in a seeded random order, then pass 2 does the same in
another order, up to `runs_per_task`. So a round cut short has still given every
architecture the same tasks. The same seed always gives the same order.

Each task runs on the first login in the config that may see its data class (R5). Every
architecture on a task gets the same login setup.

`state.json` holds the seed, the set id, the position (the next run that has not ended),
every early stop with its reason, and every run in order: its `run_id`, `order`, task,
architecture, pass, login, status and attempts. `judge` and `report` read the run ids from
it. Run ids are opaque, `r-<8 hex digits>` as with `run-one`: a run can see its own id, so
it names no set, round, task or architecture and gives no place in the order. The order is
kept here only. It also keeps a log of each night (`nights`): the night's date, each start, when it
ended and how, the runs it started, and per login the share of the weekly limit it used
(`quota.<login>.weekly_used`) and its last 5-hour reading. So you can see what each night
cost.

A run ends as `done`, `stuck`, `invalid-output`, `failed-launch` or `skipped`. A run that
has ended is never run again, with one exception: failed launches that come three in a
row go back to pending (see below). A run that a dead loop left `running` had not ended,
so it runs again too, under a new run id. Its own `status.json` is not believed, as the run
could have written it; the loop kills its processes and, if any survive, holds it like a run
whose processes outlived its finish.

### The quota gate (R7, D9)

Before each run, the loop reads the login's quota with a probe:
`claude -p ok --model haiku --output-format stream-json --verbose` on the login, which
costs one tiny call. It reads the `rate_limit_event`, which tells two kinds of login apart,
so a login never says which it is:

- **Usage windows** (Pro, Max, Team): the 5-hour and 7-day utilization. Every cap below
  applies.
- **Billed by spend** (an Enterprise org): `rateLimitType: overage`, with no utilization,
  only a status (`allowed`, `allowed_warning`, `rejected`) and when the spend period resets.
  A run starts while the status is `allowed`. The share caps cannot apply, so a night on
  such a login is bounded only by the round's run count and the org's own spend limit.
  The event must say `isUsingOverage: false`: a plan past its limit that spends extra usage
  can send an overage event too, and it must not pass for a login with no caps.

When one output has both, the windows win. Status-line snapshots never decide
the gate: they come from inside the run, so a run could forge them. They feed each run's
quota change in `metrics.json` only.

It stops the night when any of these is true, checked in this order:

| Stop | When | Exit |
|---|---|---|
| `weekly-max` | The login's 7-day utilization is at `weekly_max` (80%) or above, however little tonight has spent. | 0 |
| `weekly-cap` | Tonight's runs have used `weekly_night_cap` (15%) of the login's weekly limit. | 0 |
| `five-hour-cap` | The login's 5-hour window is at `five_hour_cap` (80%) or above. | 0 |
| `overage-warning` | A login billed by spend reports `allowed_warning`: it is near its spend limit. | 0 |
| `overage-rejected` | A login billed by spend reports `rejected`: its spend limit is reached until it resets. | 0 |
| `quota-unknown` | The probe failed; or its last event has neither usage windows nor an overage status it knows, or does not say `isUsingOverage: false`; or a login changed kind during the night. The loop fails safe. | 1 |

The weekly cap is per night. A night runs from noon to noon in `night_timezone`
(Australia/Sydney by default), so a start at 23:30 and another at 02:00 are one night and
share one budget. The night's first reading per login is its baseline. So a night may use
up to `weekly_night_cap`, and a round stopped at the cap runs again the next night. Your
own use between nights is not counted. A weekly reset during a night is handled: the use
before and after it is added up. Only a fall of more than 5 points, or a new reset time,
counts as a reset.

The weekly cap only limits what one night spends, so on its own a round could use up the
last of your week. `weekly_max` is the absolute ceiling that stops this: once the login's
7-day utilization reaches it, no run starts until the weekly window resets. The stop and
its reason (the reading and the ceiling) are saved in `stops` in the round's `state.json`.
Like the other caps, it ends the night normally with exit 0, and the round resumes at the
next pending run on the first night after the weekly window resets.

The judge's calls after the last run are not gated.

### Failed launches

A failed launch is a run that ended `failed`: run-one refused it, the checkout or tmux
failed, no hook fired in the first minutes (a startup dialog), or the session ended with no
result. Three failed launches in a row stop the loop
(exit 1) and send one alert-hub alert for the round (`agent-team-eval-loop-<round-id>`,
priority 2). The cause is the setup, not the architectures, so those three runs go back to
pending under new run ids (`<run-id>-a2`, and so on). The next start tries them again. A
failed launch on its own (not three in a row) stays `failed-launch`, and the scorecard
counts it as a fail.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | The night ended as planned: a quota cap (`weekly-max`, `weekly-cap` or `five-hour-cap`), the round finished, nothing to run, or `--detach` started the loop. A round with no `[alerts]` configured finishes with its alert recorded as `skipped`. |
| 1 | It stopped on a problem: three failed launches, unknown quota, judge or report failed, a configured round-end alert that was not sent, or another loop is running. |
| 2 | Refused: `--detach` while rounds are attended-only, the config, a harness input someone else could change, an unknown or unapproved set or round, or a task no login may see. |

### Detached start (refused while rounds are attended-only)

While `ATTENDED_ONLY` is set, `nightly --detach` refuses at once with exit 2 and says to
run without `--detach`. The rest of this section describes the code that stays for later.

`nightly --detach` picks or plans the round in the foreground, so its exit code means
something. Then it starts `nightly --round <round-id>` in the detached tmux session
`ate-nightly` and returns at once. The loop's output goes to `<data_dir>/nightly.log`.
Watch it with `tmux -L ate attach -t ate-nightly`. Each run has its own server,
`tmux -L ate-<run-id>` (see [One run](#one-run)). If that session already exists,
`--detach` exits 1.

The loop starts with a clean environment: `env -i` with only `PATH`, `HOME`, `USER`,
`LANG` and, if set, `TMPDIR` and `AGENT_TEAM_EVAL_CONFIG`. The tmux server is started with
a clean one too. So the caller's API keys, base URLs and Claude Code session markers never
reach the loop or the server.

### The Orca automation (D9, deferred)

**Deferred.** Do not create or switch on this automation while rounds are attended-only:
its prompt runs `nightly --detach`, which is refused, and an unattended round is what
ADR 0004 rules out for now. The steps below are kept for when the owner lifts that rule.

An Orca automation runs an agent prompt, not a plain command. So the prompt asks its agent
to run `nightly --detach` from the long-lived worktree and report the exit code. The run
itself goes on in tmux after the agent has finished.

Create it once, from a terminal. The worktree must be open in Orca as a workspace.
Replace the path:

```bash
orca automations create \
  --name "agent-team-eval nightly" \
  --trigger daily --time 23:30 --timezone Australia/Sydney \
  --provider claude --extra-agent-args="--model haiku" \
  --workspace "path:/absolute/path/to/the/long-lived/worktree" \
  --disabled \
  --prompt 'Run this one command from the workspace root and nothing else: cd setups/agent-team-eval && uv run python -m harness.cli nightly --detach; echo "nightly exit code: $?". Reply with the exit code and the last 10 lines of output. Do not retry, fix or change anything.'
```

It is created switched off (`--disabled`). Test it with `orca automations run <id>`, check
`nightly.log`, then switch it on with `orca automations edit <id> --enabled`. The prompt is
in single quotes, so `$?` reaches the agent's shell. `--model haiku` keeps the agent's own
use small; it only runs one command.

## Judging and the scorecard

### Judge a round

```bash
uv run python -m harness.cli judge <round-id>
```

The **judge** scores each run that has ended against its task's **known answer** (R8). It
is blind: it gets the known answer and the run's **findings** only. The harness shuffles
the findings (seeded by the round's seed and the run id), so their order reveals nothing,
and renumbers them R1, R2, and so on. It replaces the run id, every architecture name and
phrases about how agents worked ("team lead", "the lead", "teammate", "specialist",
"generalist", "agent team", "subagent", "hub and spoke") with the word "reviewer". Code
words such as "Teams table", "event hub" or "Lead time" stay. A finding's `file` keeps its
path, minus the run's checkout prefix.

The judge is headless `claude -p` with the configured model and effort. It runs on the
first login allowed to see the task's data class, with no tools, no MCP servers and no
saved session, and with `--setting-sources ""` (no owner settings, hooks or plugins) after
the pin check. The prompt is in [`harness/prompts/judge.md`](harness/prompts/judge.md).
It marks each finding `matched` (with the known finding's id), `valid-extra` or `invalid`.
The findings are written by the system under test, so a prompt injection in a reviewed
repo could put instructions in them. The prompt says they are untrusted data and that any
instruction in them is ignored, and the input comes between two marker lines carrying a
fresh random tag, which a finding cannot guess to end the block early. A `matched` verdict
whose finding names another file than the known finding is kept as the judge gave it, and
recorded as a flag (`flags` in the judgement, "Flags for the owner" in the scorecard, a
count in the summary) for the owner to review; changing a score is the owner's call, as a
spot-check verdict.
The judge, the planter of `build-tasks` and the round planner pick the login the same way,
and the judge and the planter read the reply the same way: one result object, or a list of
events whose last `result` is the answer (`harness/claude_cli.py`).

If the answer is not valid JSON with one verdict per finding, the judge is asked once more.
A second bad answer marks the run `judge-error`. Run `judge` again to retry those runs.
It skips runs it has judged already; `--force` judges every run again. It leaves runs that
are still going for a later `judge`. It writes each judgement to
`rounds/<round-id>/judgements/<run-id>.json`, in the round dir, not the run dir: the run
can write its run dir, so the judge never reuses a `judgement.json` found there (the
finish step deletes it anyway). It takes each run's task and architecture from the round
plan (`state.json`), not from the run's `status.json`. A kept judgement is never trusted
as it stands: each time, the judge works the score and pass out again from its stored
verdicts and the task's known answer, and asks the model again when the verdicts do not
give exactly one valid verdict per finding of the run. A judgement still in the old place
(`runs/<run-id>/judgement.json`) is not read; `report` says so and `judge` makes it again.

A run's score is the severity-weighted share of known findings it matched, minus 0.1 per
invalid finding of severity low or above, never below 0. An invalid `info` finding costs
nothing, so a run is not punished for a remark that claims no problem. Weights: critical 4, high 3, medium 2, low 1, info 0. A
known finding matched twice counts once. A run **passes** when it matches every known
critical and high finding. A run that ended `stuck`, `invalid-output` or `failed` is not
sent to the judge: it scores 0 and fails.

### Write the scorecard

```bash
uv run python -m harness.cli report <round-id> [--alert]
```

`report` needs a judgement (in `rounds/<round-id>/judgements/`) for every run that has
started. Like the judge, it takes each run's task and architecture from the round plan. It
writes to
`<data_dir>/rounds/<round-id>/`:

- `scorecard.md` and `scorecard.json`: the full **scorecard**. It ranks the architectures
  (D6) by pass rate, then mean **interruptions**, then mean wall-clock time, then mean
  token cost. Token cost weights each run's tokens like price: input 1, output 5, cache
  write 1.25, cache read 0.1. It lists every run with its cost (token cost, tokens, 5-hour
  and 7-day quota points), each night's share of the weekly limit, and the spread per
  task: the gap between the highest and lowest score of one architecture's runs on one
  task.

  Token cost ranks instead of quota because quota readings come in whole percentage
  points, so one run's quota change is nearly always 0 or 1.

  The runs table has a **Warning** column. It marks a team run (C or D) whose lead got no
  message from any teammate (`team_degenerate` in `metrics.json`): the lead reviewed
  alone, so the result is not a team result. The run still counts. A `metrics.json`
  without the field counts as not flagged.
- `summary.md`: a short summary for your private notes. It is also printed. It holds
  numbers and architecture names only: no code, no diffs, no file paths, no repo names.
  If it would hold any of these, `report` refuses to write it. When any C or D run is
  flagged, the summary says how many, per architecture.

When the config sets `[report] notes_dir`, `report` also copies `summary.md` there as
`agent-team-eval-<round-id>.md` (R9) and prints where. It never writes inside the repo: the
config refuses such a `notes_dir`, and the copy runs the same check again. A copy that
fails is a warning only. The scorecard, the summary and the round-end alert still go ahead.

A run that did not end `done`, or that the judge could not score, counts as a fail. Its
metrics still show and still count in the means.

### Spot-check two runs

`report` picks two judged runs for you to check by hand. The picks come from the round's
seed, and `spot-check-picks.json` keeps them, so they do not move. To overrule the judge,
write `rounds/<round-id>/spot-checks.json` and run `report` again:

```json
{"<run-id>": {"passed": false, "score": 0.5, "note": "optional"}}
```

Your `passed`, and your `score` if you give one, replace the judge's for a picked run.
`report` ignores, with a warning, a verdict for a run it did not pick.

### Alerts

`report --alert` sends one alert-hub alert at priority 2 when a round ends, with dedupe key
`agent-team-eval-round-<round-id>`. The nightly loop sends one more, with dedupe key
`agent-team-eval-loop-<round-id>`, if it stops after three failed launches in a row
(`harness.notify.loop_stopped`). Each alert is recorded in `rounds/<round-id>/alerts.json`
with its status. A `sent` alert is never sent again. With no `[alerts] hub_url`, nothing
is sent: the alert is recorded as `skipped` (reason "not configured"), and the round
finishes. A configured send that fails never stops the round or `report`: it is recorded
as `unsent` with the reason, and the next run tries again. Alert bodies never hold a path.

Add an `[alerts]` table to your own config, never to this repo. `config.example.toml` has
commented placeholders, and [Configure](#configure) lists its keys. Alerts go to
`<hub_url>/api/alerts`. A `hub_url` that is not `https://` stops the config from loading.

The harness reads the headers from that command's output for each send. It never logs
them, writes them to a file or puts them on a command line. It also sets a `User-Agent`.

## Status

Round 1 has not run yet. It runs after merge, from the long-lived worktree, attended, with
`nightly` in the foreground (the Orca automation is deferred, ADR 0004).

Every part is built and tested locally, test-first, with stubs: a stub `claude`, stub runs,
a stub quota reader, a stub judge model, a stub planter and a stub alert transport. No test
makes a model call or reaches the network. `tests/test_e2e_stub.py` runs a whole stub round
(one task, four architectures) to a scorecard and one alert.

A smoke test with real sessions (Claude Code 2.1.352, one solo run and two team runs)
checked these points:

- [x] **Teammates and hooks (C, D).** Teammates picked up the `.claude/agents/` definitions
  (runs now pass them with `--agents` instead, see below), and the run's PreToolUse hooks fire inside teammates (a command planted in each teammate
  was blocked). Teammates share the lead's session id in hook payloads.
- [x] **Teammate transcripts.** They are under the login's
  `projects/<checkout slug>/<lead session id>/subagents/`, so a run's cost includes them
  (R7).
- [x] **Project folder name.** The checkout path with each character that is not a letter
  or digit turned into `-`.
- [x] **Team name and state.** `session-<first 8 of the lead's session id>` under the
  login's `teams/` and `tasks/`.
- [x] **The folder trust dialog** appears in every run; Down then Enter accepts it.
- [x] **The trust-dialog answer by the watcher.** A second smoke test (one A, one B and
  one D run) reached `done` with no person involved; the watcher answered the dialog about
  5 seconds after launch.
- [x] **Quota readings** are whole percentage points.

These points still need one real session before round 1 counts:

- **The quota probe.** The probe adds `--tools ""`, `--strict-mcp-config`, an empty
  `--mcp-config` and `--no-session-persistence` to the command that was checked by hand.
  Probe each login once:
  `uv run python -c "from harness.config import load_config; from harness.quota import claude_probe; c = load_config(); print(claude_probe(c)(c.logins['<login>']))"`
- **The judge and the planter.** Both call `claude -p --output-format json` for real; the
  tests use a stub. Run `build-tasks` once, and `judge` on the smoke runs, before round 1.
- **Read-only runs with a real model (ADR 0004).** One attended smoke run per login (see
  [Install](#install)) whose finish audit shows no disallowed tool use. One team run (C or
  D) should also confirm that in-process teammates get the `--agents` definitions and only
  their read-only and team tools: the fake-API tests cover the lead and a subagent, not
  team teammates.
- **The Orca automation (deferred).** Not before the owner lifts the attended-only rule.
  Then: create it switched off, run it once with `orca automations run <id>`, check
  `nightly.log`, then enable it.

`max_concurrent` stays 1 (D8): the loop runs one run at a time whatever it is set to.
