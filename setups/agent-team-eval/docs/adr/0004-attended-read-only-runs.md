# Runs get no shell: read-only tools, dontAsk, attended rounds

The fourth review found R4-B1. Any process can read the environment of any other process of the same user through `sysctl(KERN_PROCARGS2)`, and no SBPL rule stops it. So code that a run runs inside its sandbox could read claude's own login token. It could also read the environment of every other process of the owner: other Claude Code sessions, shells, and tools that hold API keys. The sandbox ([ADR 0003](0003-sandbox-exec-run-isolation.md)) cannot close this. The owner decided that **runs get no shell and no code execution**:

- Read-only tools, plus the agent and team tools each architecture needs.
- `--permission-mode dontAsk`, with the harness's own permission rules.
- Rounds the owner starts and watches (attended rounds).

The sandbox stays as the second layer.

## What a run gets

Each lead gets `--tools` with exactly the tools below, and nothing else is offered. Tool names were read from claude 2.1.353: a local fake Messages API recorded the tools each request offered, with no model call. Agent teams are made with the Agent tool (its `team_name` and `name` fields). TeamCreate and TeamDelete exist in the binary but are not offered.

| Architecture | Lead (`LEAD_TOOLS`) | Its agents (`AGENT_TOOLS`) |
|---|---|---|
| `a-solo` | Read, Grep, Glob, Write | none |
| `b-hub-and-spoke` | Read, Grep, Glob, Write, Agent | Read, Grep, Glob |
| `c-team-generalists`, `d-team-specialists` | Read, Grep, Glob, Write, Agent, SendMessage, TaskCreate, TaskGet, TaskList, TaskUpdate | Read, Grep, Glob, SendMessage, TaskCreate, TaskGet, TaskList, TaskUpdate |

How it is enforced (`harness/tools.py`, `harness/launch.py`):

- **`--tools`.** A tool that is not listed is not offered. A call to it fails with "No such tool available". That holds "in subagents as well as here", as claude's own refusal says.
- **`--permission-mode dontAsk` and `permissions`.** These go in the run's `--settings` file and in its config copy's `settings.json`.
  - `defaultMode` is `dontAsk`: a call that no rule allows is refused, never asked.
  - `deny` lists `DENIED_TOOLS`: Bash, PowerShell, WebFetch, WebSearch, Skill, Workflow, Monitor, NotebookEdit, the cron and remote-trigger tools, the worktree tools and TaskStop. A deny holds even when a tool is listed in `--tools`; the fake API showed this for Bash.
  - The harness's own `change.diff` and `changed-files.txt` are denied too (`Edit(...)`).
  - `allow` permits writes (`Edit` rules cover Write) only to `<run dir>/review.md` and `<run dir>/result.json`. It permits reads in the run dir and in the review skill's folder. Claude checks a path both as named and as its links end, so each rule names both forms.

  The owner's own `permissions` are no longer copied (`SETTINGS_KEPT`). In a probe, the owner's `allow: ["Edit", "Write"]` and `defaultMode` let a dontAsk run write anywhere the sandbox allowed: the checkout, the config copy, and any file in the run dir.
- **`--agents`.** The architecture's agent definitions go in by flag as JSON, each with `AGENT_TOOLS`, its prompt, `model: inherit` and its effort. They are no longer copied into the checkout. Before launch, the harness refuses (exit 2) any definition that names a tool outside `AGENT_TOOLS`, Bash above all. It also refuses one that sets `permissionMode`, `mcpServers`, `hooks`, `skills` or `disallowedTools`.
- **`--setting-sources user`.** Nothing project-scoped in the reviewed checkout loads. While building this, a probe found a second route to code execution, of the same class as R4-B1. Once the watcher accepts the folder trust dialog, a reviewed repo's `.claude/settings.json` loads, and these ran shell commands outside every tool limit:
  - its hooks;
  - its `statusLine`;
  - its `apiKeyHelper` and `otelHeadersHelper`;
  - its `settings.local.json` hooks.

  Its `allow` rules also pre-approved writes, and its `.claude/agents/` could grant Bash. Under `--setting-sources user`, `tests/test_tool_limits.py` plants all of these in a trusted checkout, with a `.mcp.json` server. None of the commands runs, and neither the planted agent nor the MCP server loads. The architecture's own agents load from `--agents`, and the harness's hooks from `--settings`. `--strict-mcp-config`, with the harness's empty `mcp.json`, keeps any `.mcp.json` out. `CLAUDE.md` in the checkout is only prompt text, so it stays.
- **The owner's hooks still run.** They come from the config copy (a user source), as the owner's code, inside the sandbox.

`--restricted` was considered. It also removes the code-running tools, but it ignores user settings, so the owner's hooks and the harness's permission rules in the copy would not load. The explicit flags above give the same limit and keep both.

## The change and the review method are files, not commands

A run has no `git`. So the harness writes `change.diff` (`git diff base...review`) and `changed-files.txt` (its `--stat`) into the run dir before the launch, as the owner and outside the sandbox (`checkout.write_change`). External diff and textconv programs are switched off. The run may read both files but not rewrite them: a permission rule denies it, and the profile denies writing either path.

**Skill is excluded.** A skill's dynamic context runs shell commands when the skill loads, which would be code execution by another name. So every brief and agent definition reads the `pr-code-review` method instead. The brief names the file in the run's config copy (`{{review_skill}}`, `<config copy>/skills/pr-code-review/SKILL.md`). The method and its reference files are read with Read, through a Read allow rule. The wording is the same for all four architectures, so the comparison stays fair. The briefs say to write `result.json` once with the Write tool. Before, they said to write a temporary file, check it with `python3 -m json.tool` and rename it, which needed a shell.

## The audit at the finish

After the transcripts are copied into the run dir, `tools.audit` reads every tool call in them, the subagents' and teammates' files included:

- A call outside the run's allowed set, or a call that a rule, dontAsk or the guard refused, becomes a `blocked` event. The event has source `audit`, rule `audit-refused` or `audit-ran`, the tool, and the tool-use id. Events are written relative to the run dir's fd and never through a link.
- **A disallowed tool that ran fails the run** (`status: failed`, with `disallowed_tools` and a reason), whatever it wrote. The owner is alerted once per run (`notify.disallowed_tool`), and the attended stream prints an `alert` line.
- A refused attempt is only recorded. A disallowed call with no result counts as run: it may have been running when the run ended.

## Attended rounds

The owner starts a round from a supervising Claude session: `nightly` without `--detach`, or `run-one` for one run. Each run prints one line per event as it happens, `ate <kind> <run id>: <detail> | <tmux attach command>`. The kinds are started, blocked, stuck, held, finished, and alert. A supervising session can watch that output with a Monitor, as it does `dh watch`.

Anything outside the tools is refused automatically, and recorded as an event. `nightly --detach` is refused with this reason (`ATTENDED_ONLY`). So the Orca automation (D9), which runs `nightly --detach`, is not used for now. Its code stays.

## Considered options

- **Keep the shell, and tighten the sandbox:** rejected. No SBPL operation covers `KERN_PROCARGS2`, so the token and every other process's environment stay readable.
- **A separate macOS user per run:** it would hide the owner's processes, but not claude's own environment. It was already rejected in ADR 0003 for its setup cost.
- **Bash with a command allowlist** (`Bash(git diff:*)`): rejected. Any allowed program that can run another (git's pager, aliases, `-c` options) is a way out, and the review needs no command once the diff is a file.
- **The Skill tool for the review method:** rejected, since dynamic context runs commands when a skill loads.

## Consequences

- Runs cannot run tests, linters or the code under review. Every architecture has the same limit, so the comparison stays fair, but the reviews are read-only reviews.
- R4-B1 is closed by having no code execution, not by the sandbox. If code execution ever comes back, it comes back.
- What has been checked, against the real claude binary and a fake API with no model call:
  - the lead's Bash is refused;
  - a subagent's Bash is refused, and the subagent is offered Read, Grep and Glob only;
  - writes outside the two result files are refused;
  - a planted checkout runs nothing;
  - interactive claude works under the profile;
  - the audit reads the refusals from the real transcripts.

  These are `tests/test_tool_limits.py` and probes. Permission enforcement is client-side, so a real API call would meet the same refusal. **No real model call was made** in this pass: while the company's endpoint security reviews this machine, no Keychain login was used.
- Agent-team teammates (C and D) were not spawned against the fake API. They run in the lead's process (`--teammate-mode in-process`), under the same session-wide deny ("in subagents as well as here"). **Owner step before round 1:** in the first attended smoke run, confirm that the finish audit shows no disallowed tool use. It checks the transcripts of the lead, subagents and teammates automatically.
- The owner's hooks still run inside the sandbox, as before.
