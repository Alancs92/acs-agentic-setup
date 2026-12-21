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
    "TaskStop",
)
"""Denied by rule as well as left out of --tools: tools that run code or commands, reach the
web, load a skill (its dynamic context runs commands), or start work outside the run. Not
Edit: a bare Edit deny would deny Write too (Edit rules cover every file write)."""

OUTPUT_FILES = ("review.md", "result.json")
INPUT_FILES = ("change.diff", "changed-files.txt")
"""Written by the harness before the run starts; the run reads them but may not rewrite them."""

REVIEW_SKILL = Path("skills") / "pr-code-review"
"""The review skill, relative to the run's config copy. Read with Read, never loaded as a skill."""

FORBIDDEN_KEYS = ("permissionMode", "mcpServers", "hooks", "skills", "disallowedTools")
"""Agent front matter keys the harness refuses: each would change what an agent may do."""

REFUSALS = (
    "No such tool available",
    "has been denied",
    "denied by your permission settings",
    "Permission to use",
    "Blocked",
)
"""Texts of an error tool result that mean the call was refused: tool not offered, a
permission rule or dontAsk, or the run's guard hook (block_outward.REASONS start "Blocked")."""

_RULE_UNSAFE = re.compile(r"[*?\[\]{}()\\]")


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


def permissions(run_dir: Path, skill_dir: Path) -> dict:
    """The `permissions` of a run's settings."""
    allow = [rule for name in OUTPUT_FILES for rule in _rules("Edit", run_dir / name)]
    allow += _rules("Read", run_dir, "/**") + _rules("Read", skill_dir, "/**")
    deny = list(DENIED_TOOLS) + [rule for name in INPUT_FILES for rule in _rules("Edit", run_dir / name)]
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
    for path in sorted((architecture_dir / "agents").glob("*.md")):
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


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(content)


def audit(files: Iterable[Path], allowed: Iterable[str]) -> list[dict]:
    """Every tool call in the transcripts outside `allowed` (outcome `ran`, or `refused` if
    its result says so) and every allowed call a rule or the guard refused (`refused`).
    A disallowed call with no result counts as `ran`: it may have run when the run ended.
    The tool's input is never copied."""
    allowed = set(allowed)
    found = []
    for path in files:
        try:
            lines = Path(path).read_text(errors="replace").splitlines()
        except OSError:
            continue
        calls: dict[str, str] = {}
        order: list[str] = []
        results: dict[str, tuple[bool, str]] = {}
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            for item in content if isinstance(content, list) else []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "tool_use" and isinstance(item.get("id"), str):
                    if item["id"] not in calls:
                        order.append(item["id"])
                    calls[item["id"]] = str(item.get("name"))
                elif item.get("type") == "tool_result" and isinstance(item.get("tool_use_id"), str):
                    results[item["tool_use_id"]] = (item.get("is_error") is True, _result_text(item.get("content")))
        for call_id in order:
            name = calls[call_id]
            is_error, text = results.get(call_id, (False, None))
            refused = is_error and text is not None and any(marker in text for marker in REFUSALS)
            if name in allowed and not refused:
                continue
            found.append({"tool": name, "outcome": "refused" if refused else "ran", "tool_use_id": call_id,
                          "file": str(path), "detail": (text or "")[:200] if refused else ""})
    return found
