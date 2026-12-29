# claude-account-router

- **Created:** 2026-11-13
- **Status:** active (built and tested; live install pending)
- **Agents involved:** Claude Code, Orca, herdr, cmux
- **Environment:** local
- **Topology:** single wrapper in front of every `claude` launch

## What this is

A `claude` wrapper that picks the `claude-acs` account for each launch from rules, then runs
the real `claude`. It is installed ahead of the real one on PATH, so anything that starts
`claude` by name goes through it: a terminal, a herdr pane, an Orca tab, Orca's chat view, an
Orca restore, an agent spawning another agent. The account is applied the way
`claude-acs switch` applies it (config dir plus that account's telemetry and privacy env), by
sourcing `~/claude_code_toggle.sh` and calling it.

| File | Installs to | Role |
|---|---|---|
| `bin/claude` | `~/.local/share/claude-router/bin/` | The wrapper |
| `bin/claude-route` | same | `which`, `check`, `pin`, `run`, `status`, `login`, `log` |
| `lib/claude-router.zsh` | `~/.local/share/claude-router/lib/` | The decision logic, shared by both |
| `config/rules.example` | `~/.config/claude-router/rules` (first install only) | Rule syntax and examples |
| `config/zsh/claude-router.zsh` | managed block in `~/.zshrc` | Puts the router first on PATH; marks a manual `claude-acs sw` as a choice |

## Why

- **One account per launch, decided by where and how it starts.** herdr routes by session
  name, but Orca, plain terminals and restored panes start on whatever the shell's default
  is. Orca's own account switcher is global, ignores `claude-acs` and drops its per-account
  telemetry env. Its per-project accounts (PR stablyai/orca#23228) are unmerged and use
  Orca's own logins, not `~/.claude-accounts`.
- **Not tied to Orca.** The rules live with us and work for every way of starting `claude`.
  Orca stays on "System default" (no managed accounts) and is only the UI.
- Research and the Orca findings: textx-docs
  `Projects/acs-agentic-setup/research/orca-vs-cmux-herdr.md`.

## How a launch is decided

First hit wins. `claude-route which [dir]` prints the result and the reason.

1. **`CLAUDE_ROUTE_ACCOUNT`**: a one-off (`claude-route run personal ...`) or an automation.
2. **An account someone already chose**: `CLAUDE_CONFIG_DIR` set by a manual `claude-acs sw`,
   a herdr session routed by name, or a script. What does *not* count as a choice: the
   default account an interactive shell starts on (the zsh block exports
   `CLAUDE_ROUTER_SHELL=1`, and `claude-acs sw` clears it), and a config dir another tool
   picked (`CLAUDE_ROUTER_MANAGED_DIRS`, default `*/orca/claude-profiles/*`).
3. **A repo pin**: `git config claude.account`, set with `claude-route pin <account>`. In a
   bare repo it is shared by every worktree.
4. **The rules file**, first matching line.
5. **Nothing matched**: the shell's account stays, or the default if there is none.

If the chosen account isn't saved, the toggle is missing, or the switch doesn't take, the
wrapper refuses to start `claude` rather than run it on another account. Once the wrapper has
switched, it clears `CLAUDE_ROUTER_SHELL`, so a `claude` started from inside that session
keeps the same account.

## Rules

`~/.config/claude-router/rules`, one rule per line: `<account> [condition ...]`. All conditions
must hold; a line with no conditions always matches.

| Condition | Matches | Case |
|---|---|---|
| `path=<glob>` | the launch folder or anything inside it (`~` allowed, symlinks resolved) | sensitive |
| `remote=<glob>` | `git remote get-url origin` | insensitive |
| `repo=<glob>` | repo name from origin, else the folder holding `.git`/`.bare` | insensitive |
| `branch=<glob>` | current branch | sensitive |
| `host=<glob>` | short hostname | insensitive |
| `app=<glob>` | where it runs: `orca`, `herdr`, `cmux`, or `terminal` when none of them (herdr inside cmux is both) | insensitive |
| `project=<glob>` | the **Orca project**'s display name (the name in Orca's sidebar; rename it there) | insensitive |
| `workspace=<glob>` | the **Orca workspace**'s display name (one worktree in Orca) | insensitive |
| `env:NAME=<glob>` | an environment variable; `env:NAME=?*` means set and non-empty | sensitive |

Prefix `!` to negate. Globs are zsh extended globs, and `*` also matches `/`; write a space in
a name as `?` (`project=Side?Hustle`). Conditions on one line combine with AND; for OR, write
more lines. So one repo can go to different accounts depending on where it is opened:

```text
personal  remote=git@github-personal:*           # cloned with the personal SSH key
personal  remote=*[:/]Alancs92/*                 # personal GitHub repos
personal  project=Side* app=orca                 # Orca projects named Side..., only in Orca
personal  repo=textx-v2 app=orca                 # the vault: personal in Orca...
harrison  repo=textx-v2                          # ...work everywhere else
harrison  branch=V2B-*
```

`project=` and `workspace=` ask the running Orca (its CLI: `orca worktree list`, `orca project
list`, about 0.3 s each, only when such a rule is reached, only inside Orca). Outside Orca they
never match. If Orca can't be asked when one of them decides the launch, the router refuses to
start `claude` rather than guess (`CLAUDE_ROUTER_DISABLE=1 claude` to bypass once). Put rules
that don't need Orca first: a launch that matches an earlier line never asks Orca.

> **Adding a new account?** Follow [`onboard-a-claude-account.md`](../../docs/handbook/onboard-a-claude-account.md); it covers this setup's part in order with the others.

## Logins

The router only chooses which account folder `claude` runs on; each account keeps its own
login there, as with `claude-acs`, and Claude Code refreshes it on its own. `claude-acs switch`
only points at the folder and never restores old credentials, so a new login sticks. Orca's
own account switcher is not used, so Orca never signs anything in or out.

```bash
claude-route status            # each account: logged in?, email, plan, when the login expires
claude-route login harrison    # claude auth login on that account, email prefilled from <account>.email
claude-route login harrison --sso
```

`status` exits 1 and names the command to run when an account is logged out or expires within
7 days.

## Using it with Orca

Tested end to end against Orca 1.4.258 (`scripts/e2e_orca.sh`):

- Leave Orca on **System default**: add no Claude accounts in Orca. Its `claude` shell
  function then always hands off to `command claude`, which is the router.
- Every Orca entry point went through the router and got the rule's account: a `claude`
  typed in an Orca terminal (what a restored pane runs: `claude --resume <id>` in the
  worktree), `orca agent launch --surface terminal`, and the native chat view
  (`--surface chat`), which Orca spawns without a shell.
- Route by **Orca project**: `project=<name>`, with the project named in Orca's sidebar. Orca
  doesn't pass the project to `claude`, so the router looks it up: from `ORCA_WORKTREE_ID`
  (`<repoId>::<path>`) in terminals, from the folder in the chat view (which only gets
  `ORCA_USER_DATA_PATH`). A git project is `github:<owner>/<repo>` and lists its repos in
  `sourceRepoIds`; a folder project is `repo:<id>`.
- `app=orca` singles out Orca without naming a project.
- To set a repo's account from inside Orca, run `claude-route pin <account>` in any of its
  terminals.
- Orca's usage readout runs `claude` from its own data folder, so it reports the default
  account unless a rule says otherwise.

### Reopening chats that ran on another account

Orca reopens every Claude chat on one account: the one set by the Environment line on the
Claude row of Settings → Agents (`CLAUDE_CONFIG_DIR=<store>/<default> CLAUDE_ROUTER_SHELL=1`).
When the router ran a chat on another account, the chat's history file is in that account, and
Orca refuses to reopen it ("This chat's history is in another Claude account"). Orca tests the
folder and the file with `lstat`, so a symlink fails and a hard link passes.

`bin/claude-history-link` handles this without moving anything. `install.sh` adds it as a
`Stop` hook to every account in the store that has a `settings.json`, except the default
account and `minimal`. A mirror account gets it from its source through `mirror_account.py`,
but only when the hook entry is all the sync would change. Otherwise `install.sh` lists what
else a sync would change and stops, so you can decide whether to run `claude-acs mirror`.
After each finished turn of a chat that Orca started on a non-default account, the hook gives
the chat's history file a second name (a hard link) in the default account's matching
`projects/<folder>/`. It is the same file, with no copy. The hook prints nothing and always exits 0.

- **Orca's Environment line and `$CLAUDE_ACCOUNT_STORE/.default` must name the same account.**
  Links go to `.default`.
- `claude-history-link check` lists Orca's Claude chats (other agents' chats are left out), from
  Orca's session DB opened read-only, as
  `linked`, `needs link`, `conflict`, `default only` or `not found`. `--apply` creates the
  missing links: use it for chats from before the hook was installed. A chat-view chat that
  shows `needs link` after a finished turn means the hook didn't recognise the launch as
  Orca's: check the `ORCA_*` variables it tests.
- `check --remove-links` removes each name in the default account that has a twin in another
  account. It never removes a file that has only one name.
- Changes and problems go to `~/.local/state/claude-router/history-links.log`. A problem that
  meets a chat on every turn (a conflict, say) is logged once, not per turn, and again after the
  hook logs a different outcome for that chat. Every new link is logged.
- `install.sh` replaces each `settings.json` whole: it writes a new file beside it and swaps it
  in, so a run cut off halfway can't leave it half-written. A symlinked `settings.json` stays a
  symlink; one with other hard links is left alone and reported, since a new file would split them.
- Claude Code reads hooks when a session starts, so chats already running are linked only
  after they restart.
- Undo: `scripts/install.sh --remove-history-link` removes only the hook entry. Then run
  `claude-history-link check --remove-links`.
- Not covered: Orca's fork and rewind copy a chat into the default account under a new id, and
  the router then runs the copy on the other account, which doesn't have it. A chat with no
  finished turn isn't linked until `check --apply`.
- `claude-code-usage-stats` counts a linked file once, under the account that ran the chat.

## Reproducing it

```bash
setups/claude-account-router/scripts/install.sh
$EDITOR ~/.config/claude-router/rules     # or: claude-route edit
claude-route check
claude-route which ~/repos/<some-repo>
```

`install.sh` copies the files (not symlinks: the repo lives in worktrees), backs up any
differing live file as `*.bak-<timestamp>-<pid>`, creates the rules file only if it is
missing, and writes the managed block at the end of `~/.zshrc`, after
`source ~/claude_code_toggle.sh` and the herdr block. Re-runs replace the block in place.
It also installs `claude-history-link` and adds its `Stop` hook to the non-default accounts
(see above). Re-run it after adding an account.
Open shells pick it up when they restart. To turn the router off for one launch:
`CLAUDE_ROUTER_DISABLE=1 claude`; for good: delete the block.

Tests (fake `HOME`, fake accounts, fake `claude`; nothing live is touched):

```bash
python3 setups/claude-account-router/scripts/test_claude_router.py   # 46 unit and shell tests
python3 setups/claude-account-router/scripts/test_history_link.py    # 47 linker and installer tests
setups/claude-account-router/scripts/e2e_orca.sh                     # Orca end to end, if installed
```

`e2e_orca.sh` runs a headless `orca serve` on 127.0.0.1 with pairing off, its own data dir,
fake accounts and a fake `claude`. Its rule routes by an Orca project name it sets with
`orca project setup-update --display-name`, so a pass proves the project lookup inside Orca. Orca starts terminal shells through `/usr/bin/login`,
which resets `HOME` to the real one, so the script reaches those shells through `ZDOTDIR`
and a toggle copy whose account store is inside the sandbox. A sandbox that only changes
`HOME` is not enough: the shells then load the real `~/.zshrc` and accounts. Re-run it after
each Orca update.

## Config

No secrets. Environment overrides: `CLAUDE_ROUTER_RULES`, `CLAUDE_ROUTER_TOGGLE`,
`CLAUDE_ROUTER_LOG`, `CLAUDE_ROUTER_MANAGED_DIRS`, `CLAUDE_ROUTER_REAL_CLAUDE`, `CLAUDE_ROUTER_ORCA` (the Orca CLI),
`CLAUDE_ROUTER_VERBOSE=1` (print the decision to stderr), `CLAUDE_ROUTER_DISABLE=1`.

Each launch appends one line to `~/.local/state/claude-router/decisions.log`: time, account,
action, folder, Orca/herdr context and reason. Never the arguments, which can hold prompts.
`claude-route log` shows the tail. `claude-history-link` writes its changes and problems to
`history-links.log` in the same folder.

## Notes / known issues

- Only launches that resolve `claude` by name are routed. Scripts that run
  `~/.local/bin/claude` directly (the morning-briefing and EOD launchers) set
  `CLAUDE_CONFIG_DIR` themselves and are unaffected.
- A script that exports the default account's `CLAUDE_CONFIG_DIR` from inside an interactive
  shell still carries `CLAUDE_ROUTER_SHELL=1`, so rules can override it. Use
  `CLAUDE_ROUTE_ACCOUNT` there.
- Adds about 0.07 s to a launch that keeps its account and about 0.1 s to one that switches.
- Not covered by the e2e script: an Orca **desktop** cold restore. Headless `orca serve` does not
  restore panes; the restore path is the `claude --resume <id>` launch that is covered.
