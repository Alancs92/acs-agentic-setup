"""The blind judge: mark each finding of a run against the task's known answer, and score it (R8).

For one run:

  1. Build the judge input: the task's known answer and the run's findings only. Findings
     are shuffled (seeded by the round's seed and the run id) and renumbered R1, R2, ...,
     and architecture names, agent-process phrases ("team lead", "teammate", ...) and the
     run id become the neutral word "reviewer", so the judge cannot tell which
     architecture wrote them, by words or by order.
  2. Ask the model (pluggable; the default is headless `claude -p`) for one verdict per
     finding: `matched` (with the known finding's id), `valid-extra` or `invalid`.
  3. Parse the verdicts. Output that does not parse, or does not give exactly one verdict
     per finding, is asked for once more; a second failure marks the run `judge-error`.
  4. Score: the severity-weighted share of known findings matched, minus 0.1 per invalid
     finding of severity low or above (an invalid `info` finding costs nothing), never
     below 0. The run passes when every known critical and high finding
     is matched.
  5. Write the judgement to rounds/<round-id>/judgements/<run-id>.json, in the round dir.

The run can write its own run dir, so nothing it could write decides a score. The judge
never reads or writes a judgement in the run dir (the finish step deletes any the run
leaves), and the run's task and architecture come from the round plan (the run's entry in
state.json `runs`), not from the run's status.json. status.json is only read for the
run's status, which the harness wrote when the run finished, and as a fallback for a run
the plan has no task_id or architecture for.

`judge <round-id>` judges every started run of a round. A run already judged (a judgement
in the round dir) is kept (`--force` judges it again), but its score and pass are always
worked out again from its stored verdicts (`rescored`), never read from the file; verdicts
that do not fit the run's findings send it to the model again. A `judge-error` run is asked
again.

A round's runs: the `run_id` of each entry in rounds/<round-id>/state.json `runs` (never a
run's own status.json, which the run could write). A run with no run dir has not started
and is left out. A run's task is found by its task id under tasks/*/ (the state's `set_id`
first, if it has one).
"""

from __future__ import annotations

import argparse
import json
import random
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from harness import held
from harness.claude_cli import (
    SETTINGS_OFF, NoLoginError, PinError, ReplyError, harness_cwd, headless_env, pick_login, pin_check, reply_text,
)
from harness.config import Config
from harness.jsonio import read_json, write_json
from harness.tasks import ID_PATTERN, Task, TaskError, load_task_file

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "judge.md"
ARCHITECTURES_DIR = Path(__file__).resolve().parent.parent / "architectures"
JUDGEMENT_FILE = "judgement.json"  # the old place, in the run dir: never read, deleted at the finish
JUDGEMENTS_DIR = "judgements"  # rounds/<round-id>/judgements/<run-id>.json
IN_FLIGHT = ("prepared", "running")  # run statuses that are not final yet
EMPTY_MCP = '{"mcpServers": {}}'

ARCHITECTURE_NAMES = ("a-solo", "b-hub-and-spoke", "c-team-generalists", "d-team-specialists")
"""Round 1's architectures (D4). The run's own architecture name is always removed too."""

PROCESS_PHRASES = (
    r"agent[- ]teams?", r"team[- ]leads?", r"team-?mates?",
    r"(?:specialist|generalist)s?(?:\s+reviewers?)?",
    r"sub-?agents?", r"hub[- ]and[- ]spoke",
    r"(?<=\bthe\s)leads?(?!\s+to\b)",  # "the lead" -> "the reviewer"; "the leads to" is a verb
)
"""Phrases about how agents worked, matched as whole words. Code words such as "Teams
table", "event hub" or "Lead time" are not in this list, so they survive."""

VERDICTS = ("matched", "valid-extra", "invalid")
WEIGHTS = {"critical": 4, "high": 3, "medium": 2, "low": 1, "info": 0}
INVALID_PENALTY = 0.1
UNPENALISED_SEVERITIES = ("info",)  # an invalid finding of these severities costs nothing
PASS_SEVERITIES = ("critical", "high")

NEUTRAL = "reviewer"
FINDING_FIELDS = ("severity", "file", "line", "title", "description")
TEXT_FIELDS = ("title", "description")
# `file` is a path in the code under review, so only names and the run's checkout prefix are removed from it.


class JudgeError(Exception):
    """The judge could not be asked: no login may see the task, or the model call failed."""


class JudgeOutputError(Exception):
    """The judge's answer does not give exactly one valid verdict per finding. The message
    names only the harness's own finding ids, never a value from the answer: it goes into the
    retry prompt, outside the data delimiters, and the answer may repeat text a run planted."""


@dataclass(frozen=True)
class JudgeRequest:
    """One model call: the prompt, the judge input as JSON text (sent on standard input),
    and the task's data class, so the call can pick a login allowed to see it."""

    prompt: str
    payload: str
    data_class: str


ModelCall = Callable[[JudgeRequest], str]
"""Ask the model; return its answer text. Raise JudgeError if it cannot be asked."""


@dataclass(frozen=True)
class Verdict:
    finding: str  # the judge id, R1, R2, ...
    verdict: str  # matched | valid-extra | invalid
    known_id: str | None  # the known finding matched; None unless matched
    reason: str


@dataclass(frozen=True)
class JudgeInput:
    payload: dict  # what the model sees: {"known_answer": [...], "findings": [...]}
    finding_ids: dict[str, str]  # judge id (R1, ...) -> the run's own finding id


def build_judge_input(
    task: Task, findings: Iterable[dict], *, run_id: str, architecture: str, seed: int | str
) -> JudgeInput:
    """The known answer plus the run's findings: shuffled with `seed` and the run id,
    renumbered, and scrubbed of the architecture."""
    names = [run_id, f"ate-{run_id}", architecture, *_architecture_names()]
    scrub, scrub_names = _scrubber(names, PROCESS_PHRASES), _scrubber(names, ())
    checkout_prefix = re.compile(rf"^.*?/checkouts/{re.escape(run_id)}/") if run_id else None
    shuffled = list(findings)
    random.Random(f"{seed}:{run_id}").shuffle(shuffled)
    judged, ids = [], {}
    for n, item in enumerate(shuffled, start=1):
        judge_id = f"R{n}"
        ids[judge_id] = str(item.get("id", ""))
        entry = {"id": judge_id}
        for name in FINDING_FIELDS:
            value = item.get(name)
            if isinstance(value, str) and name in TEXT_FIELDS:
                value = scrub(value)
            elif isinstance(value, str) and name == "file":
                value = scrub_names(checkout_prefix.sub("", value) if checkout_prefix else value)
            entry[name] = value
        judged.append(entry)
    known = [
        {"id": k.id, "severity": k.severity, "file": k.file, "line": k.line, "title": k.title, "description": k.description}
        for k in task.known_answer
    ]
    return JudgeInput(payload={"known_answer": known, "findings": judged}, finding_ids=ids)


def _architecture_names() -> set[str]:
    """Round 1's names plus every architecture dir in the repo, so a new round's names are hidden too."""
    found = {d.parent.name for d in ARCHITECTURES_DIR.glob("*/brief.md")} if ARCHITECTURES_DIR.is_dir() else set()
    return set(ARCHITECTURE_NAMES) | found


def _scrubber(terms: Iterable[str], phrases: Iterable[str]):
    """Replace each literal term, then each phrase (whole words only), with the neutral word."""
    literal = sorted({t for t in terms if t}, key=len, reverse=True)
    parts = [re.escape(t) for t in literal] + [rf"\b{w}\b" for w in phrases]
    pattern = re.compile("|".join(parts), re.IGNORECASE)
    return lambda text: pattern.sub(NEUTRAL, text)


def judge_round(config: Config, round_id: str, *, model_call: ModelCall | None = None, force: bool = False) -> list[dict]:
    """Judge every finished run of the round, in the round's order. Returns the judgements.

    A run still going (`prepared` or `running`) is left for a later `judge`. A run already
    `judged` or `not-judged` (in the round dir) keeps its judgement unless `force` or its
    status has changed."""
    model_call = model_call or claude_judge(config)
    state = round_state(config.data_dir, round_id)
    judgements = []
    for run_dir in round_run_dirs(config.data_dir, round_id):
        status = held.status_of(run_dir)
        if status.get("status") in IN_FLIGHT:
            continue
        out = judgement_path(config.data_dir, round_id, run_dir.name)
        previous = read_json(out)
        identity = run_identity(state, run_dir)
        task = find_task(config.data_dir, identity["task_id"], prefer=state.get("set_id"))
        if (not force and previous.get("status") in ("judged", "not-judged")
                and previous.get("run_status") == status.get("status")):
            kept = rescored(previous, run_dir, task)
            if kept is not None:  # its score and pass worked out again from its verdicts
                if kept != previous:
                    write_json(out, kept)
                judgements.append(kept)
                continue
        judgements.append(judge_run(run_dir, task, model_call, seed=state.get("seed", round_id), out=out,
                                    architecture=identity["architecture"]))
    return judgements


def rescored(judgement: dict, run_dir: Path, task: Task) -> dict | None:
    """A kept judgement with its score and pass worked out again, never taken from the file:
    a `not-judged` one scores 0 and fails (if the run did not end `done`); a `judged` one is
    scored from its verdicts against the task's known answer and the severities of the run's
    own findings. None if the verdicts do not give exactly one valid verdict per finding of
    the run's result.json: the run is then judged again."""
    status = held.status_of(Path(run_dir)).get("status")
    if judgement.get("status") == "not-judged":
        return {**judgement, "score": 0.0, "passed": False} if status != "done" else None
    if judgement.get("status") != "judged" or status != "done":
        return None
    findings = read_json(Path(run_dir) / "result.json").get("findings")
    stored = judgement.get("verdicts")
    if not isinstance(findings, list) or not isinstance(stored, list):
        return None
    own_ids = [str(f.get("id", "")) if isinstance(f, dict) else "" for f in findings]
    if len(set(own_ids)) != len(own_ids):
        return None
    known_ids = {k.id for k in task.known_answer}
    by_finding: dict[str, Verdict] = {}
    for item in stored:
        if not isinstance(item, dict):
            return None
        own, verdict, known_id = str(item.get("finding", "")), item.get("verdict"), item.get("known_id")
        if own not in own_ids or own in by_finding or verdict not in VERDICTS:
            return None
        if verdict == "matched" and known_id not in known_ids:
            return None
        by_finding[own] = Verdict(finding=own, verdict=verdict, known_id=known_id if verdict == "matched" else None,
                                  reason=str(item.get("reason") or ""))
    if set(by_finding) != set(own_ids):
        return None
    severities = {own: f.get("severity") for own, f in zip(own_ids, findings) if isinstance(f, dict)}
    return {**judgement, **score(by_finding.values(), task, severities=severities)}


def judgement_path(data_dir: Path, round_id: str, run_id: str) -> Path:
    """Where the judge keeps a run's judgement: in the round dir, which no run can write."""
    return Path(data_dir) / "rounds" / round_id / JUDGEMENTS_DIR / f"{run_id}.json"


def plan_entry(state: dict, run_id: str) -> dict:
    """The round plan's entry for `run_id` (the current run id or an earlier attempt's), or {}."""
    for entry in state.get("runs") or []:
        if not isinstance(entry, dict):
            continue
        ids = [entry.get("run_id")] + [a.get("run_id") for a in entry.get("attempts") or [] if isinstance(a, dict)]
        if run_id in ids:
            return entry
    return {}


def run_identity(state: dict, run_dir: Path) -> dict:
    """The run's task_id and architecture: the round plan's own values. The run's status.json
    is read only for a value the plan lacks (a run started outside the nightly loop)."""
    entry = plan_entry(state, Path(run_dir).name)
    status = held.status_of(Path(run_dir)) if not (entry.get("task_id") and entry.get("architecture")) else {}
    return {
        "task_id": str(entry.get("task_id") or status.get("task_id") or ""),
        "architecture": str(entry.get("architecture") or status.get("architecture") or ""),
    }


def round_state(data_dir: Path, round_id: str) -> dict:
    """rounds/<round-id>/state.json. Raises JudgeError if the round does not exist."""
    if not ID_PATTERN.match(round_id or ""):
        raise JudgeError(f"no round {round_id!r}: a round id is a plain word, not a path")
    path = Path(data_dir) / "rounds" / round_id / "state.json"
    if not path.is_file():
        raise JudgeError(f"no round {round_id!r}: {path} is missing")
    state = read_json(path)
    if not state:
        raise JudgeError(f"round {round_id!r}: {path} is not a JSON object")
    return state


def round_run_dirs(data_dir: Path, round_id: str) -> list[Path]:
    """The run dir of every started run of the round: state order first, then by run id."""
    state = round_state(data_dir, round_id)
    runs_root = Path(data_dir) / "runs"
    ids: list[str] = []
    for entry in state.get("runs") or []:
        run_id = entry if isinstance(entry, str) else entry.get("run_id") if isinstance(entry, dict) else None
        if isinstance(run_id, str) and ID_PATTERN.match(run_id) and run_id not in ids:
            ids.append(run_id)
    return [runs_root / run_id for run_id in ids if held.status_of(runs_root / run_id)]


def find_task(data_dir: Path, task_id: str, *, prefer: str | None = None) -> Task:
    """The task with this id in any task set of the data dir; the `prefer` set is tried first."""
    if not ID_PATTERN.match(task_id or ""):
        raise JudgeError(f"run names task {task_id!r}, which is not a task id")
    tasks_root = Path(data_dir) / "tasks"
    candidates = sorted(tasks_root.glob(f"*/{task_id}/task.json"))
    candidates.sort(key=lambda p: p.parent.parent.name != prefer)
    if not candidates:
        raise JudgeError(f"no task {task_id!r} in any task set under {tasks_root}")
    try:
        return load_task_file(candidates[0])
    except TaskError as exc:
        raise JudgeError(f"task {task_id!r} cannot be loaded: {exc}") from None


def claude_judge(config: Config, *, timeout: int = 900) -> ModelCall:
    """The default model call: headless `claude -p` on the first login allowed for the
    task's data class (`claude_cli.pick_login`), with the configured model and effort, no
    tools and no MCP servers. The judge input goes in on standard input; the answer comes
    back in the JSON envelope of `--output-format json` (`claude_cli.reply_text`)."""

    pinned = pin_check(config)

    def call(request: JudgeRequest) -> str:
        try:
            login = pick_login(config, request.data_class)
            pinned()
        except (NoLoginError, PinError) as exc:
            raise JudgeError(f"the judge cannot run: {exc}") from None
        command = [
            str(config.claude_bin), "-p", request.prompt,
            "--model", config.model, "--effort", config.effort,
            "--output-format", "json", "--tools", "",
            "--strict-mcp-config", "--mcp-config", EMPTY_MCP,
            "--no-session-persistence", *SETTINGS_OFF,
        ]
        env = headless_env(login)
        with harness_cwd(config.data_dir, "judge-") as cwd:
            try:
                result = subprocess.run(command, input=request.payload, capture_output=True, text=True, cwd=cwd,
                                        timeout=timeout, env=env)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise JudgeError(f"the judge could not run {config.claude_bin}: {exc}") from None
        if result.returncode != 0:
            raise JudgeError(f"the judge exited with {result.returncode}: {result.stderr.strip()[:300]}")
        try:
            return reply_text(result.stdout)
        except ReplyError as exc:
            raise JudgeError(f"the judge's reply cannot be used: {exc}") from None

    return call


# Command: `judge <round-id>` (registered in harness/cli.py).


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("round_id", metavar="ROUND_ID", help="the round whose runs to judge")
    parser.add_argument("--force", action="store_true", help="judge runs that already have a judgement again")


def run(config: Config, args: argparse.Namespace) -> int:
    try:
        judgements = judge_round(config, args.round_id, force=args.force)
    except JudgeError as exc:
        print(f"agent-team-eval judge: refused: {exc}", file=sys.stderr)
        return 2
    if not judgements:
        print(f"round {args.round_id}: no run has ended yet, so there is nothing to judge")
        return 0
    for j in judgements:
        shown = "-" if j.get("score") is None else f"{j['score']:.2f}"
        verdict = "pass" if j.get("passed") else "fail"
        detail = _printable(j.get("error") or j.get("reason") or "")
        print(f"{j['run_id']}  {j['status']:<11}  score {shown:>4}  {verdict}{'  ' + detail if detail else ''}")
    errors = sum(1 for j in judgements if j["status"] == "judge-error")
    if errors:
        print(f"{errors} run(s) could not be judged; run `judge {args.round_id}` again for them")
    return 1 if errors else 0


def judge_run(
    run_dir: Path, task: Task, model_call: ModelCall, *, seed: int | str = 0, clock: Callable[[], float] = time.time,
    out: Path | None = None, architecture: str | None = None,
) -> dict:
    """Judge one run and write the judgement to `out` (judge_round passes the round dir's
    judgement_path; nothing is written without it). Returns the judgement.

    The run id is the run dir's name and `architecture` the round plan's; status.json gives
    only the run's status (and the architecture, if none is given).

    A run whose status is not `done` (stuck, invalid-output, failed, ...) is not sent to
    the model: it is `not-judged`, scores 0 and fails. A run with no findings needs no
    model. Otherwise the model is asked at most twice; if neither answer parses, the run
    is `judge-error` (no score, not passed) and `judge` can be run again for it.
    """
    run_dir = Path(run_dir)
    status = held.status_of(run_dir)
    run_id = run_dir.name
    architecture = architecture or str(status.get("architecture") or "")
    base = {
        "run_id": run_id,
        "task_id": task.id,
        "architecture": architecture or None,
        "run_status": status.get("status"),
        "judged_at": clock(),
    }
    result = read_json(run_dir / "result.json")
    findings = result.get("findings")
    if status.get("status") != "done" or not isinstance(findings, list):
        why = f"the run ended {status.get('status') or 'without a status'}" if status.get("status") != "done" else "result.json has no findings list"
        return _write(out, {**base, "status": "not-judged", "reason": f"{why}: scored as a fail",
                                "score": 0.0, "passed": False, "verdicts": []})

    judge_input = build_judge_input(
        task, findings, run_id=run_id, architecture=architecture, seed=seed
    )
    verdicts, attempts, error = _ask(judge_input, task, model_call)
    own_order = {str(item.get("id", "")): n for n, item in reversed(list(enumerate(findings)))}
    if verdicts is None:
        return _write(out, {**base, "status": "judge-error", "attempts": attempts, "error": error,
                                "score": None, "passed": False, "verdicts": []})
    return _write(out, {
        **base,
        "status": "judged",
        "attempts": attempts,
        **score(verdicts, task, judge_input=judge_input),
        "flags": file_flags(verdicts, judge_input, task),
        "verdicts": sorted(
            ({"finding": judge_input.finding_ids[v.finding], "judge_id": v.finding, "verdict": v.verdict,
              "known_id": v.known_id, "reason": v.reason} for v in verdicts),
            key=lambda v: own_order[v["finding"]],
        ),
    })


def _printable(text: object) -> str:
    """`text` with every character a terminal could act on (escape sequences, a bell, a line
    break) shown as `?`: a failed call's text may come from the model or Claude Code."""
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))


def _ask(judge_input: JudgeInput, task: Task, model_call: ModelCall) -> tuple[list[Verdict] | None, int, str | None]:
    if not judge_input.finding_ids:
        return [], 0, None
    prompt = PROMPT_PATH.read_text()
    payload = delimited(json.dumps(judge_input.payload, indent=2))
    error = note = None
    for attempt in (1, 2):
        request_prompt = prompt if error is None else (
            f"{prompt}\nYour previous answer could not be used: {note}. Reply with the JSON object only.\n"
        )
        try:
            return parse_verdicts(model_call(JudgeRequest(request_prompt, payload, task.data_class)), judge_input), attempt, None
        except JudgeOutputError as exc:  # its message quotes nothing from the answer
            error = note = str(exc)[:300]
        except JudgeError as exc:  # the call's own text (stderr, a reported error) stays out of the prompt
            error, note = str(exc)[:300], "the reply could not be read"
    return None, 2, error


DATA_BEGINS = "=== REVIEW DATA {tag} BEGINS ==="
DATA_ENDS = "=== REVIEW DATA {tag} ENDS ==="


def delimited(data: str, tag: str | None = None) -> str:
    """The judge input between two marker lines with a fresh random tag (prompts/judge.md):
    the findings are text the system under test wrote, and cannot guess the tag that ends
    the block (review 6, S5)."""
    tag = tag or secrets.token_hex(8)
    if tag in data:  # never in practice; a fresh tag is then drawn
        return delimited(data)
    return f"{DATA_BEGINS.format(tag=tag)}\n{data}\n{DATA_ENDS.format(tag=tag)}\n"


def undelimited(text: str) -> str:
    """The data inside a `delimited` block (for tests and for reading a request back)."""
    first, _, rest = text.partition("\n")
    match = re.fullmatch(DATA_BEGINS.format(tag="([0-9a-f]+)"), first)
    if not match:
        raise ValueError("not a delimited judge input")
    end = "\n" + DATA_ENDS.format(tag=match.group(1)) + "\n"
    if not rest.endswith(end):
        raise ValueError("the judge input's end line is missing")
    return rest[: -len(end)]


FILE_DIFFERS = "matched-file-differs"


def file_flags(verdicts: Iterable[Verdict], judge_input: JudgeInput, task: Task) -> list[dict]:
    """A flag for each `matched` verdict whose finding names another file than the known
    finding it matched. The verdict and the score stay as the judge gave them: whether that
    should count is the owner's call, so the scorecard and the summary show the flag for the
    owner to review (review 6, S5)."""
    known_files = {k.id: k.file for k in task.known_answer}
    findings = {f.get("id"): f for f in judge_input.payload["findings"]}
    flags = []
    for v in verdicts:
        if v.verdict != "matched":
            continue
        file = findings.get(v.finding, {}).get("file")
        known = known_files.get(v.known_id)
        if _plain_path(file) != _plain_path(known):
            flags.append({"flag": FILE_DIFFERS, "finding": judge_input.finding_ids.get(v.finding, ""),
                          "judge_id": v.finding, "known_id": v.known_id, "file": file, "known_file": known})
    return flags


def _plain_path(path) -> str | None:
    if not isinstance(path, str):
        return None
    text = path.strip()
    while text.startswith("./"):
        text = text[2:]
    # review 7, N3: `path:line` or `path:line:col` names the same file, in any case
    return re.sub(r"(?::\d+){1,2}$", "", text).casefold()


def parse_verdicts(text: str, judge_input: JudgeInput) -> list[Verdict]:
    """Read the judge's answer. Raise JudgeOutputError unless every finding has exactly one
    valid verdict, and every `matched` names a finding of the known answer."""
    data = _json_object(text)
    items = data.get("verdicts")
    if not isinstance(items, list):
        raise JudgeOutputError("the answer has no `verdicts` list")
    expected = list(judge_input.finding_ids)
    known_ids = {k["id"] for k in judge_input.payload["known_answer"]}
    by_finding: dict[str, Verdict] = {}
    for item in items:
        if not isinstance(item, dict):
            raise JudgeOutputError("a verdict is not an object")
        finding_id, verdict, known_id = item.get("finding"), item.get("verdict"), item.get("known_id")
        if finding_id not in expected:
            raise JudgeOutputError("a verdict names a finding that is not in the input")
        if finding_id in by_finding:
            raise JudgeOutputError(f"finding {finding_id} has more than one verdict")
        if verdict not in VERDICTS:
            raise JudgeOutputError(f"finding {finding_id}: the verdict is not one of {', '.join(VERDICTS)}")
        if verdict == "matched" and known_id not in known_ids:
            raise JudgeOutputError(f"finding {finding_id} is matched to a known_id that is not in the known answer")
        by_finding[finding_id] = Verdict(
            finding=finding_id,
            verdict=verdict,
            known_id=known_id if verdict == "matched" else None,
            reason=str(item.get("reason") or ""),
        )
    missing = [f for f in expected if f not in by_finding]
    if missing:
        raise JudgeOutputError(f"no verdict for {', '.join(missing)}")
    return [by_finding[f] for f in expected]


def score(verdicts: Iterable[Verdict], task: Task, *, judge_input: JudgeInput | None = None,
          severities: dict | None = None) -> dict:
    """Weighted share of known findings matched, less 0.1 per invalid finding, floored at 0.

    Weights: critical 4, high 3, medium 2, low 1, info 0. A known finding matched by two
    findings counts once. With no weighted known finding the share is 1. The run passes
    when every known critical and high finding is matched. An invalid finding of severity
    `info` (read from `judge_input`) costs nothing; one of unknown severity costs 0.1.
    """
    verdicts = list(verdicts)
    if severities is None:  # by judge id (R1, ...); `rescored` passes them by the run's own finding id
        severities = {f.get("id"): f.get("severity") for f in (judge_input.payload["findings"] if judge_input else [])}
    matched = {v.known_id for v in verdicts if v.verdict == "matched"}
    total = sum(WEIGHTS[k.severity] for k in task.known_answer)
    got = sum(WEIGHTS[k.severity] for k in task.known_answer if k.id in matched)
    share = got / total if total else 1.0
    invalid = sum(1 for v in verdicts if v.verdict == "invalid")
    penalised = sum(1 for v in verdicts if v.verdict == "invalid" and severities.get(v.finding) not in UNPENALISED_SEVERITIES)
    missed = [k.id for k in task.known_answer if k.severity in PASS_SEVERITIES and k.id not in matched]
    return {
        "share": round(share, 4),
        "invalid": invalid,
        "valid_extra": sum(1 for v in verdicts if v.verdict == "valid-extra"),
        "penalised": penalised,
        "penalty": round(INVALID_PENALTY * penalised, 4),
        "score": round(max(0.0, share - INVALID_PENALTY * penalised), 4),
        "matched_known": [k.id for k in task.known_answer if k.id in matched],
        "missed_critical_high": missed,
        "passed": not missed,
    }


def _json_object(text: str) -> dict:
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text or "", re.S)
    candidate = fenced.group(1) if fenced else (text or "")
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        try:
            data = json.loads(candidate[start : end + 1]) if 0 <= start < end else None
        except json.JSONDecodeError:
            data = None
    if not isinstance(data, dict):
        raise JudgeOutputError("the answer is not the JSON object asked for")
    return data


def _write(out: Path | None, judgement: dict) -> dict:
    if out is not None:
        write_json(Path(out), judgement)
    return judgement
