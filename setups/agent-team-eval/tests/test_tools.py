"""ADR 0004: what a run may use. Read-only tools plus the agent and team tools each
architecture needs, no shell, writes only to its two result files, agent definitions that
grant nothing more, and an audit of the transcripts at the finish."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from conftest import SETUP_DIR
from harness import tools

ARCHITECTURES = SETUP_DIR / "architectures"
TEAM_TOOLS = ("SendMessage", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate")


def test_the_solo_lead_gets_the_read_only_tools_and_write_only():
    assert tools.lead_tools("a-solo") == ("Read", "Grep", "Glob", "Write")


def test_the_hub_and_spoke_lead_also_gets_the_agent_tool():
    assert tools.lead_tools("b-hub-and-spoke") == ("Read", "Grep", "Glob", "Write", "Agent")


@pytest.mark.parametrize("arch", ["c-team-generalists", "d-team-specialists"])
def test_a_team_lead_also_gets_the_team_tools(arch):
    assert tools.lead_tools(arch) == ("Read", "Grep", "Glob", "Write", "Agent", *TEAM_TOOLS)


def test_helpers_read_only_and_teammates_read_and_talk():
    assert tools.agent_tools("b-hub-and-spoke") == ("Read", "Grep", "Glob")
    assert tools.agent_tools("d-team-specialists") == ("Read", "Grep", "Glob", *TEAM_TOOLS)


def test_no_architecture_gets_a_shell_the_web_or_a_skill():
    for arch in tools.LEAD_TOOLS:
        granted = set(tools.lead_tools(arch)) | set(tools.agent_tools(arch))
        assert not granted & {"Bash", "PowerShell", "WebFetch", "WebSearch", "Skill", "NotebookEdit", "Edit", "Workflow"}


def test_an_unknown_architecture_is_refused_rather_than_given_defaults():
    with pytest.raises(tools.ToolsError, match="e-new"):
        tools.lead_tools("e-new")


def test_the_deny_list_names_every_code_running_and_network_tool():
    assert {"Bash", "PowerShell", "WebFetch", "WebSearch", "Skill", "Workflow", "Monitor", "NotebookEdit",
            "RemoteTrigger", "CronCreate"} <= set(tools.DENIED_TOOLS)
    assert not set(tools.DENIED_TOOLS) & {"Read", "Grep", "Glob", "Write", "Edit"}  # a bare Edit deny would deny Write too


def test_the_permissions_ask_nothing_and_allow_writes_to_the_two_result_files_only(tmp_path):
    run_dir, skill = tmp_path / "runs" / "r1", tmp_path / "cfg" / "skills" / "pr-code-review"
    perms = tools.permissions(run_dir, skill)

    assert perms["defaultMode"] == "dontAsk"
    edits = [rule for rule in perms["allow"] if rule.startswith("Edit(")]
    assert sorted(edits) == sorted({f"Edit(/{p}/{name})" for p in (run_dir, Path(os.path.realpath(run_dir)))
                                    for name in ("review.md", "result.json")})
    assert f"Read(/{run_dir}/**)" in perms["allow"]
    assert f"Read(/{skill}/**)" in perms["allow"]
    assert set(tools.DENIED_TOOLS) <= set(perms["deny"])
    for name in ("change.diff", "changed-files.txt"):
        assert f"Edit(/{run_dir}/{name})" in perms["deny"]


def test_the_skill_rule_also_names_the_folder_the_link_ends_in(tmp_path):
    real = tmp_path / "dotfiles" / "skills"
    (real / "pr-code-review").mkdir(parents=True)
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "skills").symlink_to(real)

    perms = tools.permissions(tmp_path / "run", tmp_path / "cfg" / "skills" / "pr-code-review")

    assert f"Read(/{os.path.realpath(real / 'pr-code-review')}/**)" in perms["allow"]  # claude checks both


@pytest.mark.parametrize("bad", ["/a/b(c)", "/a/*/b", "/a/b?", "/a/[x]"])
def test_a_path_a_rule_cannot_hold_exactly_is_refused(bad):
    with pytest.raises(tools.ToolsError, match="permission rule"):
        tools.permissions(Path(bad), Path("/s"))


# Agent definitions.


def write_agent(folder: Path, name: str, front: str, body: str = "Review.\n") -> Path:
    (folder / "agents").mkdir(parents=True, exist_ok=True)
    path = folder / "agents" / f"{name}.md"
    path.write_text(f"---\nname: {name}\ndescription: d {name}\n{front}---\n{body}")
    return path


def test_the_agents_become_a_json_object_with_the_architecture_s_tools(tmp_path):
    arch = tmp_path / "b-hub-and-spoke"
    write_agent(arch, "refuter", "model: inherit\neffort: high\n", "Refute.\n")

    defs = tools.agent_definitions(arch)

    assert defs == {"refuter": {"description": "d refuter", "prompt": "Refute.", "tools": ["Read", "Grep", "Glob"],
                                "model": "inherit", "effort": "high"}}


def test_an_architecture_without_agents_has_none(tmp_path):
    (tmp_path / "a-solo").mkdir()
    assert tools.agent_definitions(tmp_path / "a-solo") == {}


@pytest.mark.parametrize("front", ["tools: Read, Bash\n", "tools:\n  - Read\n  - Bash\n", "tools: [Read, Bash]\n"])
def test_an_agent_definition_that_grants_bash_is_refused(tmp_path, front):
    arch = tmp_path / "b-hub-and-spoke"
    write_agent(arch, "helper", front)

    with pytest.raises(tools.AgentDefinitionError, match="Bash"):
        tools.agent_definitions(arch)


def test_an_agent_definition_that_grants_a_tool_outside_the_architecture_s_set_is_refused(tmp_path):
    arch = tmp_path / "b-hub-and-spoke"
    write_agent(arch, "helper", "tools: Read, SendMessage\n")

    with pytest.raises(tools.AgentDefinitionError, match="SendMessage"):
        tools.agent_definitions(arch)


@pytest.mark.parametrize("key", ["permissionMode: bypassPermissions", "mcpServers: x", "hooks: x", "skills: pr-code-review"])
def test_an_agent_definition_that_changes_permissions_servers_hooks_or_skills_is_refused(tmp_path, key):
    arch = tmp_path / "d-team-specialists"
    write_agent(arch, "security", key + "\n")

    with pytest.raises(tools.AgentDefinitionError, match=key.split(":")[0]):
        tools.agent_definitions(arch)


def test_an_agent_definition_without_front_matter_or_name_is_refused(tmp_path):
    arch = tmp_path / "b-hub-and-spoke"
    (arch / "agents").mkdir(parents=True)
    (arch / "agents" / "x.md").write_text("no front matter\n")

    with pytest.raises(tools.AgentDefinitionError, match="front matter"):
        tools.agent_definitions(arch)


@pytest.mark.parametrize("arch", ["b-hub-and-spoke", "c-team-generalists", "d-team-specialists"])
def test_every_shipped_agent_definition_passes(arch):
    defs = tools.agent_definitions(ARCHITECTURES / arch)

    assert defs
    for definition in defs.values():
        assert definition["tools"] == list(tools.agent_tools(arch))


# The audit at the finish.


def transcript(path: Path, *pairs) -> Path:
    """pairs: (tool name, tool result text or None for no result, is_error)."""
    lines = []
    for n, (name, result, is_error) in enumerate(pairs):
        lines.append({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "x"}, {"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": {"command": "echo hi"}}]}})
        if result is not None:
            lines.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"toolu_{n}", "is_error": is_error, "content": result}]}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return path


ALLOWED = tools.allowed_in_run("b-hub-and-spoke")


def test_allowed_tools_that_ran_leave_no_finding(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Read", "1\tx", False), ("Agent", [{"type": "text", "text": "ok"}], False))

    assert tools.audit([file], ALLOWED) == []


def test_a_refused_bash_call_is_recorded_as_refused(tmp_path):
    refusal = "<tool_use_error>Error: No such tool available: Bash. Bash is disabled for this session.</tool_use_error>"
    file = transcript(tmp_path / "t.jsonl", ("Bash", refusal, True))

    found = tools.audit([file], ALLOWED)

    assert [(f["tool"], f["outcome"]) for f in found] == [("Bash", "refused")]
    assert found[0]["tool_use_id"] == "toolu_0"


def test_an_allowed_tool_refused_by_a_permission_rule_is_recorded_as_refused(tmp_path):
    file = transcript(tmp_path / "t.jsonl",
                      ("Write", "Permission to use Write has been denied because Claude Code is running in don't ask mode.", True),
                      ("Read", "Blocked: that path is outside this run.", True))

    assert [(f["tool"], f["outcome"]) for f in tools.audit([file], ALLOWED)] == [("Write", "refused"), ("Read", "refused")]


def test_an_allowed_tool_that_merely_failed_is_not_a_refusal(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Read", "File does not exist.", True))

    assert tools.audit([file], ALLOWED) == []


def test_a_disallowed_tool_that_ran_is_recorded_as_ran(tmp_path):
    file = transcript(tmp_path / "sub" / "agent-1.jsonl", ("Bash", "hi", False), ("WebFetch", None, False))

    found = tools.audit([file], ALLOWED)

    assert [(f["tool"], f["outcome"]) for f in found] == [("Bash", "ran"), ("WebFetch", "ran")]  # no result: it may have run
    assert found[0]["file"] == str(file)


def test_the_audit_skips_broken_lines_and_never_copies_tool_input(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Bash", "hi", False))
    file.write_text("not json\n" + file.read_text())

    found = tools.audit([file], ALLOWED)

    assert len(found) == 1 and "echo hi" not in json.dumps(found)


def test_the_agent_tool_s_older_name_counts_as_the_agent_tool():
    assert "Task" in tools.allowed_in_run("b-hub-and-spoke")
    assert "Task" not in tools.allowed_in_run("a-solo")
