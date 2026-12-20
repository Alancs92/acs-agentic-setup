# Every run starts under a per-run sandbox-exec profile

A run executes whatever the model decides, with `--dangerously-skip-permissions`, on tasks drawn from work repositories. The guards (a PreToolUse hook that matches text and paths) stop the usual ways out. A review found that a determined run could still get past them:

- write the harness's own inputs (`claude_bin`, the login's settings, the config);
- read credential stores;
- leave a `nohup` process that outlives the run;
- plant links the finish step would follow.

So every run now starts as `/usr/bin/sandbox-exec -f <data_dir>/sandbox/<run-id>.sb claude ...`. The harness writes that profile for the run, outside every path the run may write. The kernel applies it to `claude` and to every process `claude` forks or execs. It does **not** apply to a process that some other part of the system starts on the run's behalf:
- an app opened through LaunchServices (launchd starts it, not the run);
- a Shortcuts workflow;
- a launchd job;
- any Mach or XPC service the run asks to do something.

A second review proved the first of these: a run built a `.app` in its own temp folder, opened it with `LSOpenCFURLRef` through Python's `ctypes`, and the app forged a judgement and wrote into the home, unseen by the reaper. The profile now denies `lsopen` and the programs that start the others (`open`, `osascript`, `shortcuts`, `launchctl`) and sends no Apple events. Mach services in general are still allowed (see "Not covered"), so this class of route is narrowed, not closed. The profile is the boundary. The guards stay on top of it and are still not a sandbox.

## What the profile says

It starts `(version 1)` `(allow default)`, then narrows. Paths are made real before they are written in, because the kernel matches real paths.

- **Writes.** It denies every write, then allows:
  - the run dir (with the run's `$TMPDIR`, `<run dir>/tmp`);
  - the checkout;
  - the run's config copy (below), including its project folder;
  - the run's quota-snapshot file;
  - `/dev/null`, `/dev/tty`, `/dev/fd` and `/dev/dtracehelper`. Never the rest of `/dev`: the owner's other terminals are writable by the owner.

  Then it denies again: the copy's `settings.json` and `settings.local.json`, the config file, `claude_bin`, the tmux socket folders, and the data dir outside this run's own places. Neither `/private/tmp` nor the harness's `$TMPDIR` is writable. Claude Code writes `/private/tmp/claude-<uid>/...` whatever `$TMPDIR` says. It moves those writes into the run when `CLAUDE_CODE_TMPDIR` is set. That variable is undocumented; it was found in, and verified on, Claude Code 2.1.353. If an update drops it, those writes are denied and the run fails. It fails closed, not open.
- **Reads.** It denies the whole home, then allows back only what a run needs:
  - the run's own paths and its config copy;
  - an allowlist of the login's setup (`SETUP_ENTRIES`: `CLAUDE.md`, `skills`, `commands`, `agents`, `hooks`), in the login's config dir and in `~/.claude`. Not the settings files: owners often keep tokens in their `env`. The run reads its copy's settings, which drop `env` and the credential helpers (below);
  - the real target of an entry that is itself a link (`skills` linked to a dotfiles folder), since SBPL matches real paths. If that target is the home, a folder above it, or inside a guarded root, the profile is refused with the reason, rather than the owner's setup silently failing to load;
  - the real target of each link directly inside those entries (a skill linked from a shared folder), skipped if it is the home, a folder above it, or inside a guarded root;
  - `claude` and its install folder;
  - the hooks and the Python that runs them;
  - `~/.CFUserTextEncoding`;
  - `~/Library/Keychains`, only for a Keychain login.

  The folders on the way to each allowed path allow their metadata only (names, never files), which `getcwd()` and path lookups need. Inside the allowlist it denies again:
  - the credential stores;
  - every login's token file;
  - the SSH agent socket;
  - the profile;
  - each login's state (`.claude.json`, `.credentials.json`, `projects/`, history, sessions and the rest).

  The guarded roots (other runs, repos, known answers, past sessions) deny their contents.

  Outside the home, reads of the shared and harness temp folders are denied too, before the allowlist, so the run's own places inside them stay readable:
  - all of `/private/tmp`. The owner's interactive Claude Code sessions keep their tool output under `/private/tmp/claude-<uid>/` (command output, diffs and file contents of the owner's repositories); a review read 38,789 such files from inside the earlier profile;
  - the harness's `$TMPDIR` and macOS's per-user `DARWIN_USER_TEMP_DIR` and `DARWIN_USER_CACHE_DIR` (under `/private/var/folders`).

  Claude and Python stat `/private/tmp` itself (seen in the kernel log), so its metadata alone is allowed: never its list or its files. The run has its own `$TMPDIR` in the run dir. Against the fake API, claude, its hooks and git ran with these denies and needed nothing from those folders.
- **Signals.** `(deny signal)`, then `(allow signal (target same-sandbox))`. A run can signal its own processes and nothing else of the user's, the harness included.
- **Unix sockets.** All connects are denied, then three are allowed back: sockets under the run dir or the checkout, and `/private/var/run/mDNSResponder` (DNS; claude cannot reach its API without it). So the Docker daemon, the SSH agent, tmux servers, launchd's listeners and every other local service of the user are unreachable.
- **Programs and apps.** It denies `lsopen` (an app opened through LaunchServices runs outside the sandbox; with the rule, `LSOpenCFURLRef` fails and the app never runs, and a real-sandbox test with a control proves it). It denies starting `git-credential-osxkeychain`, `osascript`, `open`, `shortcuts` and `launchctl`, and sending Apple events. A fake-API run of claude tried none of these programs. Unless the login opts into the Keychain, it also denies `/usr/bin/security` and the Keychain daemon.
- **Loopback TCP is denied** (`(remote ip "localhost:*")`). The user's local services run outside the sandbox: other Claude Code sessions, GUI automation apps, model servers. A review reached 31 of 34 local listeners from inside the earlier profile. On macOS the rule also stops connects to the machine's own LAN address (probed, and covered by a real-sandbox test with a control), so there is no way round it through the LAN address. The login needs no local proxy: the harness's default `claude_bin` is the real binary, and claude reached a fake API only through a hole the probe opened for that one port.
- **Remote TCP stays open.** Claude needs its API. SBPL cannot filter outbound connections by hostname, only by address and port, so a hostname allowlist is not possible. Limiting outbound TCP to `*:443` was considered: with the localhost rule covering the LAN address, it would only narrow which remote ports a run may use, not what it can send out. So it was not added. The defence is that nothing secret is readable: what a run can read (the task's code, its own run) it can send out.

## The login

- **Each run gets a throwaway copy of the login's config dir**, `<data_dir>/run-config/<run-id>/`, made by the harness before the launch and removed at the finish. The copy holds:
  - the settings files, copied without `env`, `apiKeyHelper`, `awsAuthRefresh`, `awsCredentialExport` and `otelHeadersHelper`. Owners keep tokens there, and the copy is readable by the run. Hooks and everything else stay. So **runs do not get the login's settings `env`**. The run cannot read the original settings files, of the login or of `~/.claude`. On the real login the copy kept the same six hook events;
  - a fresh `.claude.json` with a few onboarding keys;
  - an empty `projects/`;
  - links to the setup entries.

  The run writes only the copy, so it cannot plant anything in the real dir (no MCP servers in `.claude.json`, no `projects/` entries a later session would load). It cannot read past transcripts or history either.
- **token_file (the default).** The token from `claude setup-token` sits in a file. A small `sh` step outside the sandbox reads it by path and starts `sandbox-exec` with `CLAUDE_CODE_OAUTH_TOKEN` set. The profile denies every login's token file. This mode does not depend on any undocumented variable.
- **The token is in claude's environment (residual risk).** `claude --help` and the installed docs show no supported way to hand Claude Code the token other than the environment. A file-descriptor variable exists in the binary, but it is undocumented, so it is not used. Against a local fake Messages API (no model call), Claude Code stripped `CLAUDE_CODE_OAUTH_TOKEN` from the Bash tool's and the hooks' environment. A run's tools still share claude's user and sandbox:
  - `/bin/ps` cannot start inside the profile;
  - a direct `sysctl(KERN_PROCARGS2)` read showed no environment, but it showed none outside the sandbox either, so that test settles nothing.

  So a run reading claude's own environment is not ruled out. A setup token is long-lived. Treat it as exposed to the runs of that login, and revoke it if a run is suspected.
- **Keychain (opt-in, unsafe).** Claude Code keeps an interactive login in the Keychain, and a run that can read the Keychain can read other tools' logins too. In an earlier test, gh's token item was readable (exit codes only, no value printed). So `keychain = true` is an explicit opt-in, refused for the work classes. A copied config dir is not logged in by itself. With `CLAUDE_SECURESTORAGE_CONFIG_DIR` set to the real dir, it is. That variable is also undocumented, found in and verified on 2.1.353. Before every Keychain launch, the harness runs `claude auth status` under the run's profile. If it is not logged in, the launch fails with a message naming the variable. It never falls back to the real config dir. That check gets the run's environment through `env=`, never in its argv, and its leftover processes are reaped. The real login check (Keychain mode, `claude -p ok --model haiku` under this profile) passed, and passed again after the second review's profile changes. Both times the transcript landed in the copy, and the real config dir got nothing.
- **claude_bin must be the real binary.** Each loop start runs `claude --version` (no model call) under a throwaway profile built like a run's. Links are resolved, so the real install folder is allowed. A wrapper script whose real binary lies outside what a run may read fails this check, and the loop refuses to start with a message to point `claude_bin` at the real binary (the file `~/.local/bin/claude` links to).
- **Owner step before round 1:** run `claude setup-token` for each login, set its `token_file`, then do the login check (one `run-one` smoke test). The `token_file` login check has not been run here.
- **The harness's own headless calls** (the judge, the quota probe, the planter) are not sandboxed. Claude Code reads `CLAUDE.md` and settings from its working dir and the folders above it. So each call works in a fresh folder under `<data_dir>/harness-cwd/`, which no run can write. A `token_file` login's calls get its token, since a setup-token login has no Keychain item to fall back on.

## No process outlives its run

Each run gets its own tmux server, which the finish kills. A process can leave the pane's tree and process group (`nohup`, `setsid`). So the profile marks the run's processes: it denies reading `<run-id>.sb` and allows reading `<run-id>.id`, and `sandbox_check` asks the kernel about both for each process. The reaper works in two steps:

1. List candidates without signalling.
2. Check each candidate again before `SIGKILL`: same user, never PID 1, never the harness or its parents, and either under the tmux pane or matching both markers.

The finish tries this up to three times. If anything survives, the run is **held**:

- Its final status (`failed`) goes to `<data_dir>/survivors/<run-id>.json`, which no run can write.
- Nothing in the run dir is written or deleted, since a survivor could still swap it for a link.
- The checkout, config copy and profile stay.
- Every reader of a run's status (judge, report, round, loop) takes that record over the run dir's `status.json`.
- The loop tries the kill again at its start, after every run and at its end (also when the night stops early). Each try that still finds survivors alerts the owner (one notification per run). Once none is left, it writes the final status into the run dir, deletes the harness's files a survivor may have planted, and removes the record.

Without survivors, the finish opens the run dir once with `O_DIRECTORY|O_NOFOLLOW` and does every write and delete relative to that fd.

## Considered options

- A separate macOS user per run (or one user for all runs): rejected. It is the stronger wall, but it needs an admin to create the user, a login copied to it, file permissions kept right on every checkout and run dir, and the tmux and Keychain plumbing for a second user. The owner chose the lighter boundary.
- More guard patterns: rejected. The guards match the text of a tool call. Any interpreter, alias or encoding gets past a text match, and each new pattern closes only one route.
- A denylist of known credential stores: rejected after review. It missed cloud, npm, kube and op stores and the shell histories. Reads are now deny-by-default in the home.
- Accept the risk: rejected. The tasks hold work code, and the run holds a login. A leak or a forged score would undo the reason for the harness.

## Consequences

- `sandbox-exec` is deprecated by Apple, and its profile language (SBPL) is undocumented. It still works on current macOS, and Apple's own services use the same language. If it disappears, runs refuse to start rather than run without it. The harness is macOS-only.
- SBPL has a trap: a rule naming one operation (`file-read-data`) beats a wildcard (`file-read*`) whatever the order. So every allow and deny pair names the same operations.
- Two undocumented Claude Code variables are relied on: `CLAUDE_CODE_TMPDIR` (all modes) and `CLAUDE_SECURESTORAGE_CONFIG_DIR` (Keychain mode only). Both fail closed: a denied write, or a refused launch.
- **Runs are not hermetic.** The owner's setup entries load in every run: settings (without `env` and the credential helpers), `CLAUDE.md`, skills, commands, agents, hooks. So the owner's hooks run inside the sandbox. In the fake-API probe, no owner hook blocked a tool call. Earlier, when `~/.claude` was wholly unreadable, the owner's PreToolUse guard hook (a script under `~/.claude/skills/`) failed and blocked Bash. These reads are denied and not followed:
  - a plugin marketplace file under `~/.claude` (plugins are not on the allowlist);
  - an extra directory the owner's settings name inside the guarded repos root;
  - `~/.local/state/claude/locks`;
  - `~/.gitconfig` and `~/.config/git/ignore` (git warns once; the run's git config is `/dev/null` anyway).

  A hook that reads private notes outside these entries fails. Reads are not widened for it.
- Not covered:
  - Remote TCP is open, so what a run can read (the task's code, its own run) can be sent out.
  - Mach and XPC services are not filtered beyond the ones named above. A service that acts on the run's behalf does so outside the profile, so another such route may exist.
  - Reads outside the home, the guarded roots and the temp folders above are allowed, so system files and other users' world-readable files are readable.
  - The run can write its own `events.jsonl` and transcripts, so it can forge its own record (never another run's, the round dir or the harness's files).
  - Folder names on the way to allowed paths can be listed.
