# Runs get no shell: read-only tools, dontAsk, attended rounds

The fourth review found R4-B1. Any process can read the environment of any other process of the same user through `sysctl(KERN_PROCARGS2)`, and no SBPL rule stops it. So code that a run runs inside its sandbox could read claude's own login token. It could also read the environment of every other process of the owner: other Claude Code sessions, shells, and tools that hold API keys. The sandbox ([ADR 0003](0003-sandbox-exec-run-isolation.md)) cannot close this. The owner decided that **runs get no shell and no code execution**:

- Read-only tools, plus the agent and team tools each architecture needs.
- `--permission-mode dontAsk`, with the harness's own permission rules.
- Rounds the owner starts and watches (attended rounds).

The sandbox stays as the second layer.

## What a run gets

Each lead gets `--tools` with exactly the tools below, and nothing else is offered. Tool names were read from claude 2.1.353: a local fake Messages API recorded the tools each request offered, with no model call. A launch refuses any other claude version (`claude_version` in the config, below). Teammates are started with the Agent tool's `name` field. In 2.1.353 that starts a background agent; `team_name` is "Deprecated; ignored" by the tool's own schema (R6). TeamCreate is not offered; TeamDelete is denied.

| Architecture | Lead (`LEAD_TOOLS`) | Its agents (`AGENT_TOOLS`) |
|---|---|---|
| `a-solo` | Read, Grep, Glob, Write | none |
| `b-hub-and-spoke` | Read, Grep, Glob, Write, Agent | Read, Grep, Glob |
| `c-team-generalists`, `d-team-specialists` | Read, Grep, Glob, Write, Agent, SendMessage, TaskCreate, TaskGet, TaskList, TaskUpdate | Read, Grep, Glob, SendMessage, TaskCreate, TaskGet, TaskList, TaskUpdate |

`AGENT_TOOLS` is the most an agent may be given. In the R6 probe a C teammate was offered only Read, Grep, Glob and SendMessage.

How it is enforced (`harness/tools.py`, `harness/launch.py`):

- **`--tools`.** A tool that is not listed is not offered. A call to it fails with "No such tool available". That holds "in subagents as well as here", as claude's own refusal says.
- **`--permission-mode dontAsk` and `permissions`.** These go in the run's `--settings` file and in its config copy's `settings.json`.
  - `defaultMode` is `dontAsk`: a call that no rule allows is refused, never asked.
  - `deny` lists `DENIED_TOOLS`: Bash, PowerShell, WebFetch, WebSearch, Skill, Workflow, Monitor, NotebookEdit, the cron and remote-trigger tools, the worktree tools, TaskStop, KillShell, BashOutput, TaskOutput, LSP, the MCP resource tools, the plan-mode tools, TeamDelete and ListAgents. A deny holds even when a tool is listed in `--tools`: with the deny, Bash is not offered at all; without it (the control), Bash is offered and only dontAsk refuses it. Every name must be a real tool: claude warns on screen about a rule that matches none, so SlashCommand is not listed (Skill covers it).
  - The harness's own `change.diff` and `changed-files.txt` are denied too (`Edit(...)`). The test reads `change.diff` first, so Write's read-before-write check is not what refuses, and the result says "denied by your permission settings". With the deny rule removed, the sandbox alone still refuses the write.
  - The whole config copy is denied to writes (`Edit(<config copy>/**)`). R5 found that claude 2.1.353 auto-allows a Write to its auto-memory folder (`<config copy>/projects/<slug>/memory/`) under dontAsk, outside every allow rule. With the deny, that Write, one to `<config copy>/plans/` and one to `<run dir>/tmp/` are all refused; without it (the control), the memory Write goes through and the audit flags it.
  - `allow` permits writes (`Edit` rules cover Write) only to `<run dir>/review.md` and `<run dir>/result.json`. It permits reads in the run dir and in the review skill's folder. Claude checks a path both as named and as its links end, so each rule names both forms.

  The owner's own `permissions` are no longer copied (`SETTINGS_KEPT`). In a probe, the owner's `allow: ["Edit", "Write"]` and `defaultMode` let a dontAsk run write anywhere the sandbox allowed: the checkout, the config copy, and any file in the run dir.
- **`--agents`.** The architecture's agent definitions go in by flag as JSON, each with `AGENT_TOOLS`, its prompt, `model: inherit` and its effort. They are no longer copied into the checkout. Before launch, the harness refuses (exit 2) any definition that names a tool outside `AGENT_TOOLS`, Bash above all. It also refuses one that sets `permissionMode`, `mcpServers`, `hooks`, `skills` or `disallowedTools`.
- **`--setting-sources user`.** Nothing project-scoped in the reviewed checkout loads. While building this, a probe found a second route to code execution, of the same class as R4-B1. Once the watcher accepts the folder trust dialog, a reviewed repo's `.claude/settings.json` loads, and these ran shell commands outside every tool limit:
  - its hooks;
  - its `statusLine`;
  - its `apiKeyHelper` and `otelHeadersHelper`;
  - its `settings.local.json` hooks.

  Its `allow` rules also pre-approved writes, and its `.claude/agents/` could grant Bash. Under `--setting-sources user`, `tests/test_tool_limits.py` plants all of these in a trusted checkout, with a `.mcp.json` server. None of the commands runs, and neither the planted agent nor the MCP server loads. The architecture's own agents load from `--agents`, and the harness's hooks from `--settings`. `--strict-mcp-config`, with the harness's empty `mcp.json`, keeps any `.mcp.json` out.

  The same plant was run interactively in a tmux pane (R7), with the watcher's own step accepting the trust dialog: the harness's status line shows, and none of the planted commands, the planted agent or the MCP server runs or loads. The control, with `--setting-sources user` removed, runs the planted command. Under `--setting-sources user` the checkout's `CLAUDE.md` is not loaded at all (R8): its imports of files outside the checkout never reach the request, and the external-import dialog never shows. In the control, the dialog shows; the watcher does not answer it, and Escape declines it. A run reads a repo's `CLAUDE.md` with Read, as information about its conventions.
- **No owner hooks, agents or commands.** The config copy keeps only the `SETTINGS_KEPT` keys (model, skillOverrides, theme): no `hooks`. Only `CLAUDE.md` is linked from the login (`SETUP_ENTRIES`), and `skills/pr-code-review/` is copied, following links only inside the skill's own folder and skipping FIFOs and devices. An owner hook would run with the reviewed checkout as its cwd and the agent's tool input on stdin, so a `python -m`, `npx` or `uv run` in it would run the repo's code (review 5, B1). R2 plants a settings hook, and an agent with its own hook, an MCP server, a skill with a command in its dynamic context and `bypassPermissions`: none runs, and the agent is refused. The control, which keeps `hooks` and links `agents`, runs the hook and offers the agent. The harness's hooks are the only ones.
- **The guard's agent and message rules.** The guard (`block_outward.py`, PreToolUse) gets the architecture's agent names (`--agent`):
  - `agent-scope`: an Agent call must name one of them as `subagent_type` (and as `name`, if given), with no `isolation`. R4 checks general-purpose, Explore, fork, an owner agent, an untyped call, and `isolation` worktree and remote: all are refused.
  - `message-scope`: SendMessage only to one of those names, or, from a teammate (its hook payload carries `agent_type`), to the lead as `main`. `notify_when_idle` is refused. R3 recorded the schema (`to` takes teammate names, `main`, agent ids and other local and cloud sessions' names) and checks that names which cannot resolve are refused. No real session was addressed. Under the profile, claude also reports that cross-session messaging is off.

`--restricted` was considered. It also removes the code-running tools, but it ignores user settings, so the harness's permission rules in the copy would not load. The explicit flags above give the same limit.

## The pinned claude version

Every check above was made against claude 2.1.353. A later version may offer new tools, add fields to a tool (as `isolation` was added to Agent), or change a refusal text the audit matches. So the config pins `claude_version` (default `VERIFIED_CLAUDE_VERSION`, 2.1.353). `run-one`, and the nightly start check, run `claude --version` (no model call) and refuse to launch when it differs. After every claude update, re-run R1 to R4 (`tests/test_tool_limits.py`) against it before changing the pin.

## The change and the review method are files, not commands

A run has no `git`. So the harness writes `change.diff` (`git diff base...review`) and `changed-files.txt` (its `--stat`) into the run dir before the launch, as the owner and outside the sandbox (`checkout.write_change`). External diff and textconv programs are switched off. The run may read both files but not rewrite them: a permission rule denies it, and the profile denies writing either path.

**Skill is excluded.** A skill's dynamic context runs shell commands when the skill loads, which would be code execution by another name. So every brief and agent definition reads the `pr-code-review` method instead. The brief names the file in the run's config copy (`{{review_skill}}`, `<config copy>/skills/pr-code-review/SKILL.md`). The method and its reference files are read with Read, through a Read allow rule. The wording is the same for all four architectures, so the comparison stays fair. The briefs say to write `result.json` once with the Write tool. Before, they said to write a temporary file, check it with `python3 -m json.tool` and rename it, which needed a shell.

## The audit at the finish

After the transcripts are copied into the run dir, `tools.audit` reads every tool call in them, the subagents' and teammates' files included:

- A call outside the run's allowed set, or a call that a rule, dontAsk or the guard refused, becomes a `blocked` event. The event has source `audit`, rule `audit-refused` or `audit-ran`, the tool, and the tool-use id. Events are written relative to the run dir's fd and never through a link.
- **A disallowed tool that ran fails the run** (`status: failed`, with `disallowed_tools` and a reason), whatever it wrote. The owner is alerted once per run (`notify.disallowed_tool`), and the attended stream prints an `alert` line.
- A refused attempt is only recorded. A disallowed call with no result counts as run: it may have been running when the run ended.
- **Refusals are matched at the start of the result, against 2.1.353's exact texts** (review 5, S1). A tool that was not offered counts as refused only with "No such tool available: <name>". An offered tool also counts with dontAsk's "Permission to use <name> has been denied" or the path-deny text. A result starting "Blocked" counts only when the guard's own event names that tool-use id, since the run can write that word. Any other error text, such as a Bash result with `is_error` that echoes a refusal text, counts as ran.
- **A Write or Edit that succeeded on any path but `review.md` and `result.json`** (named or as its links end) counts as ran, whatever the tool's name (S2).
- **The audit fails closed** (S2). No lead transcript, an unreadable transcript, or a line that is not JSON fails the run with `audit_incomplete` and the reason "audit incomplete: ... check the transcripts by hand", and alerts the owner (`notify.audit_incomplete`). Only an unterminated last line is skipped: claude may have been writing it when the run ended.
- **The audit is a tripwire, not proof.** If code ever ran in a run, it could rewrite its own transcripts in the config copy before the finish (ADR 0003 lists "the run can write its own transcripts"). The tool limits above are the protection; the audit catches a limit that failed without such code.

## Attended rounds

The owner starts a round from a supervising Claude session: `nightly` without `--detach`, or `run-one` for one run. Each run prints one line per event as it happens, `ate <kind> <run id>: <detail> | <tmux attach command>`. The kinds are started, blocked, stuck, held, finished, and alert. A supervising session can watch that output with a Monitor, as it does `dh watch`.

**Event lines carry only text the harness made** (review 5, B2). A finished line gives the status, the error count and the first error's JSON path, each checked against a fixed form; no message from a schema error. Tool names must match `^[A-Za-z0-9_.:-]{1,64}$`, or print as `<unlisted tool>`; rules, sources and outcomes print only as plain words. A test plants a marker in a result.json that breaks the schema and checks that it never reaches stdout. Even so, **event lines and every file in a run dir are untrusted data** for the supervising session: a run chooses its own output, and a session that reads them must not follow instructions in them.

Anything outside the tools is refused automatically, and recorded as an event. `nightly --detach` is refused with this reason (`ATTENDED_ONLY`). So the Orca automation (D9), which runs `nightly --detach`, is not used for now. Its code stays.

## Considered options

- **Keep the shell, and tighten the sandbox:** rejected. No SBPL operation covers `KERN_PROCARGS2`, so the token and every other process's environment stay readable.
- **A separate macOS user per run:** it would hide the owner's processes, but not claude's own environment. It was already rejected in ADR 0003 for its setup cost.
- **Bash with a command allowlist** (`Bash(git diff:*)`): rejected. Any allowed program that can run another (git's pager, aliases, `-c` options) is a way out, and the review needs no command once the diff is a file.
- **The Skill tool for the review method:** rejected, since dynamic context runs commands when a skill loads.

## Consequences

- Runs cannot run tests, linters or the code under review. Every architecture has the same limit, so the comparison stays fair, but the reviews are read-only reviews.
- R4-B1 is closed by having no code execution, not by the sandbox. If code execution ever comes back, it comes back.
- What has been checked, against the real claude 2.1.353 binary and a fake API with no model call (`tests/test_tool_limits.py`):
  - the lead's Bash is refused, and writes outside the two result files are refused;
  - a subagent's Bash is refused, and the subagent is offered Read, Grep and Glob only;
  - `change.diff` is protected by its deny rule, and by the sandbox alone;
  - the Bash deny holds even when `--tools` names Bash;
  - R1: Grep and Glob never hand ripgrep a flag. Fourteen calls put `--pre=<script>` and similar values in path, pattern, glob and type; each was taken as a path, a pattern or a file type, and the marker script never ran;
  - R2: the owner's hooks, agents, MCP servers and skills never load;
  - R3 and R4: the guard's message and agent rules, above;
  - R5: the built-in write locations are refused;
  - R6: a C teammate (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`, in-process) is offered only read and message tools, its Bash is refused, `main` reaches the lead, and its transcript lies under the lead's `subagents/` folder, where the audit reads it;
  - R7 and R8: the planted checkout, interactively, and the external-import dialog;
  - the audit reads the refusals from the real transcripts.

  Each protection was also removed once, in a scratch copy of the code, to show that its test then fails. Permission enforcement is client-side, so a real API call would meet the same refusal. **No real model call was made**: while the company's endpoint security reviews this machine, no Keychain login was used.
- **Owner step before round 1** (R9): the `token_file` smoke run (ADR 0003). In it, also confirm that the finish audit shows no disallowed tool use.
