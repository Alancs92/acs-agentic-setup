# Every run starts under a per-run sandbox-exec profile

A run executed whatever the model decided, with `--dangerously-skip-permissions`, on tasks drawn from work repositories. (Since [ADR 0004](0004-attended-read-only-runs.md), runs have no shell: read-only tools, `dontAsk`, attended rounds. This profile stays as the second layer.) The guards (a PreToolUse hook that matches text and paths) stop the usual ways out. A review found that a determined run could still get past them:

- write the harness's own inputs (`claude_bin`, the login's settings, the config);
- read credential stores;
- leave a `nohup` process that outlives the run;
- plant links the finish step would follow.

So every run now starts as `/usr/bin/sandbox-exec -f <data_dir>/sandbox/<run-id>.sb claude ...`. The harness writes that profile for the run, outside every path the run may write. The kernel applies it to `claude` and to every process `claude` forks or execs. It does **not** apply to a process that some other part of the system starts on the run's behalf:
- an app opened through LaunchServices (launchd starts it, not the run);
- a Shortcuts workflow;
- a launchd job;
- any Mach or XPC service the run asks to do something.

This is the **Mach/XPC class**: a system service runs outside the sandbox and does what the run asks. Each review found one more member:
- the second review: LaunchServices. A run built a `.app` in its own temp folder, opened it with `LSOpenCFURLRef` through Python's `ctypes`, and the app forged a judgement and wrote into the home, unseen by the reaper;
- the third review: WindowServer and cfprefsd. macOS grants TCC rights (Accessibility, Input Monitoring, Screen Recording) to the *responsible* app, the app at the top of the process chain, here whatever started the loop. A sandbox profile does not take them away. From inside the profile, a run made a listen-only keyboard event tap (a keylogger) and read the titles of all on-screen windows. Through cfprefsd it read and wrote any preferences domain of the owner, past the home deny (a Terminal profile's start-up command runs outside the sandbox).

So `mach-lookup` is now **deny-by-default with an allowlist**, the way reads in the home are: `(deny mach-lookup)`, then only the services a run was seen to need (below). Preferences are denied too. The point rules stay on top: `lsopen`, Apple events and the programs that start the other routes (`open`, `osascript`, `shortcuts`, `launchctl`) are denied. The profile is the boundary. The guards stay on top of it and are still not a sandbox.

## What the profile says

It starts `(version 1)` `(allow default)`, then narrows. Paths are made real before they are written in, because the kernel matches real paths.

- **Writes.** It denies every write, then allows:
  - the run dir (with the run's `$TMPDIR`, `<run dir>/tmp`);
  - the checkout;
  - the run's config copy (below), including its project folder;
  - the run's quota-snapshot file;
  - `/dev/null`, `/dev/tty`, `/dev/fd` and `/dev/dtracehelper`. Never the rest of `/dev`: the owner's other terminals are writable by the owner.

  Then it denies again: the copy's `settings.json` and `settings.local.json`, the config file, `claude_bin`, the tmux socket folders, the data dir outside this run's own places, and the checkout's `.git` and `.claude` folders (review 6, S4 and R-D). A run that could write `.git/config` or `.git/hooks` would have Claude Code's own git calls in the checkout run its code (an fsmonitor, a hook); `.claude/agent-memory/` was auto-allowed under `dontAsk`. Interactive claude still starts with `.git` read-only and reads the git context (a tmux test). The run's env also sets `core.fsmonitor=false` and `core.hooksPath=/dev/null` as command-line config (`GIT_CONFIG_COUNT`), which a repo's `.git/config` cannot override, and `GIT_LFS_SKIP_SMUDGE=1`. Neither `/private/tmp` nor the harness's `$TMPDIR` is writable. Claude Code writes `/private/tmp/claude-<uid>/...` whatever `$TMPDIR` says. It moves those writes into the run when `CLAUDE_CODE_TMPDIR` is set. That variable is undocumented; it was found in, and verified on, Claude Code 2.1.353. If an update drops it, those writes are denied and the run fails. It fails closed, not open.
- **Reads.** It denies the whole home, then allows back only what a run needs:
  - the run's own paths and its config copy;
  - the login's `CLAUDE.md` (`SETUP_ENTRIES`), in the login's config dir and in `~/.claude`. Since review 5 (B1), the owner's skills, commands, agents and hooks are not linked into the copy and not readable; only `skills/pr-code-review/` is copied into the copy, as files. Not the settings files: owners often keep tokens in their `env`. The run reads its copy's settings, which drop `env`, the credential helpers and `hooks` (below);
  - the real target of an entry that is itself a link (`CLAUDE.md` linked to a dotfiles folder), since SBPL matches real paths. The profile is refused with the reason, rather than the owner's setup silently failing to load, if that target is the home or a folder above it, lies inside a guarded root, or is (or holds) a configured login's config dir, `~/.claude`, a temp folder or a credential store;
  - `claude` and its install folder;
  - the hooks and the Python that runs them;
  - `~/.CFUserTextEncoding`;
  - `~/Library/Keychains`, only for a Keychain login.

  The folders on the way to each allowed path may be stat'ed (`file-read-metadata`), never listed or read. Path lookups need that; `getcwd()`, `pwd -P`, git and the hooks ran with it in an interactive run. So `ls ~/repos` fails, and the owner's project names are not listable. Claude lists the folder `claude_bin` sits in once, and that is denied without effect. Inside the allowlist it denies again:
  - the credential stores;
  - every login's token file;
  - the SSH agent socket;
  - the profile;
  - each login's state (`.claude.json`, `.credentials.json`, `projects/`, history, sessions and the rest) and its settings files, in the login's dir, in `~/.claude` and under every linked setup target (a linked folder may hold a login's state of its own).

  The guarded roots (other runs, repos, known answers, past sessions) deny their contents.

  Outside the home, these are denied too, before the allowlist, so the run's own places inside them stay readable:
  - all of `/private/tmp`. The owner's interactive Claude Code sessions keep their tool output under `/private/tmp/claude-<uid>/` (command output, diffs and file contents of the owner's repositories); a review read 38,789 such files from inside the earlier profile;
  - `/private/var/tmp`, `/Users/Shared` (a review found 41,955 readable files there) and `/Volumes` (external drives and network shares);
  - the harness's `$TMPDIR` and the whole per-user folder under `/private/var/folders` (`<x>/<y>`: the temp, cache and `DARWIN_USER_DIR` folders).

  Claude and Python stat `/private/tmp` itself (seen in the kernel log), so its metadata alone is allowed. The run has its own `$TMPDIR` in the run dir. In an interactive run against the fake API, claude, its hooks and git needed nothing from those places: the kernel log showed no denial there.
- **The user's terminals.** `/dev/ttys*` cannot be opened for reading (`file-read-data`), as they already cannot be for writing. Otherwise a run could read in a loop from the owner's idle terminal and race the shell for what the owner types, such as a password at a `sudo` prompt. The pane's own terminal is an inherited fd, and `/dev/tty` is separate. In the interactive run, claude once opened its own pane's tty by path. The open was denied, and nothing changed: the dialogs and keys still reached it.
- **Signals.** `(deny signal)`, then `(allow signal (target same-sandbox))`. A run can signal its own processes and nothing else of the user's, the harness included.
- **Unix sockets.** All connects are denied, then three are allowed back: sockets under the run dir or the checkout, and `/private/var/run/mDNSResponder` (DNS; claude cannot reach its API without it). So the Docker daemon, the SSH agent, tmux servers, launchd's listeners and every other local service of the user are unreachable.
- **Mach services: none, then an allowlist** (`MACH_SERVICES` in `harness/sandbox.py`). It is the lasting fix for the Mach/XPC class. The list came from the kernel's denials while everything a run starts ran under `(deny mach-lookup)`: real claude against a local fake API, in `-p` mode and interactively in a tmux pane like a real run, with the owner's hooks, the Bash tool, git and Python; real claude against the real API host with a fake token (DNS, TLS, then a 401, no model call); curl and Python TLS; and the darwin tests. Each entry, and the denial that justified it:

  | Service | Denial seen | What it does |
  |---|---|---|
  | `com.apple.system.opendirectoryd.libinfo` | git, python3, zsh, plutil, claude | user and group lookups (`getpwuid`) |
  | `com.apple.system.notification_center` | git, python3, zsh, plutil, claude | libnotify (time zone and other change notices) |
  | `com.apple.logd` | claude | `os_log` |

  None of the three acts for the caller. Everything else is denied. Seen in the log, denied, and not needed:
  - `com.apple.FSEvents` (claude's file watcher; claude ran as before);
  - `com.apple.SystemConfiguration.configd` (curl's proxy lookup; curl still connected);
  - the Keychain daemons.

  DNS goes through the mDNSResponder socket, and TLS needed no service. These are never allowed, whatever a denial names (`MACH_NEVER`, checked by a test): WindowServer, `com.apple.CARenderServer`, `tccd`, the accessibility server, the LaunchServices daemons, the Keychain daemons and cfprefsd. The one exception: a login that opts into the Keychain gets the Keychain daemons (`KEYCHAIN_SERVICES`), since its login lives there. Real-sandbox tests with controls show:
  - a listen-only key tap is NULL and the on-screen window-title count is 0 (outside: a tap, and 45 titled windows);
  - WindowServer, tccd, cfprefsd, LaunchServices, the pasteboard and FSEvents cannot be looked up;
  - user lookups still work.

  Distributed notifications, Quick Look, Spotlight importers, `pluginkit` and `sharingd` are all reached through Mach services, so the deny covers them. One route stays open by design: `notify_post` of any name goes through the allowed `com.apple.system.notification_center`, so a run can post a notification other processes of the user listen for. That is a nuisance, not an escape: libnotify carries a name, no data, and acts for no one.

  The tmux server is not started with its responsibility disclaimed or from a LaunchAgent. The disclaim is a private macOS call with no stable, supported interface. Moving the loop to a LaunchAgent changes how the owner starts it. With WindowServer and tccd unreachable, the TCC rights a run inherits have nothing to act through.
- **Registering services, IOKit and POSIX IPC (review 4).** `(deny mach-register)`: a run cannot register a Mach name of its own for another process of the user to look up and trust (R4-S1). `(deny iokit-open)`: no IOKit user client, which talks to a driver outside the sandbox (R4-S2). `(deny ipc-posix*)`: no POSIX shared memory or named semaphores, which any process of the user can open by name (N4-shm). Real claude, interactive in a tmux pane like a run and in `-p` mode, against the fake API (no model call), started and worked under all three: it read files, wrote its result, and showed no new failure.
- **Preferences.** `(deny user-preference-read user-preference-write)`, with no exception. (An allow for reading `kCFPreferencesAnyApplication` was dropped after review 4: it was inert, since cfprefsd is not on the Mach allowlist.) cfprefsd runs outside the sandbox and reads and writes `~/Library/Preferences` for its caller, past the home deny. A real-sandbox test with a probe domain this test makes and deletes (never a real app's) shows that a run cannot read it or write to it. The control without the rules can do both. Claude, the hooks and git asked for no other domain.
- **Programs and apps.** It denies `lsopen` (an app opened through LaunchServices runs outside the sandbox; with the rule, `LSOpenCFURLRef` fails and the app never runs, and a real-sandbox test with a control proves it). It denies starting `git-credential-osxkeychain`, `osascript`, `open`, `shortcuts` and `launchctl`, and sending Apple events. A fake-API run of claude tried none of these programs. A copy of a platform binary made by the run (a copied `launchctl`) is killed on start by macOS's launch constraints, not by this profile. Unless the login opts into the Keychain, it also denies `/usr/bin/security`.
- **Loopback is denied** (`(remote ip "localhost:*")`), and so is outbound IPv6 TCP and UDP (`(remote tcp6 "*:*") (remote udp6 "*:*")`). The user's local services run outside the sandbox: other Claude Code sessions, GUI automation apps, model servers. A review reached 31 of 34 local listeners from inside the earlier profile. On macOS the localhost rule also stops connects to the machine's own LAN address. But the third review got past it with an IPv4-mapped IPv6 address (`::ffff:127.0.0.1`, `::ffff:<LAN>`), hence the IPv6 deny; the API is reached over IPv4.

  The reviewer's suggested `(remote ip6 "*:*")` was not used. Probed on macOS 26, it silently switches the IPv4 localhost rule off: 127.0.0.1 became reachable again. Real-sandbox tests with controls cover 127.0.0.1, the LAN address, both mapped forms and `::1` over TCP, and 127.0.0.1 and its mapped form over UDP. The login needs no local proxy: the harness's default `claude_bin` is the real binary, and claude reached a fake API only through a hole the probe opened for that one port.
- **Remote IPv4 stays open.** Claude needs its API. SBPL cannot filter outbound connections by hostname, only by address and port, so a hostname allowlist is not possible. Limiting outbound TCP to `*:443` was considered. It would only narrow which remote ports a run may use, not what it can send out (and mapped loopback on 443 would have stayed open without the IPv6 deny). So it was not added. What a run can read (the task's code, its own run) it can send out.

## The login

- **Each run gets a throwaway copy of the login's config dir**, `<data_dir>/run-config/<run-id>/`, made by the harness before the launch and removed at the finish. The copy holds:
  - the settings files, cut down to an allowlist of keys (`SETTINGS_KEPT`: `model`, `skillOverrides`, `theme`; no `hooks` since review 5, B1), with the harness's own `permissions` in `settings.json` (ADR 0004; the owner's `allow: ["Write"]` and `defaultMode` would pre-approve writes, so they are dropped). Owners keep tokens in `env`, the credential helpers (`apiKeyHelper` and the rest) hand them out, and a `statusLine` command line may hold one; the copy is readable by the run. An allowlist also keeps out any credential setting Claude Code adds later. So **runs do not get the login's settings `env`**, its credential helpers, its status line, its plugins or its hooks. The run cannot read the original settings files, of the login or of `~/.claude`;
  - a fresh `.claude.json` with a few onboarding keys;
  - an empty `projects/`;
  - a link to the login's `CLAUDE.md` (the only `SETUP_ENTRIES` entry since review 5) and a copy of `skills/pr-code-review/`;
  - `autoMemoryEnabled: false` in `settings.json`, as in the run's `--settings` file, with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` in the env (review 6, N6).

  The run writes only the copy, so it cannot plant anything in the real dir (no MCP servers in `.claude.json`, no `projects/` entries a later session would load). It cannot read past transcripts or history either.
- **token_file (the default).** The token from `claude setup-token` sits in a file. A small `sh` step outside the sandbox reads it by path and starts `sandbox-exec` with `CLAUDE_CODE_OAUTH_TOKEN` set. The profile denies every login's token file. This mode does not depend on any undocumented variable.
- **The token is in claude's environment (residual risk).** `claude --help` and the installed docs show no supported way to hand Claude Code the token other than the environment. A file-descriptor variable exists in the binary, but it is undocumented, so it is not used. Against a local fake Messages API (no model call), Claude Code stripped `CLAUDE_CODE_OAUTH_TOKEN` from the Bash tool's and the hooks' environment. But that does not keep it from code a run runs: the fourth review showed (R4-B1) that any process can read the environment of any other process of the same user through `sysctl(KERN_PROCARGS2)`, and no SBPL rule stops it. (An earlier version of this ADR said a direct read "showed no environment"; that test was wrong.) So code a run could run would read claude's token, and the environment of every other process of the owner: other Claude Code sessions, shells, tools holding API keys. That is why runs get no shell or code execution at all ([ADR 0004](0004-attended-read-only-runs.md)): with Read, Grep, Glob and the agent tools only, no code of the run's choosing runs, and no owner hook runs either (ADR 0004). A setup token is long-lived. Treat it as exposed to the runs of that login, and revoke it if a run is suspected.
- **Keychain (opt-in, unsafe).** Claude Code keeps an interactive login in the Keychain, and a run that can read the Keychain can read other tools' logins too. In an earlier test, gh's token item was readable (exit codes only, no value printed). So `keychain = true` is an explicit opt-in, refused for the work classes. A copied config dir is not logged in by itself. With `CLAUDE_SECURESTORAGE_CONFIG_DIR` set to the real dir, it is. That variable is also undocumented, found in and verified on 2.1.353. Before every Keychain launch, the harness runs `claude auth status` under the run's profile. If it is not logged in, the launch fails with a message naming the variable. It never falls back to the real config dir. That check gets the run's environment through `env=`, never in its argv, and its leftover processes are reaped. The real login check (Keychain mode, `claude -p ok --model haiku` under this profile) passed three times: first, after the second review's changes, and after the third's (the mach allowlist with the Keychain daemons added for the opt-in). Each time the transcript landed in the copy, and the real config dir got nothing. In Keychain mode claude and `security` also asked for `com.apple.trustd.agent` and `com.apple.analyticsd`; both were denied, and the login still worked.
- **claude_bin must be the real binary.** The loop runs `claude --version` (no model call) under a throwaway profile built like a run's, at its start and again before every launch, together with the input check (owner, mode, links). A process that got outside the sandbox could otherwise swap `claude_bin` partway through the night. Links are resolved, so the real install folder is allowed. A wrapper script whose real binary lies outside what a run may read fails this check. At the start the loop then refuses to run; before a launch, the night stops there and the owner is alerted. The message says to point `claude_bin` at the real binary (the file `~/.local/bin/claude` links to).
- **Owner step before round 1:** run `claude setup-token` for each login, set its `token_file`, then do the login check (one `run-one` smoke test), and on that login one judge call and one quota probe (README, Before round 1), which run with `--setting-sources ""`. The `token_file` login check has not been run here.
- **The harness's own headless calls** (the judge, the quota probe, the planter) are not sandboxed. Claude Code reads `CLAUDE.md` and settings from its working dir and the folders above it. So each call works in a fresh folder under `<data_dir>/harness-cwd/`, which no run can write. A `token_file` login's calls get its token, since a setup-token login has no Keychain item to fall back on. Since review 6 (S5) each runs with `--setting-sources ""`, so the owner's settings, hooks and plugins never load or see the text it is fed (the judge's input holds run-written findings), and each checks `claude --version` against the pin before its first call. A Keychain login still works: its item is found by `CLAUDE_CONFIG_DIR`, not a setting.

## No process outlives its run

Each run gets its own tmux server, which the finish kills. A process can leave the pane's tree and process group (`nohup`, `setsid`). So the profile marks the run's processes: it denies reading `<run-id>.sb` and allows reading `<run-id>.id`, and `sandbox_check` asks the kernel about both for each process. The reaper works in two steps:

1. List candidates without signalling.
2. Check each candidate again before `SIGKILL`: same user, never PID 1, never the harness or its parents, and either under the tmux pane or matching both markers.

The finish tries this up to three times. If anything survives, the run is **held**:

- Its final status (`failed`) goes to `<data_dir>/survivors/<run-id>.json`, which no run can write.
- Nothing in the run dir is written or deleted, since a survivor could still swap it for a link.
- The checkout, config copy and profile stay.
- Every reader of a run's status (judge, report, round, loop) takes that record over the run dir's `status.json`.
- The loop tries the kill again at its start, after every run and at its end (also when the night stops early). Each try that still finds survivors alerts the owner (one notification per run). A held run that no round plans has nowhere to record the alert, so the loop logs that the alert was not sent instead. Once none is left, it writes the final status into the run dir, deletes the harness's files a survivor may have planted, and removes the record.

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
- **Runs are not hermetic.** A little of the owner's setup loads in every run: the `SETTINGS_KEPT` keys (model, skillOverrides, theme) and `CLAUDE.md`. Since review 5 (B1), no owner hook, agent, command or other skill loads: an owner hook ran with the reviewed checkout as its cwd, so a `python -m`, `npx` or `uv run` in it ran the repo's code (ADR 0004, R2). These reads are denied and not followed:
  - a plugin marketplace file under `~/.claude` (plugins are not on the allowlist);
  - an extra directory the owner's settings name inside the guarded repos root;
  - `~/.local/state/claude/locks`;
  - `~/.gitconfig` and `~/.config/git/ignore` (git warns once; the run's git config is `/dev/null` anyway).

- Not covered by the profile (the remaining risks). Since ADR 0004, a run runs no code of its own, which makes most of these moot; they are listed for the day code execution comes back:
  - **Other processes' environments** (R4-B1): any process of the user can read them through `KERN_PROCARGS2`. Closed by having no code execution (ADR 0004), not by the profile.
  - **Remote IPv4 is open**, including hosts on the LAN and behind a VPN (R4-S3): internal services the machine can reach, the run's code could reach. Moot under ADR 0004: with no shell and WebFetch and WebSearch denied, a run reaches the network only through claude's own API calls. What a run can read it could still put in its own messages to the API.
  - **The Mach/XPC class is closed by allowlist, not by proof.** The three allowed services act for no one, but the allowlist was taken from the runs tried here. A Claude Code update that needs another service fails closed, with a denial in the kernel log. Distributed notifications, Quick Look, Spotlight importers, `pluginkit` and `sharingd` are Mach services, so the deny covers them; `notify_post` of any name still works (a nuisance, not an escape).
  - **`mach-register` and `iokit-open`** were open until review 4; both are denied now, with `ipc-posix*`. Other kernel routes the profile does not name stay open under `(allow default)`.
  - **`/Library/Logs/DiagnosticReports`** and the rest of `/Library/Logs` are readable: crash reports of the owner's apps can name paths and hold memory excerpts.
  - **TCC rights still reach the run's processes**, since the responsible app is not changed. With WindowServer and tccd unreachable, the key tap, window list and screen capture fail; a future route to a TCC-guarded service would carry them again.
  - **The token is in claude's environment** (above): treat a setup token as exposed to its login's runs.
  - Reads outside the home, the guarded roots and the shared places above are allowed: system files, `/private/var/log` and other users' world-readable files.
  - The run can write its own `events.jsonl` and transcripts, so it can forge its own record (never another run's, the round dir or the harness's files).
  - Folders on the way to allowed paths can be stat'ed, so a run can test whether a path it guesses exists.
  - A survivor of a held run can live for up to one run's length before the next retry.
  - The `token_file` login check has not been run for real here.
