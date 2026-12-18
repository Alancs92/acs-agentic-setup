"""Count interruptions without anyone watching the screen (R2).

One script for four hook events:

  PreToolUse on AskUserQuestion  first time: deny with the auto-reply (Claude reads the
                                 reason) and record an interruption. After that: record
                                 stuck. A question is never ambiguous, so the hook decides.
  Stop                           never blocked; records a `stop` event. A lead in a team
                                 architecture (or with background helpers) ends its turn
                                 while it waits, so a stop alone means nothing. The watcher
                                 decides whether the run sits waiting for a person.
  Notification                   recorded only (`--notification prompt|idle`). The watcher
                                 answers a `prompt` one: Escape, then the auto-reply.
  UserPromptSubmit               marks the session active (the run started, or a reply landed).

Interruptions share one count (`events.count_interruption`, also used by the watcher),
kept in <run dir>/events.jsonl. A question is denied before anything is logged; if the log
cannot be written the hook exits 2, which still blocks the question. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import events  # noqa: E402  (sibling module; this file runs as a script)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--notification", choices=("prompt", "idle"), default="prompt")
    args = parser.parse_args(argv)

    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    hook = payload.get("hook_event_name")
    session_id = payload.get("session_id")
    run_dir = args.run_dir

    if hook == "PreToolUse":  # the deny goes out before anything that can fail
        json.dump(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": events.AUTO_REPLY,
                }
            },
            sys.stdout,
        )
        sys.stdout.flush()
    try:
        events.note_session(run_dir, payload)
        if hook == "PreToolUse":
            events.touch_activity(run_dir, session_id)
            events.count_interruption(run_dir, "ask", session_id)
        elif hook == "Stop":
            events.append(run_dir, {"kind": "stop", "session_id": session_id})
        elif hook == "Notification":
            message = str(payload.get("message", ""))[:200]
            events.append(run_dir, {"kind": "notification", "type": args.notification, "session_id": session_id, "message": message})
        elif hook == "UserPromptSubmit":
            events.touch_activity(run_dir, session_id)
    except Exception as exc:
        print(f"unattended hook: could not write the run's event log: {type(exc).__name__}: {exc}", file=sys.stderr)
        if hook == "PreToolUse":  # exit 2 still blocks the question; Claude reads stderr
            print(events.AUTO_REPLY, file=sys.stderr)
            return 2
        # Stop, Notification and UserPromptSubmit: exit 2 would block a stop or drop a prompt.
    return 0


if __name__ == "__main__":
    sys.exit(main())
