"""Quota readings and the gate the nightly loop checks before every run (R7, D9).

A reading comes from the probe: headless `claude -p ok` on the login with the smallest
model and stream-json output. Its `rate_limit_event` says which kind of limit the login has,
so a login never has to say:

  - `windows` (Pro, Max, Team): the 5-hour and 7-day utilization as fractions (0 to 1), with
    each window's reset time, from `rate_limit_info.unifiedWindows`. Every cap below applies.
  - `overage` (an org billed by spend, as Enterprise is): no utilization at all, only the
    status (`allowed`, `allowed_warning`, `rejected`) and when the spend period resets
    (`rateLimitType: overage`, `resetsAt`). The gate runs while the status is `allowed` and
    stops at a warning or a rejection; the share caps cannot apply, as there is no share.

When one output has both, the windows win: they carry the numbers every cap needs. An overage
reading fails closed in three ways, as the kind is read and not configured:

  - only the last `rate_limit_event` can give it, so a later event the gate cannot judge never
    leaves an earlier `allowed` standing;
  - the event must say `isUsingOverage: false`: a plan with windows that is past its limit and
    spends extra usage may send an overage event with no windows, and it must not pass for a
    login billed by spend, which has no caps;
  - a login that changes kind during a night stops the gate.

The probe costs one tiny model call before each run. It is pluggable, so tests never run it.

Status-line snapshots (harness/hooks/statusline.py) never decide the gate: a run can run
shell commands, so anything it could write must not open the gate. They feed the run's
metrics only (harness/metrics.py validates each record).

No reading means the quota is unknown, and the gate stops the night (fail safe).

For a `windows` login, the gate stops before a run when any of these holds, checked in
this order:

  - the login's 7-day utilization is at `weekly_max` or above (an absolute ceiling, so a
    round never eats the owner's last weekly headroom, whatever each night spent),
  - this night has used `weekly_night_cap` of the login's weekly limit, or
  - the login's 5-hour window is at `five_hour_cap` or above.

One gate is one night (one start of the nightly loop). Its first reading per login is
that night's baseline, so each night may spend up to the cap and a round stopped at the
cap runs again the next night. The night's use is kept per login in the night's log in
the round state (`nights[].quota`), as segments: a weekly reset during the night opens a
new segment that starts at 0, and the night's use is the sum of (last - start).
"""

from __future__ import annotations

import math
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from harness.claude_cli import SETTINGS_OFF, PinError, harness_cwd, headless_env, pin_check
from harness.config import Config, Login, Quota
from harness.jsonio import parse_jsonl
from harness.launch import UNSET_ENV

PROBE_MODEL = "haiku"  # the smallest model: the probe only needs the response's rate-limit event
PROBE_PROMPT = "ok"
EMPTY_MCP = '{"mcpServers": {}}'
RESET_TOLERANCE_SECONDS = 3600  # a weekly reset moves resets_at by days; small moves are noise
DROP_TOLERANCE = 0.05  # weekly use never falls inside one window: a fall of more than 5 points is a reset
OVERAGE_STATUSES = ("allowed", "allowed_warning", "rejected")  # the statuses the gate can judge


class QuotaError(Exception):
    """No reading could be had. The message says why."""


@dataclass(frozen=True)
class Reading:
    five_hour: float | None  # 0 to 1; None for an overage login
    seven_day: float | None  # 0 to 1; None for an overage login
    five_hour_resets_at: float | None  # Unix seconds
    seven_day_resets_at: float | None
    at: float  # when it was read, Unix seconds
    source: str  # probe (or a test's name)
    kind: str = "windows"  # windows | overage (billed by spend: no utilization)
    status: str | None = None  # an overage login's status: one of OVERAGE_STATUSES
    resets_at: float | None = None  # when an overage login's spend period resets, Unix seconds


Probe = Callable[[Login], Reading]
"""Read a login's quota now. Raise QuotaError if it cannot."""

Reader = Probe


# The reader.


def current_reading(data_dir: Path, login: Login, *, probe: Probe, now: float) -> Reading:
    """The probe's reading, always. Raises QuotaError. Nothing under `data_dir` is read: a
    run may write there (its run dir), and what a run writes never decides the gate."""
    return probe(login)


def claude_probe(config: Config, *, timeout: float = 120) -> Probe:
    """The default probe: `claude -p ok --model haiku --output-format stream-json --verbose`
    on the login's CLAUDE_CONFIG_DIR, with no tools, no MCP servers and no saved session."""

    pinned = pin_check(config)

    def probe(login: Login) -> Reading:
        try:
            pinned()
        except PinError as exc:
            raise QuotaError(f"the quota probe cannot run: {exc}") from None
        command = [
            str(config.claude_bin), "-p", PROBE_PROMPT, "--model", PROBE_MODEL,
            "--output-format", "stream-json", "--verbose",
            "--tools", "", "--strict-mcp-config", "--mcp-config", EMPTY_MCP,
            "--no-session-persistence", *SETTINGS_OFF,
        ]
        env = headless_env(login, UNSET_ENV)
        with harness_cwd(config.data_dir, "quota-") as cwd:
            try:
                result = subprocess.run(command, capture_output=True, text=True, cwd=cwd, env=env,
                                        timeout=timeout, stdin=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise QuotaError(f"the quota probe could not run {config.claude_bin}: {type(exc).__name__}") from None
        if result.returncode != 0:
            raise QuotaError(f"the quota probe exited with {result.returncode}: {result.stderr.strip()[:200]}")
        return parse_probe_output(result.stdout, at=time.time())

    return probe


def parse_probe_output(text: str, *, at: float) -> Reading:
    """The last `rate_limit_event` in stream-json output that has both windows, else an overage
    reading, which only the last `rate_limit_event` can give (see the module docstring)."""
    found = spend = refused = None
    for event in parse_jsonl(text):
        if event.get("type") != "rate_limit_event":
            continue
        info = event.get("rate_limit_info")
        info = info if isinstance(info, dict) else {}
        spend = refused = None  # a later event the gate cannot judge never leaves an earlier allowed standing
        if info.get("rateLimitType") == "overage" and info.get("status") in OVERAGE_STATUSES:
            if info.get("isUsingOverage") is not False:
                refused = ("the overage event does not say isUsingOverage: false, so it may be a plan with usage "
                           "windows that is past its limit and spends extra usage, whose caps it cannot show")
            else:
                spend = Reading(five_hour=None, seven_day=None, five_hour_resets_at=None, seven_day_resets_at=None,
                                at=at, source="probe", kind="overage", status=info["status"],
                                resets_at=_number(info, "resetsAt"))
        windows = info.get("unifiedWindows")
        windows = windows if isinstance(windows, dict) else {}
        five, seven = windows.get("five_hour"), windows.get("seven_day")
        if _number(five, "utilization") is not None and _number(seven, "utilization") is not None:
            for name, value in (("five_hour", five["utilization"]), ("seven_day", seven["utilization"])):
                if not (math.isfinite(value) and 0 <= value <= 1):  # NaN compares false against every cap
                    raise QuotaError(f"the probe's {name} utilization {value!r} is not a number from 0 to 1")
            found = Reading(five_hour=float(five["utilization"]), seven_day=float(seven["utilization"]),
                            five_hour_resets_at=_number(five, "resetsAt"), seven_day_resets_at=_number(seven, "resetsAt"),
                            at=at, source="probe")
    if found is None and refused:
        raise QuotaError(refused)
    if found is None and spend is None:
        raise QuotaError("the probe output has no rate_limit_event with both windows or with an overage status "
                         f"({', '.join(OVERAGE_STATUSES)}): is the login a subscriber?")
    return found or spend


# The gate.


@dataclass(frozen=True)
class Decision:
    go: bool
    kind: str  # ok | weekly-max | weekly-cap | five-hour-cap | overage-warning | overage-rejected | quota-unknown
    reason: str
    night_weekly: float | None = None
    five_hour: float | None = None


class QuotaGate:
    """Decide, before each run, whether the night may start it. Make one per night, with
    that night's quota log (`night`, a dict it fills per login): segments, weekly_used and
    the last reading."""

    def __init__(self, caps: Quota, night: dict, read: Reader):
        self.caps, self.night, self.read = caps, night, read

    def check(self, login: Login) -> Decision:
        try:
            reading = self.read(login)
        except QuotaError as exc:
            return Decision(False, "quota-unknown", f"the quota of login {login.name} is unknown: {exc}")
        except Exception as exc:  # any other failure of the probe is no reading too, and is recorded
            return Decision(False, "quota-unknown",
                            f"the quota of login {login.name} is unknown: the probe failed ({type(exc).__name__}: {exc})"[:300])
        before = self.night.get(login.name, {})
        earlier = "overage" if before.get("limit") == "overage" else "windows" if "segments" in before else None
        if earlier is not None and earlier != reading.kind:
            return Decision(False, "quota-unknown",
                            f"login {login.name} read as {_KIND_WORDS[earlier]} earlier tonight and as "
                            f"{_KIND_WORDS[reading.kind]} now; the gate cannot judge a login that changes kind "
                            "during a night")
        if reading.kind == "overage":
            return self._check_overage(login.name, reading)
        used = self._record(login.name, reading)
        if round(reading.seven_day, 6) >= self.caps.weekly_max:  # 0.7999999 is 80%
            return Decision(False, "weekly-max",
                            f"login {login.name}'s weekly limit is at {_pct(reading.seven_day)}; "
                            f"runs stop at {_pct(self.caps.weekly_max)} of it (weekly_max)", used, reading.five_hour)
        if used >= self.caps.weekly_night_cap:
            return Decision(False, "weekly-cap",
                            f"tonight has used {_pct(used)} of login {login.name}'s weekly limit; "
                            f"the nightly cap is {_pct(self.caps.weekly_night_cap)}", used, reading.five_hour)
        if round(reading.five_hour, 6) >= self.caps.five_hour_cap:  # 0.7999999 is 80%
            return Decision(False, "five-hour-cap",
                            f"login {login.name}'s 5-hour window is at {_pct(reading.five_hour)}; "
                            f"the cap is {_pct(self.caps.five_hour_cap)}", used, reading.five_hour)
        return Decision(True, "ok", f"weekly use tonight {_pct(used)}, 5-hour window {_pct(reading.five_hour)}",
                        used, reading.five_hour)

    def _check_overage(self, login: str, reading: Reading) -> Decision:
        """A login billed by spend has no share to cap: it runs while its status is allowed."""
        entry = self.night.setdefault(login, {})
        entry.update(limit="overage", status=reading.status, resets_at=reading.resets_at, last_reading=asdict(reading))
        until = f"; it resets {_when(reading.resets_at)}" if reading.resets_at is not None else ""
        if reading.status == "rejected":
            return Decision(False, "overage-rejected",
                            f"login {login}'s spend limit is reached (overage status rejected){until}")
        if reading.status == "allowed_warning":
            return Decision(False, "overage-warning",
                            f"login {login} is near its spend limit (overage status allowed_warning){until}; "
                            "runs stop at the warning")
        return Decision(True, "ok", f"login {login} is billed by spend; overage status allowed{until}")

    def _record(self, login: str, reading: Reading) -> float:
        entry = self.night.setdefault(login, {"segments": []})
        segments = entry["segments"]
        if not segments:  # the night's baseline
            segments.append({"start": reading.seven_day, "opened_at": reading.at})
        elif _new_window(segments[-1], reading):
            segments.append({"start": 0.0, "opened_at": reading.at})
        segments[-1].update(last=reading.seven_day, last_at=reading.at, resets_at=reading.seven_day_resets_at)
        entry["weekly_used"] = round(sum(max(0.0, s["last"] - s["start"]) for s in segments), 6)
        entry["five_hour"] = reading.five_hour
        entry["last_reading"] = asdict(reading)
        return entry["weekly_used"]


def _new_window(segment: dict, reading: Reading) -> bool:
    before, now = segment.get("resets_at"), reading.seven_day_resets_at
    if isinstance(before, (int, float)) and isinstance(now, (int, float)) and now > before + RESET_TOLERANCE_SECONDS:
        return True
    return round(segment["last"] - reading.seven_day, 6) > DROP_TOLERANCE


def _number(window, key: str) -> float | None:
    value = window.get(key) if isinstance(window, dict) else None
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


_KIND_WORDS = {"windows": "a plan with usage windows", "overage": "billed by spend"}


def _when(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))


def _pct(fraction: float) -> str:
    return f"{fraction * 100:.0f}%"
