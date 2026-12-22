"""The docs keep up with the code: the README's config table lists every key of
config.example.toml with the default the loader really uses, and INDEX.md names every
module and test file."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from conftest import SETUP_DIR
from harness.config import DEFAULT_DATA_DIR, ConfigError, load_config
from harness.launch import DEFAULT_TMUX_SOCKET

README = SETUP_DIR / "README.md"
EXAMPLE = SETUP_DIR / "config.example.toml"
INDEX = SETUP_DIR / "INDEX.md"

# The smallest config that loads, with one login and one repo; each REQUIRED line is needed.
MINIMAL = """\
data_dir = "{data_dir}"

[logins.one]
config_dir = "/logins/one"

[repos.one]
path = "/repos/one"
record_repo = "owner/one"
data_class = "public"
"""
REQUIRED = {
    "[logins.<name>] config_dir": 'config_dir = "/logins/one"\n',
    "[repos.<key>] path": 'path = "/repos/one"\n',
    "[repos.<key>] record_repo": 'record_repo = "owner/one"\n',
    "[repos.<key>] data_class": 'data_class = "public"\n',
}

VALUES = {
    "claude_bin": lambda c: c.claude_bin,
    "claude_version": lambda c: c.claude_version,
    "model": lambda c: c.model,
    "effort": lambda c: c.effort,
    "runs_per_task": lambda c: c.runs_per_task,
    "max_concurrent": lambda c: c.max_concurrent,
    "stuck_minutes": lambda c: c.stuck_minutes,
    "idle_minutes": lambda c: c.idle_minutes,
    "poll_seconds": lambda c: c.poll_seconds,
    "tmux_socket": lambda c: c.tmux_socket or DEFAULT_TMUX_SOCKET,  # unset means the harness's own server
    "review_guide": lambda c: c.review_guide,
    "[quota] weekly_night_cap": lambda c: c.quota.weekly_night_cap,
    "[quota] five_hour_cap": lambda c: c.quota.five_hour_cap,
    "[quota] night_timezone": lambda c: c.quota.night_timezone,
    "[quota] weekly_max": lambda c: c.quota.weekly_max,
    "[logins.<name>] classes": lambda c: c.logins["one"].classes,
    "[logins.<name>] token_file": lambda c: c.logins["one"].token_file,
    "[logins.<name>] keychain": lambda c: c.logins["one"].keychain,
    "[logins.<name>.checks] ai_use_policy": lambda c: c.logins["one"].ai_use_policy,
    "[logins.<name>.checks] training_off": lambda c: c.logins["one"].training_off,
    "[build] review_records": lambda c: c.build.review_records,
    "[repos.<key>] review_guide": lambda c: c.repos["one"].review_guide,
    "[alerts] hub_url": lambda c: c.alerts.hub_url,
    "[alerts] category": lambda c: c.alerts.category,
    "[alerts] sub": lambda c: c.alerts.sub,
    "[alerts] headers_command": lambda c: c.alerts.headers_command,
    "[report] notes_dir": lambda c: c.report.notes_dir,
}


def example_keys() -> set[str]:
    """Every key in config.example.toml, commented-out ones included, named as the README
    names them: `key`, `[table] key`, with `<name>` and `<key>` for the per-login and
    per-repo tables."""
    keys, table = set(), None
    for line in EXAMPLE.read_text().splitlines():
        line = line.lstrip("# ").rstrip()
        if header := re.match(r"^\[([\w.-]+)\]$", line):
            table = re.sub(r"^logins\.[\w-]+", "logins.<name>", header.group(1))
            table = re.sub(r"^repos\.[\w-]+", "repos.<key>", table)
        elif key := re.match(r"^([a-z_]+) = ", line):
            keys.add(f"[{table}] {key.group(1)}" if table else key.group(1))
    return keys


def configure_table() -> dict[str, str]:
    """The README's Configure table: key -> default cell."""
    section = README.read_text().split("\n## Configure\n", 1)[1].split("\n## ", 1)[0]
    rows = {}
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip("|").split("|")]
        if line.startswith("| `") and len(cells) == 3:
            rows[cells[0].strip("`")] = cells[1]
    return rows


def as_default(value) -> str:
    """How the README writes a loaded default."""
    if value in (None, "", ()):
        return "none"
    if isinstance(value, bool):
        return f"`{str(value).lower()}`"
    if isinstance(value, Path):
        return "`" + str(value).replace(os.path.expanduser("~"), "~", 1) + "`"
    if isinstance(value, float):
        return f"`{value:.2f}`" if value < 1 else f"`{value:g}`"
    return f"`{value}`"


def test_the_configure_table_lists_every_key_of_the_example_config():
    assert set(configure_table()) == example_keys()


def test_the_configure_table_shows_the_defaults_the_loader_uses(tmp_path):
    table = configure_table()
    path = tmp_path / "config.toml"
    path.write_text(MINIMAL.replace("{data_dir}", str(tmp_path / "data")))
    config = load_config(path)

    for key, value in VALUES.items():
        assert table[key] == as_default(value(config)), key
    # data_dir must point outside the repo in a test, so its default is checked as text.
    assert table["data_dir"] == as_default(Path(DEFAULT_DATA_DIR).expanduser())
    assert set(table) == set(VALUES) | set(REQUIRED) | {"data_dir"}


@pytest.mark.parametrize("key", sorted(REQUIRED))
def test_a_key_the_table_calls_required_is_required(tmp_path, key):
    assert configure_table()[key] == "required"
    path = tmp_path / "config.toml"
    path.write_text(MINIMAL.replace("{data_dir}", str(tmp_path / "data")).replace(REQUIRED[key], ""))

    with pytest.raises(ConfigError):
        load_config(path)


def test_the_index_names_every_module_test_file_and_the_architectures():
    text = INDEX.read_text()
    files = [*SETUP_DIR.glob("harness/*.py"), *SETUP_DIR.glob("harness/hooks/*.py"), *SETUP_DIR.glob("tests/*.py")]
    named = {p.relative_to(SETUP_DIR).as_posix() for p in files if p.name != "__init__.py"}

    missing = sorted(name for name in named if f"`{name}`" not in text)

    assert not missing, f"INDEX.md does not name {missing}"
    assert "[`architectures/`](architectures)" in text
