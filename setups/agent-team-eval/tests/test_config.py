"""R3: the config loader and `check-config` refuse a data directory inside the repo."""

from __future__ import annotations

import subprocess
import sys

import pytest

from conftest import REPO_ROOT, SETUP_DIR
from harness.cli import main


def test_check_config_refuses_a_data_dir_inside_the_repo(write_config, capsys):
    config = write_config()
    inside = REPO_ROOT / "setups" / "agent-team-eval" / "data"

    code = main(["check-config", "--config", str(config), "--data-dir", str(inside)])

    assert code != 0
    err = capsys.readouterr().err
    assert "inside the repository" in err
    assert str(inside) in err


def test_check_config_passes_for_a_data_dir_outside_the_repo(write_config, tmp_path, capsys):
    config = write_config()

    code = main(["check-config", "--config", str(config), "--data-dir", str(tmp_path / "elsewhere")])

    assert code == 0
    assert str(tmp_path / "elsewhere") in capsys.readouterr().out


def test_check_config_shows_only_the_classes_each_login_may_see_now(tmp_path, capsys):
    code = main(["check-config", "--config", str(SETUP_DIR / "config.example.toml"), "--data-dir", str(tmp_path)])

    out = capsys.readouterr().out
    assert code == 0
    personal = next(line for line in out.splitlines() if line.startswith("login personal"))
    work = next(line for line in out.splitlines() if line.startswith("login work"))
    assert personal.endswith("data classes: public, personal; withheld: work-code (needs ai_use_policy and training_off)")
    assert work.endswith("data classes: public, work-code, work-customer-data")


def test_the_repo_root_itself_is_refused(write_config, capsys):
    code = main(["check-config", "--config", str(write_config(data_dir=REPO_ROOT))])

    assert code != 0
    assert "inside the repository" in capsys.readouterr().err


def test_a_data_dir_from_the_config_file_is_guarded_too(write_config, capsys):
    config = write_config(data_dir=REPO_ROOT / "runs-data")

    assert main(["check-config", "--config", str(config)]) != 0
    assert "inside the repository" in capsys.readouterr().err


def test_a_symlink_that_points_into_the_repo_is_refused(write_config, tmp_path, capsys):
    link = tmp_path / "looks-outside"
    link.symlink_to(SETUP_DIR)

    code = main(["check-config", "--config", str(write_config()), "--data-dir", str(link / "data")])

    assert code != 0
    assert "inside the repository" in capsys.readouterr().err


def test_a_relative_data_dir_is_resolved_before_the_check(write_config, monkeypatch, capsys):
    monkeypatch.chdir(SETUP_DIR)

    assert main(["check-config", "--config", str(write_config()), "--data-dir", "data"]) != 0
    assert "inside the repository" in capsys.readouterr().err


def test_tilde_is_resolved_against_home(write_config, tmp_path, monkeypatch):
    from harness.config import load_config

    monkeypatch.setenv("HOME", str(tmp_path))
    config = load_config(write_config(data_dir="~/ate-data"))

    assert config.data_dir == tmp_path.resolve() / "ate-data"
    assert config.logins["personal"].config_dir == tmp_path.resolve() / "claude-personal"


def test_claude_bin_keeps_its_symlink_so_an_update_does_not_strand_it(write_config, tmp_path, monkeypatch):
    """The installer's `claude` is a symlink to a versioned file that updates replace."""
    from harness.config import load_config

    versioned = tmp_path / "versions" / "1.0.0"
    versioned.parent.mkdir()
    versioned.write_text("")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "claude").symlink_to(versioned)
    monkeypatch.setenv("HOME", str(tmp_path))
    body = 'data_dir = "{data_dir}"\nclaude_bin = "~/bin/claude"\n'

    assert load_config(write_config(body)).claude_bin == tmp_path / "bin" / "claude"


def test_the_claude_version_is_pinned_to_the_verified_one_unless_set(write_config):
    """Review 5: every Claude Code update means re-running the tool-limit checks (R1 to R4)."""
    from harness.config import VERIFIED_CLAUDE_VERSION, ConfigError, load_config

    assert VERIFIED_CLAUDE_VERSION == "2.1.354"
    assert load_config(write_config('data_dir = "{data_dir}"\n')).claude_version == "2.1.354"
    assert load_config(write_config('data_dir = "{data_dir}"\nclaude_version = "2.1.400"\n')).claude_version == "2.1.400"
    with pytest.raises(ConfigError, match="claude_version"):
        load_config(write_config('data_dir = "{data_dir}"\nclaude_version = "latest"\n'))


def test_the_example_config_loads_with_its_defaults(tmp_path):
    from harness.config import load_config

    config = load_config(SETUP_DIR / "config.example.toml", data_dir=tmp_path / "data")

    assert config.model == "claude-opus-5-5"
    assert config.effort == "high"
    assert config.runs_per_task == 2
    assert config.max_concurrent == 1
    assert config.stuck_minutes == 45
    assert config.quota.weekly_night_cap == 0.15
    assert config.quota.five_hour_cap == 0.80
    assert config.quota.weekly_max == 0.80
    assert set(config.logins) == {"personal", "work"}
    assert config.logins["personal"].ai_use_policy is False
    assert config.logins["work"].training_off is True


def test_the_example_config_default_data_dir_is_outside_the_repo(tmp_path, monkeypatch):
    from harness.config import load_config

    monkeypatch.setenv("HOME", str(tmp_path))
    config = load_config(SETUP_DIR / "config.example.toml")

    assert config.data_dir == tmp_path.resolve() / ".local" / "share" / "agent-team-eval"


def test_the_config_path_comes_from_the_environment_when_not_given(write_config, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_TEAM_EVAL_CONFIG", str(write_config()))

    assert main(["check-config"]) == 0
    assert str(tmp_path / "config.toml") in capsys.readouterr().out


def test_a_missing_config_file_is_an_error_that_names_the_path(tmp_path, capsys):
    missing = tmp_path / "nope.toml"

    assert main(["check-config", "--config", str(missing)]) != 0
    assert str(missing) in capsys.readouterr().err


def test_an_unknown_data_class_is_an_error(write_config, capsys):
    body = 'data_dir = "{data_dir}"\n[logins.x]\nconfig_dir = "~/x"\nclasses = ["work_code"]\n'

    assert main(["check-config", "--config", str(write_config(body))]) != 0
    assert "work_code" in capsys.readouterr().err


def test_the_cli_script_form_from_the_spec_refuses_a_repo_path(write_config):
    """The spec's verification line: `harness/cli.py check-config --data-dir <repo path>`."""
    result = subprocess.run(
        [sys.executable, "harness/cli.py", "check-config", "--config", str(write_config()), "--data-dir", str(REPO_ROOT)],
        cwd=SETUP_DIR,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "inside the repository" in result.stderr


def test_a_data_dir_inside_another_worktree_of_the_same_repo_is_refused(write_config, tmp_path, git_env):
    from harness.config import ConfigError, load_config

    main_tree = tmp_path / "repo"
    other_tree = tmp_path / "other-branch"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main_tree)], check=True, env=git_env)
    subprocess.run(["git", "-C", str(main_tree), "commit", "-q", "--allow-empty", "-m", "init"], check=True, env=git_env)
    subprocess.run(
        ["git", "-C", str(main_tree), "worktree", "add", "-q", "-b", "other", str(other_tree)], check=True, env=git_env
    )

    with pytest.raises(ConfigError, match="inside the repository"):
        load_config(write_config(), data_dir=other_tree / "data", repo_anchor=main_tree)


@pytest.mark.parametrize("which", ["another repo", "a missing dir"])
def test_git_variables_in_the_environment_do_not_switch_off_the_guard(write_config, tmp_path, git_env, monkeypatch, which):
    """Hooks and scripts often run with GIT_DIR/GIT_WORK_TREE set; the guard must ignore them."""
    other = tmp_path / "other"
    if which == "another repo":
        subprocess.run(["git", "init", "-q", str(other)], check=True, env=git_env)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    code = main(["check-config", "--config", str(write_config()), "--data-dir", str(SETUP_DIR / "data")])

    assert code != 0


def test_the_guard_fails_closed_when_git_cannot_find_the_repository(write_config, tmp_path):
    from harness.config import ConfigError, load_config

    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()

    with pytest.raises(ConfigError, match="cannot check"):
        load_config(write_config(), data_dir=tmp_path / "data", repo_anchor=not_a_repo)


def test_a_case_changed_path_into_the_repo_is_refused(write_config, capsys):
    changed = REPO_ROOT.parent / REPO_ROOT.name.swapcase()  # the case change must hit the root itself
    if not changed.exists():
        pytest.skip("this file system is case-sensitive")

    code = main(["check-config", "--config", str(write_config()), "--data-dir", str(changed / "new" / "data")])

    assert code != 0
    assert "inside the repository" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["", "$HOME/ate-data", "${XDG_DATA_HOME}/ate"])
def test_an_empty_data_dir_or_one_with_a_dollar_is_refused(write_config, bad, capsys):
    assert main(["check-config", "--config", str(write_config()), "--data-dir", bad]) != 0
    assert "data_dir" in capsys.readouterr().err

    body = f'data_dir = "{bad}"\n'
    assert main(["check-config", "--config", str(write_config(body))]) != 0
    assert "data_dir" in capsys.readouterr().err


def test_check_config_names_each_withheld_class_and_the_missing_check(write_config, tmp_path, capsys):
    body = (
        'data_dir = "{data_dir}"\n'
        '[logins.half]\nconfig_dir = "~/h"\nclasses = ["public", "work-code", "work-customer-data"]\n'
        "[logins.half.checks]\nai_use_policy = true\n"
    )

    assert main(["check-config", "--config", str(write_config(body))]) == 0

    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("login half"))
    assert "data classes: public" in line
    assert "withheld: work-code, work-customer-data (needs training_off)" in line


def test_the_old_round_cap_key_is_refused_with_its_new_name(write_config):
    from harness.config import ConfigError, load_config

    body = 'data_dir = "{data_dir}"\n\n[quota]\nweekly_round_cap = 0.15\n'

    with pytest.raises(ConfigError, match="weekly_night_cap"):
        load_config(write_config(body))


@pytest.mark.parametrize("key", ["weekly_night_cap", "five_hour_cap", "weekly_max"])
@pytest.mark.parametrize("value", ["0", "-0.1", "1.5", "15"])
def test_a_quota_cap_outside_zero_to_one_is_refused(write_config, key, value):
    from harness.config import ConfigError, load_config

    body = f'data_dir = "{{data_dir}}"\n\n[quota]\n{key} = {value}\n'

    with pytest.raises(ConfigError, match=key):
        load_config(write_config(body))


def test_a_quota_cap_of_one_and_the_night_time_zone_load(write_config):
    from harness.config import load_config

    body = 'data_dir = "{data_dir}"\n\n[quota]\nweekly_night_cap = 1\nfive_hour_cap = 1.0\nweekly_max = 1\nnight_timezone = "UTC"\n'

    config = load_config(write_config(body))

    assert (config.quota.weekly_night_cap, config.quota.five_hour_cap, config.quota.weekly_max) == (1.0, 1.0, 1.0)
    assert load_config(write_config()).quota.weekly_max == 0.80
    assert config.quota.night_timezone == "UTC"


def test_the_night_time_zone_defaults_to_sydney_and_an_unknown_zone_is_refused(write_config):
    from harness.config import ConfigError, load_config

    assert load_config(write_config()).quota.night_timezone == "Australia/Sydney"
    with pytest.raises(ConfigError, match="night_timezone"):
        load_config(write_config('data_dir = "{data_dir}"\n\n[quota]\nnight_timezone = "Mars/Olympus"\n'))


def test_the_watch_seams_have_defaults_and_load_from_the_file(write_config):
    from harness.config import load_config

    default = load_config(write_config())
    assert (default.poll_seconds, default.tmux_socket) == (5, None)

    config = load_config(write_config('data_dir = "{data_dir}"\npoll_seconds = 0.2\ntmux_socket = "ate-test"\n'))
    assert (config.poll_seconds, config.tmux_socket) == (0.2, "ate-test")

    from harness.config import ConfigError

    for bad in ('poll_seconds = 0', 'tmux_socket = "../x"'):
        with pytest.raises(ConfigError):
            load_config(write_config('data_dir = "{data_dir}"\n' + bad + '\n'))


def test_a_repo_can_name_its_own_review_guide(write_config, tmp_path):
    from harness.config import load_config

    body = (
        'data_dir = "{data_dir}"\nreview_guide = "/guides/all.md"\n\n'
        '[repos.one]\npath = "/r/one"\nrecord_repo = "o/one"\ndata_class = "public"\nreview_guide = "/guides/one.md"\n\n'
        '[repos.two]\npath = "/r/two"\nrecord_repo = "o/two"\ndata_class = "public"\n'
    )

    config = load_config(write_config(body))

    assert str(config.repos["one"].review_guide) == "/guides/one.md"
    assert config.repos["two"].review_guide is None


def test_the_notes_dir_is_optional_and_loads_resolved(write_config, tmp_path):
    from harness.config import load_config

    assert load_config(write_config()).report.notes_dir is None
    assert load_config(write_config('data_dir = "{data_dir}"\n\n[report]\nnotes_dir = ""\n')).report.notes_dir is None

    config = load_config(write_config(f'data_dir = "{{data_dir}}"\n\n[report]\nnotes_dir = "{tmp_path}/notes"\n'))

    assert config.report.notes_dir == tmp_path.resolve() / "notes"


def test_a_notes_dir_inside_the_repo_is_refused_like_the_data_dir(write_config):
    from harness.config import ConfigError, load_config

    inside = REPO_ROOT / "setups" / "agent-team-eval" / "notes"

    with pytest.raises(ConfigError, match="inside the repository") as refused:
        load_config(write_config(f'data_dir = "{{data_dir}}"\n\n[report]\nnotes_dir = "{inside}"\n'))
    assert "notes_dir" in str(refused.value)
    assert not inside.exists()


def test_a_notes_dir_with_a_dollar_is_refused(write_config):
    from harness.config import ConfigError, load_config

    with pytest.raises(ConfigError, match=r"notes_dir .*'\$'"):
        load_config(write_config('data_dir = "{data_dir}"\n\n[report]\nnotes_dir = "$HOME/notes"\n'))
