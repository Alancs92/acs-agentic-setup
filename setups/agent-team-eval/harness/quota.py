"""Quota readings and the gate the nightly loop checks before every run (R7, D9).

A reading is a login's 5-hour and 7-day utilization as fractions (0 to 1), with each
window's reset time. It always comes from the probe: headless `claude -p ok` on the login
with the smallest model and stream-json output. Its `rate_limit_event` carries both windows
in `rate_limit_info.unifiedWindows` (`utilization` is 0 to 1). The probe costs one tiny
model call before each run. It is pluggable, so tests never run it.

Status-line snapshots (harness/hooks/statusline.py) never decide the gate: a run can run
shell commands, so anything it could write must not open the gate. They feed the run's
metrics only (harness/metrics.py validates each record).

No reading means the quota is unknown, and the gate stops the night (fail safe).

The gate stops before a run when any of these holds, checked in this order:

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


class QuotaError(Exception):
    """No reading could be had. The message says why."""


@dataclass(frozen=True)
class Reading:
    five_hour: float  # 0 to 1
    seven_day: float  # 0 to 1
    five_hour_resets_at: float | None  # Unix seconds
    seven_day_resets_at: float | None
    at: float  # when it was read, Unix seconds
    source: str  # probe (or a test's name)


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
    """The last `rate_limit_event` in stream-json output that has both windows."""
    found = None
    for event in parse_jsonl(text):
        if event.get("type") != "rate_limit_event":
            continue
        windows = (event.get("rate_limit_info") or {}).get("unifiedWindows") or {}
        five, seven = windows.get("five_hour"), windows.get("seven_day")
        if _number(five, "utilization") is not None and _number(seven, "utilization") is not None:
            for name, value in (("five_hour", five["utilization"]), ("seven_day", seven["utilization"])):
                if not (math.isfinite(value) and 0 <= value <= 1):  # NaN compares false against every cap
                    raise QuotaError(f"the probe's {name} utilization {value!r} is not a number from 0 to 1")
            found = Reading(five_hour=float(five["utilization"]), seven_day=float(seven["utilization"]),
                            five_hour_resets_at=_number(five, "resetsAt"), seven_day_resets_at=_number(seven, "resetsAt"),
                            at=at, source="probe")
    if found is None:
        raise QuotaError("the probe output has no rate_limit_event with both windows (is the login a subscriber?)")
    return found


# The gate.


@dataclass(frozen=True)
class Decision:
    go: bool
    kind: str  # ok | weekly-max | weekly-cap | five-hour-cap | quota-unknown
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


def _pct(fraction: float) -> str:
    return f"{fraction * 100:.0f}%"
