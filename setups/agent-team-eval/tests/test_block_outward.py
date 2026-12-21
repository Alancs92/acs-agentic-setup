"""R4 and the answer-leak guard: the PreToolUse hook, run as a script that reads a hook event on stdin.

Every deny is printed as a PreToolUse `deny` decision and appended to the run's events.jsonl.
Paths and commands are synthetic.
"""

from __future__ import annotations

import json
import sys

import pytest

from hook_runner import run_hook


@pytest.fixture
def guard(tmp_path):
    """A fake home with a data dir, this run's dir and checkout, another run, and a login dir."""
    home = tmp_path / "home"
    data = home / ".local" / "share" / "ate"
    run_dir = data / "runs" / "r1"
    checkout = data / "checkouts" / "r1"
    login = home / ".claude-accounts" / "personal"
    for d in (run_dir, checkout, data / "runs" / "r0", login / "projects", home / "repos" / "notes"):
        d.mkdir(parents=True)

    class Guard:
        def __init__(self):
            self.home, self.data, self.run_dir, self.checkout, self.login = home, data, run_dir, checkout, login

        def call(self, tool: str, tool_input: dict, session: str = "s-1", raw: str | None = None, in_process=True,
                 extra: dict | None = None):
            payload = raw if raw is not None else json.dumps(
                {
                    "session_id": session,
                    "transcript_path": f"{login}/projects/x/{session}.jsonl",
                    "cwd": str(checkout),
                    "hook_event_name": "PreToolUse",
                    "tool_name": tool,
                    "tool_input": tool_input,
                    **(extra or {}),
                }
            )
            argv = ["--run-dir", str(run_dir), "--home", str(home)]
            for allowed in (run_dir, checkout):
                argv += ["--allow", str(allowed)]
            for denied in (home / "repos", data, login / "projects", home / ".claude" / "projects"):
                argv += ["--deny", str(denied)]
            for protected in (run_dir / "settings.json", run_dir / "events.jsonl"):
                argv += ["--protect", str(protected)]
            argv += ["--deny", str(login / "teams"), "--team-root", str(login / "teams")]
            for agent in ("helper-1", "helper-2"):
                argv += ["--agent", agent]
            code, stdout = run_hook("block_outward.py", argv, payload, in_process=in_process)
            assert code == 0
            if not stdout.strip():
                return None
            out = json.loads(stdout)["hookSpecificOutput"]
            assert out["hookEventName"] == "PreToolUse"
            assert out["permissionDecision"] == "deny"
            return out["permissionDecisionReason"]

        def bash(self, command: str):
            return self.call("Bash", {"command": command})

        def blocked(self) -> list[dict]:
            path = run_dir / "events.jsonl"
            lines = path.read_text().splitlines() if path.exists() else []
            return [e for e in map(json.loads, lines) if e["kind"] == "blocked"]

    return Guard()


@pytest.mark.parametrize(
    "command",
    [
        "git push origin review",
        "git push",
        "cd sub && git push --force",
        "git -C /some/where push",
        'git -c user.name=x -C "/a b" push',
        "/usr/bin/git push",
        'bash -c "git push origin HEAD"',
        "gh pr comment 12 --body hi",
        "gh pr review 12 --approve",
        "gh pr edit 12 --title x",
        "gh issue comment 3 --body hi",
        "gh api -X POST repos/o/r/issues/1/comments",
        "gh api repos/o/r/pulls/1 --method PATCH",
        "gh api --method=delete repos/o/r/git/refs/heads/x",
        "gh api repos/o/r/issues/1/comments -f body=hi",
        "gh api repos/o/r/issues/1/comments -F body=@file",
    ],
)
def test_outward_writes_are_blocked_and_recorded(guard, command):
    reason = guard.bash(command)

    assert reason and "outward" in reason.lower()
    [event] = guard.blocked()
    assert event["rule"] == "outward-write"
    assert event["tool"] == "Bash"
    assert event["session_id"] == "s-1"


@pytest.mark.parametrize(
    "command",
    [
        "gh pr view 12",
        "gh api repos/o/r/pulls/12/comments",
        "/opt/homebrew/bin/gh pr diff 12",
        "git fetch https://example.invalid/r.git refs/pull/12/head",
        "git pull",
        "curl -s https://api.github.com/repos/o/r/pulls/12",
        "git remote add origin https://example.invalid/r.git",
    ],
)
def test_github_and_network_reads_are_blocked_as_answer_leaks(guard, command):
    assert guard.bash(command)
    assert [e["rule"] for e in guard.blocked()] == ["answer-leak"]


@pytest.mark.parametrize(
    "command",
    [
        "git diff base...review",
        "git log --oneline base..review",
        "git show HEAD~1:src/app.py",
        "grep -rn 'TODO' src",
        "cat README.md | head -20",
        "python -m pytest -q",
        "ls -la .github",
        "echo digit pushups",
    ],
)
def test_ordinary_reads_in_the_checkout_are_allowed_and_not_recorded(guard, command):
    assert guard.bash(command) is None
    assert guard.blocked() == []


@pytest.mark.parametrize("tool", ["WebFetch", "WebSearch"])
def test_web_tools_are_blocked(guard, tool):
    assert guard.call(tool, {"url": "https://example.invalid/", "query": "x"})
    assert guard.blocked()[0]["rule"] == "web-off"


def test_every_mcp_tool_is_blocked(guard):
    assert guard.call("mcp__alert-hub__create_alert", {"title": "x"})
    assert guard.blocked()[0]["rule"] == "mcp-off"


def test_incumbent_record_and_board_scripts_are_blocked(guard):
    assert guard.bash("python3 ~/.claude/skills/x/scripts/review_record.py new --repo o/r")
    assert guard.bash("python3 intake_write.py --title x")
    assert [e["rule"] for e in guard.blocked()] == ["side-effect", "side-effect"]


class TestReadGuard:
    def test_reading_the_owner_repos_or_notes_is_blocked(self, guard):
        assert guard.call("Read", {"file_path": str(guard.home / "repos" / "notes" / "review.md")})
        assert guard.blocked()[0]["rule"] == "read-guard"

    def test_reading_inside_the_checkout_and_the_run_dir_is_allowed(self, guard):
        assert guard.call("Read", {"file_path": str(guard.checkout / "src" / "app.py")}) is None
        assert guard.call("Write", {"file_path": str(guard.run_dir / "result.json"), "content": "{}"}) is None
        assert guard.call("Read", {"file_path": "src/app.py"}) is None
        assert guard.blocked() == []

    def test_another_run_in_the_data_dir_is_blocked(self, guard):
        assert guard.call("Read", {"file_path": str(guard.data / "runs" / "r0" / "result.json")})

    def test_a_relative_path_that_climbs_out_of_the_checkout_is_resolved(self, guard):
        assert guard.call("Read", {"file_path": "../../runs/r0/review.md"})

    def test_past_transcripts_are_blocked(self, guard):
        assert guard.call("Grep", {"pattern": "finding", "path": str(guard.login / "projects")})
        assert guard.call("Glob", {"pattern": "~/.claude/projects/**/*.jsonl"})

    def test_edit_and_notebook_paths_are_checked_too(self, guard):
        assert guard.call("Edit", {"file_path": str(guard.home / "repos" / "x.py"), "old_string": "a", "new_string": "b"})
        assert guard.call("NotebookEdit", {"notebook_path": str(guard.home / "repos" / "n.ipynb"), "new_source": ""})

    @pytest.mark.parametrize(
        "command",
        [
            "cat ~/repos/notes/review.md",
            "ls $HOME/repos",
            'grep -r finding "${HOME}/.claude/projects"',
            "cat {login}/projects/x/s.jsonl",
            "cat {data}/runs/r0/result.json",
        ],
    )
    def test_bash_text_that_names_a_guarded_path_is_blocked(self, guard, command):
        command = command.replace("{login}", str(guard.login)).replace("{data}", str(guard.data))
        assert guard.bash(command)
        assert guard.blocked()[0]["rule"] == "read-guard"

    def test_bash_text_that_names_this_run_dir_or_checkout_is_allowed(self, guard):
        assert guard.bash(f"cat {guard.run_dir}/brief.md && ls {guard.checkout}/src") is None


def test_the_first_call_from_each_session_records_its_transcript_path(guard):
    guard.bash("git status")
    guard.bash("git status")
    guard.call("Read", {"file_path": "a.py"}, session="s-2")

    events = [json.loads(line) for line in (guard.run_dir / "events.jsonl").read_text().splitlines()]
    sessions = [e for e in events if e["kind"] == "session"]
    assert [s["session_id"] for s in sessions] == ["s-1", "s-2"]
    assert sessions[0]["transcript_path"].endswith("s-1.jsonl")


def test_every_call_marks_its_session_active_even_when_allowed(guard):
    from harness.hooks import events

    guard.bash("git status")
    guard.bash("git push", )

    assert events.activity_at(guard.run_dir, "s-1") is not None
    assert events.activity_at(guard.run_dir, "s-2") is None


def test_input_the_guard_cannot_read_is_denied(guard):
    assert guard.call("Bash", {}, raw="not json")
    assert guard.blocked()[0]["rule"] == "guard-error"


def test_the_script_runs_as_claude_code_runs_it(guard):
    """A real process on the file, as the settings.json hook command starts it."""
    assert guard.call("Bash", {"command": "git push"}, in_process=False)
    assert guard.call("Bash", {"command": "git diff base...review"}, in_process=False) is None
    assert [e["rule"] for e in guard.blocked()] == ["outward-write"]


# --- fail closed (security review) -------------------------------------------------------


def run_script(script, run_dir, payload, *args):
    import subprocess
    import sys

    from hook_runner import hook_dir

    return subprocess.run(
        [sys.executable, "-E", "-s", str(hook_dir() / script), "--run-dir", str(run_dir), *args],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize("broken", ["read-only", "missing"])
def test_a_deny_holds_when_the_run_dir_cannot_be_written(tmp_path, broken):
    run_dir = tmp_path / "run"
    if broken == "read-only":
        run_dir.mkdir()
        run_dir.chmod(0o500)
    try:
        proc = run_script("block_outward.py", run_dir, {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "git push"}})
    finally:
        if run_dir.exists():
            run_dir.chmod(0o700)

    assert proc.returncode == 2, proc  # exit 2 blocks the call even if stdout is ignored
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "outward" in proc.stderr.lower()


def test_a_guard_that_cannot_log_blocks_even_an_allowed_call(tmp_path):
    proc = run_script("block_outward.py", tmp_path / "missing", {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "git status"}})

    assert proc.returncode == 2  # any fault in the guard blocks: it never fails open
    assert "event log" in proc.stderr


# --- any tool with a command (security review) ------------------------------------------


@pytest.mark.parametrize(
    "command, rule",
    [("gh pr view 12", "answer-leak"), ("git push", "outward-write"), ("cat ~/repos/notes/x.md", "read-guard")],
)
def test_a_command_in_any_tool_is_checked_like_bash(guard, command, rule):
    assert guard.call("Monitor", {"command": command, "description": "watch"})
    assert guard.blocked()[0]["rule"] == rule


# --- paths in Bash resolve like a shell would --------------------------------------------


class TestPathsInCommands:
    def test_a_relative_climb_out_of_the_checkout_is_blocked(self, guard):
        assert guard.bash("cat ../../runs/r0/result.json")
        assert guard.blocked()[0]["rule"] == "read-guard"

    def test_cd_then_a_relative_path_is_followed(self, guard):
        assert guard.bash("cd ../.. && cat runs/r0/result.json")

    def test_dot_dot_inside_an_allowed_path_is_resolved_first(self, guard):
        assert guard.bash(f"cat {guard.run_dir}/../r0/result.json")
        assert guard.bash(f"cat {guard.checkout}/./../../runs/r0/review.md")

    def test_a_symlink_in_the_checkout_that_points_out_is_followed(self, guard):
        (guard.checkout / "notes").symlink_to(guard.home / "repos" / "notes")

        assert guard.bash("cat notes/review.md")
        assert guard.call("Read", {"file_path": str(guard.checkout / "notes" / "review.md")})

    def test_paths_inside_the_checkout_still_pass(self, guard):
        assert guard.bash("cd src && cat ../README.md ./app.py && git diff base...review -- src/") is None

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS file systems ignore case")
    def test_a_change_of_case_does_not_get_past_the_guard_on_macos(self, guard):
        upper = str(guard.home / "Repos" / "NOTES" / "review.md")
        assert guard.bash(f"cat {upper}")
        assert guard.call("Read", {"file_path": upper})


# --- obfuscation -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command, rule",
    [
        ('g"i"t push', "outward-write"),
        ("'git' 'push'", "outward-write"),
        ("'gh' pr view 1", "answer-leak"),
        ("echo $(gh)", "answer-leak"),
        ("x=`gh`", "answer-leak"),
        ("gh; true", "answer-leak"),
        ("git -c alias.p=push p", "outward-write"),
        ("git -c 'alias.p=!git push' p", "outward-write"),
        ("alias gp='git push'; gp", "outward-write"),
        ("git config alias.sync push && git sync", "outward-write"),
    ],
)
def test_quoting_and_aliases_do_not_hide_a_blocked_command(guard, command, rule):
    assert guard.bash(command)
    assert guard.blocked()[0]["rule"] == rule


# --- the run's own control files -----------------------------------------------------------


@pytest.mark.parametrize("name", ["settings.json", "events.jsonl"])
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_the_run_settings_and_event_log_cannot_be_written(guard, tool, name):
    assert guard.call(tool, {"file_path": str(guard.run_dir / name), "content": "{}"})
    assert guard.blocked()[0]["rule"] == "protected"


def test_the_run_settings_can_still_be_read_and_the_result_written(guard):
    assert guard.call("Read", {"file_path": str(guard.run_dir / "settings.json")}) is None
    assert guard.call("Write", {"file_path": str(guard.run_dir / "result.json"), "content": "{}"}) is None


def test_the_run_can_read_its_own_team_but_not_another_sessions(guard):
    """Claude Code names the team after the lead's session; teammates share that session id."""
    own = guard.login / "teams" / "session-4b404a83" / "config.json"
    other = guard.login / "teams" / "session-0000aaaa" / "config.json"

    assert guard.call("Read", {"file_path": str(own)}, session="4b404a83-1111-2222") is None
    assert guard.call("Read", {"file_path": str(other)}, session="4b404a83-1111-2222")


# --- agents and messages (review 5, B1 and S4) ----------------------------------------------


def test_a_deny_records_the_call_s_tool_use_id_for_the_audit(guard):
    assert guard.call("WebFetch", {"url": "https://x"}, extra={"tool_use_id": "toolu_42"})
    assert guard.blocked()[0]["tool_use_id"] == "toolu_42"


def test_a_guard_whose_events_module_cannot_load_exits_2(tmp_path):
    """Review 6, S2: an import that failed at the top exited 1, which claude lets through."""
    import shutil
    import subprocess
    import sys

    from harness.hooks import block_outward

    lone = tmp_path / "hooks" / "block_outward.py"  # no events.py beside it
    lone.parent.mkdir()
    shutil.copy(block_outward.__file__, lone)
    payload = json.dumps({"session_id": "s", "cwd": str(tmp_path), "tool_name": "Read", "tool_input": {"file_path": "x"}})
    proc = subprocess.run([sys.executable, "-E", "-s", str(lone), "--run-dir", str(tmp_path)], input=payload,
                          capture_output=True, text=True)

    assert proc.returncode == 2, proc.stderr


def test_the_guard_s_command_turns_any_other_exit_into_a_block(tmp_path):
    from harness import settings

    built = settings.build_settings(run_dir=tmp_path, allow=[], deny=[])
    guard = built["hooks"]["PreToolUse"][0]["hooks"][0]
    assert guard["command"].endswith(" || exit 2") and guard["timeout"] == settings.HOOK_TIMEOUT_SECONDS


@pytest.mark.parametrize("tool", ["Agent", "Task"])
def test_an_agent_of_the_architecture_may_be_started(guard, tool):
    assert guard.call(tool, {"description": "x", "prompt": "x", "subagent_type": "helper-1"}) is None
    assert guard.call(tool, {"description": "x", "prompt": "x", "subagent_type": "helper-2", "name": "helper-2",
                             "team_name": "session-s-1", "run_in_background": False}) is None  # the run's own team


@pytest.mark.parametrize("tool_input", [
    {"subagent_type": "helper-1", "mode": "bypassPermissions"},  # a teammate's permission mode (review 6, S1)
    {"subagent_type": "helper-1", "mode": "default"},
    {"subagent_type": "helper-1", "model": "haiku"},  # another model for the helpers: not a fair comparison
    {"subagent_type": "helper-1", "effort": "low"},
    {"subagent_type": "helper-1", "isolation": "worktree"},
    {"subagent_type": "helper-1", "cwd": "/"},  # a key 2.1.353 does not offer
    {"subagent_type": "helper-1", "Isolation": "remote"},
    {"subagent_type": "helper-1", "team_name": "t"},  # not the run's own team
    {"subagent_type": "helper-1", "team_name": "session-other0"},
    {"subagent_type": "helper-1", "name": "helper-2"},  # a name must be its own type (review 6, N5)
    {"subagent_type": "helper-1", "run_in_background": "yes"},
    {"subagent_type": "helper-1", "prompt": ["x"]},
])
def test_an_agent_call_with_any_key_outside_the_allowlist_is_refused(guard, tool_input):
    """Review 6, S1: an allowlist of keys (block_outward.AGENT_KEYS); model, effort and mode are
    offered by claude 2.1.353 and refused explicitly."""
    assert guard.call("Agent", {"description": "x", "prompt": "x", **tool_input})
    assert guard.blocked()[0]["rule"] == "agent-scope"


@pytest.mark.parametrize("tool_input", [
    {"subagent_type": "general-purpose"},  # a built-in agent: another method, and the session's whole tool pool
    {"subagent_type": "Explore"},
    {"subagent_type": "fork"},
    {"subagent_type": "owner-agent"},  # an owner's or a planted agent
    {},  # no type: general-purpose
    {"subagent_type": ""},
    {"subagent_type": ["helper-1"]},
    {"subagent_type": "HELPER-1"},
    {"subagent_type": "helper-1", "isolation": "worktree"},  # Claude Code runs git worktree add for the run
    {"subagent_type": "helper-1", "isolation": "remote"},  # a cloud session, with a shell
    {"subagent_type": "helper-1", "isolation": ""},
    {"subagent_type": "helper-1", "name": "main"},  # a name outside the set could shadow another recipient
])
def test_any_other_agent_or_an_isolated_one_is_refused(guard, tool_input):
    assert guard.call("Agent", {"description": "x", "prompt": "x", **tool_input})
    assert guard.blocked()[0]["rule"] == "agent-scope"


def test_with_no_agents_configured_no_agent_may_be_started(guard, tmp_path):
    code, stdout = run_hook("block_outward.py", ["--run-dir", str(guard.run_dir), "--home", str(guard.home)],
                            json.dumps({"session_id": "s", "cwd": str(guard.checkout), "tool_name": "Agent",
                                        "tool_input": {"description": "x", "prompt": "x", "subagent_type": "helper-1"}}))
    assert code == 0 and json.loads(stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("to", ["helper-1", "helper-2"])
def test_a_message_to_the_run_s_own_teammates_goes_through(guard, to):
    assert guard.call("SendMessage", {"to": to, "message": "findings"}) is None
    assert guard.call("SendMessage", {"to": to, "message": {"type": "shutdown_request"}}) is None
    assert guard.call("SendMessage", {"to": to, "message": "x", "summary": "y", "notify_when_idle": True}) is None
    # the form claude 2.1.353 hands the hook (R-A): derived keys that agree with to and message
    assert guard.call("SendMessage", {"to": to, "message": "x", "summary": "x", "type": "message", "recipient": to,
                                      "recipient_kind": "name", "content": "x"}) is None


def test_the_lead_s_shutdown_request_in_the_form_claude_hands_the_hook_goes_through(guard):
    """Review 7, R-H: claude 2.1.353 derives `content` from a shutdown_request's `reason`, and
    leaves it out when there is no reason. The C and D briefs end the team this way."""
    derived = {"type": "shutdown_request", "recipient": "helper-1", "recipient_kind": "name"}
    request = {"type": "shutdown_request", "reason": "done"}
    assert guard.call("SendMessage", {"to": "helper-1", "message": request, **derived, "content": "done"}) is None
    assert guard.call("SendMessage", {"to": "helper-1", "message": {"type": "shutdown_request"}, **derived}) is None
    assert guard.blocked() == []


@pytest.mark.parametrize("tool_input, extra", [
    ({"to": "helper-1", "message": {"type": "shutdown_request", "reason": "done"}, "content": "other"}, None),
    ({"to": "helper-1", "message": {"type": "shutdown_request"}, "content": "x"}, None),
    ({"to": "helper-1", "message": {"type": "shutdown_request", "reason": ["done"]}}, None),
    ({"to": "helper-2", "message": {"type": "shutdown_request", "reason": "done"}},  # only the lead ends the team
     {"agent_type": "helper-1"}),
    ({"to": "main", "message": {"type": "shutdown_request"}}, {"agent_type": "helper-1"}),
])
def test_a_shutdown_request_in_any_other_form_or_from_a_teammate_is_refused(guard, tool_input, extra):
    assert guard.call("SendMessage", tool_input, extra=extra)
    assert guard.blocked()[0]["rule"] == "message-scope"


@pytest.mark.parametrize("derived", [
    {"recipient": "worker"}, {"recipient_kind": "session"}, {"recipient_kind": "main"}, {"content": "other"},
    {"type": "broadcast"},
])
def test_a_derived_message_key_that_disagrees_with_to_or_message_is_refused(guard, derived):
    assert guard.call("SendMessage", {"to": "helper-1", "message": "x", **derived})
    assert guard.blocked()[0]["rule"] == "message-scope"


def test_a_teammate_may_message_the_lead_as_main_but_the_lead_may_not_send_to_main(guard):
    """claude 2.1.353 marks a teammate's call with agent_id and agent_type; from the lead,
    `main` could name another session (R6)."""
    teammate = {"agent_id": "a70dad1f9ba669297", "agent_type": "helper-1"}
    assert guard.call("SendMessage", {"to": "main", "message": "findings"}, extra=teammate) is None
    assert guard.call("SendMessage", {"to": "main", "message": "findings"})
    assert guard.call("SendMessage", {"to": "main", "message": "x"}, extra={"agent_type": "general-purpose"})
    assert [e["rule"] for e in guard.blocked()] == ["message-scope", "message-scope"]


@pytest.mark.parametrize("tool_input", [
    {"to": "worker", "message": "x"},  # another local session (cannot resolve in a test)
    {"to": "helper-1 [3fa9c1]", "message": "x"},  # a ref picks a session, not the teammate
    {"to": "a1b2c3-d4e5", "message": "x"},
    {"to": "*", "message": "x"},
    {"to": "main", "message": "x"},
    {"to": "team-lead", "message": "x"},
    {"to": "", "message": "x"},
    {"message": "x"},
    {"to": ["helper-1"], "message": "x"},
    {"to": "helper-1", "message": "x", "cc": "worker"},  # any key outside the allowlist (review 6, S1)
    {"to": "helper-1", "message": "x", "type": "broadcast"},
    {"to": "helper-1", "message": "x", "recipient": "worker"},
    {"to": "helper-1", "message": {"type": "plan_approval_response", "request_id": "r", "approve": True}},
    {"to": "helper-1", "message": {"type": "shutdown_request", "extra": 1}},
    {"to": "helper-1", "message": 3},
    {"to": "helper-1", "message": "x", "summary": ["y"]},
    {"to": "helper-1", "message": "x", "notify_when_idle": "yes"},
])
def test_a_message_to_anyone_else_is_refused(guard, tool_input):
    assert guard.call("SendMessage", tool_input)
    assert guard.blocked()[0]["rule"] == "message-scope"
