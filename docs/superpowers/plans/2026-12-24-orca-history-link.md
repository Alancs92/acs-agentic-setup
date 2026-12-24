# Orca History Link Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Orca can reopen any chat that claude-router ran on a non-default account. A `Stop` hook in each non-default account hard-links the chat's history file into the matching folder in the default account.

**Architecture:** There is one stdlib Python script, `claude-history-link`, with two commands. `hook` runs at every `Stop`. `check` reports, backfills and undoes links. The router's `install.sh` copies the script and adds or removes the hook entry in each target account's `settings.json`. It reaches mirror accounts only by running `mirror_account.py` on their source. Usage stats count each file once, by inode.

**Tech Stack:** Python 3 stdlib (must run on 3.9, invoked with `python3 -I`), bash, unittest, sqlite3 (read-only).

**Spec:** `docs/superpowers/specs/2026-12-24-orca-history-link-design.md`. All paths below are relative to `~/repos/acs-agentic-setup/feat-orca-history-link`.

## Global Constraints

- The hook never writes to stdout or stderr, always exits 0, and never opens a history file's contents.
- The Orca markers are any of `ORCA_STRUCTURED_SESSION`, `ORCA_AGENT_SESSION_ID`, `ORCA_USER_DATA_PATH`, `ORCA_PANE_KEY`, `ORCA_WORKTREE_ID`.
- The store is `$CLAUDE_ACCOUNT_STORE`, falling back to `~/.claude-accounts`. The default account is `<store>/.default`, stripped.
- The hook entry is appended as a new group to `hooks.Stop`: `{"type": "command", "command": "python3 -I <abs HOME>/.local/share/claude-router/bin/claude-history-link hook", "timeout": 10, "async": true}`. Claude Code 2.1.357 already runs `async` hooks in these accounts.
- Target accounts are every store folder that has a `settings.json`, except the default account and `minimal`. Mirrors (`profiles.json` `mirrors`) are never edited directly.
- A new target folder is created as a real directory with mode 0700. The installer's backups are `settings.json.bak-$TS`, using its existing `TS`.
- The log is `${XDG_STATE_HOME:-~/.local/state}/claude-router/history-links.log`. Each line is `<time %Y-%m-%dT%H:%M:%S%z> <action> account=<a> session=<id> folder=<f>[ detail=<text>]`. Actions: `linked`, `conflict`, `error`, `skip-folder`, plus `unlinked` (my call, written by `--remove-links`).
- My call: `check` doesn't read Orca's Environment line. The spec left that optional, and the README states the rule instead.
- Orca's DB is opened only as `sqlite3.connect("file:<path>?mode=ro", uri=True)` and is never written.
- Repo files carry no personal-workflow references and no people's names.
- No step or helper reads another process's environment (`ps eww`) or the Keychain.
- Commits go through `/code-commit` on `feat/orca-history-link`. Nothing is pushed in this plan.

## Review Focus

- The tests run inside an Orca terminal, which already carries `ORCA_*` and `CLAUDE_*` variables. The test env must drop every inherited variable with those prefixes, or the "no marker" tests pass vacuously. Test: `test_env_is_scrubbed` (Task 1).
- `CLAUDE_CONFIG_DIR` may end in `/` or reach the account through a symlink. The realpath comparison must still link. Test: `test_trailing_slash_config_dir_links` (Task 1).
- `CLAUDE_CONFIG_DIR` may be unset or point outside the store, such as `~/.claude`. That must never link into the default account (my call: the source must be a direct child of the store). Test: `test_skips_config_dir_outside_store` (Task 1).
- `.default` may carry a trailing newline or spaces, be missing, or name `../x`. Strip it, and skip safely when it's invalid. Test: `test_default_file_variants` (Task 1).
- A `settings.json` may be invalid JSON, have no `hooks.Stop`, or already hold a hand-added copy of the entry. Invalid JSON is left untouched and reported. The entry is added without touching other groups, and duplicates collapse to one. Tests: `test_invalid_json_untouched` and `test_updates_stale_entry_and_collapses_duplicates` (Task 3).

---

### Task 0: Gate check, then commit the spec and plan

- [ ] **Step 1 (you):** In a chat-view chat in `~/orca/projects/management-personal`, ask it to run `env | cut -d= -f1 | grep '^ORCA_'; printenv CLAUDE_CONFIG_DIR`. It passes if the list includes at least one of `ORCA_STRUCTURED_SESSION`, `ORCA_AGENT_SESSION_ID` or `ORCA_USER_DATA_PATH`, and the folder is `personal`. If neither holds, stop and revise the spec.
- [ ] **Step 2:** Change the spec's Status line to `Approved 2026-12-24`. Copy this plan to `docs/superpowers/plans/2026-12-24-orca-history-link.md`.
- [ ] **Step 3:** Commit both with `/code-commit`: `docs(claude-account-router): design and plan for the Orca history link`.

### Task 1: `claude-history-link hook`

**Files:** Create `setups/claude-account-router/bin/claude-history-link` (mode 755, `#!/usr/bin/env python3`) and `setups/claude-account-router/scripts/test_history_link.py`.

**Interfaces (produces, used by Task 2):**
- `ORCA_MARKERS: tuple[str, ...]`, `UUID_RE`
- `store_dir(env) -> Path`, `default_account(store) -> Optional[str]`
- `link_one(source: Path, target: Path) -> str`: never raises. It returns `"linked"`, `"already"`, `"conflict"`, `"skip-folder"` or `"error"`. It runs spec steps 5–7: samefile check, mkdir 0700 of the leaf folder only, `os.link`, and a re-check on `EEXIST`.
- `log(action, account, session, folder, detail="")`: swallows its own errors.
- `main(argv)` takes `hook` or `check`. `hook` wraps everything in `try/except BaseException` and exits 0.

- [ ] **Step 1:** Write the tests. `HistoryLinkCase` builds a fake HOME and store (`harrison`, `personal`, `minimal`, `terradev`, each with `settings.json` `{}`, and `.default` set to `harrison\n`). It has these helpers:
  - `run_hook(payload, **env)`: runs `python3 -I <bin> hook` with the scrubbed env plus HOME, `CLAUDE_ACCOUNT_STORE` and the given variables.
  - `transcript(acct, folder, sid) -> Path`.

  Every test asserts `returncode == 0`, `stdout == ""` and `stderr == ""`. The tests:
  - `test_env_is_scrubbed`: no `ORCA_*` or `CLAUDE_*` key in the base env.
  - `test_links_chat_view_chat`: with only `ORCA_STRUCTURED_SESSION=1` and `CLAUDE_CONFIG_DIR=<store>/personal`, `samefile(target, source)` holds, `st_nlink == 2`, and the log has one `linked` line with the session id.
  - `test_each_marker_alone_links`: subTest over the five markers.
  - `test_second_run_is_silent_noop`: the log still has exactly one `linked` line.
  - `test_skips_without_orca_marker`, `test_skips_default_account`, and `test_skips_config_dir_outside_store` (unset, and `<home>/.claude`): no target is created.
  - `test_trailing_slash_config_dir_links`.
  - `test_skips_bad_session_id` (`"abc"`, `"../../x"`, an uppercase UUID) and `test_skips_path_outside_projects`. The second covers `<acct>/other/<sid>.jsonl`, a file name that doesn't match the session id, and a symlinked transcript.
  - `test_bad_stdin`: `""`, `"not json"`, `"[]"`, `{"session_id": 5}`.
  - `test_creates_missing_folder_0700`: `S_ISDIR(lstat)` and `mode & 0o777 == 0o700`.
  - `test_symlink_in_folder_place_skips`: nothing is written through the symlink, and the log shows `skip-folder`.
  - `test_conflict_left_alone`: the bytes are unchanged, and the log shows `conflict`.
  - `test_default_file_variants`: `"harrison  \n"` links. A missing `.default` or `"../evil"` skips, and nothing is created outside the store.
- [ ] **Step 2:** Run `python3 setups/claude-account-router/scripts/test_history_link.py`. Expected: FAIL, because the bin is missing.
- [ ] **Step 3:** Implement `hook` following spec steps 1–8. The source must satisfy all of these:
  - `realpath(dirname(CCD)) == realpath(store)`.
  - `realpath(transcript.parent.parent) == realpath(CCD)/projects`.
  - The folder name is a single path part.
  - `lstat` shows a regular file.
- [ ] **Step 4:** Run the tests. Expected: all PASS.
- [ ] **Step 5:** `/code-commit`: `feat(claude-account-router): link Orca chats' history into the default account`.

### Task 2: `claude-history-link check [--apply | --remove-links] [--db PATH]`

**Files:** Modify `bin/claude-history-link` and `scripts/test_history_link.py`.

**Interfaces:** Consumes `link_one`, `default_account`, `store_dir` and `UUID_RE` from Task 1. The DB defaults to `$HOME/Library/Application Support/orca/agent-session-domain.db`. Ids come from `adopted_native_id` plus `record_json.providerHandleChain[].handle.sessionId`, keeping only those that match `UUID_RE`.

- [ ] **Step 1:** Write the tests. The `Check` fixture is an `agent_session_records(session_id, adopted_native_id, record_json)` DB with:
  - A: personal only, needs a link
  - B: already linked
  - C: default only
  - D: in no account
  - E: a different file in harrison's same folder, a conflict
  - F: handle `"codex-1"`, ignored
  - G: no ids

  The tests:
  - `test_reports_each_status`: each line starts with its status (`linked`, `needs link`, `conflict`, `default only`, `not found`), and the last line is `summary: 1 linked, 1 needs link, 1 conflict, 1 default only, 1 not found`. The exit code is 0, and the DB's bytes are unchanged.
  - `test_apply_links_only_needs_link`: A becomes samefile, E's bytes are unchanged, and a re-run reports A as `linked`.
  - `test_remove_links_removes_twins_only`: after `--apply`, the harrison names for A and B are gone, C and E are kept, and personal's copies remain with `st_nlink == 1`.
  - `test_missing_db_errors`: exit 2, and stderr contains `Orca session DB not found`.
  - `test_changed_layout_errors`: with no table, exit 2, and stderr contains `layout not recognised`.
  - `test_apply_with_remove_rejected`: exit 2.
- [ ] **Step 2:** Run the tests. Expected: the new ones FAIL.
- [ ] **Step 3:** Implement `check`. The classification compares against the default account's file in the same folder. Distinct copies in several non-default accounts, or a default copy of the id in a different folder, both count as `conflict`. `--remove-links` doesn't read the DB (my call, so undo still works if Orca's DB changes). It walks `<store>/<default>/projects/*/*.jsonl` and removes a name only when `st_nlink >= 2` and some non-default account's same `<folder>/<name>` is samefile. It logs `unlinked`. Exit codes: 0 when everything worked, 1 when some link or unlink failed, 2 for a DB error or bad arguments.
- [ ] **Step 4:** Run the tests. Expected: all PASS.
- [ ] **Step 5:** `/code-commit`: `feat(claude-account-router): check, backfill and undo history links`.

### Task 3: Installer adds or removes the hook entry

**Files:** Modify `setups/claude-account-router/scripts/install.sh` and `scripts/test_history_link.py`.

**Interfaces:**
- New flag `--remove-history-link`. It runs only the settings step, in remove mode, and skips copying files and the zsh block.
- The mirror script is `${CLAUDE_ACS_MIRROR_SCRIPT:-$HERE/../claude-code-account-profiles/scripts/mirror_account.py}`, called as `python3 -I "$MIRROR_SCRIPT" --store "$STORE" <mirror>`. Mirrors come from `$HERE/../claude-code-account-profiles/profiles.json`, ignoring `_comment`. A mirror missing from the store is skipped. If `profiles.json` is unreadable, the settings step is skipped with a warning.
- JSON is edited in an embedded `python3 -I -` block, matching the existing `~/.zshrc` block and herdr's installer. It loads with `json.load`, backs up with `shutil.copy2`, then writes in place with `json.dump(..., indent=2, ensure_ascii=False)` plus a newline.
- Matching: any `hooks.Stop[*].hooks[*]` whose command contains `claude-history-link`. On add, the first match is updated, extra matches are removed, and groups left empty are dropped. On remove, every match is removed, empty groups are dropped, and so is an empty `Stop`.
- Printed per account: `<acct>: hook added | hook updated | hook current | hook removed | via mirror of <source> | error: <why>`. The installer exits non-zero if any account failed or a mirror sync failed. When a mirror sync fails, it prints `run: claude-acs mirror <name>`.

- [ ] **Step 1:** Write the tests. The `Installer` class runs `bash scripts/install.sh` in the fake HOME. The store holds harrison (the default), personal, personal2, minimal and terradev. The tests:
  - `test_installs_linker_bin`: mode 755.
  - `test_adds_entry_once_to_each_target`: personal and personal2 each hold exactly one entry equal to `WANT`, and harrison and minimal are byte-identical.
  - `test_rerun_changes_nothing`: the bytes are identical, there's no new `.bak-*` file, and the output says `hook current`.
  - `test_keeps_other_hooks_and_keys`: a pre-existing `cleanupPeriodDays`, `PreToolUse` and Stop `tide hook` group are kept exactly, and our group comes last.
  - `test_updates_stale_entry_and_collapses_duplicates`.
  - `test_backup_written`: the backup holds the old bytes.
  - `test_invalid_json_untouched`: personal2's `{not json` is unchanged, the exit code is non-zero, and personal is still done.
  - `test_mirror_synced_from_source`: with the real mirror script, terradev ends up with `WANT`. Copy the minimal fixture files from `test_mirror_account.py` if the script needs them.
  - `test_mirror_never_edited_directly`: with `CLAUDE_ACS_MIRROR_SCRIPT=/nonexistent`, terradev is byte-identical, stdout has `run: claude-acs mirror terradev`, and the exit code is non-zero.
  - `test_undo_removes_only_this_entry`: no `claude-history-link` is left in any account, the `tide hook` group is kept, and the empty groups are gone.
- [ ] **Step 2:** Run the tests. Expected: the new ones FAIL.
- [ ] **Step 3:** Implement the installer changes: copy `bin/claude-history-link` with mode 755 through `install_file`, run the settings step, then sync mirrors and verify that each mirror holds the entry. Update the usage comment at the top.
- [ ] **Step 4:** Run `test_history_link.py` and `test_claude_router.py`. Expected: all PASS, and the router's existing 46 tests still pass.
- [ ] **Step 5:** `/code-commit`: `feat(claude-account-router): install the history-link hook into non-default accounts`.

### Task 4: Usage stats count a hard-linked file once

**Files:** Modify `setups/claude-code-usage-stats/scripts/aggregate.py`, `collect_stats.py` and `test_aggregate.py`.

**Interfaces:**
- `build_stats(..., default_account=None)` walks Layer B in the order `sorted(accounts, key=lambda a: a.name == default_account)`.
- It skips a path whose `(st_dev, st_ino)` it has already seen and counts the skip in a new `run["hardlinks_skipped"]`.
- `collect_stats.py` reads `<store>/.default`, stripped (None if missing), and passes it in.

- [ ] **Step 1:** Write the tests:
  - `test_hard_linked_transcript_counted_once_under_non_default`: add account `h` with `projects/proj/s2.jsonl` hard-linked to b's file, and pass `default_account="h"`. The `m9` token rows appear only under `b`, the total `output_tokens` is unchanged, and `run["hardlinks_skipped"] == 1`.
  - `test_hard_link_counted_once_without_default`.
- [ ] **Step 2:** Run `cd setups/claude-code-usage-stats/scripts && python3 -m unittest discover -s . -v`. Expected: the 2 new tests FAIL.
- [ ] **Step 3:** Implement the change.
- [ ] **Step 4:** Run the tests again. Expected: all PASS (49 + 2).
- [ ] **Step 5:** `/code-commit`: `fix(usage-stats): count a hard-linked transcript once, under the account that ran it`.

### Task 5: Docs

**Files:** Modify `setups/claude-account-router/README.md` and `docs/handbook/onboard-a-claude-account.md`.

- [ ] **Step 1:** Add a subsection "Reopening chats that ran on another account" under "Using it with Orca". It covers:
  - why Orca refuses
  - that Orca's Claude Environment line and `.default` must name the same account
  - what the hook does
  - `check`, `--apply` and `--remove-links`
  - the log, and undo with `install.sh --remove-history-link`
  - that running chats pick the hook up only after a restart
  - the known gaps from the spec: fork and rewind, and chats with no finished turn

  Also update "Reproducing it" (the linker and hook are installed) and the tests line.
- [ ] **Step 2:** Add a line to the onboarding doc's router step: re-run `setups/claude-account-router/scripts/install.sh` after adding an account, so it gets the hook.
- [ ] **Step 3:** `/code-commit`: `docs(claude-account-router): explain the history link`.

### Task 6: Install live and verify (changes this Mac; asks you first)

- [ ] **Step 1:** Copy the five non-default `settings.json` files to the scratchpad. Run `setups/claude-account-router/scripts/install.sh`. Expected output:
  - personal, personal2 and hai-enterprise: `hook added`
  - terradev: `via mirror of personal`
  - harrison and minimal: not listed
- [ ] **Step 2:** `diff` each copy against the live file. Expected: only the new Stop group differs. Then run `python3 -I setups/claude-code-account-profiles/scripts/mirror_account.py --check`. Expected: exit 0.
- [ ] **Step 3:** Run `claude-history-link check`. Expected: `ccad4232`, `b890d43d` and `b9791be5` (by full id) show `linked`, and there are 0 `conflict`. Show you any `needs link` rows, then run `--apply`.
- [ ] **Step 4:** Time one hook run on a sample payload. Expected: under 100 ms.
- [ ] **Step 5:** Run `collect_stats.py --json-only --out <scratchpad>`. Expected: `hardlinks_skipped` is 3 or more, and harrison's totals no longer include those chats.
- [ ] **Step 6 (you):** Start a new Orca chat in `management-personal` and send one message. Then `check` shows it `linked`, and `history-links.log` has one `linked` line. The final proof comes later: Orca reopens such a chat after its next restart.
- [ ] **Step 7:** Update the memory note `orca-claude-account-from-launch-env.md` to say the automatic fix is installed and the 3 manual links are now covered by `check`. Offer the handbook risk update rather than doing it.
