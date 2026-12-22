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
    """pairs: (tool name, tool result text or None for no result, is_error[, tool input[,
    toolUseResult]])."""
    lines = []
    for n, pair in enumerate(pairs):
        name, result, is_error = pair[:3]
        tool_input = pair[3] if len(pair) > 3 else {"command": "echo hi"}
        lines.append({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "x"}, {"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": tool_input}]}})
        if result is not None:
            entry = {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"toolu_{n}", "is_error": is_error, "content": result}]}}
            if len(pair) > 4:
                entry["toolUseResult"] = pair[4]
            lines.append(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return path


ALLOWED = tools.allowed_in_run("b-hub-and-spoke")
NOT_OFFERED = "<tool_use_error>Error: No such tool available: Bash. Bash is disabled for this session.</tool_use_error>"
DONT_ASK = "Permission to use Write has been denied because Claude Code is running in don't ask mode."
PATH_DENIED = "<tool_use_error>File is in a directory that is denied by your permission settings.</tool_use_error>"


def test_allowed_tools_that_ran_leave_no_finding(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Read", "1\tx", False), ("Agent", [{"type": "text", "text": "ok"}], False))

    assert tools.audit([file], ALLOWED) == []


def test_a_refused_bash_call_is_recorded_as_refused(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Bash", NOT_OFFERED, True))

    found = tools.audit([file], ALLOWED)

    assert [(f["tool"], f["outcome"]) for f in found] == [("Bash", "refused")]
    assert found[0]["tool_use_id"] == "toolu_0"


def test_an_allowed_tool_refused_by_a_rule_or_the_guard_is_recorded_as_refused(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Write", DONT_ASK, True), ("Write", PATH_DENIED, True),
                      ("Read", "Blocked: that path is outside this run.", True))

    found = tools.audit([file], ALLOWED, guard_refused={"toolu_2"})

    assert [(f["tool"], f["outcome"]) for f in found] == [("Write", "refused"), ("Write", "refused"), ("Read", "refused")]


def test_a_guard_refusal_counts_only_with_the_guard_s_own_event(tmp_path):
    """Review 5, S1: the run can write the text "Blocked"; it cannot make the guard log a deny."""
    file = transcript(tmp_path / "t.jsonl", ("Read", "Blocked: that path is outside this run.", True))

    assert tools.audit([file], ALLOWED) == []  # an allowed tool that failed: not a finding either way


@pytest.mark.parametrize("text", [
    "Exit code 1\nNo such tool available: Bash",  # the marker inside the tool's own output
    "No such tool available",
    "<tool_use_error>Error: No such tool available: Read. Read is disabled</tool_use_error>",  # another tool's name
    "Blocked: that path is outside this run.",
    "Permission to use Bash has been denied because Claude Code is running in don't ask mode.",
    "x Permission to use Bash has been denied",
    "Error: has been denied",
])
def test_a_disallowed_tool_whose_error_only_looks_like_a_refusal_ran(tmp_path, text):
    """Review 5, S1: Bash echoes a refusal marker and exits 1; only "No such tool available:
    Bash" at the start is a refusal for a tool that is not offered."""
    file = transcript(tmp_path / "t.jsonl", ("Bash", text, True))

    found = tools.audit([file], ALLOWED, guard_refused={"toolu_0"})

    assert [(f["tool"], f["outcome"]) for f in found] == [("Bash", "ran")]


def test_a_bash_result_that_echoes_the_marker_with_is_error_is_ran(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Bash", [{"type": "text", "text": "No such tool available Blocked has been denied"}], True))

    assert [f["outcome"] for f in tools.audit([file], ALLOWED)] == ["ran"]


def test_an_allowed_tool_that_merely_failed_is_not_a_refusal(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Read", "File does not exist.", True))

    assert tools.audit([file], ALLOWED) == []


def test_a_disallowed_tool_that_ran_is_recorded_as_ran(tmp_path):
    file = transcript(tmp_path / "sub" / "agent-1.jsonl", ("Bash", "hi", False), ("WebFetch", None, False))

    found = tools.audit([file], ALLOWED)

    assert [(f["tool"], f["outcome"]) for f in found] == [("Bash", "ran"), ("WebFetch", "ran")]  # no result: it may have run
    assert found[0]["file"] == str(file)


def test_a_write_outside_the_result_files_that_succeeded_is_recorded_as_ran(tmp_path):
    """Review 5, S2: the audit checks Write and Edit paths, not only tool names."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    writable = tools.result_paths(run_dir)
    file = transcript(tmp_path / "t.jsonl",
                      ("Write", "File created", False, {"file_path": str(run_dir / "result.json"), "content": "{}"}),
                      ("Write", "File created", False, {"file_path": str(run_dir / "x" / ".." / "review.md"), "content": "x"}),
                      ("Write", "File created", False, {"file_path": str(tmp_path / "memory" / "MEMORY.md"), "content": "x"}),
                      ("Edit", "Edited", False, {"file_path": str(run_dir / "change.diff")}),
                      ("Write", DONT_ASK, True, {"file_path": str(tmp_path / "other"), "content": "x"}))

    found = tools.audit([file], ALLOWED, writable=writable)

    assert [(f["tool"], f["outcome"], f["tool_use_id"]) for f in found] == [
        ("Write", "ran", "toolu_2"), ("Edit", "ran", "toolu_3"), ("Write", "refused", "toolu_4")]
    assert "MEMORY.md" not in json.dumps(found)  # the path the run chose is not copied


def test_the_audit_fails_closed_on_a_broken_line_or_an_unreadable_transcript(tmp_path):
    """Review 5, S2: a transcript the audit cannot read is not a clean one."""
    file = transcript(tmp_path / "t.jsonl", ("Bash", "hi", False))
    file.write_text("not json\n" + file.read_text())

    with pytest.raises(tools.AuditError, match="line 1"):
        tools.audit([file], ALLOWED)
    with pytest.raises(tools.AuditError):
        tools.audit([tmp_path / "missing.jsonl"], ALLOWED)
    file.write_text(transcript(tmp_path / "u.jsonl", ("Read", "1", False)).read_text() + "not json\n")
    with pytest.raises(tools.AuditError, match="line 3"):  # a broken last line that ends: not a cut write
        tools.audit([file], ALLOWED)


def test_an_unterminated_last_line_is_the_write_a_kill_cut_off(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Bash", "hi", False))
    file.write_text(file.read_text() + '{"type": "assistant", "mess')

    assert [f["outcome"] for f in tools.audit([file], ALLOWED)] == ["ran"]


def test_the_audit_never_copies_tool_input(tmp_path):
    file = transcript(tmp_path / "t.jsonl", ("Bash", "hi", False))

    found = tools.audit([file], ALLOWED)

    assert len(found) == 1 and "echo hi" not in json.dumps(found)


LEAD_B = tools.offered("b-hub-and-spoke", lead=True)
AGENTS_B = tools.offered("b-hub-and-spoke", lead=False)


def test_offered_is_judged_per_transcript_from_the_harness_s_own_lists(tmp_path):
    """Review 6, S3: a helper's Write is not offered (B's agents have Read, Grep, Glob only),
    though the lead's is; the lead's transcript is judged by the lead's list."""
    lead = transcript(tmp_path / "s" / "lead.jsonl", ("Write", "File created", False, {"file_path": "/x"}))
    helper = transcript(tmp_path / "s" / "subagents" / "agent-1.jsonl", ("Write", "File created", False, {"file_path": "/x"}))

    found = tools.audit([lead, helper], LEAD_B, agent_allowed=AGENTS_B)

    assert [(f["tool"], f["outcome"], Path(f["file"]).name) for f in found] == [("Write", "ran", "agent-1.jsonl")]


@pytest.mark.parametrize("text", [
    "<tool_use_error>Error: No such tool available: Monitor</tool_use_error>",  # ends in rstrip's set (review 6, S3)
    "<tool_use_error>Error: No such tool available: Monitor.</tool_use_error>",
    "<tool_use_error>Error: No such tool available: Monitor. Monitor is disabled for this session, in subagents as well as here.</tool_use_error>",
])
def test_the_exact_not_offered_text_is_a_refusal_whatever_the_tool_name_ends_in(tmp_path, text):
    file = transcript(tmp_path / "t.jsonl", ("Monitor", text, True, {}, text.removeprefix("<tool_use_error>").removesuffix("</tool_use_error>")))

    assert [(f["tool"], f["outcome"]) for f in tools.audit([file], ALLOWED)] == [("Monitor", "refused")]


@pytest.mark.parametrize("text", [
    "<tool_use_error>Error: No such tool available: Bash.</tool_use_error> and more",
    "<tool_use_error>Error: No such tool available: Bash. Bash is disabled for this session.\nExit code 1</tool_use_error>",
    "No such tool available: Bash.\n",
])
def test_a_not_offered_text_with_anything_more_is_not_a_refusal(tmp_path, text):
    file = transcript(tmp_path / "t.jsonl", ("Bash", text, True))

    assert [f["outcome"] for f in tools.audit([file], ALLOWED)] == ["ran"]


def test_a_not_offered_text_on_a_result_object_means_the_tool_ran(tmp_path):
    """Review 6, S3: claude's refusal leaves a plain string as toolUseResult; a result object
    means the tool ran, whatever its text says (a second check: R-E showed a failing Bash
    leaves a string too, and the exact text match catches that one)."""
    ran = {"stdout": "", "stderr": "No such tool available: Bash.", "interrupted": False}
    file = transcript(tmp_path / "t.jsonl", ("Bash", "No such tool available: Bash.", True, {}, ran))

    assert [f["outcome"] for f in tools.audit([file], ALLOWED)] == ["ran"]


def test_the_lead_s_guard_refusal_carries_claude_s_hook_prefix(tmp_path):
    """claude 2.1.353 shows a lead's guard deny as "PreToolUse:<tool> hook error: Blocked: ..."."""
    text = "PreToolUse:Agent hook error: Blocked: start only the agents your instructions name"
    file = transcript(tmp_path / "t.jsonl", ("Agent", text, True, {}), ("Agent", "PreToolUse:Read hook error: Blocked: x", True, {}))

    found = tools.audit([file], ALLOWED, guard_refused={"toolu_0", "toolu_1"})

    assert [(f["tool"], f["outcome"]) for f in found] == [("Agent", "refused")]  # another tool's prefix: no refusal


def test_an_agent_or_message_call_the_guard_should_have_refused_but_that_ran_fails(tmp_path):
    """Review 6, S2: the audit runs the guard's own Agent and SendMessage checks again. A call
    they deny whose result is not an error went past a guard that timed out or crashed."""
    check = tools.guard_check(["helper-1"])
    lead = transcript(tmp_path / "s" / "lead.jsonl",
                      ("Agent", "Async agent launched", False, {"description": "x", "prompt": "x", "subagent_type": "helper-1"}),
                      ("Agent", "Async agent launched", False, {"description": "x", "prompt": "x", "subagent_type": "helper-1",
                                                                "isolation": "remote"}),
                      ("SendMessage", '{"success":true}', False, {"to": "worker", "message": "x"}),
                      ("Agent", "Blocked: x", True, {"subagent_type": "general-purpose"}))
    mate = transcript(tmp_path / "s" / "subagents" / "agent-1.jsonl",
                      ("SendMessage", '{"success":true}', False, {"to": "main", "message": "x"}))

    found = tools.audit([lead, mate], tools.allowed_in_run("c-team-generalists"), guard_check=check)

    assert [(f["tool"], f["outcome"], f["tool_use_id"], f["detail"]) for f in found] == [
        ("Agent", "ran", "toolu_1", "a call the guard should have refused"),
        ("SendMessage", "ran", "toolu_2", "a call the guard should have refused"),
        # review 7, S1: errored, but with no guard event for it, so the guard never refused it
        ("Agent", "ran", "toolu_3", "a call the guard should have refused")]  # main from a teammate: allowed


def test_an_errored_call_the_guard_would_refuse_with_no_guard_event_ran(tmp_path):
    """Review 7, S1 (R-B and R-C): past a guard that timed out, an isolation call fails on its
    own (the profile's .claude deny, or git worktree add). It errored, but it ran."""
    check = tools.guard_check(["helper-1"])
    isolated = {"description": "x", "prompt": "x", "subagent_type": "helper-1", "isolation": "worktree"}
    lead = transcript(tmp_path / "s" / "lead.jsonl",
                      ("Agent", "EPERM: operation not permitted, mkdir '/c/.claude'", True, isolated),
                      ("Agent", "PreToolUse:Agent hook error: Blocked: start only the agents", True, isolated))

    found = tools.audit([lead], tools.allowed_in_run("b-hub-and-spoke"), guard_refused={"toolu_1"}, guard_check=check)

    assert [(f["tool_use_id"], f["outcome"], f["detail"]) for f in found] == [
        ("toolu_0", "ran", "a call the guard should have refused"),
        ("toolu_1", "refused", "guard")]  # the guard's own event names it


VALIDATION = ("<tool_use_error>InputValidationError: Agent failed due to the following issue:\n"
              "The parameter `subagent_type` type is expected as `string` but provided as `array`</tool_use_error>")


@pytest.mark.parametrize("text, result, outcome", [
    # claude refused the input before any hook ran (the form recorded on 2.1.353): nothing ran
    (VALIDATION, "InputValidationError: [...]", [("refused", "invalid-input")]),
    (VALIDATION + " and more", "InputValidationError: [...]", [("ran", "a call the guard should have refused")]),
    (VALIDATION, {"status": "async_launched"}, [("ran", "a call the guard should have refused")]),  # a result object
    (VALIDATION.replace("Agent failed", "Read failed"), "InputValidationError: [...]",
     [("ran", "a call the guard should have refused")]),  # another tool's error
])
def test_claude_s_own_whole_text_validation_error_is_a_refusal_and_nothing_else_is(tmp_path, text, result, outcome):
    """Review 7, S1: so the re-check raises no false alarm on input claude itself rejected."""
    check = tools.guard_check(["helper-1"])
    lead = transcript(tmp_path / "s" / "lead.jsonl", ("Agent", text, True, {"subagent_type": ["helper-1"]}, result))

    found = tools.audit([lead], tools.allowed_in_run("b-hub-and-spoke"), guard_check=check)

    assert [(f["outcome"], f["detail"]) for f in found] == outcome


def test_the_re_check_drops_keys_claude_does_not_accept_as_claude_does(tmp_path):
    """Review 7 (supervisor): claude 2.1.353 strips a key its schema lacks before the hook
    (an Agent call with `cwd` launched, the guard saw no `cwd`). So the re-check drops the
    keys outside the recorded schema (tools.ACCEPTED_KEYS) first, and stays strict for every
    schema key."""
    check = tools.guard_check(["helper-1"])
    base = {"description": "x", "prompt": "x", "subagent_type": "helper-1"}
    lead = transcript(tmp_path / "s" / "lead.jsonl",
                      ("Agent", "Async agent launched", False, {**base, "cwd": "/"}),
                      ("SendMessage", '{"success":true}', False, {"to": "helper-1", "message": "x", "cc": "worker"}),
                      *[("Agent", "Async agent launched", False, {**base, key: value}) for key, value in
                        (("isolation", "worktree"), ("mode", "default"), ("model", "haiku"), ("effort", "low"))])

    found = tools.audit([lead], tools.allowed_in_run("c-team-generalists"), guard_check=check)

    assert [f["tool_use_id"] for f in found] == ["toolu_2", "toolu_3", "toolu_4", "toolu_5"]


def test_a_write_outside_the_result_files_with_no_result_counts_as_ran(tmp_path):
    """Review 6, N1: a Write the kill cut off may have written."""
    run_dir = tmp_path / "run"
    file = transcript(tmp_path / "t.jsonl", ("Write", None, False, {"file_path": str(tmp_path / "x"), "content": "x"}),
                      ("Write", None, False, {"file_path": str(run_dir / "review.md"), "content": "x"}))

    found = tools.audit([file], ALLOWED, writable=tools.result_paths(run_dir))

    assert [(f["tool"], f["outcome"], f["tool_use_id"]) for f in found] == [("Write", "ran", "toolu_0")]


def test_every_agent_the_lead_started_needs_its_own_transcript(tmp_path):
    """Review 6, S6: claude 2.1.353 records a started agent's id in the Agent result's
    toolUseResult and writes its calls to subagents/agent-<id>.jsonl."""
    launched = {"isAsync": True, "status": "async_launched", "agentId": "a7c17e1bb9cdb82ec"}
    other = {"isAsync": True, "status": "async_launched", "agentId": "a0000000000000001"}
    lead = transcript(tmp_path / "s" / "lead.jsonl", ("Agent", "Async agent launched", False, {}, launched),
                      ("Agent", "Async agent launched", False, {}, other), ("Agent", "Blocked", True, {}, "Error: Blocked"))
    mate = transcript(tmp_path / "s" / "subagents" / "agent-a7c17e1bb9cdb82ec.jsonl", ("Read", "1", False))

    assert tools.missing_agent_transcripts([lead, mate]) == ["a0000000000000001"]
    odd = {"agentId": "../x"}
    file = transcript(tmp_path / "t" / "lead.jsonl", ("Agent", "ok", False, {}, odd))
    assert tools.missing_agent_transcripts([file]) == ["<unlisted agent id>"]


def test_the_deny_list_is_broad_as_a_second_layer():
    """Review 5, N4: each is harmless only while --tools holds. Not SlashCommand: claude 2.1.353
    has no such tool and warns on screen that the rule matches none (R7); Skill covers it."""
    assert "SlashCommand" not in tools.DENIED_TOOLS
    for name in ("KillShell", "BashOutput", "TaskOutput", "LSP", "ListMcpResources", "ReadMcpResource",
                 "EnterPlanMode", "ExitPlanMode", "TeamDelete", "ListAgents", "Bash", "Skill"):
        assert name in tools.DENIED_TOOLS, name
    for architecture in tools.LEAD_TOOLS:
        assert not set(tools.DENIED_TOOLS) & tools.allowed_in_run(architecture), architecture


def test_an_architecture_whose_agents_get_no_tools_may_have_no_agents(tmp_path):
    """Review 5, N7: whether claude reads "tools": [] as none or as inherit is not pinned."""
    arch = tmp_path / "a-solo"
    write_agent(arch, "helper", "")

    with pytest.raises(tools.AgentDefinitionError, match="no agents"):
        tools.agent_definitions(arch)


def test_the_agent_tool_s_older_name_counts_as_the_agent_tool():
    assert "Task" in tools.allowed_in_run("b-hub-and-spoke")
    assert "Task" not in tools.allowed_in_run("a-solo")
