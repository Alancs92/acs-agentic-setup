"""Check a run's result.json against architectures/result.schema.json (R1).

A result that is not JSON, or does not match the schema, makes the run `invalid-output`,
which scores as a fail. The harness, not the agent, records which architecture produced
the result.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator

from harness.hooks.events import open_plain

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "architectures" / "result.schema.json"


@dataclass(frozen=True)
class ResultCheck:
    valid: bool
    data: dict | None = None
    errors: list[str] = field(default_factory=list)
    """For status.json: jsonschema's messages, which quote the run's own values (untrusted)."""
    error_paths: list[str] = field(default_factory=list)
    """Harness-made text only, one per error: the JSON path, with any key that is not a plain
    name shown as `<key>` (review 5, B2). Safe to print to a supervising session."""


_PLAIN_KEY = re.compile(r"^[A-Za-z0-9_]{1,40}$")


def safe_path(parts) -> str:
    """A JSON path of run-written data, as harness output may show it."""
    shown = [str(p) if isinstance(p, int) or _PLAIN_KEY.match(str(p)) else "<key>" for p in parts]
    return "/".join(shown) or "(top level)"


def check_result(path: Path, *, architecture: str) -> ResultCheck:
    """Read and validate `path`. On success `data` carries `architecture` set by the harness."""
    try:  # never through a link, never waiting on a FIFO the run left (review 5, N1)
        fd = open_plain(Path(path), os.O_RDONLY)
        with os.fdopen(fd, "r") as handle:
            data = json.loads(handle.read())
    except (OSError, UnicodeDecodeError) as exc:
        return ResultCheck(False, errors=[f"cannot read {path}: {exc}"], error_paths=["(unreadable)"])
    except json.JSONDecodeError as exc:
        return ResultCheck(False, errors=[f"result.json is not valid JSON: {exc}"], error_paths=["(not JSON)"])

    found = sorted(_validator().iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path])
    if found:
        return ResultCheck(False, data=data if isinstance(data, dict) else None,
                           errors=[f"{safe_path(e.absolute_path)}: {e.message}" for e in found],
                           error_paths=[safe_path(e.absolute_path) for e in found])
    return ResultCheck(True, data={**data, "architecture": architecture})


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SCHEMA_PATH.read_text()))
