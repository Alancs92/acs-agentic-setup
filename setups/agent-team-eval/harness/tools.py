"""What a run may use: read-only tools, no shell, writes to its two result files only (ADR 0004).

Any process can read the environment of any other process of the same user
(KERN_PROCARGS2), and no sandbox rule stops it. So a run gets no way to run code at all:

  --tools              LEAD_TOOLS for the lead: Read, Grep, Glob and Write, plus the agent
                       and team tools its architecture needs. Nothing else is offered.
  --permission-mode    dontAsk: whatever no rule allows is refused, never asked.
  permissions          (`permissions`) in the run's settings: DENIED_TOOLS denied outright
                       (a deny holds in subagents and teammates too), Write allowed only to
                       review.md and result.json, Read allowed in the run dir and the
                       review skill's folder (the checkout is the working dir: readable).
  --agents             the architecture's agent definitions (`agent_definitions`), each
                       given AGENT_TOOLS; a definition that grants more is refused.
  --setting-sources user  no project or local settings from the reviewed checkout: its
                       hooks, statusLine, helpers, permission rules and agents never load.

`audit` reads the run's transcripts at the finish: every tool call outside the allowed set,
and every call a rule or the guard refused, becomes a `blocked` event. A disallowed tool
that ran fails the run.

Tool names were read from claude 2.1.353 (a fake API recorded the tools each request
offers): teams are made with the Agent tool (`team_name`, `name`); TeamCreate and
TeamDelete are not offered. Skill is left out on purpose: a skill's dynamic context runs
shell commands when it loads. The skill's files are read with Read instead.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Iterable

READ_ONLY = ("Read", "Grep", "Glob")
TEAM = ("SendMessage", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate")

LEAD_TOOLS = {
    "a-solo": (*READ_ONLY, "Write"),
    "b-hub-and-spoke": (*READ_ONLY, "Write", "Agent"),
    "c-team-generalists": (*READ_ONLY, "Write", "Agent", *TEAM),
    "d-team-specialists": (*READ_ONLY, "Write", "Agent", *TEAM),
}
"""The lead's --tools per architecture. Write is the lead's alone: it writes the result."""

AGENT_TOOLS = {
    "a-solo": (),
    "b-hub-and-spoke": READ_ONLY,
    "c-team-generalists": (*READ_ONLY, *TEAM),
    "d-team-specialists": (*READ_ONLY, *TEAM),
}
"""What each agent definition of the architecture gets: helpers read, teammates read and talk."""

AGENT_ALIASES = {"Agent": ("Task",)}
"""Older names a transcript may use for an allowed tool (the init message says Task)."""

DENIED_TOOLS = (
    "Bash", "PowerShell", "WebFetch", "WebSearch", "Skill", "Workflow", "Monitor", "NotebookEdit",
    "RemoteTrigger", "CronCreate", "CronDelete", "CronList", "ScheduleWakeup", "EnterWorktree", "ExitWorktree",
    "TaskStop", "KillShell", "BashOutput", "TaskOutput", "LSP", "ListMcpResources", "ReadMcpResource",
    "EnterPlanMode", "ExitPlanMode", "TeamDelete", "ListAgents",
)
"""Denied by rule as well as left out of --tools: tools that run code or commands (and their
output and kill tools), start language servers (LSP), reach the web or MCP, load a skill or
a command (its dynamic context runs commands), list other sessions (ListAgents), or start
work outside the run. A second layer: --tools is the allowlist, so make this broad
(review 5, N4). Not Edit: a bare Edit deny would deny Write too (Edit rules cover every
file write)."""

OUTPUT_FILES = ("review.md", "result.json")
INPUT_FILES = ("change.diff", "changed-files.txt")
"""Written by the harness before the run starts; the run reads them but may not rewrite them."""

REVIEW_SKILL = Path("skills") / "pr-code-review"
"""The review skill, relative to the run's config copy. Read with Read, never loaded as a skill."""

FORBIDDEN_KEYS = ("permissionMode", "mcpServers", "hooks", "skills", "disallowedTools")
"""Agent front matter keys the harness refuses: each would change what an agent may do."""

_RULE_UNSAFE = re.compile(r"[*?\[\]{}()\\]")
TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
UNLISTED_TOOL = "<unlisted tool>"


def safe_tool(name: object) -> str:
    """A tool name as harness output may show it: the model picks tool names, including ones
    that do not exist, so anything but a plain name prints as UNLISTED_TOOL (review 5, B2)."""
    return name if isinstance(name, str) and TOOL_NAME.match(name) else UNLISTED_TOOL


class ToolsError(Exception):
    """The run's tool limits cannot be built."""


class AgentDefinitionError(ToolsError):
    """An architecture's agent definition grants more than its architecture allows."""


def lead_tools(architecture: str) -> tuple[str, ...]:
    if architecture not in LEAD_TOOLS:
        raise ToolsError(f"architecture {architecture!r} has no tool list in harness/tools.py (LEAD_TOOLS, "
                         "AGENT_TOOLS): add one before it runs")
    return LEAD_TOOLS[architecture]


def agent_tools(architecture: str) -> tuple[str, ...]:
    lead_tools(architecture)
    return AGENT_TOOLS[architecture]


def allowed_in_run(architecture: str) -> frozenset[str]:
    """Every tool name a transcript of the run may show without a finding."""
    names = set(lead_tools(architecture)) | set(agent_tools(architecture))
    for name, aliases in AGENT_ALIASES.items():
        if name in names:
            names.update(aliases)
    return frozenset(names)


def _paths(path: Path) -> list[str]:
    """`path` as named and as the links end (claude checks both), each safe in a rule."""
    found = list(dict.fromkeys([os.path.abspath(path), os.path.realpath(path)]))
    for item in found:
        if _RULE_UNSAFE.search(item):
            raise ToolsError(f"{item} holds a character a permission rule reads as a pattern; "
                             "use a data_dir and config dir without * ? [ ] { } ( ) or \\")
    return found


def _rules(tool: str, path: Path, suffix: str = "") -> list[str]:
    return [f"{tool}(/{p}{suffix})" for p in _paths(path)]  # "//" marks an absolute path


CHECKOUT_DENIED = (".claude", ".git")
"""Folders of the checkout denied to Edit and Write by rule: claude 2.1.353 auto-allows a Write
to `.claude/agent-memory/` under dontAsk (review 6, R-D), and one write to `.git/config` would
make Claude Code's own git calls run code (S4; the profile denies `.git` too)."""


def permissions(run_dir: Path, skill_dir: Path, config_dir: Path | None = None, checkout: Path | None = None) -> dict:
    """The `permissions` of a run's settings.

    `config_dir` (the run's config copy) is denied to Edit and Write as a whole: Claude Code
    auto-allows a Write to its auto-memory folder (<config>/projects/<slug>/memory/) even under
    dontAsk, outside the allow rules (review 5, R5, probed on 2.1.353). A deny rule wins.
    So are the checkout's CHECKOUT_DENIED folders (review 6, R-D and S4)."""
    allow = [rule for name in OUTPUT_FILES for rule in _rules("Edit", run_dir / name)]
    allow += _rules("Read", run_dir, "/**") + _rules("Read", skill_dir, "/**")
    deny = list(DENIED_TOOLS) + [rule for name in INPUT_FILES for rule in _rules("Edit", run_dir / name)]
    if config_dir is not None:
        deny += _rules("Edit", config_dir, "/**")
    if checkout is not None:
        deny += [rule for name in CHECKOUT_DENIED for rule in _rules("Edit", checkout / name, "/**")]
    return {"defaultMode": "dontAsk", "allow": list(dict.fromkeys(allow)), "deny": list(dict.fromkeys(deny))}


# Agent definitions.


def _front_matter(path: Path) -> tuple[dict[str, object], str]:
    text = path.read_text()
    if not text.startswith("---\n") or "\n---" not in text[3:]:
        raise AgentDefinitionError(f"{path} has no front matter (--- name, description ---)")
    head, body = text[4:].split("\n---", 1)
    meta: dict[str, object] = {}
    key = None
    for line in head.splitlines():
        if not line.strip():
            continue
        if line.startswith((" ", "\t")) and key is not None:  # a YAML list item under the last key
            item = line.strip().removeprefix("-").strip()
            current = meta.get(key)
            meta[key] = [*(current if isinstance(current, list) else []), item]
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        meta[key] = value
    return meta, body.lstrip("-").strip()


def _names(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [name.strip() for name in str(value).strip("[]").split(",") if name.strip()]


def agent_definitions(architecture_dir: Path) -> dict[str, dict]:
    """The architecture's agents/*.md as the `--agents` object, each with AGENT_TOOLS.

    Refuses a definition that names a tool outside AGENT_TOOLS (Bash above all), or sets a
    FORBIDDEN_KEYS key. Agents in the reviewed checkout never load (--setting-sources user)."""
    architecture_dir = Path(architecture_dir)
    architecture = architecture_dir.name
    allowed = agent_tools(architecture)
    found: dict[str, dict] = {}
    paths = sorted((architecture_dir / "agents").glob("*.md"))
    if paths and not allowed:  # "tools": [] may read as none or as inherit (review 5, N7)
        raise AgentDefinitionError(f"{architecture} has agent definitions but its agents get no tools (AGENT_TOOLS): "
                                   "an architecture with no agent tools may have no agents")
    for path in paths:
        meta, body = _front_matter(path)
        name, description = str(meta.get("name") or ""), str(meta.get("description") or "")
        if not name or not description:
            raise AgentDefinitionError(f"{path}: the front matter needs a name and a description")
        for key in FORBIDDEN_KEYS:
            if key in meta:
                raise AgentDefinitionError(f"{path} sets {key}, which no agent of a run may set (ADR 0004)")
        if "tools" in meta:
            extra = [tool for tool in _names(meta["tools"]) if tool not in allowed]
            if extra:
                raise AgentDefinitionError(f"{path} grants {', '.join(extra)}; agents of {architecture} may use "
                                           f"{', '.join(allowed) or 'no tools'} only (ADR 0004)")
        definition: dict[str, object] = {"description": description, "prompt": body, "tools": list(allowed)}
        for key in ("model", "effort"):
            if meta.get(key):
                definition[key] = meta[key]
        found[name] = definition
    return found


# The audit.


class AuditError(ToolsError):
    """A transcript the audit cannot read: the audit is incomplete, so the run fails."""


WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
_WRAPPERS = ("<tool_use_error>", "Error: ")
PATH_DENIED = "File is in a directory that is denied by your permission settings."


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # [{"type": "text", "text": ...}, ...]
        return "".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return json.dumps(content)


def refusal(text: str, name: str, *, offered: bool, guard: bool, result_object: bool = False) -> str | None:
    """Which refusal an error result is, against claude 2.1.353's exact forms, or None.

    A tool the harness did not offer in that transcript (`offered` False) is refused only when
    the whole text, its `<tool_use_error>` wrapper and `Error: ` removed, is exactly the
    "No such tool available: <name>." form, and the result left no result object
    (`result_object`, review 6, S3). Any other text means it ran. R-E showed that a failing
    Bash leaves a plain-string toolUseResult too, so the whole-text match carries the
    weight: its result always starts "Exit code N". An offered tool is also refused by dontAsk's or the path
    deny's text at the start, or by "Blocked" (after claude's `PreToolUse:<name> hook error: `
    prefix, which the lead's results carry) only with the guard's own event for that call
    (`guard`): the run can write that word (review 5, S1)."""
    head = text.removeprefix("<tool_use_error>").removesuffix("</tool_use_error>").removeprefix("Error: ")
    if not result_object and _NOT_OFFERED(name).fullmatch(head):
        return "not-offered"
    if not offered:
        return None
    if not result_object and _INVALID_INPUT(name).fullmatch(text):
        return "invalid-input"  # claude rejected the input before any hook ran (review 7, S1)
    if head.startswith(f"Permission to use {name} has been denied"):
        return "permission"
    if head.startswith(PATH_DENIED):
        return "path-denied"
    if guard and head.removeprefix(f"PreToolUse:{name} hook error: ").startswith("Blocked"):
        return "guard"
    return None


def _NOT_OFFERED(name: str) -> re.Pattern:
    n = re.escape(name)
    return re.compile(rf"No such tool available: {n}(?:\.(?: {n} is disabled for this session"
                      rf"(?:, in subagents as well as here)?\.)?)?")


def _INVALID_INPUT(name: str) -> re.Pattern:
    """claude 2.1.353's own input-validation error, as the whole result text (recorded in
    tests/test_tool_limits.py): no hook runs and nothing is done."""
    return re.compile(rf"<tool_use_error>InputValidationError: {re.escape(name)} failed due to the following "
                      rf"issues?:\n.+</tool_use_error>", re.S)


ACCEPTED_KEYS: dict[str, frozenset[str]] = {
    "Agent": frozenset({"description", "prompt", "subagent_type", "name", "run_in_background", "team_name",
                        "isolation", "model", "effort", "mode"}),
    "SendMessage": frozenset({"to", "message", "summary", "notify_when_idle"}),
}
ACCEPTED_KEYS["Task"] = ACCEPTED_KEYS["Agent"]
"""Every input key claude 2.1.353 and 2.1.354 offer for Agent and SendMessage, to any role: the union of
tests/fixtures/tool-schemas-2.1.354.json, which R-A keeps equal to this. claude drops any other
key before the hook runs (an Agent call with `cwd` launched, and the guard saw no `cwd`:
review 7), so the audit's re-check drops them too. Refresh both with the pin."""


def offered(architecture: str, *, lead: bool) -> frozenset[str]:
    """The tools the harness offers the lead (`--tools`) or an agent (`--agents`), with aliases."""
    names = set(lead_tools(architecture) if lead else agent_tools(architecture))
    for name, aliases in AGENT_ALIASES.items():
        if name in names:
            names.update(aliases)
    return frozenset(names)


GUARD_REFUSED = "a call the guard should have refused"


def guard_check(agents: Iterable[str]):
    """The guard's own Agent and SendMessage rules (block_outward.check), for the audit to run
    again over the transcripts (review 6, S2): check(name, tool_input, teammate, session_id)
    returns the rule a call breaks, or None."""
    from harness.hooks import block_outward

    agents = list(agents)

    def check(name: str, tool_input: object, teammate: bool, session_id: object) -> str | None:
        if name not in ACCEPTED_KEYS:
            return None
        if isinstance(tool_input, dict):  # as claude does before the hook: keys outside its schema dropped
            tool_input = {k: v for k, v in tool_input.items() if k in ACCEPTED_KEYS[name]}
        payload = {"tool_name": name, "tool_input": tool_input, "session_id": session_id,
                   "cwd": "/", **({"agent_type": agents[0]} if teammate and agents else {})}
        verdict = block_outward.check(payload, allow=[], deny=[], home="/nonexistent", agents=agents)
        return verdict[0] if verdict else None

    return check


def result_paths(run_dir: Path) -> frozenset[str]:
    """The only files a Write or Edit of the run may change: OUTPUT_FILES, named and real."""
    return frozenset(form for name in OUTPUT_FILES for form in (os.path.abspath(run_dir / name),
                                                               os.path.realpath(run_dir / name)))


def _outside(tool_input: object, writable: frozenset[str]) -> bool:
    path = tool_input.get("file_path") or tool_input.get("notebook_path") if isinstance(tool_input, dict) else None
    if not isinstance(path, str) or not path:
        return True
    return not ({os.path.normpath(path), os.path.realpath(path)} & writable)


_AGENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def missing_agent_transcripts(files: Iterable[Path]) -> list[str]:
    """The ids of agents the lead started whose transcript is not among `files` (review 6,
    S6). claude 2.1.353 puts a started agent's id in the Agent result's toolUseResult
    (`agentId`) and its calls in `subagents/agent-<id>.jsonl`. An id that is not a plain word
    is listed as "<unlisted agent id>". Unreadable lines are left to `audit`."""
    files = [Path(f) for f in files]
    have = {f.stem.removeprefix("agent-") for f in files if f.parent.name == "subagents"}
    missing: list[str] = []
    for path in files:
        if path.parent.name == "subagents":
            continue
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError as exc:
            raise AuditError(f"cannot read transcript {path.name}: {type(exc).__name__}") from None
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            result = entry.get("toolUseResult") if isinstance(entry, dict) else None
            if not isinstance(result, dict) or "agentId" not in result:
                continue
            agent_id = result["agentId"]
            if not isinstance(agent_id, str) or not _AGENT_ID.match(agent_id):
                missing.append("<unlisted agent id>")
            elif agent_id not in have and agent_id not in missing:
                missing.append(agent_id)
    return missing


def audit(files: Iterable[Path], allowed: Iterable[str], *, guard_refused: Iterable[str] = (),
          writable: Iterable[str] | None = None, agent_allowed: Iterable[str] | None = None,
          guard_check=None) -> list[dict]:
    """Every tool call in the transcripts outside what that transcript was offered (outcome
    `ran`, or `refused` if its result is an exact refusal: `refusal`), every offered call a
    rule or the guard refused (`refused`), and, when `writable` is given, every Write or Edit
    on any other path that succeeded or has no result (`ran`, review 6, N1). A disallowed
    call with no result counts as `ran`: it may have run when the run ended.

    `allowed` is what the lead's transcript was offered; `agent_allowed`, if given, what a
    `subagents/` transcript was (review 6, S3; else `allowed` for both). `guard_refused` are
    the tool_use_ids the guard's own events denied. `guard_check` (from `guard_check`) runs
    the guard's Agent and SendMessage rules again (on the input as claude handed it to the
    hook, keys outside ACCEPTED_KEYS dropped): a call they deny that is not an exact refusal
    is `ran`, errored or not (review 6, S2; review 7, S1). claude's own whole-text
    input-validation error is a refusal (`invalid-input`): no hook ran and nothing was done. Raises AuditError for a transcript it cannot read or a line that
    is not JSON (review 5, S2), except an unterminated last line: the write a kill cut off.
    The tool's input is never copied."""
    lead_allowed, guard_refused = set(allowed), set(guard_refused)
    agent_allowed = set(agent_allowed) if agent_allowed is not None else lead_allowed
    writable = frozenset(writable) if writable is not None else None
    found = []
    for path in files:
        teammate = Path(path).parent.name == "subagents"
        allowed = agent_allowed if teammate else lead_allowed
        try:
            text = Path(path).read_text(errors="replace")
        except OSError as exc:
            raise AuditError(f"cannot read transcript {Path(path).name}: {type(exc).__name__}") from None
        lines = text.splitlines()
        calls: dict[str, tuple[str, object, object]] = {}
        order: list[str] = []
        results: dict[str, tuple[bool, str]] = {}
        result_objects: set[str] = set()  # calls whose result left a tool result object
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                if number == len(lines) and not text.endswith("\n"):
                    continue  # the last write, cut off when the session was killed
                raise AuditError(f"transcript {Path(path).name}, line {number}, is not JSON") from None
            message = entry.get("message") if isinstance(entry, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            for item in content if isinstance(content, list) else []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "tool_use" and isinstance(item.get("id"), str):
                    if item["id"] not in calls:
                        order.append(item["id"])
                    calls[item["id"]] = (str(item.get("name")), item.get("input"), entry.get("sessionId"))
                elif item.get("type") == "tool_result" and isinstance(item.get("tool_use_id"), str):
                    results[item["tool_use_id"]] = (item.get("is_error") is True, _result_text(item.get("content")))
                    if isinstance(entry.get("toolUseResult"), (dict, list)):
                        result_objects.add(item["tool_use_id"])
        for call_id in order:
            name, tool_input, session_id = calls[call_id]
            is_error, text = results.get(call_id, (False, None))
            kind = refusal(text, name, offered=name in allowed, guard=call_id in guard_refused,
                           result_object=call_id in result_objects) if is_error and text is not None else None
            detail = kind or ""
            if kind:
                outcome = "refused"
            elif name not in allowed:
                outcome = "ran"
            elif (writable is not None and name in WRITE_TOOLS and not is_error and _outside(tool_input, writable)):
                outcome, detail = "ran", "a write outside the run's result files"  # it went through, or may have
            elif guard_check is not None and guard_check(name, tool_input, teammate, session_id):
                # Past a guard that timed out or crashed, errored or not (review 7, S1): the guard
                # wrote no event for it, and the error is not one of the exact refusals above.
                outcome, detail = "ran", GUARD_REFUSED
            else:
                continue
            found.append({"tool": name, "outcome": outcome, "tool_use_id": call_id, "file": str(path), "detail": detail})
    return found
