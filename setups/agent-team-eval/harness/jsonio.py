"""Small JSON and JSON-lines file helpers shared by the harness modules.

`read_json` and `read_jsonl` never raise: a missing, broken or non-object file reads as
empty, so callers decide what an empty answer means. `read_json_strict` raises instead, for
callers that must name the problem. Writes go to a temporary file in the same folder and are
renamed into place, so a reader never sees half a file.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def read_json(path: str | Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def read_json_strict(path: str | Path) -> dict:
    """The JSON object in `path`, for callers that must say why a file cannot be used.
    Raises FileNotFoundError when it is missing and ValueError when it is not a JSON object
    (json.JSONDecodeError, which is a ValueError, says where it broke)."""
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"the top level is {type(data).__name__}, not a JSON object")
    return data


def read_jsonl(path: str | Path) -> list[dict]:
    """Every JSON object in a JSON-lines file, in order. Never raises: a missing or unreadable
    file reads as `[]`, and a broken, half-written or non-object line is skipped. Bytes that
    are not UTF-8 become U+FFFD, so one bad byte does not lose the whole file."""
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return []
    return parse_jsonl(text)


def parse_jsonl(text: str) -> list[dict]:
    """Every JSON object in JSON-lines text (a file's, or a command's output), in order.
    A broken or non-object line is skipped."""
    records = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def write_text(path: str | Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def write_json(path: str | Path, data: dict) -> None:
    write_text(path, json.dumps(data, indent=2) + "\n")
