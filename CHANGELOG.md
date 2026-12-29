# Changelog

Dated, human-readable log of notable changes to setups documented in this
repo. This is the timeline view — for the structural map, see
[`README.md`](README.md). Newest entries first.

## Unreleased

- **Orca history link: safer settings writes, a quieter log, and `check` lists only Claude chats** ([`setups/claude-account-router/`](setups/claude-account-router/README.md)). `install.sh` now swaps in a whole new `settings.json` instead of rewriting it in place, so a run cut off halfway can't leave it half-written (a symlink stays a symlink; a file with other hard links is left alone and reported). The hook logs a problem that repeats on every turn once, until that chat's outcome changes. `claude-history-link check` leaves out other agents' chats.
- **Orca can reopen chats the router ran on another account** ([`setups/claude-account-router/`](setups/claude-account-router/README.md)). Orca reopens every chat on the default account and refused chats whose history was in another account. `claude-history-link`, installed by the router's `install.sh` as a `Stop` hook in every non-default account (mirrors through their source), gives such a chat's history file a second name, a hard link, in the default account's matching folder. It prints nothing and always exits 0. `claude-history-link check` reports Orca's chats from its session DB, read-only, `--apply` links older chats, and `--remove-links` undoes the links without ever removing a file that has only one name. `install.sh --remove-history-link` removes the hook. `claude-code-usage-stats` now counts a hard-linked transcript once, under the account that ran it. Every change was tested first, in a fake home and account store.
- **Devin CLI documented as an agent** ([`agents/devin/`](agents/devin/README.md)). Covers what the curl installer does (checks the download's SHA-256, one folder per version, no sudo), signing in to a Devin Enterprise org, and launching Devin from Orca 1.4.317 as a terminal agent. Orca needs no Devin account: with none added, it uses Devin's own login. Orca's full-access default becomes `--permission-mode bypass --respect-workspace-trust false`, and on the first launch Orca adds its own hooks to `~/.config/devin/config.json`.
- **Agent team evaluation: the audit catches an agent call that got past a timed-out guard and then failed, and a lead can end its team** ([`setups/agent-team-eval/`](setups/agent-team-eval/README.md), [ADR 0004](setups/agent-team-eval/docs/adr/0004-attended-read-only-runs.md)). A seventh security review said ship, with one should-fix. The finish audit now re-checks every agent and message call against the guard's rules, including calls that errored, so a worktree call that went past a timed-out guard and then failed on its own fails the run. With the old check, a test that replaces the guard with a 40-second sleep showed nothing recorded. Claude Code's own input-validation errors count as refused, and keys that Claude Code drops before the hook are dropped for the re-check too, so the audit raises no false alarm on real team transcripts. A test showed the guard refused a lead's `shutdown_request` to its teammate, which the team briefs depend on, because Claude Code derives the message content from the request's reason. The guard now accepts that form, only from the lead to its own teammate. The scorecard shows a run's file name and finding id only when they are plain, and the file check ignores case and line suffixes. The docs now say exactly what a guard timeout leaves open, and the owner's pre-round step adds one judge call and one quota probe on the `token_file` login. Every change was tested first, with the real `claude` binary against a fake API and a fake token. No real model call or login was made.
- **Agent team evaluation: an allowlist guard that fails closed, a judge that treats findings as untrusted, and a fuller audit** ([`setups/agent-team-eval/`](setups/agent-team-eval/README.md), [ADR 0004](setups/agent-team-eval/docs/adr/0004-attended-read-only-runs.md)). A sixth security review said ship for an attended first round, with should-fix items. The guard now takes an allowlist of fields for starting an agent and for messaging. It refuses a worktree or remote run, a permission mode, and a model or effort of the run's choosing (each architecture's agents keep the harness's model and effort, for a fair comparison). The Agent and SendMessage schemas of the pinned Claude Code are recorded in a fixture that a test compares against. Claude Code let a call through when a hook timed out or crashed, so the guard now fails closed, and the finish audit checks every agent and message call against the guard's rules again. The audit decides "not offered" from the tools the harness offered each transcript, matches a refusal only as the whole result text, and fails the run when a transcript cannot be copied or a started agent's transcript is missing. Runs can no longer write the checkout's `.git` or `.claude` (Claude Code auto-allowed a write to `.claude/agent-memory/`), Claude Code's own git in the checkout runs no fsmonitor, hook or LFS filter, and auto memory is off. The judge, the planter and the quota probe load no owner settings, hooks or plugins and check the pinned version first. The judge's prompt says the findings are untrusted data, and they come in a block with a random tag. A matched verdict on another file is flagged for the owner instead of rescored. `run-one` makes the sandboxed start check, and JSON reads of run files no longer follow a link or wait on a FIFO. Every change was tested first, with the real `claude` binary against a fake API and a fake token. No real model call or login was made.
- **Agent team evaluation: no owner hooks in a run, a pinned Claude Code, and a stricter audit** ([`setups/agent-team-eval/`](setups/agent-team-eval/README.md), [ADR 0004](setups/agent-team-eval/docs/adr/0004-attended-read-only-runs.md)). A fifth security review found that an owner hook ran with the reviewed checkout as its working folder, so it could run the repo's code. A run's config copy now keeps no hooks, links no owner agents, commands or skills, and copies only the review skill. The guard lets the lead start only its architecture's agents, never in a worktree or remote, and lets agents message only their own team, or the lead as `main`. Writes anywhere in the config copy are denied, because Claude Code auto-allowed a write to its memory folder even in dontAsk mode. The config pins `claude_version`, and a launch refuses any other version until the tool-limit checks are run again. Event lines carry only text the harness made, and the README says to treat them and the run files as untrusted. The audit matches Claude Code's exact refusal texts, checks guard refusals against the guard's own log, flags a write to any file but the two result files, and fails the run when it cannot read a transcript. Event-log and result reads no longer follow a link or wait on a FIFO, and the harness's own git calls ignore the owner's git config and hooks. Every change was tested first, with the real `claude` binary against a fake API, in `-p` mode and in tmux. Each protection was removed once in a scratch copy to show that its test then fails. No real model call was made.
- **Agent team evaluation: runs get no shell, and rounds are attended** ([`setups/agent-team-eval/`](setups/agent-team-eval/README.md), [ADR 0004](setups/agent-team-eval/docs/adr/0004-attended-read-only-runs.md)). A security review found that any process can read the environments of the owner's other processes, tokens included, and no sandbox rule stops it. So runs now use only Read, Grep and Glob plus the agent and team tools each architecture needs, and may write only `review.md` and `result.json`. Claude Code starts with `--permission-mode dontAsk` in place of `--dangerously-skip-permissions`, a per-architecture `--tools` list, and a deny list for the shell, web, skill and scheduling tools. The harness refuses to launch an architecture whose agent definition grants any other tool. Nothing project-scoped in the reviewed checkout loads (`--setting-sources user`, a harness-owned MCP config), so a repo's own hooks, settings, agents or MCP servers cannot run commands; agent definitions go in by `--agents`. The harness writes the change's diff and file list into the run dir before launch, as files the run may read but not rewrite, and every architecture reads the review method as a file instead of loading it as a skill. At the finish, the transcripts are audited: each refused or disallowed tool call becomes a `blocked` event, and a disallowed tool that ran fails the run and alerts the owner. `run-one` and `nightly` print one line per run event (started, blocked, stuck, held, finished, alert) with the tmux attach command; `nightly --detach` is refused and the Orca automation is deferred while rounds are attended-only. The sandbox stays as a second layer and also denies registering Mach services, opening IOKit and POSIX IPC, drops its last preferences exception, refuses run paths inside the owner's login dirs, and re-checks `claude_bin` and the config by inode, size and hash before each launch. The login's own permission rules no longer reach a run's config copy. Probes that touch the Keychain, system programs or other processes now run only with `ATE_SECURITY_PROBES=1`. Every change was tested first, with the real `claude` binary against a fake API; no real model call was made.
- **Agent team evaluation: every run starts under its own `sandbox-exec` profile** ([`setups/agent-team-eval/`](setups/agent-team-eval/README.md), [ADR 0003](setups/agent-team-eval/docs/adr/0003-sandbox-exec-run-isolation.md)). A run may write only its run dir, its checkout and its own throwaway copy of the login's config dir. It may read nothing in the home but what it needs: no credential store, shell history, past session or `~/.claude.json`, and only an allowlist of the login's setup. It may not read the shared places outside the home (`/private/tmp`, where the owner's Claude Code sessions keep tool output, `/private/var/tmp`, `/Users/Shared`, `/Volumes` and the per-user folder), list the folders on the way to what it may read, open the owner's terminals, or read the login's original settings: its copy keeps only an allowlist of a few harmless settings keys. It may look up only three system services (user lookups, libnotify, logging), taken from the kernel's denials of real runs, so WindowServer (and with it the TCC rights of the app that started the loop), cfprefsd (every preferences domain) and LaunchServices are out of reach. It may signal only its own processes and reach no local unix socket but DNS (no Docker, SSH agent or tmux), no loopback port and no IPv6 address. It cannot open apps through LaunchServices or start `open`, `osascript`, `shortcuts` or `launchctl`, since those act outside the sandbox. Neither `/private/tmp` nor the harness's temp dir is writable. The loop refuses to start when `claude_bin` does not start under a run's profile (a wrapper script), and checks that and the harness inputs again before every launch. It logs in with a `token_file`. Keychain logins are an unsafe opt-in that depends on an undocumented Claude Code variable and is checked before each launch. The judge and the quota probe work in a folder no run can write and get a `token_file` login's token. The finish kills and confirms gone every process the run left. If any survive, the run is held: nothing in its run dir is touched, its status is recorded in the data dir, the loop tries the kill again at its start, after every run and at its end, and the owner is notified. Every finish write goes through one run-dir fd that never follows a link. The judge re-scores kept judgements from their verdicts.
- **Agent team evaluation: runs can no longer sway the gate, the score or the status** ([`setups/agent-team-eval/`](setups/agent-team-eval/README.md)). The quota gate now asks the probe before every run and never reads status-line snapshots, which moved out of the run dir and are checked before they feed a run's metrics. The judge keeps its judgements in the round dir and takes each run's task and architecture from the round plan; the finish step deletes the harness's files a run left behind and rebuilds `status.json` itself. Runs get no git or gh credentials: no global or system git config, no git password prompt, an empty per-run gh config dir, and never a GitHub token. Every change was tested first.

## 2026-12-18

- **Agent team evaluation harness** ([`setups/agent-team-eval/`](setups/agent-team-eval/README.md)). Built a harness to compare four agent architectures (solo, hub and spoke, and two Claude Code agent teams) on finished work with a known answer. `build-tasks` turned past review records into a task set of 4 real and 2 planted-bug tasks, which ran only after the owner approved it. Each run was an interactive Claude Code session in a detached tmux session, in a fresh checkout with no remote and no later history, behind hooks that blocked outward writes, GitHub reads, MCP tools and reads of the owner's repos, notes and past transcripts. Questions and idle stops got one fixed reply and counted as interruptions; a second one marked the run stuck. A nightly Orca automation started the round loop, which ran one run at a time and stopped at a per-night share of the weekly limit or at the 5-hour cap, then resumed the next night. A blind headless judge scored each run, and `report` ranked the architectures by pass rate, interruptions, wall-clock and token cost, wrote a code-free summary (copied to the owner's notes when `[report] notes_dir` was set) and sent one alert per round. All evaluation data stayed outside the repo: every command refused a data or notes directory inside it, and a pre-commit hook and the setup's `.gitignore` kept task, run and diff files out. Everything was tested locally with stubs; round 1 had not run yet.

## 2026-11-21

- **Runbook for onboarding a Claude account** ([`docs/handbook/onboard-a-claude-account.md`](docs/handbook/onboard-a-claude-account.md)). One page, in order, for adding a personal or work login to plain Claude Code, herdr and Orca: mirror vs standalone, telemetry, herdr hooks, router rules, verification (including a fake Orca CLI to test `project=` rules with Orca closed), offboarding and gotchas. Linked from the herdr, router and profiles READMEs.
- **`terradev` routes in Orca.** The live router rules gained `terradev project=*-terradev`, so an Orca project named `*-terradev` starts Claude on terradev. herdr already routed `terradev` and `*-terradev` sessions, since the mirror has a `settings.json`. Checked with the fake-Orca test from the runbook.

## 2026-11-19

- **`token-weather` 0.2.0 counts live sessions** ([`setups/claude-code-mods/`](setups/claude-code-mods/README.md)). At full width, and only where the line has room, the band ends with how many sessions of the same account are live. Each session rewrites one small file of its own every minute under its account's config folder, so there is no server, no lock and no model request. A session removes its file when it ends, including on `/clear`, and files over an hour old are pruned. 10 new tests; six deliberate breakages of the new code were each caught.
- **`next-steps-plus` 0.1.1 drops the ghost-text suggestion** ([`setups/claude-code-mods/`](setups/claude-code-mods/README.md)). It no longer puts its first suggestion in the empty prompt box as dim text (`$.prompt.suggest`). What the suggester reads (PR titles, check names, files) can steer what it writes, so a suggestion now reaches the prompt box only as an editable draft after a 1, 2 or 3 press. The band, the hover and focus preview, and the context are unchanged. A new test fails if the mod ever calls `prompt.suggest`; 20 tests.

## 2026-11-18

- **`next-steps-plus` replaces `next-steps`** ([`setups/claude-code-mods/`](setups/claude-code-mods/README.md)). A mod of my own, adapted from the community `next-steps` (MIT). Its suggester also gets the repo's git state, the branch's PR and checks (`gh`, cached two minutes), and the notes files and notes folders I configure, with paths kept in local settings rather than here. Hovering or focusing a suggestion shows its full prompt. The manifest's `core` swaps `next-steps@claude-community` for `next-steps-plus@acs-mods`; the golden personal hash is now `b05c1599…` (22 plugins). 19 tests.
- **Claude Code mods on every account** ([`setups/claude-code-mods/`](setups/claude-code-mods/README.md)). `token-weather` draws one line above the prompt: context fill with a trend sparkline, tokens per turn and turns left, and the 5-hour and weekly usage limits with where each lands at its reset (red when the pace hits the limit first). It reads the `session.measure` event, so no log parsing. It lives in a local marketplace, `acs-mods` at `~/.claude/mods`, with a tracked copy in the setup folder. `next-steps` comes from Anthropic's community marketplace. Both are installed on harrison, personal, personal2 and hai-enterprise.
- **The profile manifest keeps the mods** ([`setups/claude-code-account-profiles/`](setups/claude-code-account-profiles/README.md)). `core` now lists `token-weather@acs-mods` and `next-steps@claude-community` and both marketplaces, so `apply-profile` no longer drops them. A `directory` marketplace path may start with `~`; `apply_profile.py` expands it when writing `settings.json`, so the repo carries no machine path. Golden personal hash is now `7d3ff968…` (21 plugins).
- **`swift-lsp` joins the personal overlay** ([`setups/claude-code-account-profiles/`](setups/claude-code-account-profiles/README.md)), so `apply-profile` keeps it. Golden personal hash is now `37ac4972…` (22 plugins).
- **`claude-acs discord` cleans up the token on every way out.** One subshell owns the `.env` from creation to removal, with an EXIT trap (zsh runs it on a hangup by itself; SIGTERM gets an explicit exit). Ctrl-C, which cancels a turn in Claude, no longer risks skipping the clean-up: the subshell keeps waiting instead of exiting without its trap. A stale `.env` is removed before writing, so an old world-readable file can't keep the token at mode 644. `umask 077` stays on the write alone, and Claude's own files keep the normal mask. Tests cover each case, and 7 deliberate breakages were each caught.
- **token-weather 0.1.1 ignores a drop before the reset** ([`setups/claude-code-mods/`](setups/claude-code-mods/README.md)). A lower reading before the window's reset time keeps the last good one instead of showing 0% and wiping the burn history; that history loss made the next real reading look like a runaway burn. Idea borrowed from `claude-usage-statusline`.
- **Tracked `claude_code_toggle.sh` refreshed from the live file.** `hai-enterprise` now gets telemetry by default, like `harrison`. The org-account check no longer breaks when the list holds two names: zsh doesn't word-split `$LIST`, so `for org in $LIST` saw one word. New `claude-acs discord` (`dc`) starts Claude on the personal account with the Discord channel plugin. The bot token comes from 1Password and sits in the plugin's `.env` (mode 600) only while Claude runs. It is never exported, so Claude's Bash commands can't see it. The 1Password account and item live in a private file in the account store, not in the repo; a test fails if either lands in the tracked copy. `test_toggle_shell.py` gains 13 tests; 9 deliberate breakages of the new code were each caught.

## 2026-11-13

- **claude-router picks the Claude account per launch** ([`setups/claude-account-router/`](setups/claude-account-router/README.md)). A `claude` wrapper first on PATH: an account someone chose (manual `claude-acs sw`, herdr session, script) wins, then a per-repo pin, then first-match rules on folder, remote, repo, branch, host, app (`orca`, `herdr`, `cmux`, `terminal`), Orca project or workspace name, or any env var; conditions on a line combine, so one repo can take different accounts in different apps. `claude-route status` shows each account's login and expiry; `claude-route login <account>` signs one in again. It applies the account through `claude-acs switch`, so the per-account telemetry env comes along, and refuses to start rather than fall back to another account. With Orca on "System default", terminals, `orca agent launch`, the chat view and restored panes all route through it. Tests: `scripts/test_claude_router.py` (fake HOME) and `scripts/e2e_orca.sh` (headless Orca in a closed sandbox).

## 2026-11-04

- **herdr sessions route to a Claude account by name** ([`setups/herdr/`](setups/herdr/README.md)). A session named `personal`, or ending in `-personal`, starts its panes on that account. Other sessions keep the default. Nothing in the setup names an account any more: `install.sh` sets up every saved account, including herdr's own Claude integration, and `capture.sh` reads from any account. The zsh block is now a managed block that re-runs replace in place. A missing `settings.json` or a failed reload no longer aborts the install. Marks of Claude sessions unseen for 14 days are pruned. Tests: `setups/herdr/scripts/test_herdr_setup.py`.

## 2026-10-28

- **herdr adopted as the persistent agent runtime under cmux** ([`setups/herdr/`](setups/herdr/README.md)). It versions the herdr config, the `acs.attention` marks plugin, the cmux notification hook and the zsh guard that stops cmux restoring a single `claude --resume` in place of herdr. An idempotent `install.sh` copies repo to live, and `capture.sh` copies live back to the repo.

## 2026-09-27

- **Laya benchmark executed: DROP. The open-weight decision model fails every precision gate on our own
  decisions, so nothing was adopted**
  ([`setups/laya-decision-benchmark/results/REPORT.md`](setups/laya-decision-benchmark/results/REPORT.md)).
  It runs fine locally (29 ms per call on MPS, 1.4 GB). Zero-shot, though, it covers 7% of duplicates at
  1.00 precision, scores below the majority class on handbook type, and sits at chance on related-note
  relevance. A logistic head on its frozen encoder reaches 57% duplicate coverage, still below the
  Jaccard matcher already in production (68%).
- Side finding: at the duplicate gate, only Opus held 1.00 precision (79% coverage). Haiku and Sonnet
  each made one false consume at their calibration-chosen threshold.
- New setup [`setups/laya-decision-benchmark/`](setups/laya-decision-benchmark/README.md) (archived) keeps
  the reproducible harness: PHI-gated dataset builders, Laya and Claude systems, metrics with tests, and
  dataset cards. Raw data stays in `~/.cache/acs-laya-bench`.

## 2026-09-26

- **New research note: an executable runbook for benchmarking Laya on our own
  decisions**
  ([`research/laya-decision-model-benchmark.md`](research/laya-decision-model-benchmark.md)).
  Laya is an open-weight, non-autoregressive decision model (typed choice/score/yes-no,
  one forward pass, ~2 GB): the open alternative to TypeSafe's Jev. Its public
  zero-shot numbers are weak (0.36 on typed-decisions, below majority class); the
  headline 0.766 is fine-tuned on that benchmark's own train split. So the question
  is not "is it good" but "does it clear *our* precision gates on *our* labelled
  decisions".
- The note is written to be executed by Claude Code on the MacBook end to end:
  six tasks drawn from the tide-triage and vault tooling (duplicate matcher, triage
  action, handbook type, category, related-note relevance, broken-link class);
  gold-vs-silver labels, time-based splits, and verdicts on gold only, so Claude
  isn't graded against its own past answers. Baselines are majority, existing
  heuristic, and Haiku/Sonnet/Opus via isolated `claude -p`. The headline metric is
  coverage at each task's required precision (1.00 for duplicate consumption, per
  the matcher spec).
- Winners get wired in **shadow mode only** (`ACS_LAYA=shadow`); `dismiss` is never
  automatable. Raw data and predictions stay in `~/.cache/acs-laya-bench`, never
  committed.

## 2026-09-21

- **The usage-stats dashboard now has a written-down theme**
  ([`setups/claude-code-usage-stats/THEME.md`](setups/claude-code-usage-stats/THEME.md)).
  The palette already existed in `dashboard/template.html`; this records it with
  measured contrast for every token — eight categorical series (worst case
  `--s2` at 4.37:1, against a 3:1 mark floor), a five-step sequential heat
  scale, a reserved warn triad — plus the denylist. No colour values changed.
- Enforced by a second brand profile,
  [`usage-dashboard.json`](setups/impeccable-brand-lint/brands/usage-dashboard.json),
  hash-linked to `THEME.md`. It needs **no** `ignoreRules`: unlike Casenote,
  which mandates Inter and must suppress `overused-font`, the dashboard uses the
  system stack and upstream objects to nothing. The suppression list is a
  property of the brand, not of the tool.
- Two linter bugs found by pointing it at a real page rather than its fixtures:
  - `status-as-series` flagged `color: var(--warn-ink)` on `--warn-bg` — the
    warn triad doing its job. Narrowed to the mark surface (`fill`/`stroke`),
    where categorical series actually live; `color` and `border-*` are UI chrome.
  - A profile's relative `source_file` resolved against the process cwd, so the
    staleness check passed from the repo root and raised a false alarm from
    `scripts/`. Now anchored to the repo root.
- Stats data refreshed: 10,150 prompts across 4 accounts, 280 projects, 1,296
  sessions, 2026-02-16 → 2026-09-19. Output stays in `~/.cache/claude-acs-stats`
  and is never committed, per the setup's privacy rule.
- 61 tests in `impeccable-brand-lint`.

## 2026-09-20 (later)

- **`setups/impeccable-casenote` renamed to
  [`setups/impeccable-brand-lint`](setups/impeccable-brand-lint/README.md) and
  made brand-agnostic.** v1 hard-coded one brand's hexes, token names and
  `ignoreRules` into the rule functions — wrong shape, since Impeccable itself
  is brand-neutral and `brand-guidelines` is already multi-brand.
- Five rules were already universal; the other four needed *values*, not
  different logic. They now read from a `brands/<brand>.json` profile, and
  return no findings when unconfigured rather than falling back to a default
  brand. `casenote_lint.py` became `brand_lint.py`; rule ids lost their
  Casenote vocabulary (`site-token-names` → `forbidden-token-names`,
  `accent-bright-as-mark` → `gradient-only-as-mark`, `seventh-series-colour` →
  `series-ceiling`).
- The same profile now emits the detector's `ignoreRules` via
  `--emit-impeccable-config`, so one brand drives both tools. In v1 that config
  was a separate hand-maintained file that could silently disagree.
- Profiles are hand-authored and record the `source_sha256` of their brand
  markdown; the linter exits 1 on drift, naming both hashes. Deriving profiles
  by parsing the brand files was rejected — their section shapes differ, so a
  parser tuned to one returns an empty profile for the others, and empty reads
  as "clean".
- A synthetic second brand (`Acme`) in the suite asserts its own violations are
  caught *and* that Casenote's tokens are invisible under it. Without that,
  every test would still pass on a Casenote-shaped engine. 51 tests.

## 2026-09-20

- [`setups/impeccable-casenote`](setups/impeccable-brand-lint/README.md) built and
  active. Two composable checks: `fetch_engine.py` resolves a version-pinned
  Impeccable engine from its platform npm package, verifies the registry's
  dist.integrity sha512 and records provenance in a committed
  `engine.lock.json`; `casenote_lint.py` adds 9 rules encoding the
  mechanically-testable half of Casenote's denylist. Shared exit-code contract
  (0/1/2) so both run in one CI step. 35 tests.
- No fork of upstream was needed. `IMPECCABLE_BIN` points at a binary we hold,
  and the single rule Casenote disagrees with (`overused-font`, on Inter) is
  suppressed by one `ignoreRules` entry.
- The composition paid for itself immediately: upstream's contrast check caught
  two real defects in the hand-written clean fixture — a dark-mode block that
  forgot to re-declare `--surface` (1.7:1), and a bordered container with no
  inset — the first being a denylist item `casenote_lint.py` deliberately
  cannot encode.

## 2026-09-19

- Design for [`setups/impeccable-casenote`](setups/impeccable-brand-lint/design.md)
  — the scoped adoption the Impeccable evaluation recommended: upstream's
  detector, version-pinned and vendored, plus a `casenote-lint` checker encoding
  the mechanically-testable half of Casenote's denylist, both sharing one
  exit-code contract. `brands/alan-personal.md` remains the single source of
  truth for token values; nothing forks upstream. Designed only — not built.
- Fixed a `side-tab` anti-pattern in the usage-stats dashboard: `.utc-note`
  dropped its 3px accent `border-left`. Detector now clean (exit 0) on
  `dashboard/template.html`.

## 2026-09-18

- Evaluated [Impeccable](https://github.com/pbakaus/impeccable), a third-party
  design-language skill for coding agents
  ([`research/impeccable-design-skill.md`](research/impeccable-design-skill.md)).
  Ran its standalone detector against the usage-stats dashboard — one `side-tab`
  anti-pattern (`.utc-note`, 3px accent border + border-radius). Verdict: keep
  scoped — the zero-context-cost detector is the valuable half; the 24-command
  skill stays uninstalled until a personal project with sustained UI work can
  justify the slot against the lean profile.

## 2026-08-25

- Consolidated skill ownership. `~/.claude/skills` tracked 13 entries as git
  symlink objects whose content was an **absolute path containing the
  username**, so cloning the skills repo on any other machine produced dangling
  links instead of skills. Those 13 are now real files, the stale
  `claude-bootstrap/skills/` (19, untouched since February, carrying a drifted
  duplicate `git-worktrees`) is retired, and the dependency direction is
  reversed: the bootstrap repo is a curated export target rather than an input.
  Provisioning a machine is now a `git clone`.
  See [`docs/superpowers/specs/2026-08-25-skills-repo-consolidation-design.md`](docs/superpowers/specs/2026-08-25-skills-repo-consolidation-design.md).
- New setup: [`setups/claude-skills-sync`](setups/claude-skills-sync/README.md)
  — `claude-acs skills {pull,status,install-schedule}`, a daily pull-only
  launchd job. Deliberately one-directional: automating the write side of a
  working tree you edit by hand means auto-committing half-finished work.
  Safety is structural — an allow-list of 8 git subcommands with `merge` pinned
  to `--ff-only`, so `reset`/`clean`/`stash`/`checkout`/`rebase`/`push` are
  unreachable rather than merely unused.

## 2026-08-24

- New setup: [`setups/claude-skills-backup`](setups/claude-skills-backup/README.md)
  — `claude-acs backup`, a versioned, hash-deduped backup of hand-authored
  Claude config (skills, commands, agents, hooks, per-account settings, plugin
  manifests). Snapshots only what changed; timestamps are excluded from the
  content hash so a `touch` or a cloud resync costs nothing. Retention does what
  git structurally cannot — keep 30 days, thin weekly past 30 and monthly past
  90, collapse a unit untouched for 180 days to its newest two, with a hard
  floor of one surviving snapshot. Blobs live in OneDrive rather than git,
  because anything committed can never be pruned; the audit trail is a
  byte-stable `catalog.jsonl` that diffs as plain English.
  See [`docs/superpowers/specs/2026-08-25-claude-skills-backup-design.md`](docs/superpowers/specs/2026-08-25-claude-skills-backup-design.md).

## 2026-08-23

- New setup: [`setups/claude-code-usage-stats`](setups/claude-code-usage-stats/README.md)
  — `claude-acs stats`, cross-account usage statistics emitting a versioned
  `stats.json` plus a standalone 13-panel HTML dashboard over prompt history
  and session transcripts, with `(timestamp, display)` dedup across accounts.


## 2026-07-25

- Token-usage audit ([`research/token-usage-audit.md`](research/token-usage-audit.md))
  + reusable baseline methodology
  ([`research/baseline-metric-methodology.md`](research/baseline-metric-methodology.md)):
  measured a lean 18-plugin Claude Code profile cutting the startup context tax
  ~20% (via built-in tool schemas; MCP is deferred to 0 tokens).
- New setup: [`setups/claude-code-account-profiles`](setups/claude-code-account-profiles/README.md)
  — a shared lean-core plugin/skill profile applied per account via a new
  `claude-acs apply-profile <account>` subcommand, with per-account overlays,
  reversible skill pruning (opt-in; the skills dir can be shared across
  accounts), and a golden-hash regression anchor.

## 2026-07-18

- Initial scaffolding: repo structure (`agents/`, `setups/`, `research/`,
  `scripts/`, `templates/`), navigation conventions, and templates.
- First documented setup: [`setups/claude-code-web-github`](setups/claude-code-web-github/README.md)
  — Claude Code on the web running in a remote execution environment with
  the GitHub MCP integration, branch-per-task workflow, and PR auto-watch.
- `main` initialized as a minimal placeholder branch so this scaffolding
  could land through a reviewable pull request.
