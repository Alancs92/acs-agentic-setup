# Devin CLI

- **Vendor / project:** Cognition (Devin)
- **Interfaces:** CLI (`devin`); the same login also drives Devin's cloud sessions (`devin cloud`) and Devin Desktop
- **Status:** documented (installed and checked 2026-12-23/24: Devin CLI v3000.18.2, macOS arm64, Orca 1.4.317)

Cognition's coding agent for the terminal. Here it's signed in to a work **Devin Enterprise** org and launched
from Orca as a terminal agent, next to Claude Code.

## Install

The official one-liner is `curl -fsSL https://cli.devin.ai/install.sh | bash`. Download the script and read it
before running it:

```sh
mkdir -p /tmp/devin-install && cd /tmp/devin-install
curl -fsSL https://cli.devin.ai/install.sh -o install.sh
less install.sh
bash install.sh
devin --version
```

What the script does (read at v3000.18.2):

- **No sudo.** It writes only inside your home folder and respects `XDG_DATA_HOME`.
- **Checks what it downloads.** It reads a manifest from `static.devin.ai`, downloads the bundle for your platform,
  and refuses to unpack it if its SHA-256 doesn't match the manifest.
- **Installs each version in its own folder.** It unpacks to `~/.local/share/devin/cli/_versions/<version>/` and
  points `_versions/current` at that folder. `~/.local/bin/devin` links to `…/current/bin/devin`. An update moves
  `current`, so going back to an older version is just pointing `current` at it again.
- **Won't overwrite your files.** It stops if `~/.local/bin/devin` already exists and isn't its own link.
- **Adds man pages** as links in `~/.local/share/man/man1/devin-*.1`.
- **Signs you in last.** Its final line runs `devin setup`, which is interactive (see the gotchas below).

`~/.local/bin` must be on `PATH`. To remove Devin, run `devin uninstall` ("Uninstall and remove data"). What it leaves
behind hasn't been checked, so look at `~/.config/devin/` and the man-page links afterwards.

## Sign in (Devin Enterprise)

- **One installer for everyone.** Enterprise uses the same public installer as everyone else. Your org comes from the
  account you sign in with, not from the installer.
- **Sign in in a real terminal** with `devin setup` (a wizard) or `devin auth login`. The usual flow opens a browser.
  On SSH or a remote machine, `devin auth login --force-manual-token-flow` prints a link instead, and you paste the
  token from the browser back into the terminal.
- **Use your work account.** For an Enterprise org, the web app is `https://<org>.devinenterprise.com`. If your
  browser is signed in to a different Devin account, use a private window.
- **Check the login** with `devin auth status --process-model in-process`. It should show `Logged in`, the org's
  Devin webapp, and `Tier: Devin Enterprise`. `--process-model in-process` stops the check from starting the
  background daemon.
- **Signing out:** `devin auth logout`.

## Config surface

| Piece | Where | Purpose |
|---|---|---|
| Binary | `~/.local/bin/devin` → `~/.local/share/devin/cli/_versions/current/bin/devin` | One folder per version; the `current` link picks which one runs. |
| Update channel | `~/.local/share/devin/cli/_versions/<version>/distribution` | Tells `devin update` where to get updates from (`curl-bash` for this installer). |
| Login | `~/.local/share/devin/credentials.toml` | The account's credentials, written by `devin setup` and `devin auth login`. Lives outside any repo; never copy it into one. |
| Settings | `~/.config/devin/config.json` | Settings such as `theme_mode` and `shell`, plus `hooks`. Use `--config <path>` to point at a different file. |
| Hooks | `hooks` in `config.json` | Event hooks: `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PermissionRequest`, `PostCompaction`, `Stop`, `SessionEnd`. Orca adds its own on the first launch (see below). |
| Sessions | `~/.local/share/devin/cli/` (`sessions.db`, `transcripts/`, `logs/`) | Local session history. `devin ls` lists sessions; `-c` continues the last one and `-r <id>` resumes a specific one. |
| Permission mode | `--permission-mode` | `--help` lists `normal`, `accept-edits`, `smart`, `dangerous` and `autonomous`. Orca passes `bypass`, which Devin accepts; the status bar then shows `bypass`. |
| Workspace trust | `--respect-workspace-trust true\|false` | Whether Devin checks folder trust before working in a folder. |
| Process model | `--process-model daemon\|in-process` | Where local agents run: in the shared background daemon (the default) or inside the command itself. |
| Extensions | `devin mcp`, `devin rules`, `devin skills`, `devin plugins` | MCP servers, agent rules, skills and plugins. `devin migrate` copies config over from other tools. |

## Where it runs

- **Locally:** on macOS and Linux (arm64 and x86_64). On Windows, the bash installer hands over to a PowerShell
  installer.
- **In the cloud:** `devin cloud`, `devin ssh` and `devin forward`, or `--cloud` for one run. These are Devin's
  hosted sessions, on the same login. This page covers only the local CLI.
- **From Orca:** see the next section.

## Running it from Orca

Checked with Orca 1.4.317.

- **Orca finds it automatically.** Once `devin` is on `PATH`, `orca agent installed --json` lists `devin`; nothing
  needs registering.
- **Launching:**

  ```sh
  orca agent launch --agent devin --prompt "<task>" --json                      # in the current workspace
  orca worktree create --name <task> --agent devin --prompt "<task>" --json     # in a new checkout
  ```

  Orca's Chat | CLI setting decides whether Devin opens as a chat or a terminal; with CLI it opens a terminal tab.
  To read the reply:

  ```sh
  orca terminal wait --terminal <handle> --for tui-idle --timeout-ms 120000 --json
  orca terminal read --terminal <handle> --screen --json
  ```

- **Accounts: leave Orca on the system default.** This is the same rule as for Claude in
  [`onboard-a-claude-account.md`](../../docs/handbook/onboard-a-claude-account.md). With no Devin account added in
  Orca, Orca starts `devin` on its own login, so `orca account list` showing no Devin accounts is expected. Add a
  Devin account in Orca only to keep a second login:
  - `orca account add --agent devin --label <name>` runs `devin auth login --force-manual-token-flow`. You have to
    paste the token, so run it in a real terminal.
  - Switch with `orca account select --agent devin --account <label|system>`.
- **Permissions:** Orca turns its agent-permission default into Devin's own flags. With Orca on **full access**,
  every launch runs `devin --permission-mode bypass --respect-workspace-trust false`, so Devin skips approval
  prompts and the folder-trust check. To make Devin ask first, give it a per-agent permission setting in Orca. The
  command line at the top of the tab shows the flags actually used.
- **Hooks:** on the first launch, Orca backs up `~/.config/devin/config.json` to `config.json.bak` and adds hooks for
  all eight events. They all run `~/.orca/agent-hooks/devin-hook.sh`, which is how Orca tracks whether the agent is
  working, waiting or done. They're in Devin's global config, so leave them there while you use Devin through Orca.

## Notes / gotchas

- **The installer reports a failed sign-in when it can't prompt.** If an agent or script runs it without a TTY, its
  last step (`devin setup`) stops with `Error: Login canceled`. The install has already succeeded by then. Check with
  `devin --version`, then run `devin setup` yourself in a terminal.
- **An empty Devin list in `orca account list` doesn't mean you're signed out.** Check
  `devin auth status --process-model in-process` before signing in again.
- **Treat the first Orca launch as full access.** With Orca's default set to full access, start with a read-only
  prompt, in a repo you'd let Devin change.
- **Older installs get moved.** If `~/.local/share/cognition` or `~/.local/share/chisel` exists, the installer moves
  it to `~/.local/share/devin` and leaves a link at the old path, so credentials and sessions carry over.
- **The version number really is that large** (v3000.18.2).
