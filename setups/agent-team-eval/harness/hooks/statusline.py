"""Status line for a run: saves rate-limit readings, free, while the session works (R7).

Claude Code runs this on each new message and every `refreshInterval` seconds, with the
session's state as JSON on stdin. When that JSON has `rate_limits` (subscribers only, after
the first model call), this appends {"ts", "session_id", "rate_limits"} to
<run dir>/quota-snapshots.jsonl, but only when the reading changed. `used_percentage` is
0 to 100; `resets_at` is Unix seconds. It prints a short status line. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

SNAPSHOTS_FILE = "quota-snapshots.jsonl"
_LAST_FILE = ".quota-last.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args(argv)
    run_dir = Path(args.run_dir)

    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        payload = {}
    limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    if isinstance(limits, dict) and limits:
        reading = json.dumps(limits, sort_keys=True)
        last = run_dir / _LAST_FILE
        if not last.exists() or last.read_text() != reading:
            with open(run_dir / SNAPSHOTS_FILE, "a") as out:
                out.write(json.dumps({"ts": time.time(), "session_id": payload.get("session_id"), "rate_limits": limits}) + "\n")
            last.write_text(reading)

    five = (limits or {}).get("five_hour", {}) if isinstance(limits, dict) else {}
    used = five.get("used_percentage") if isinstance(five, dict) else None
    print(f"agent-team-eval run · 5h {used:.0f}%" if isinstance(used, (int, float)) else "agent-team-eval run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
