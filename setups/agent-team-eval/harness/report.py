"""The scorecard: rank the architectures of a round, show spread and cost, and summarise (R8, R9).

`report <round-id>` reads every started run of the round (see harness/judge.py for which
runs those are) with its status.json and metrics.json (both rebuilt by the harness when the
run finished), its judgement (rounds/<round-id>/judgements/<run-id>.json, the judge's own)
and its task and architecture from the round plan, never from the run dir, and writes to
rounds/<round-id>/:

  scorecard.json, scorecard.md  the full scorecard: ranking, every run with its cost, the
                                spread per task, the spot-check picks
  summary.md                    a short summary with no code, diffs, file paths or repo
                                names, for the owner's private notes; also printed
  spot-check-picks.json         the two runs picked for the owner's spot-check, kept so the
                                picks do not move when the report runs again

Ranking (D6): pass rate, then mean interruptions, then mean wall-clock, then mean token
cost, each lower is better after the first. Token cost weights the tokens in metrics.json
like price: input 1, output 5, cache write 1.25, cache read 0.1. It stands in for quota,
because quota readings come in whole percentage points, so one run's quota change is
nearly always 0 or 1. Quota points still show per run, and the round state's `nights[]`
gives each night's share of the weekly limit. A run that did not end `done` (stuck,
invalid-output, failed) or that the judge could not score is a fail; its metrics still
show and still count in the means.

When the config sets `[report] notes_dir`, summary.md is also copied there as
`agent-team-eval-<round-id>.md` (R9). The config loader refuses a notes_dir inside the repo,
and the copy checks again with the same guard (config.ensure_outside_repo). A copy that
fails is a warning: the scorecard, the summary and the round-end alert go ahead.

A team run (C or D) whose metrics.json has `team_degenerate` true got no message from any
teammate, so the lead reviewed alone. It still counts, but the scorecard marks it in a
Warning column and the summary says how many there were. A missing field is false.

Spot-checks (R8): two judged runs are picked with a random generator seeded from the
round's seed. The owner may write rounds/<round-id>/spot-checks.json:

  {"<run-id>": {"passed": true, "score": 0.75, "note": "optional"}}

For a picked run, the owner's `passed` (and `score`, if given) replace the judge's.
Entries for runs that were not picked are ignored with a warning.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Callable, Iterable

from harness import held, notify
from harness.config import Config, ConfigError, ensure_outside_repo
from harness.jsonio import read_json, write_json, write_text
from harness.judge import JudgeError, judgement_path, round_run_dirs, round_state, run_identity
from harness.launch import TEAM_ARCHITECTURES

TOKEN_COST_WEIGHTS = {
    "input_tokens": 1.0,
    "output_tokens": 5.0,
    "cache_creation_input_tokens": 1.25,
    "cache_read_input_tokens": 0.1,
}
"""Token cost in input-token equivalents, weighted like price."""

SPOT_CHECK_COUNT = 2
SPOT_CHECKS_FILE = "spot-checks.json"
PICKS_FILE = "spot-check-picks.json"
NOTES_NAME = "agent-team-eval-{round_id}.md"
DEGENERATE_WARNING = "no teammate message: the lead reviewed alone"
CLEAN_FORBIDDEN_CHARS = ("/", "\\", "`")
_FILE_NAME = re.compile(r"\b[A-Za-z_][\w-]*\.[A-Za-z]{1,5}\b")


class ReportError(Exception):
    """The scorecard cannot be written. The message says what to do first."""


def write_report(config: Config, round_id: str, *, out: Callable[[str], None] = print) -> dict:
    """Write the full scorecard and the summary for the round; print the summary. Returns the scorecard."""
    try:
        state = round_state(config.data_dir, round_id)
        run_dirs = round_run_dirs(config.data_dir, round_id)
    except JudgeError as exc:
        raise ReportError(str(exc)) from None
    round_dir = Path(config.data_dir) / "rounds" / round_id
    if not run_dirs:
        raise ReportError(f"round {round_id!r} has no started run yet, so there is nothing to report")

    judgements = {d.name: judgement_path(config.data_dir, round_id, d.name) for d in run_dirs}
    unjudged = [f"{d.name} ({held.status_of(d).get('status') or 'no status'})"
                for d in run_dirs if not judgements[d.name].is_file()]
    if unjudged:
        old = [d.name for d in run_dirs if not judgements[d.name].is_file() and (d / "judgement.json").exists()]
        hint = (f" Runs {', '.join(old)} have a judgement in the old place (the run dir), from before judgements "
                "moved to the round dir; it is never read, so `judge` asks the model for them again." if old else "")
        raise ReportError(f"runs {', '.join(unjudged)} have no judgement; run `judge {round_id}` first, "
                          f"after every run has ended.{hint}")
    runs = [_run_row(d, judgements[d.name], run_identity(state, d)) for d in run_dirs]

    picks = _picks(round_dir, state.get("seed", round_id), runs)
    overridden = _apply_owner_verdicts(round_dir / SPOT_CHECKS_FILE, runs, picks, warn=lambda m: out(f"warning: {m}"))
    card = {
        "round_id": round_id,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ranking": _rank(runs),
        "spread": _spread(runs),
        "runs": runs,
        "nights": _nights(state),
        "spot_checks": {"picked": picks, "overridden": overridden, "file": SPOT_CHECKS_FILE},
    }

    write_json(round_dir / "scorecard.json", card)
    write_text(round_dir / "scorecard.md", _scorecard_md(card))
    summary = _summary(card)
    _check_clean(summary, _forbidden_terms(config))
    write_text(round_dir / "summary.md", summary)
    out(summary.rstrip("\n"))
    copy = _copy_to_notes(config, round_id, summary, warn=lambda m: out(f"warning: {m}"))
    if copy:
        out(f"Summary copied to {copy}")
    return card


def _copy_to_notes(config: Config, round_id: str, summary: str, *, warn: Callable[[str], None]) -> Path | None:
    """Copy the summary to `[report] notes_dir`, if set. Never inside the repo; never fatal."""
    notes_dir = config.report.notes_dir
    if notes_dir is None:
        return None
    try:
        target = ensure_outside_repo(notes_dir, what="[report] notes_dir") / NOTES_NAME.format(round_id=round_id)
        write_text(target, summary)
    except (ConfigError, OSError) as exc:
        warn(f"the summary was not copied to [report] notes_dir: {exc}")
        return None
    return target


def _run_row(run_dir: Path, judgement_file: Path, identity: dict) -> dict:
    """One run's row. Task and architecture are the round plan's (`identity`), the judgement
    is the judge's own in the round dir; status.json and metrics.json are the files the
    finish step rebuilt after the run."""
    status = held.status_of(run_dir)
    # A held run's metrics.json is whatever a survivor left (the finish never wrote one).
    metrics = {} if held.record(run_dir.parent.parent, run_dir.name) else read_json(run_dir / "metrics.json")
    judgement = read_json(judgement_file)
    quota = metrics.get("quota") if isinstance(metrics.get("quota"), dict) else {}
    tokens = metrics.get("tokens")
    judged = judgement.get("status") == "judged" and status.get("status") == "done"
    architecture = identity.get("architecture") or judgement.get("architecture")
    return {
        "run_id": run_dir.name,
        "task_id": identity.get("task_id") or judgement.get("task_id"),
        "architecture": architecture,
        "status": status.get("status"),
        "judge_status": judgement.get("status"),
        "score": judgement.get("score") if judged else (None if judgement.get("status") == "judge-error" else 0.0),
        "passed": bool(judgement.get("passed")) and judged,
        "verdict_by": "judge",
        "interruptions": metrics.get("interruptions"),
        "wall_clock_seconds": metrics.get("wall_clock_seconds"),
        "tokens": sum(v for v in tokens.values() if isinstance(v, int)) if isinstance(tokens, dict) else None,
        "token_cost": _token_cost(tokens),
        "quota_five_hour": _delta(quota, "five_hour"),
        "quota_seven_day": _delta(quota, "seven_day"),
        "team_degenerate": architecture in TEAM_ARCHITECTURES and metrics.get("team_degenerate") is True,
        "flags": _flags(judgement) if judged else [],
    }


def _flags(judgement: dict) -> list[dict]:
    """The judge's flags for the owner (judge.file_flags): shown, never scored. The finding's
    `file` and id are run-written (result.json), and the supervising session reads the
    scorecard, so they show only as a plain relative path and a plain id; anything else is a
    placeholder (review 7, N1). The rest is harness data, still made one table-safe line."""
    flags = judgement.get("flags")
    keys = ("flag", "known_id", "known_file")

    def cell(value) -> str:
        return " ".join(str(value).split()).replace("|", "\\|")[:200] if value is not None else "-"

    def plain(value, pattern: re.Pattern, other: str) -> str:
        return value if isinstance(value, str) and pattern.fullmatch(value) else other

    return [{**{k: cell(f.get(k)) for k in keys},
             "finding": plain(f.get("finding"), _PLAIN_ID, "<other id>"),
             "file": plain(f.get("file"), _PLAIN_FILE, "<other file>")}
            for f in flags if isinstance(f, dict)] if isinstance(flags, list) else []


_PLAIN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
_PLAIN_FILE = re.compile(r"(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9_.-][A-Za-z0-9_./-]{0,199}")


def _token_cost(tokens) -> float | None:
    if not isinstance(tokens, dict):
        return None
    cost = sum(weight * tokens[name] for name, weight in TOKEN_COST_WEIGHTS.items()
               if isinstance(tokens.get(name), (int, float)) and not isinstance(tokens.get(name), bool))
    return round(cost, 1)


def _nights(state: dict) -> list[dict]:
    """Each night of the round: when it ended and why, its runs, and its share of each
    login's weekly limit (0 to 1) as the nightly loop logged it."""
    rows = []
    for night in state.get("nights") or []:
        if not isinstance(night, dict):
            continue
        quota = night.get("quota") if isinstance(night.get("quota"), dict) else {}
        used = {login: entry["weekly_used"] for login, entry in quota.items()
                if isinstance(entry, dict) and isinstance(entry.get("weekly_used"), (int, float))}
        rows.append({"night": night.get("night"), "end": night.get("end"), "runs": len(night.get("runs") or []),
                     "weekly_used": used, "weekly_used_total": round(sum(used.values()), 4)})
    return rows


def _delta(quota: dict, window: str) -> float | None:
    entry = quota.get(window)
    value = entry.get("delta") if isinstance(entry, dict) else None
    return value if isinstance(value, (int, float)) else None


def _picks(round_dir: Path, seed, runs: list[dict]) -> list[str]:
    run_ids = {r["run_id"] for r in runs}
    saved = read_json(round_dir / PICKS_FILE).get("runs")
    if isinstance(saved, list) and saved and set(saved) <= run_ids:
        return saved
    pool = sorted(r["run_id"] for r in runs if r["judge_status"] == "judged" and r["status"] == "done")
    picks = random.Random(f"{seed}:spot-check").sample(pool, k=min(SPOT_CHECK_COUNT, len(pool)))
    if len(picks) == SPOT_CHECK_COUNT:
        write_json(round_dir / PICKS_FILE, {"seed": seed, "runs": picks})
    return picks


def _apply_owner_verdicts(path: Path, runs: list[dict], picks: list[str], *, warn: Callable[[str], None]) -> list[str]:
    if not path.is_file():
        return []
    try:
        verdicts = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ReportError(f"{path.name} is not valid JSON: {exc}") from None
    if not isinstance(verdicts, dict):
        raise ReportError(f'{path.name} must be an object: {{"<run-id>": {{"passed": true, "score": 0.5}}}}')
    by_id = {r["run_id"]: r for r in runs}
    overridden = []
    for run_id, verdict in verdicts.items():
        if not isinstance(verdict, dict) or not isinstance(verdict.get("passed"), bool):
            raise ReportError(f"{path.name}: run {run_id!r} needs `passed` true or false")
        owner_score = verdict.get("score")
        if owner_score is not None and (isinstance(owner_score, bool) or not isinstance(owner_score, (int, float))
                                        or not 0 <= owner_score <= 1):
            raise ReportError(f"{path.name}: run {run_id!r} has score {owner_score!r}; use a number from 0 to 1")
        if run_id not in picks:
            warn(f"{path.name} has a verdict for {run_id}, which was not picked for the spot-check; it is ignored")
            continue
        row = by_id[run_id]
        row.update(passed=verdict["passed"], verdict_by="owner", owner_note=str(verdict.get("note") or ""))
        if owner_score is not None:
            row["score"] = float(owner_score)
        overridden.append(run_id)
    return overridden


def _rank(runs: list[dict]) -> list[dict]:
    rows = []
    for architecture in sorted({r["architecture"] for r in runs}):
        mine = [r for r in runs if r["architecture"] == architecture]
        passed = sum(1 for r in mine if r["passed"])
        rows.append({
            "architecture": architecture,
            "runs": len(mine),
            "passed": passed,
            "pass_rate": round(passed / len(mine), 4),
            "mean_score": _mean(r["score"] or 0.0 for r in mine),
            "mean_interruptions": _mean(r["interruptions"] for r in mine),
            "mean_wall_clock_seconds": _mean(r["wall_clock_seconds"] for r in mine),
            "mean_quota_five_hour": _mean(r["quota_five_hour"] for r in mine),
            "mean_quota_seven_day": _mean(r["quota_seven_day"] for r in mine),
            "mean_tokens": _mean(r["tokens"] for r in mine),
            "mean_token_cost": _mean(r["token_cost"] for r in mine),
            "stuck": sum(1 for r in mine if r["status"] == "stuck"),
            "invalid_output": sum(1 for r in mine if r["status"] == "invalid-output"),
            "other_fails": sum(1 for r in mine if r["status"] not in ("done", "stuck", "invalid-output")),
            "judge_errors": sum(1 for r in mine if r["judge_status"] == "judge-error"),
            "team_degenerate": sum(1 for r in mine if r["team_degenerate"]),
        })

    def last_if_missing(value):
        return (value is None, value or 0)

    rows.sort(key=lambda r: (-r["pass_rate"], last_if_missing(r["mean_interruptions"]),
                             last_if_missing(r["mean_wall_clock_seconds"]), last_if_missing(r["mean_token_cost"])))
    for rank, row in enumerate(rows, start=1):
        row["rank"] = rank
    return rows


def _spread(runs: list[dict]) -> list[dict]:
    """Per task and architecture: the scores of its runs and the gap between the highest and lowest.
    A run the judge could not score (no score) is left out."""
    groups: dict[tuple, list[float]] = {}
    for r in runs:
        scores = groups.setdefault((r["task_id"], r["architecture"]), [])
        if r["score"] is not None:
            scores.append(r["score"])
    return [
        {"task_id": task_id, "architecture": architecture, "scores": scores,
         "spread": round(max(scores) - min(scores), 4) if len(scores) > 1 else None}
        for (task_id, architecture), scores in sorted(groups.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1])))
    ]


def _mean(values: Iterable) -> float | None:
    known = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return round(mean(known), 4) if known else None


# Output.


def _scorecard_md(card: dict) -> str:
    lines = [f"# Scorecard: round {card['round_id']}", "", f"Generated {card['generated_at']}.", "",
             "## Ranking", "",
             "Pass rate, then mean interruptions, then mean wall-clock, then mean token cost (D6). Token cost is in "
             "input-token equivalents: input 1, output 5, cache write 1.25, cache read 0.1. Quota is in whole "
             "percentage points, too coarse to rank on, so it is shown but not ranked.", "",
             "| Rank | Architecture | Passed | Pass rate | Mean score | Interruptions | Wall-clock (min) "
             "| Token cost | Tokens | 5-hour quota (points) | 7-day quota (points) | Stuck | Invalid output | Judge errors |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in card["ranking"]:
        lines.append(
            f"| {r['rank']} | {r['architecture']} | {r['passed']} of {r['runs']} | {_pct(r['pass_rate'])} "
            f"| {_num(r['mean_score'], 2)} | {_num(r['mean_interruptions'], 1)} | {_minutes(r['mean_wall_clock_seconds'])} "
            f"| {_num(r['mean_token_cost'], 0)} | {_num(r['mean_tokens'], 0)} | {_num(r['mean_quota_five_hour'], 2)} "
            f"| {_num(r['mean_quota_seven_day'], 2)} | {r['stuck']} | {r['invalid_output']} | {r['judge_errors']} |"
        )
    lines += ["", "## Runs and cost", "",
              "| Run | Task | Architecture | Run status | Judge | Score | Passed | Verdict by | Interruptions "
              "| Wall-clock (min) | Token cost | Tokens | 5-hour quota (points) | 7-day quota (points) | Warning |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in card["runs"]:
        lines.append(
            f"| {r['run_id']} | {r['task_id']} | {r['architecture']} | {r['status']} | {r['judge_status']} "
            f"| {_num(r['score'], 2)} | {'yes' if r['passed'] else 'no'} | {r['verdict_by']} | {_num(r['interruptions'], 0)} "
            f"| {_minutes(r['wall_clock_seconds'])} | {_num(r['token_cost'], 0)} | {_num(r['tokens'], 0)} "
            f"| {_num(r['quota_five_hour'], 2)} | {_num(r['quota_seven_day'], 2)} "
            f"| {DEGENERATE_WARNING if r['team_degenerate'] else '-'} |"
        )
    lines += ["", "## Quota per night", "", "Each night's share of each login's weekly limit, from the nightly loop's log.",
              "", "| Night | Runs | Ended | Weekly limit used |", "|---|---|---|---|"]
    for n in card["nights"]:
        used = ", ".join(f"{login} {_pct1(v)}" for login, v in n["weekly_used"].items()) or "-"
        lines.append(f"| {n['night']} | {n['runs']} | {n['end'] or '-'} | {used} |")
    if not card["nights"]:
        lines.append("| - | - | - | no night logged |")
    lines += ["", "## Spread per task", "", "The gap between the highest and lowest score of one architecture's runs "
              "on one task.", "", "| Task | Architecture | Scores | Spread |", "|---|---|---|---|"]
    for s in card["spread"]:
        lines.append(f"| {s['task_id']} | {s['architecture']} | {', '.join(_num(x, 2) for x in s['scores'])} "
                     f"| {_num(s['spread'], 2)} |")
    flagged = [(r["run_id"], f) for r in card["runs"] for f in r.get("flags") or []]
    lines += ["", "## Flags for the owner", "",
              "A `matched` verdict whose finding names another file than the known finding. The judge's verdict "
              "and the score are kept as given; review these and record any change as a spot-check verdict.", ""]
    if flagged:
        lines += ["| Run | Finding | Known finding | Finding's file | Known file |", "|---|---|---|---|---|"]
        lines += [f"| {run_id} | {f['finding']} | {f['known_id']} | {f['file']} | {f['known_file']} |" for run_id, f in flagged]
    else:
        lines.append("None.")
    picks = card["spot_checks"]["picked"]
    lines += ["", "## Spot-checks", "",
              f"Picked for the owner: {', '.join(picks) or 'none (no judged run)'}.",
              f"Owner verdicts applied: {', '.join(card['spot_checks']['overridden']) or 'none yet'}.", "",
              f"To record a verdict, write `{SPOT_CHECKS_FILE}` in this folder and run `report` again:", "",
              "```json", '{"<run-id>": {"passed": true, "score": 0.75, "note": "optional"}}', "```", ""]
    return "\n".join(lines)


def _summary(card: dict) -> str:
    """Numbers and architecture names only, so it is safe for the owner's private notes."""
    runs = card["runs"]
    tasks = {r["task_id"] for r in runs}
    spread_by_arch: dict[str, list[float]] = {}
    for s in card["spread"]:
        if s["spread"] is not None:
            spread_by_arch.setdefault(s["architecture"], []).append(s["spread"])
    lines = [f"# Agent team eval: round {card['round_id']}", "",
             f"{len(runs)} runs on {len(tasks)} {'task' if len(tasks) == 1 else 'tasks'}, "
             f"{len(card['ranking'])} architectures. Ranked by pass rate, then interruptions, then time, then token cost.",
             "Ranking: " + ", ".join(f"{r['rank']} {r['architecture']}" for r in card["ranking"]) + ".", ""]
    for r in card["ranking"]:
        spread = _mean(spread_by_arch.get(r["architecture"], []))
        lines.append(
            f"{r['rank']}. {r['architecture']}: passed {r['passed']} of {r['runs']} ({_pct(r['pass_rate'])}), "
            f"mean score {_num(r['mean_score'], 2)}. Per run: {_num(r['mean_interruptions'], 1)} interruptions, "
            f"{_minutes(r['mean_wall_clock_seconds'])} minutes, token cost {_num(r['mean_token_cost'], 0)} "
            f"({_num(r['mean_tokens'], 0)} tokens), {_quota(r['mean_quota_five_hour'])} points of the 5-hour window. "
            f"Spread between runs of a task: {_num(spread, 2)}."
        )
    stuck = sum(r["stuck"] for r in card["ranking"])
    invalid = sum(r["invalid_output"] for r in card["ranking"])
    other = sum(r["other_fails"] for r in card["ranking"])
    errors = sum(r["judge_errors"] for r in card["ranking"])
    lines.append("")
    lines.append(f"Fails: {stuck} stuck, {invalid} invalid output, {other} other." if stuck or invalid or other
                 else "No run got stuck, failed or wrote invalid output.")
    if errors:
        lines.append(f"{errors} runs could not be judged; they count as fails until the judge runs again.")
    degenerate = [(r["architecture"], r["team_degenerate"]) for r in card["ranking"] if r["team_degenerate"]]
    if degenerate:
        lines.append(f"Warning: {sum(n for _, n in degenerate)} team runs got no message from any teammate, so the "
                     "lead reviewed alone and the result is not a team result ("
                     + ", ".join(f"{architecture} {n}" for architecture, n in degenerate) + ").")
    if card["nights"]:
        lines.append("Quota per night (share of the weekly limit, all logins): "
                     + ", ".join(f"{n['night']} {_pct1(n['weekly_used_total'])}" for n in card["nights"]) + ".")
    flagged = sum(len(r.get("flags") or []) for r in runs)
    if flagged:
        lines.append(f"Flags: {flagged} matched verdicts name another file than the known finding; the scores are "
                     "unchanged, see the scorecard's flags for the owner.")
    picked, overridden = card["spot_checks"]["picked"], card["spot_checks"]["overridden"]
    lines.append(f"Spot-checks: {len(picked)} runs picked for the owner, {len(overridden)} owner verdicts applied.")
    return "\n".join(lines) + "\n"


def _forbidden_terms(config: Config) -> list[str]:
    terms = [str(config.data_dir), str(Path.home())]
    for key, repo in config.repos.items():
        terms += [key, str(repo.path), repo.path.name, repo.record_repo, *repo.record_repo.split("/")]
    return [t for t in terms if t]


def _check_clean(summary: str, forbidden: list[str]) -> None:
    """Refuse to write a summary that holds a path, code or a repo name (fail closed)."""
    problems = [repr(c) for c in CLEAN_FORBIDDEN_CHARS if c in summary]
    problems += [repr(t) for t in forbidden if re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", summary)]
    problems += [repr(m) for m in _FILE_NAME.findall(summary)]
    if problems:
        raise ReportError(f"the summary would contain {', '.join(problems)}; nothing was written to summary.md")


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def _num(value, places: int) -> str:
    if value is None:
        return "-"
    return f"{value:.{places}f}"


def _quota(points) -> str:
    return "unknown" if points is None else f"{points:.1f}"


def _pct1(fraction) -> str:
    return "-" if fraction is None else f"{fraction * 100:.1f}%"


def _minutes(seconds) -> str:
    return "-" if seconds is None else f"{seconds / 60:.1f}"


# Command: `report <round-id>` (registered in harness/cli.py).


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("round_id", metavar="ROUND_ID", help="the round to report on; judge it first")
    parser.add_argument("--alert", action="store_true",
                        help="also send the round-end alert (once per round; see [alerts] in the config)")


def run(config: Config, args: argparse.Namespace, *, transport: notify.Transport | None = None) -> int:
    """Write the scorecard. With --alert, send the round-end alert through `transport`
    (default: the alert hub from the config's [alerts])."""
    try:
        write_report(config, args.round_id)
    except ReportError as exc:
        print(f"agent-team-eval report: refused: {exc}", file=sys.stderr)
        return 2
    round_dir = Path(config.data_dir) / "rounds" / args.round_id
    print(f"Full scorecard: {round_dir / 'scorecard.md'}")
    if not args.alert:
        return 0
    outcome = notify.round_end(config, args.round_id, (round_dir / "summary.md").read_text(), transport=transport)
    if outcome == "unsent":
        error = read_json(round_dir / notify.ALERTS_FILE).get(notify.dedupe_key("round", args.round_id), {}).get("error")
        print(f"agent-team-eval report: the round-end alert was not sent ({error}); "
              "the next `report --alert` tries again", file=sys.stderr)
    elif outcome == "skipped":
        print("Round-end alert skipped: [alerts] is not configured.")
    else:
        print("Round-end alert sent." if outcome == "sent" else "Round-end alert already sent for this round; not sent again.")
    return 0
