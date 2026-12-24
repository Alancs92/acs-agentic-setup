# Orca history link: Design

**Date:** 2026-12-24
**Status:** Approved 2026-12-24
**Branch:** `feat/orca-history-link`
**Lives in:** `setups/claude-account-router/` (it is a router concern: the router is what sends a chat
to another account)

## Why

Orca reopens every Claude chat in one account: the one named on the Claude row of Settings → Agents
(`CLAUDE_CONFIG_DIR=~/.claude-accounts/harrison CLAUDE_ROUTER_SHELL=1`). claude-router then picks the
account the chat really runs on, from the rules file. For a folder such as
`~/orca/projects/management-personal` or a repo with a personal GitHub remote, that is `personal`, so
the chat's history file is written under `~/.claude-accounts/personal/projects/`.

When Orca later has to restart that chat (after a reboot, a crash or an Orca update that drops it),
it first checks that the history is in harrison. It is not, but Orca finds it in `personal`, because
`personal` is on the list of account folders Orca has seen Claude use
(`~/Library/Application Support/orca/claude-observed-config-dirs.json`). Orca then refuses:
"This chat's history is in another Claude account". The user hits this in daily use. herdr does not
have the problem, because it resumes each session on the account it ran on.

Orca has no per-chat account setting (upstream: per-project account #23227, PR #23228 open; restore
uses the wrong account #26499). This design works around it locally, without waiting for Orca.

On 2026-12-24 the three Orca chats that had history only in `personal` were fixed by hand with hard
links: `ccad4232` "Claude route lookup", `b890d43d` and `b9791be5` "Macro keypad". This design does
the same thing automatically for every new chat.

### How Orca's check works (Orca 1.4.317, unchanged in 1.4.321)

From `packed-workers-desktop-*.js`: functions `ft`, `pt`, `lt`, `dt` in 1.4.317, renamed `mr`, `hr`,
`dr`, `pr` in 1.4.321 with the same logic:

- Orca builds the folder name from the chat's working folder (Claude's own naming:
  `/Users/x/repos/palette` becomes `-Users-x-repos-palette`), then tests
  `<config dir>/projects/<folder>` and `<folder>/<session id>.jsonl` with `lstat`. The folder must be a
  real directory and the file a real file. `pt` then falls back to every folder in `projects/`, with
  the same test.
- `lstat` does not follow symlinks, so a symlinked file or folder fails. A **hard link** is a real
  file, so it passes. A hard link is a second name for the same file: same data, same inode, no extra
  disk.
- If the file is found in the selected account, Orca resumes. The router then runs the chat on the
  account its rules pick, which reads and appends to the same file.

## Goals

- Any Orca chat the router runs on a non-default account can be reopened by Orca, with nothing for
  the user to do.
- The chat keeps running on the account the router picked.
- Each account keeps its own history folder. Nothing is moved or merged.

## Non-goals

- A per-chat account inside Orca. That is Orca's fix to make.
- Orca's fork and rewind of such chats (see Known gaps).
- Chats outside Orca (herdr, plain terminals). They resume on the right account already.
- Merging `projects/` across accounts (the shared-store approach, not chosen).

## Anti-goals (it fails even if it works if…)

- A hook that slows a chat, blocks it from stopping, or prints anything into it.
- Changing Orca's own files or settings: session DB, observed-dirs list, profile DB.
- Usage numbers that count a linked chat twice.
- Anything that deletes a history file that has no other name.

## Constraints

- Every account folder sits under `~/.claude-accounts/` on one APFS volume, so hard links work
  (they cannot cross volumes).
- Each account's `settings.json` is a real, separate file
  (`setups/claude-code-account-profiles/synced-settings.md`). A hook must be added to each account
  that needs it. `apply_profile.py` only manages `enabledPlugins` and `extraKnownMarketplaces`.
- The router's default account is in `$CLAUDE_ACCOUNT_STORE/.default` (today: `harrison`;
  `_cr_default_account` in `lib/claude-router.zsh`). Orca's Environment line names the same account.
- Orca marks its launches with environment variables, and the set differs by kind of chat
  (checked in Orca 1.4.321's code and the router's notes):
  - **Chat-view chats**, the ones Orca's account check applies to and the ones in Orca's session DB,
    carry `ORCA_STRUCTURED_SESSION=1`, `ORCA_AGENT_SESSION_ID` and `ORCA_USER_DATA_PATH`. Orca strips
    `ORCA_PANE_KEY`, `ORCA_AGENT_LAUNCH` and similar from their environment.
  - **Terminal panes** carry `ORCA_PANE_KEY`, `ORCA_WORKTREE_ID`, `ORCA_AGENT_LAUNCH` and more.
  - The router already tests "inside Orca" with `_cr_in_orca` (`ORCA_PANE_KEY`, `ORCA_WORKTREE_ID` or
    `ORCA_USER_DATA_PATH`, `lib/claude-router.zsh` line 62).
  - Child processes inherit all of these. `ORCA_CLAUDE_CONFIG_DIR` is `~/.claude`, not the selected
    account, so it can't name the target.
- `terradev` mirrors `personal` (`profiles.json` `mirrors`): its `settings.json` must not be edited.
  Change `personal`, then run `claude-acs mirror` (`synced-settings.md`).
- Claude Code hooks get JSON on stdin with `session_id`, `transcript_path` and `cwd`. A `Stop` hook
  that exits non-zero or prints a decision can keep Claude from stopping.
- Claude Code reads hooks when a session starts. Chats already running pick up the hook only after
  they restart.
- `cleanupPeriodDays` is 3650 in every account, so Claude Code does not prune history files in
  practice.

## Approaches

| Approach | What it does | Trade-off | Verdict |
|---|---|---|---|
| **1. Hard-link hook** | A `Stop` hook in each non-default account adds a hard link of the chat's history into the default account's matching folder | Small, reversible, no migration. Usage tools that walk every account must count a file once. | **Chosen** |
| 2. Shared `projects/` store | Symlink every account's `projects/` to one shared folder, like `skills/` and `plugins/` | Most herdr-like and covers every tool. A big one-way migration of about 4.5 GB, memory notes for 24 projects in more than one account to merge, and one cleanup rule for all accounts. | Not chosen: the user wants histories kept separate |
| 3. Edit Orca's seen-accounts list | Remove `personal` etc. from `claude-observed-config-dirs.json`, so Orca resumes without finding the file elsewhere | Orca adds the folders back as it sees them again. It edits Orca's own files. | Rejected |
| 1b. Sweep only, no hook | A scheduled job links Orca chats from Orca's DB | A chat restarted before the next sweep still fails. It needs a schedule and depends on Orca's DB layout. | Kept only as the `check --apply` backfill |

Symlinks in place of hard links were ruled out because Orca's `lstat` test rejects them.

## Design

### Pieces

| Piece | Path in the repo | Installed to |
|---|---|---|
| Linker (Python 3, stdlib only, run with `-I`) | `setups/claude-account-router/bin/claude-history-link` | `~/.local/share/claude-router/bin/claude-history-link` |
| Tests | `setups/claude-account-router/scripts/test_history_link.py` | — |
| Installer changes | `setups/claude-account-router/scripts/install.sh` | — |
| Docs | `setups/claude-account-router/README.md`, section "Using it with Orca" | — |
| Usage-stats fix | `setups/claude-code-usage-stats/scripts/aggregate.py` and its tests | — |

The linker has two commands: `hook` (run by Claude Code) and `check` (run by hand).

### `claude-history-link hook`: runs at every `Stop`

`Stop` fires after each finished turn, when the history file exists. `SessionStart` is too early for
a new chat (no file yet). The hook is idempotent, so running it every turn costs two `lstat` calls once
the link is there.

Steps (any "skip" ends with exit 0):

1. Skip unless the launch is inside Orca: any of `ORCA_STRUCTURED_SESSION`, `ORCA_AGENT_SESSION_ID`,
   `ORCA_USER_DATA_PATH`, `ORCA_PANE_KEY` or `ORCA_WORKTREE_ID` is set. This is the router's
   `_cr_in_orca` set plus the two chat-view markers. Accepting any of them means that if Orca renames
   one variable, the others still match. It also links terminal-pane chats, which costs nothing (see
   Known gap 3).
2. Read the default account from `$CLAUDE_ACCOUNT_STORE/.default` (fallback `~/.claude-accounts`).
   Skip if it's missing, or if `realpath(CLAUDE_CONFIG_DIR)` is the default account's folder (a
   harrison chat needs nothing).
3. Parse stdin. Skip unless `session_id` looks like a Claude session id (UUID) and `transcript_path`
   is exactly `<CLAUDE_CONFIG_DIR>/projects/<folder>/<session_id>.jsonl` and is a regular file
   (`lstat`).
4. Target: `<store>/<default>/projects/<folder>/<session_id>.jsonl`, with `<folder>` copied from the
   source path. Both accounts name folders the same way, so Orca's lookup finds it.
5. If the target exists: same file (`os.path.samefile`) means done, silently. A different file means
   a **conflict**: leave it alone and log it.
6. If the target folder is missing, create it as a real directory, mode 0700, like the other harrison
   folders. If something that isn't a real directory is there (such as a symlink), log and skip.
7. `os.link(source, target)`. If it raises `EEXIST` because another process got there first, repeat
   step 5. Any other `OSError`: log and skip.
8. Never print to stdout or stderr. Always exit 0. Never read the file's contents.

Registered as a `Stop` hook entry in each target account's `settings.json`:

```json
{ "type": "command",
  "command": "python3 -I ~/.local/share/claude-router/bin/claude-history-link hook",
  "timeout": 10 }
```

Use the absolute path in the real entry. If the installed Claude Code supports background (`async`)
command hooks, mark it async. Otherwise it must stay well under 100 ms.

### Which accounts get the hook

Every account folder in `$CLAUDE_ACCOUNT_STORE` that has a `settings.json`, except the default
account and `minimal`. Today that is personal, personal2, hai-enterprise and terradev. `minimal` is a
deliberately bare profile that the router never selects. Re-run the installer after adding an account.

Mirror accounts (today only terradev, per `profiles.json` `mirrors`) are not edited directly. The
installer edits their source account (personal), then runs `claude-acs mirror`, or prints that
command if it can't run it. Afterwards it checks that the mirror has the entry.

### `claude-history-link check [--apply] [--remove-links]`: backfill, audit and undo

- Lists Orca chats' Claude session ids from Orca's session DB, opened read-only
  (`file:…/agent-session-domain.db?mode=ro`): `agent_session_records.adopted_native_id` plus each
  `record_json.providerHandleChain[].handle.sessionId`. This logic is already proven in
  `scan-chat-transcript-accounts.py` (2026-12-23).
- For each id, it finds which accounts hold `projects/*/<id>.jsonl` and reports one of: `linked`
  (default account has the same file), `needs link`, `conflict`, `default only`, `not found`.
- `--apply` creates the missing links, using the same rules as the hook.
- `--remove-links` undoes them. It deletes a name in the default account only when the same file
  also has a name in another account (link count ≥ 2 and `samefile` matches). It never deletes a
  file with one name.
- If Orca's DB is missing or its layout changed, it prints a clear error and exits non-zero. The hook
  never depends on Orca's DB.
- It is also the safety net for the hook's Orca test. A chat-view chat that shows `needs link` after a
  finished turn means the hook didn't recognise it, so the test in step 1 needs updating.

### Installer

`scripts/install.sh` additionally:

- Copies `bin/claude-history-link` the same way it copies the other files (backs up any file that
  differs).
- Adds the hook entry to each target account's `settings.json`, matched by a command containing
  `claude-history-link`. It updates the entry in place if one is there and never adds a second.
  Before any change it writes `settings.json.bak-<timestamp>`, keeps every other key and hook as
  they were, and prints each account it changed.
- Offers an undo flag that removes only that hook entry from each account.

### Log

`~/.local/state/claude-router/history-links.log`, next to the router's `decisions.log`. One line per
change or problem: time, action (`linked`, `conflict`, `error`, `skip-folder`), account, session id,
folder. It doesn't log "already linked" each turn and never logs file contents.

### Usage stats: count a linked file once

`claude-code-usage-stats` walks every account's `projects/**/*.jsonl` and credits each file to that
account (`aggregate.py`, Layer B). A linked file would be counted under both accounts; the three
manual links from 2026-12-24 already are. Fix: remember each file's `(st_dev, st_ino)` and skip a
file whose inode was already counted. Walk the non-default accounts before the default one, so the
tokens land on the account that ran the chat. Add a test with a hard-linked fixture.

Other tools, checked 2026-12-24:

- **claude-ato `usage-capture`:** indexes transcripts by session id (one entry per id) and counts
  prompts from `history.jsonl`. Unaffected.
- **ccusage:** reads only the account folder(s) it is pointed at. Pointed at harrison, it would
  include linked chats. No skill runs it, so no change; noted under Known gaps.

## Failure behaviour

| Situation | Result |
|---|---|
| Hook fails for any reason | Chat unaffected (exit 0, no output). Logged if possible. That chat can't be reopened by Orca until `check --apply` runs. |
| Target already has a different file | Left alone, logged as `conflict`, shown by `check`. |
| Default account changed in `.default` but not in Orca's Environment line (or the other way) | Links go to the wrong account. The two must name the same account; the README says so. |
| Orca changes its check (e.g. starts following symlinks or adds a per-chat account) | Links are harmless leftovers. `check --remove-links` cleans them up. |
| A history file is later rewritten in place of appended | The link keeps the old copy; `check` reports `conflict`. Claude Code appends today. |

## Testing

- **First build step, before writing the hook:** confirm the Orca markers in a real chat-view chat
  on `personal`. Ask a chat-view chat in a `-personal` folder to run
  `env | cut -d= -f1 | grep '^ORCA_'`, which prints names only. Don't read other processes'
  environments (`ps eww` and similar): the work Mac's endpoint security flags that as probing.
- Unit tests (`test_history_link.py`, temporary folders standing in for the account store and
  `HOME`, like `test_claude_router.py`):
  - links a non-default Orca chat, and running it again is a no-op;
  - links when only `ORCA_STRUCTURED_SESSION` is set (chat view) and when only `ORCA_PANE_KEY` is set
    (terminal pane);
  - skips with no Orca marker, in the default account, with a malformed session id, with a
    path outside `projects/<folder>/`, and with bad or empty stdin;
  - creates a missing folder as a real directory; skips when a symlink is in its place;
  - leaves a conflicting file untouched;
  - always exits 0 with empty stdout and stderr.
- `check` against a small SQLite fixture with the `agent_session_records` columns: report,
  `--apply`, and `--remove-links`, which never removes a single-name file.
- Installer: adds the entry once, re-running changes nothing, other hooks kept, backup written,
  default account and `minimal` skipped, a mirror account never edited directly, undo removes only
  this entry.
- Usage stats: a hard-linked fixture is counted once, under the non-default account.
- Live, after install: start a new Orca chat in a `-personal` folder, send one message, then
  `claude-history-link check` shows it `linked`. The real proof is Orca reopening such a chat after
  its next restart (user-observed, recorded in the chat's `lastTurn`).

## Known gaps

1. **Fork or rewind in Orca** copies the history into the default account under a new id. The router
   then runs the copy on `personal`, which doesn't have it, so it fails. A possible follow-up: at
   launch, the router links in the other direction when `--resume <id>` names a file that only the
   default account has.
2. A chat whose turns never finished (no `Stop`) isn't linked until a turn finishes. `check --apply`
   covers it.
3. Orca terminal-pane chats, and any `claude` started inside an Orca chat (it inherits the Orca
   variables), also get linked when they run on a non-default account. This is harmless: no extra
   disk, and the usage fix counts each file once.
4. If a rules change moves a folder to another account, older chats there can't resume. That is a
   different problem and isn't handled here.
5. harrison's `/resume` list shows linked chats when run in those folders. The router sends those
   folders to other accounts, so it rarely comes up.
6. Running ccusage against harrison alone includes linked chats.

## Left to the builder

- How `install.sh` edits JSON (an embedded Python block, as it already does for `~/.zshrc`, or a
  helper script), and how it matches each file's existing indentation.
- Whether `check` also reads Orca's Environment line (profile DB, read-only) to warn when it names an
  account other than `.default`.
- The exact name of the undo flag, and the log line format.
- Whether to use `async` for the hook entry, depending on the installed Claude Code.

## Calls made in this design, for the reader to check

- The trigger is `Stop`, not `SessionStart` (no history file exists yet at start).
- Any Orca launch is linked (any of five Orca variables), not only chat-view chats. Plain terminals
  and herdr outside Orca are left alone.
- The target is the router's default account (`.default`), not an Orca variable.
- Accounts covered: personal, personal2, hai-enterprise, and terradev through `claude-acs mirror`.
  `minimal` is skipped.
- The usage-stats fix is part of this work, because without it the dashboard over-counts harrison.
- The code lives in `setups/claude-account-router` and is installed by its `install.sh`.
