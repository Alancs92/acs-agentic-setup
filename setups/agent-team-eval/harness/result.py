"""Check a run's result.json against architectures/result.schema.json (R1).

A result that is not JSON, or does not match the schema, makes the run `invalid-output`,
which scores as a fail. The harness, not the agent, records which architecture produced
the result.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "architectures" / "result.schema.json"


@dataclass(frozen=True)
class ResultCheck:
    valid: bool
    data: dict | None = None
    errors: list[str] = field(default_factory=list)


def check_result(path: Path, *, architecture: str) -> ResultCheck:
    """Read and validate `path`. On success `data` carries `architecture` set by the harness."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, UnicodeDecodeError) as exc:
        return ResultCheck(False, errors=[f"cannot read {path}: {exc}"])
    except json.JSONDecodeError as exc:
        return ResultCheck(False, errors=[f"result.json is not valid JSON: {exc}"])

    errors = [
        f"{'/'.join(str(p) for p in error.absolute_path) or '(top level)'}: {error.message}"
        for error in sorted(_validator().iter_errors(data), key=lambda e: list(e.absolute_path))
    ]
    if errors:
        return ResultCheck(False, data=data if isinstance(data, dict) else None, errors=errors)
    return ResultCheck(True, data={**data, "architecture": architecture})


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SCHEMA_PATH.read_text()))
