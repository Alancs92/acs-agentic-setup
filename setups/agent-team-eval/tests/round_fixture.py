"""Write a synthetic round to a temp data dir: a task set, a round state, finished runs and
their judgements (in rounds/<round-id>/judgements/, where the judge keeps them).

Everything here is made up. The files have the shapes the harness writes: task.json
(harness.tasks), status.json (harness.launch), result.json (the result schema) and
metrics.json (harness.metrics).
"""

from __future__ import annotations

import json
from pathlib import Path

from harness.tasks import Finding, Task, TaskSet, save_set

KNOWN = (
    Finding("K1", "critical", "src/auth.py", 10, "Token check skipped", "The token is never compared."),
    Finding("K2", "high", "src/store.py", 22, "Write not awaited", "The save can be lost."),
    Finding("K3", "medium", "src/store.py", 40, "Retry without backoff", "Retries hammer the service."),
    Finding("K4", "low", "src/util.py", 5, "Unused import", "An import is not used."),
    Finding("K5", "info", "src/util.py", 9, "Naming", "A name could be clearer."),
)


def make_task(task_id: str = "t-1", data_class: str = "public", known=KNOWN) -> Task:
    return Task(
        id=task_id, kind="real", source_repo="repo-a", head_ref=f"refs/ate/tasks/{task_id}/head",
        base_ref=f"refs/ate/tasks/{task_id}/base", data_class=data_class, known_answer=tuple(known),
        review_instructions="Review the change.",
    )


def save_tasks(data_dir: Path, *tasks: Task, set_id: str = "set-1") -> None:
    save_set(data_dir, TaskSet(id=set_id, status="approved", created_at="2026-12-18T00:00:00Z", tasks=tasks))


def finding(fid: str, title: str, *, severity: str = "high", file: str = "src/auth.py", line: int | None = 10,
            description: str = "Details.") -> dict:
    return {"id": fid, "severity": severity, "file": file, "line": line, "title": title, "description": description}


def write_round(data_dir: Path, round_id: str, run_ids: list[str], *, seed: int | str = 7, set_id: str = "set-1",
                nights: list[dict] | None = None, plan: dict[str, dict] | None = None) -> Path:
    """`plan` maps a run id to the round plan's own values for it (task_id, architecture)."""
    round_dir = Path(data_dir) / "rounds" / round_id
    round_dir.mkdir(parents=True, exist_ok=True)
    state = {"round_id": round_id, "seed": seed, "set_id": set_id,
             "runs": [{"run_id": r, **(plan or {}).get(r, {})} for r in run_ids], "nights": nights or []}
    (round_dir / "state.json").write_text(json.dumps(state))
    return round_dir


def write_run(
    data_dir: Path,
    run_id: str,
    *,
    task_id: str = "t-1",
    architecture: str = "a-solo",
    status: str = "done",
    findings: list[dict] | None = None,
    interruptions: int = 0,
    wall_clock: float = 600.0,
    tokens: int = 1000,
    five_hour: float | None = 2.0,
    seven_day: float | None = 0.5,
    metrics: bool = True,
    token_fields: dict | None = None,
) -> Path:
    run_dir = Path(data_dir) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "status.json").write_text(
        json.dumps({"run_id": run_id, "task_id": task_id, "architecture": architecture, "status": status})
    )
    if findings is not None:
        result = {"task_id": task_id, "architecture": architecture, "findings": findings, "assumptions": [],
                  "summary": "Summary."}
        (run_dir / "result.json").write_text(json.dumps(result))
    if metrics:
        quota = {}
        if five_hour is not None:
            quota["five_hour"] = {"start": 10, "end": 10 + five_hour, "delta": five_hour}
        if seven_day is not None:
            quota["seven_day"] = {"start": 1, "end": 1 + seven_day, "delta": seven_day}
        (run_dir / "metrics.json").write_text(json.dumps({
            "wall_clock_seconds": wall_clock,
            "tokens": token_fields or {"input_tokens": tokens // 2, "output_tokens": tokens - tokens // 2,
                                       "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
            "interruptions": interruptions,
            "quota": quota or None,
        }))
    return run_dir


def judgement_file(run_dir: Path, round_id: str = "round-1") -> Path:
    """Where the judge keeps a run's judgement: the round dir, outside the run dir."""
    run_dir = Path(run_dir)
    return run_dir.parent.parent / "rounds" / round_id / "judgements" / f"{run_dir.name}.json"


def write_judgement(run_dir: Path, *, score: float | None, passed: bool, status: str = "judged",
                    round_id: str = "round-1") -> None:
    status_json = json.loads((Path(run_dir) / "status.json").read_text())
    path = judgement_file(run_dir, round_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "run_id": status_json["run_id"], "task_id": status_json["task_id"],
        "architecture": status_json["architecture"], "run_status": status_json["status"],
        "status": status, "score": score, "passed": passed, "verdicts": [],
    }))
