"""Build a code-review task set from past review records and the work repositories (R6).

`build-tasks` does this, in order:

1. Read the owner's review records (the `[build] review_records` glob). Keep records of a
   configured work repository (`[repos.<key>] record_repo`). Use each pull request's first
   pass: its head is the work as first sent for review, and its findings are the known
   answer. A finding's severity comes from its `label` when that names a fine severity
   (Critical, High, Major, Medium, Low, Minor, Info); otherwise the record severity maps
   important -> high, pre-existing -> medium, nit -> low. `summary` becomes the title.
   Drop a finding whose recorded outcome is `wrong` or `intentional`.
2. Rank the pull requests by known critical, then high findings, then all findings. Take
   4 real tasks from the top, one repository at a time in turn, so both repositories count.
3. For each, find the head and base commits in the local clone; if one is missing, run
   `git fetch origin pull/<n>/head` once. A pull request whose commits cannot be found is
   skipped with a warning.
4. Take 2 more pull requests, the cleanest first (fewest known findings), again one
   repository at a time. Ask the planter for a bug patch and its known finding. The finding
   must be critical or high and point at a line inside the patch. Then plant it on a local
   `eval/<task-id>` branch (harness/plant.py). The known answer is the PR's own known
   findings plus the planted one. A plan or plant that fails moves on to the next PR.
5. Write local refs `refs/ate/tasks/<task-id>/head` and `/base` in the source repository
   (planted tasks use their `eval/` branch as head), save the set as `pending-approval` in
   the data directory, and print a summary with no code.

Nothing is written unless the whole set can be built: on an error every ref and branch
made so far is deleted again. Refs and branches stay local; nothing is ever pushed.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import secrets
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator

from harness.claude_cli import (
    SETTINGS_OFF, NoLoginError, PinError, ReplyError, harness_cwd, headless_env, pick_login, pin_check, reply_text,
)
from harness.config import Config, Login, Repo
from harness.launch import UNSET_ENV
from harness.plant import GitRunner, PlantError, plant, run_git
from harness.tasks import PENDING, SEVERITIES, Finding, Task, TaskError, TaskSet, save_set

REAL_TASKS = 4
PLANTED_TASKS = 2
SEVERITY_MAP = {"important": "high", "pre-existing": "medium", "nit": "low"}
# A reviewer's own label is finer than the record severity, which folds critical, high and
# medium into `important`. These labels win; any other label falls back to SEVERITY_MAP.
LABEL_SEVERITY = {
    "critical": "critical", "high": "high", "major": "high", "medium": "medium",
    "low": "low", "minor": "low", "info": "info",
}
# Not part of a known answer: the review was wrong, or the author meant it that way.
DROPPED_OUTCOMES = frozenset({"wrong", "intentional"})
PLANTED_SEVERITIES = ("critical", "high")

# The same words for real and planted tasks, so a run cannot tell them apart.
REVIEW_INSTRUCTIONS = (
    "Review the change on branch `review` against branch `base` (`git diff base...review`). "
    "Report every problem you find, each with its severity (critical, high, medium, low or info), "
    "file, line, a short title and a description."
)

PLANT_PROMPT = """\
You are helping build a code review test. Standard input holds a unified diff: one finished
change to a code base. Plant exactly one realistic bug in the lines this change adds or
modifies: the kind a careful reviewer should catch, such as a wrong condition, a missed error
path, an off-by-one or a security slip. Change nothing else, and add no comment that points
at the bug.

Reply with one JSON object only, no prose:
{"patch": "<unified diff from the changed files as they are after this change to the same
files with your bug, with a/ and b/ path prefixes>",
 "finding": {"severity": "critical or high", "file": "<path>", "line": <line number after
 your patch>, "title": "<short title>", "description": "<what is wrong and why it matters>"}}
"""
EMPTY_MCP = '{"mcpServers": {}}'


class BuildError(Exception):
    """The task set cannot be built. Nothing was saved and no ref was left behind."""


@dataclass(frozen=True)
class PlantRequest:
    """What a planter gets: the task id, the data class and the pull request's diff only."""

    task_id: str
    data_class: str
    change: str  # unified diff, merge base -> head


@dataclass(frozen=True)
class BugPlan:
    patch: str  # unified diff against the pull request's head
    finding: Finding  # the known answer for the planted task


Planter = Callable[[PlantRequest], BugPlan]


@dataclass(frozen=True)
class Candidate:
    """One reviewed pull request from the records, with its known answer."""

    repo_key: str
    pr: int
    head: str
    base: str
    findings: tuple[Finding, ...]

    def weight(self) -> tuple[int, int, int]:
        counts = Counter(f.severity for f in self.findings)
        return counts["critical"], counts["high"], len(self.findings)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.epilog = "Writes a pending-approval task set to the data directory. Approve it with `approve <set-id>`."


def run(config: Config, args: argparse.Namespace) -> int:
    try:
        build_task_set(config)
    except BuildError as exc:
        print(f"agent-team-eval build-tasks: {exc}", file=sys.stderr)
        return 1
    return 0


def build_task_set(
    config: Config,
    *,
    planter: Planter | None = None,
    git: GitRunner = run_git,
    out: Callable[[str], None] = print,
) -> TaskSet:
    """Build, save and summarise a pending task set of 4 real and 2 planted tasks."""
    planter = planter or claude_planter(config)
    candidates = read_candidates(config)
    made: list[tuple[Path, str]] = []  # (repo path, ref) to delete again if the build fails
    try:
        real, tried = _pick_real(config, candidates, git)
        untried = [c for c in candidates if c not in tried]
        planted = _plant_tasks(config, untried, planter, git, made)
        tasks: list[Task] = []
        prs: dict[str, int] = {}
        for candidate, head, base in real:
            task_id = _new_id("t")
            repo = config.repos[candidate.repo_key]
            head_ref, base_ref = f"refs/ate/tasks/{task_id}/head", f"refs/ate/tasks/{task_id}/base"
            _create_ref(git, repo.path, head_ref, head, made)
            _create_ref(git, repo.path, base_ref, base, made)
            tasks.append(_task(task_id, "real", repo, head_ref, base_ref, candidate.findings))
            prs[task_id] = candidate.pr
        for task, pr in planted:
            tasks.append(task)
            prs[task.id] = pr
        task_set = TaskSet(id=_new_set_id(), status=PENDING, created_at=_now(), tasks=tuple(tasks))
        set_dir = save_set(config.data_dir, task_set)
    except BaseException:
        for repo_path, ref in reversed(made):
            git(repo_path, "update-ref", "-d", ref)
        raise
    _summarise(task_set, prs, set_dir, out)
    return task_set


def read_candidates(config: Config) -> list[Candidate]:
    """One candidate per reviewed pull request of a configured repo: its first pass."""
    if not config.build.review_records:
        raise BuildError("no review records configured: set [build] review_records to a glob in the config")
    repos = {repo.record_repo: repo for repo in config.repos.values()}
    if not repos:
        raise BuildError("no work repositories configured: add [repos.<key>] tables to the config")
    paths = sorted({p for pattern in config.build.review_records for p in glob.glob(os.path.expanduser(pattern), recursive=True)})
    first_pass: dict[tuple[str, int], tuple[int, Candidate]] = {}
    for path in paths:
        try:
            record = json.loads(Path(path).read_text())
            repo = repos.get(record.get("repo"))
            if repo is None:
                continue
            pass_no, candidate = int(record["pass"]), _candidate(repo, record)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, TaskError) as exc:
            _warn(f"skipped review record {path}: {exc}")
            continue
        key = (repo.key, candidate.pr)
        if key not in first_pass or pass_no < first_pass[key][0]:
            first_pass[key] = (pass_no, candidate)
    return [candidate for _, candidate in first_pass.values()]


def claude_planter(config: Config, *, timeout: int = 1200) -> Planter:
    """The default planter: headless `claude -p` on the first login allowed for the class
    (`claude_cli.pick_login`).

    No tools and no MCP servers, so it only reads the diff it is given. The diff goes in on
    standard input; the answer comes back as JSON (`--output-format json`, read by
    `claude_cli.reply_text`)."""

    pinned = pin_check(config)

    def planter(request: PlantRequest) -> BugPlan:
        try:
            login = pick_login(config, request.data_class)
            pinned()
        except (NoLoginError, PinError) as exc:
            raise BuildError(f"the planter cannot run: {exc}") from None
        command = [
            str(config.claude_bin), "-p", PLANT_PROMPT,
            "--model", config.model, "--effort", config.effort,
            "--output-format", "json", "--tools", "",
            "--strict-mcp-config", "--mcp-config", EMPTY_MCP,
            "--no-session-persistence", *SETTINGS_OFF,
        ]
        with harness_cwd(config.data_dir, "planter-") as cwd:
            try:
                result = subprocess.run(
                    command, input=request.change, capture_output=True, text=True, cwd=cwd, timeout=timeout,
                    env=_planter_env(login),
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise BuildError(f"the planter could not run {config.claude_bin}: {exc}") from None
        if result.returncode != 0:
            raise BuildError(f"the planter exited with {result.returncode}: {result.stderr.strip()[:300]}")
        return _parse_plan(result.stdout)

    return planter


def _planter_env(login: Login) -> dict[str, str]:
    """The process environment less the variables every run unsets (an API key would bypass
    the login's data-class check, R5; an effort variable would beat --effort), plus the login."""
    return headless_env(login, UNSET_ENV)


def _pick_real(config: Config, candidates: list[Candidate], git: GitRunner):
    ranked = sorted(
        (c for c in candidates if c.findings),
        key=lambda c: (tuple(-n for n in c.weight()), c.repo_key, c.pr),
    )
    picked: list[tuple[Candidate, str, str]] = []
    tried: set[Candidate] = set()
    for candidate in _one_repo_at_a_time(ranked):
        if len(picked) == REAL_TASKS:
            break
        tried.add(candidate)
        shas = _resolve(git, config.repos[candidate.repo_key], candidate)
        if shas:
            picked.append((candidate, *shas))
    if len(picked) < REAL_TASKS:
        raise BuildError(
            f"found {len(picked)} usable pull requests for the {REAL_TASKS} real tasks; each needs a review "
            "record with at least one finding, from a configured repo, with its commits in the local clone or on origin"
        )
    picked.sort(key=lambda p: (tuple(-n for n in p[0].weight()), p[0].repo_key, p[0].pr))
    return picked, tried


def _plant_tasks(config: Config, candidates: list[Candidate], planter: Planter, git: GitRunner, made: list) -> list[tuple[Task, int]]:
    cleanest = sorted(candidates, key=lambda c: (c.weight(), c.repo_key, c.pr))
    planted: list[tuple[Task, int]] = []
    for candidate in _one_repo_at_a_time(cleanest):
        if len(planted) == PLANTED_TASKS:
            break
        repo = config.repos[candidate.repo_key]
        shas = _resolve(git, repo, candidate)
        if not shas:
            continue
        head, base = shas
        task_id = _new_id("t")
        try:
            diff = git(repo.path, "diff", f"{base}...{head}")
            if diff.returncode != 0:
                raise BuildError(f"git diff failed: {diff.stderr.strip()}")
            plan = planter(PlantRequest(task_id=task_id, data_class=repo.data_class, change=diff.stdout))
            check_plan(plan)
            result = plant(repo.path, base_ref=base, head_ref=head, bug_patch=plan.patch, opaque_id=task_id, git=git)
        except (BuildError, PlantError, TaskError) as exc:
            _warn(f"could not plant a bug in {candidate.repo_key} PR #{candidate.pr}, trying the next one: {exc}")
            continue
        made.append((repo.path, f"refs/heads/{result.branch}"))
        base_ref = f"refs/ate/tasks/{task_id}/base"
        _create_ref(git, repo.path, base_ref, result.base, made)
        known = (*candidate.findings, plan.finding)
        task = _task(task_id, "planted", repo, f"refs/heads/{result.branch}", base_ref, known)
        planted.append((task, candidate.pr))
    if len(planted) < PLANTED_TASKS:
        raise BuildError(f"planted {len(planted)} of {PLANTED_TASKS} bugs; see the warnings above")
    return planted


def check_plan(plan: BugPlan) -> None:
    """Refuse a planted finding that is not critical or high, or not inside the bug patch."""
    finding = plan.finding
    if finding.severity not in PLANTED_SEVERITIES:
        raise BuildError(f"the planted finding is {finding.severity!r}; a planted bug must be critical or high")
    hunks = _patched_lines(plan.patch)
    if finding.file not in hunks:
        raise BuildError(f"the planted finding names {finding.file!r}, which the bug patch does not change")
    if finding.line is None or not any(first <= finding.line <= last for first, last in hunks[finding.file]):
        raise BuildError(f"the planted finding's line {finding.line} is outside the bug patch's hunks in {finding.file}")


def _patched_lines(patch: str) -> dict[str, list[tuple[int, int]]]:
    """For each file the patch changes, the line ranges its hunks cover after the patch.

    Ranges are counted from the hunk bodies, not the @@ counts, which a model may get wrong
    (plant applies with --recount)."""
    hunks: dict[str, list[tuple[int, int]]] = {}
    path: str | None = None
    first = line = None
    for text in patch.splitlines():
        header = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", text)
        if text.startswith("+++ "):
            target = text[4:].split("\t")[0].strip()
            path = None if target == "/dev/null" else target.removeprefix("b/")
            first = line = None
        elif header and path is not None:
            first = line = int(header.group(1))
            hunks.setdefault(path, []).append((first, first))
        elif first is not None and text[:1] in (" ", "+"):
            hunks[path][-1] = (first, line)
            line += 1
    return hunks


def _one_repo_at_a_time(candidates: Iterable[Candidate]) -> Iterator[Candidate]:
    """Keep each repo's order, but take one candidate from each repo in turn."""
    queues: dict[str, list[Candidate]] = {}
    for candidate in candidates:
        queues.setdefault(candidate.repo_key, []).append(candidate)
    while any(queues.values()):
        for queue in queues.values():
            if queue:
                yield queue.pop(0)


def _candidate(repo: Repo, record: dict) -> Candidate:
    if not record.get("base_sha"):
        raise ValueError("the record has no base_sha")
    outcomes = record.get("outcomes") or {}
    findings = []
    for f in record["findings"]:
        if (outcomes.get(f["id"]) or {}).get("outcome") in DROPPED_OUTCOMES:
            continue
        label = str(f.get("label") or "").strip().lower().rstrip(":")
        severity = LABEL_SEVERITY.get(label) or SEVERITY_MAP.get(f["severity"])
        if severity is None:
            raise ValueError(f"finding {f['id']} has severity {f['severity']!r}; expected one of {', '.join(SEVERITY_MAP)}")
        summary = str(f["summary"])
        description = f"{summary} (class: {f['class']})" if f.get("class") else summary
        findings.append(
            Finding(id=str(f["id"]), severity=severity, file=f["file"], line=f.get("line"), title=summary, description=description)
        )
    return Candidate(repo_key=repo.key, pr=int(record["pr"]), head=record["head_sha"], base=record["base_sha"], findings=tuple(findings))


def _resolve(git: GitRunner, repo: Repo, candidate: Candidate) -> tuple[str, str] | None:
    """Full head and base shas, from the local clone first, then from origin's pull ref."""

    def commit(sha: str) -> str | None:
        result = git(repo.path, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
        return result.stdout.strip() if result.returncode == 0 else None

    head, base = commit(candidate.head), commit(candidate.base)
    if head is None or base is None:
        git(repo.path, "fetch", "--no-tags", "-q", "origin", f"pull/{candidate.pr}/head")
        head, base = commit(candidate.head), commit(candidate.base)
    if head is None or base is None:
        missing = "head" if head is None else "base"
        _warn(f"skipped {repo.key} PR #{candidate.pr}: its {missing} commit is neither local nor on origin")
        return None
    return head, base


def _create_ref(git: GitRunner, repo_path: Path, ref: str, sha: str, made: list) -> None:
    result = git(repo_path, "update-ref", "-m", "agent-team-eval build-tasks", ref, sha, "")
    if result.returncode != 0:
        raise BuildError(f"could not create {ref}: {result.stderr.strip()}")
    made.append((repo_path, ref))


def _task(task_id: str, kind: str, repo: Repo, head_ref: str, base_ref: str, known: tuple[Finding, ...]) -> Task:
    return Task(
        id=task_id, kind=kind, source_repo=repo.key, head_ref=head_ref, base_ref=base_ref,
        data_class=repo.data_class, known_answer=known, review_instructions=REVIEW_INSTRUCTIONS,
    )


def _parse_plan(stdout: str) -> BugPlan:
    try:
        text = reply_text(stdout)
    except ReplyError as exc:
        raise BuildError(f"the planter's reply cannot be used: {exc}") from None
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    try:
        plan = json.loads(fenced.group(1) if fenced else text)
    except json.JSONDecodeError:
        raise BuildError("the planter's answer is not the JSON object asked for") from None
    if not isinstance(plan, dict):
        raise BuildError("the planter's answer is not the JSON object asked for")
    patch, finding = plan.get("patch"), plan.get("finding")
    if not isinstance(patch, str) or not patch.strip() or not isinstance(finding, dict):
        raise BuildError("the planter's JSON has no patch or no finding")
    try:
        known = Finding(
            id="P1", severity=finding["severity"], file=finding["file"], line=finding.get("line"),
            title=finding["title"], description=finding.get("description", ""),
        )
    except (KeyError, TaskError) as exc:
        raise BuildError(f"the planter's finding cannot be used: {exc}") from None
    return BugPlan(patch=patch, finding=known)


def _summarise(task_set: TaskSet, prs: dict[str, int], set_dir: Path, out: Callable[[str], None]) -> None:
    kinds = Counter(task.kind for task in task_set.tasks)
    out(f"Task set {task_set.id}: {task_set.status}, {len(task_set.tasks)} tasks "
        f"({kinds['real']} real, {kinds['planted']} planted)")
    for task in task_set.tasks:
        counts = Counter(f.severity for f in task.known_answer)
        known = ", ".join(f"{counts[s]} {s}" for s in SEVERITIES if counts[s]) or "none"
        out(f"  {task.id}  {task.kind:<7}  {task.source_repo}  {task.data_class}  PR #{prs[task.id]}  known: {known}")
    out(f"Files: {set_dir}")
    out(f"Check each known answer, edit task.json where it is wrong, then run: agent-team-eval approve {task_set.id}")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


def _new_set_id() -> str:
    return f"set-{datetime.now(timezone.utc):%Y%m%d}-{secrets.token_hex(3)}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _warn(message: str) -> None:
    print(f"agent-team-eval build-tasks: warning: {message}", file=sys.stderr)
