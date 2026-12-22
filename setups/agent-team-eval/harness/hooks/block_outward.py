"""PreToolUse guard for every tool call in a run (R4 and the answer-leak guard).

Claude Code runs this for every tool call (matcher "*") with the hook event as JSON on
stdin. It denies, by printing a PreToolUse `deny` decision, and appends a `blocked` event
to <run dir>/events.jsonl for each deny:

  outward-write  git push (also through `git -c alias.x=...push`, `git config alias...push`
                 or a shell alias); gh pr comment|review|edit|...; gh issue comment|...;
                 gh api with a write method (-X/--method POST|PUT|PATCH|DELETE) or fields
  answer-leak    every other gh call, any text naming github.com, and git network commands
                 (fetch, pull, clone, ls-remote, remote add|set-url): real tasks were
                 reviewed on GitHub, so the answer is there
  side-effect    the incumbent skills' review-record and board-task scripts
  mcp-off        every mcp__* tool
  web-off        WebFetch and WebSearch
  read-guard     a path under a --deny root and not under an --allow root: in a file tool's
                 path, or in a command. A command is split into words; each word is
                 resolved against the call's cwd (following a leading `cd X &&`), with
                 `..`, `~`, $HOME and symlinks resolved. The whole text is also searched
                 for a denied root. On macOS paths are compared without case.
  protected      Write or Edit on a --protect file (the run's settings.json, events.jsonl)
  agent-scope    an Agent (or Task) call with any key outside AGENT_KEYS (so `isolation`,
                 `model`, `effort` and `mode` are refused: review 6, S1), whose
                 subagent_type is not one of the architecture's --agent names, whose name
                 differs from its subagent_type, or whose team_name is not the run's own
                 team. This also refuses the built-in general-purpose, Explore and fork
                 agents and any owner agent (review 5, B1)
  message-scope  a SendMessage with any key outside MESSAGE_KEYS, or whose `to` is not one
                 of the --agent names, or the lead (LEAD, from a teammate's call only):
                 SendMessage can address other local and cloud sessions of the account
                 (review 5, S4)
  guard-error    input the guard cannot read

Commands are checked in any tool that has a `command` (Bash, Monitor, ...), as written and
with quotes and backslashes removed, so `g"i"t push` is still a push.

The run's own agent-team state (`<--team-root>/session-<first 8 of the session id>`, the
name Claude Code gives a team) stays readable, though --deny covers teams/ and tasks/.

It fails closed where claude lets it (review 6, S2; R-B). The deny is printed before
anything is logged; if logging fails, the import of `events` fails, or the guard itself
fails, it exits 2, which blocks the call even when stdout is not read. Its command in the
run's settings ends in `|| exit 2` (settings.GUARD_FAIL_CLOSED), so a Python that cannot
start, or any other exit but 0, blocks too. claude 2.1.353 lets a call through when a hook
exits 1, prints no decision, or times out (R-B). A timeout cannot be turned into a block, and
nothing stops what the call then does; the finish audit only detects it afterwards, by running
the Agent and SendMessage rules again (tools.guard_check) over every such call that is not an
exact refusal, errored or not (review 7, S1).

This is a best-effort guard built on text matching, not a sandbox: a determined agent can
get around it. Its job is to stop the usual ways a review run reaches outside its checkout.
Config comes from argv, written into the run's settings.json at launch, so an agent that
edits files in the run dir cannot change the rules of the running session.
Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from pathlib import Path

def _events():
    """The sibling events module, imported inside main's guarded block (review 6, S2): an
    import that fails must exit 2, which blocks the call, not 1, which claude lets through."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import events  # noqa: PLC0415  (sibling module; this file runs as a script)

    return events


_WORD = r"""(?:"[^"]*"|'[^']*'|\S+)"""
_START = r"(?<![\w.-])"  # start of a command word: not inside another word or file name
_GIT = _START + r"git(?:\s+(?:-[Cc]\s+" + _WORD + r"|--?[\w-]+(?:=\S+)?))*\s+"
_GIT_PUSH = re.compile(_GIT + r"push\b")
_GIT_NETWORK = re.compile(_GIT + r"(?:fetch|pull|clone|ls-remote|remote\s+(?:add|set-url))\b")
_GH = re.compile(_START + r"gh(?=[\s);`|&]|$)")
_GIT_ALIAS = re.compile(_START + r"git\b[^;&|\n]*?(?:-c\s*|config\s+(?:--?\S+\s+)*)alias\.\S*?(?:=|\s+)[^;&|\n]*\bpush\b")
_SHELL_ALIAS = re.compile(_START + r"alias\s+[^;&|\n]*\bpush\b")
_GH_WRITE = re.compile(
    r"\s+(?:pr\s+(?:comment|review|edit|merge|close|create|ready|reopen)"
    r"|issue\s+(?:comment|create|edit|close|reopen|delete|transfer)"
    r"|release\s+(?:create|edit|delete|upload)"
    r"|repo\s+(?:create|delete|edit|fork))\b"
)
_GH_API = re.compile(r"\s+api\b([^;&|\n]*)")
_API_WRITE = re.compile(
    r"(?:-X\s*|--method[\s=]+)['\"]?(?:POST|PUT|PATCH|DELETE)\b|(?:^|\s)(?:-f|-F|--field|--raw-field|--input)(?:\s|=|$)",
    re.IGNORECASE,
)
_GITHUB_HOST = re.compile(r"github(?:usercontent)?\.com", re.IGNORECASE)
_SIDE_EFFECT_SCRIPTS = ("review_record.py", "intake_write.py", "link_session.py")
_PATH_KEYS = ("file_path", "notebook_path", "path")
_WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
_SEPARATORS = {"&&", "||", ";", "|", "&", "|&", ";;", "(", ")", "$", "`"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_TEAM_ID = re.compile(r"^[A-Za-z0-9-]{1,128}$")
_AGENT_TOOLS = ("Agent", "Task")  # Task: the Agent tool's older name
LEAD = "main"
"""How a teammate addresses the lead in SendMessage (claude 2.1.353: "the main conversation
(background subagents only)"; `team-lead` is not reachable). Allowed only from a teammate's
call, which Claude Code marks with `agent_type` in the hook input: from the lead, `main`
could name another session. Agent ids and `name [ref]` forms are never allowed."""
AGENT_KEYS = ("description", "prompt", "subagent_type", "name", "run_in_background", "team_name")
"""The only keys an Agent call may carry (review 6, S1); team_name only as the run's own team."""
AGENT_KEYS_REFUSED = frozenset({"isolation", "model", "effort", "mode"})
"""Offered by claude 2.1.353 and 2.1.354 (tests/fixtures/tool-schemas-2.1.354.json) and always refused:
isolation runs git or a cloud shell; mode sets a teammate's permission mode; model and effort
would change what an architecture's agents run, which the harness sets in --agents."""
MESSAGE_KEYS = ("to", "message", "summary", "notify_when_idle")
"""The only keys a SendMessage call may carry (review 6, S1)."""
MESSAGE_KEYS_DERIVED = ("type", "recipient", "recipient_kind", "content")
"""Keys claude 2.1.353 adds to a SendMessage input before the hook sees it (R-A): a call with
`to: main, message: m` reaches the hook as `{to, message, summary: m, type: "message",
recipient: main, recipient_kind: main, content: m}`. Each must agree with the keys it comes
from (`recipient` == `to`, `content` == `message`, `recipient_kind` "main" or "name"), so
they can never address anyone `to` does not."""
MESSAGE_KEYS_REFUSED: frozenset[str] = frozenset()
_CASE_BLIND = sys.platform == "darwin"  # macOS file systems ignore case by default

REASONS = {
    "outward-write": "Blocked outward write: this run must not push, post or change anything outside its checkout. "
    "Keep your work in the checkout and the run directory.",
    "answer-leak": "Blocked: GitHub and network git are off in this run. Review the local diff only "
    "(git diff base...review).",
    "side-effect": "Blocked: review records and board tasks are off in this run. Write only result.json "
    "and review.md in the run directory.",
    "mcp-off": "Blocked: MCP tools are off in this run.",
    "web-off": "Blocked: web access is off in this run. Work from the checkout only.",
    "read-guard": "Blocked: that path is outside this run. Read only the checkout and the run directory.",
    "protected": "Blocked: the run's settings and event log belong to the harness. Write only result.json "
    "and review.md in the run directory.",
    "guard-error": "Blocked: the run's guard could not read this tool call.",
    "agent-scope": "Blocked: start only the agents your instructions name, by their agent type (and the same "
    "name), with only description, prompt, subagent_type, name and run_in_background: no isolation, model, "
    "effort or mode.",
    "message-scope": "Blocked: message only your own teammates by name, or (from a teammate) the lead as \"main\".",
}
LOG_FAILED = "Blocked: the run's guard could not write its event log, so it lets no call through."


def check(
    payload: dict,
    *,
    allow: list[str],
    deny: list[str],
    home: str,
    protect: list[str] = (),
    team_roots: list[str] = (),
    agents: list[str] = (),
) -> tuple[str, str] | None:
    """Return (rule, detail) for a call to deny, or None to let it through.

    Roots must already be normalised with `_roots`.
    """
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        return "guard-error", "missing tool_name or tool_input"
    if tool.startswith("mcp__"):
        return "mcp-off", tool
    if tool in ("WebFetch", "WebSearch"):
        return "web-off", str(tool_input.get("url") or tool_input.get("query") or "")
    if tool in _AGENT_TOOLS:
        problem = _agent_problem(tool_input, agents, payload.get("session_id"))
        if problem:
            return "agent-scope", problem
    if tool == "SendMessage":
        problem = _message_problem(tool_input, agents, payload.get("agent_type"))
        if problem:
            return "message-scope", problem
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    allow = allow + _team_dirs(team_roots, payload.get("session_id"))

    if "command" in tool_input or tool == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str):
            return "guard-error", f"{tool} call without a command"
        rule = _check_command(command, cwd=cwd, allow=allow, deny=deny, home=home)
        if rule:
            return rule, command

    candidates = [tool_input.get(key) for key in _PATH_KEYS]
    if tool in _WRITE_TOOLS:
        for value in candidates:
            if isinstance(value, str) and value and _forms(value, cwd=cwd, home=home) & set(protect):
                return "protected", value
    if tool == "Glob":
        pattern = tool_input.get("pattern")
        if isinstance(pattern, str):
            base = tool_input.get("path") if isinstance(tool_input.get("path"), str) else cwd
            candidates.append(os.path.join(_expand(base, home), _expand(pattern, home)))
    for value in candidates:
        if isinstance(value, str) and value and _path_is_guarded(value, cwd=cwd, allow=allow, deny=deny, home=home):
            return "read-guard", value
    return None


def _agent_problem(tool_input: dict, agents, session_id) -> str | None:
    """Why an Agent call is refused, or None. Every key must be in AGENT_KEYS (review 6, S1)."""
    extra = sorted(set(tool_input) - set(AGENT_KEYS))
    if extra:
        return f"key {_short(extra)}"
    kind, name = tool_input.get("subagent_type"), tool_input.get("name")
    if not isinstance(kind, str) or kind not in agents:
        return f"subagent_type {_short(kind)}"
    if name is not None and name != kind:  # a name is its own type: no two agents share a name (N5)
        return f"name {_short(name)}"
    for key in ("description", "prompt"):
        if not isinstance(tool_input.get(key, ""), str):
            return f"{key} is not text"
    if not isinstance(tool_input.get("run_in_background", False), bool):
        return "run_in_background is not true or false"
    team = tool_input.get("team_name")
    own = f"session-{session_id[:8]}" if isinstance(session_id, str) and _TEAM_ID.match(session_id) else None
    if team is not None and (own is None or team != own):
        return f"team_name {_short(team)}"
    return None


_SHUTDOWN_KEYS = {"shutdown_request": {"type", "reason"}, "shutdown_response": {"type", "request_id", "approve", "reason"}}


def _message_problem(tool_input: dict, agents, agent_type) -> str | None:
    """Why a SendMessage call is refused, or None. Every key must be in MESSAGE_KEYS, and `to`
    one of the run's agents, or LEAD from a teammate (review 6, S1)."""
    extra = sorted(set(tool_input) - set(MESSAGE_KEYS) - set(MESSAGE_KEYS_DERIVED))
    if extra:
        return f"key {_short(extra)}"
    to = tool_input.get("to")
    teammate = isinstance(agent_type, str) and agent_type in agents
    if not isinstance(to, str) or not (to in agents or (teammate and to == LEAD)):
        return f"to {_short(to)}"
    message = tool_input.get("message", "")
    shutdown_request = isinstance(message, dict) and message.get("type") == "shutdown_request"
    if shutdown_request and (teammate or to == LEAD or not isinstance(message.get("reason", ""), str)):
        return "shutdown_request only from the lead to a teammate"  # review 7, R-H
    # claude 2.1.353 derives a shutdown_request's `content` from its `reason`, and leaves it
    # out when there is none (R-H); for other messages it is the message itself.
    content = message.get("reason") if shutdown_request else message
    derived = {"recipient": to, "recipient_kind": "main" if to == LEAD else "name", "content": content,
               "type": message.get("type") if isinstance(message, dict) else "message"}
    for key, expected in derived.items():
        if key in tool_input and tool_input[key] != expected:
            return f"{key} {_short(tool_input[key])}"
    if isinstance(message, dict):
        allowed = _SHUTDOWN_KEYS.get(message.get("type"))
        if allowed is None or set(message) - allowed:
            return f"message {_short(sorted(message))}"
    elif not isinstance(message, str):
        return "message is not text"
    if not isinstance(tool_input.get("summary", ""), str):
        return "summary is not text"
    if not isinstance(tool_input.get("notify_when_idle", False), bool):
        return "notify_when_idle is not true or false"
    return None


def _check_command(command: str, *, cwd: str, allow: list[str], deny: list[str], home: str) -> str | None:
    texts = [command]
    bare = re.sub(r"""["'\\]""", "", command)  # g"i"t, 'gh', g\it: what the shell runs
    if bare != command:
        texts.append(bare)
    for text in texts:
        if _GIT_PUSH.search(text) or _GIT_ALIAS.search(text) or _SHELL_ALIAS.search(text):
            return "outward-write"
        for match in _GH.finditer(text):
            rest = text[match.end():]
            if _GH_WRITE.match(rest):
                return "outward-write"
            api = _GH_API.match(rest)
            if api and _API_WRITE.search(api.group(1)):
                return "outward-write"
    for text in texts:
        if _GH.search(text) or _GITHUB_HOST.search(text) or _GIT_NETWORK.search(text):
            return "answer-leak"
        if any(name in text for name in _SIDE_EFFECT_SCRIPTS):
            return "side-effect"
    if _text_names_guarded_path(command, allow=allow, deny=deny, home=home):
        return "read-guard"
    if any(_path_is_guarded(word, cwd=at, allow=allow, deny=deny, home=home) for word, at in _command_paths(command, cwd, home)):
        return "read-guard"
    return None


def _command_paths(command: str, cwd: str, home: str) -> list[tuple[str, str]]:
    """Each word of `command` that could name a file, with the directory it is relative to.

    A naive shell reading: `cd X` changes the directory for the words after it; options
    give their value after `=`; quotes are removed by the split.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:  # unbalanced quotes: fall back to plain words
        words = command.split()
    found: list[tuple[str, str]] = []
    after_cd = False
    for raw in words:
        word = raw.strip("`")
        if not word or word in _SEPARATORS or set(word) <= set("();<>|&$`"):
            after_cd = False
            continue
        if word.startswith("-"):
            if "=" not in word:
                continue
            word = word.split("=", 1)[1]
        elif _ASSIGNMENT.match(word):
            word = word.split("=", 1)[1]
        if not word:
            continue
        found.append((word, cwd))
        if after_cd:
            cwd = os.path.join(cwd, _expand(word, home))
            after_cd = False
        elif raw == "cd":
            after_cd = True
    return found


def _short(value) -> str:
    """A run-chosen value for the event log: JSON, at most 80 characters."""
    return json.dumps(value)[:80]


def _team_dirs(team_roots: list[str], session_id) -> list[str]:
    """The run's own team dirs: Claude Code names a team `session-<first 8 of the lead's id>`."""
    if not isinstance(session_id, str) or not _TEAM_ID.match(session_id):
        return []
    return _roots([os.path.join(root, f"session-{session_id[:8]}") for root in team_roots])


def _expand(text: str, home: str) -> str:
    text = text.replace("${HOME}", home).replace("$HOME", home)
    return re.sub(r"(?<![\w~/.-])~(?=/|\s|$)", lambda _: home, text)


def _fold(path: str) -> str:
    return path.casefold() if _CASE_BLIND else path


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _forms(value: str, *, cwd: str, home: str) -> set[str]:
    """The path as written (made absolute against cwd) and with `..` and symlinks resolved."""
    path = os.path.normpath(os.path.join(cwd, _expand(value, home)))
    return {_fold(path), _fold(os.path.realpath(path))}


def _path_is_guarded(value: str, *, cwd: str, allow: list[str], deny: list[str], home: str) -> bool:
    """Guarded if either form is under a denied root and not under an allowed one."""
    for form in _forms(value, cwd=cwd, home=home):
        if any(_within(form, root) for root in deny) and not any(_within(form, root) for root in allow):
            return True
    return False


def _text_names_guarded_path(command: str, *, allow: list[str], deny: list[str], home: str) -> bool:
    text = _fold(_expand(re.sub(r"""["'\\]""", "", command), home))
    for root in deny:
        root = root.rstrip("/")
        for match in re.finditer(re.escape(root) + r"(?=[/\s;|&)<>`]|$)", text):
            if not any(
                re.match(re.escape(a.rstrip("/")) + r"(?=[/\s;|&)<>`]|$)", text[match.start():]) for a in allow
            ):
                return True
    return False


def _roots(values: list[str]) -> list[str]:
    """Each root as given and with symlinks resolved, so /tmp and /private/tmp both match."""
    out: list[str] = []
    for value in values:
        for form in (os.path.normpath(value), os.path.realpath(value)):
            if _fold(form) not in out:
                out.append(_fold(form))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--allow", action="append", default=[], help="a root the run may use (repeatable)")
    parser.add_argument("--deny", action="append", default=[], help="a root the run may not touch (repeatable)")
    parser.add_argument("--protect", action="append", default=[], help="a file no Write or Edit may touch (repeatable)")
    parser.add_argument("--team-root", action="append", default=[], help="a teams/ or tasks/ dir of the login (repeatable)")
    parser.add_argument("--agent", action="append", default=[], help="an agent the run may start and message (repeatable)")
    parser.add_argument("--home", default=str(Path.home()))
    args = parser.parse_args(argv)

    payload: dict = {}
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            payload = {}
            raise ValueError("hook input is not a JSON object")
        verdict = check(
            payload,
            allow=_roots(args.allow),
            deny=_roots(args.deny),
            home=args.home,
            protect=_roots(args.protect),
            team_roots=args.team_root,
            agents=args.agent,
        )
    except Exception as exc:  # fail closed: a guard bug must not let a call through
        verdict = ("guard-error", f"{type(exc).__name__}: {exc}")

    try:
        if verdict is not None:  # the decision goes out before anything else that can fail
            json.dump(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": REASONS[verdict[0]],
                    }
                },
                sys.stdout,
            )
            sys.stdout.flush()
        events = _events()
        events.note_session(args.run_dir, payload)
        events.touch_activity(args.run_dir, payload.get("session_id"))
        if verdict is not None:
            rule, detail = verdict
            events.append(
                args.run_dir,
                {
                    "kind": "blocked",
                    "rule": rule,
                    "tool": payload.get("tool_name"),
                    "detail": detail[:500],
                    "session_id": payload.get("session_id"),
                    # the audit counts a "Blocked" result as refused only with this id (review 5, S1)
                    "tool_use_id": payload.get("tool_use_id") if isinstance(payload.get("tool_use_id"), str) else None,
                },
            )
    except BaseException as exc:  # exit 2 blocks the call; Claude reads stderr
        reason = REASONS[verdict[0]] if verdict is not None else LOG_FAILED
        try:
            print(f"{reason} ({type(exc).__name__}: {exc})", file=sys.stderr)
        finally:
            return 2  # noqa: B012 - whatever happens, the call is blocked
    return 0


if __name__ == "__main__":
    sys.exit(main())
