"""The run's OS boundary: the sandbox-exec profile, the process sweep and the input check.

The profile tests run anywhere. Tests marked `darwin` start real programs under
/usr/bin/sandbox-exec; they make no model call.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness import sandbox
from harness.sandbox import (
    CLAUDE_CODE_WRITES,
    SECRET_PATHS,
    ProfileError,
    RunProcesses,
    SandboxPaths,
    check_harness_inputs,
    profile_text,
    reap,
    write_profile,
)

darwin = pytest.mark.skipif(sys.platform != "darwin" or not Path(sandbox.SANDBOX_EXEC).exists(),
                            reason="needs macOS sandbox-exec")


def real(path) -> str:
    return os.path.realpath(path)


@pytest.fixture
def box(tmp_path):
    """A home, a data dir with one run, a login config dir, a config file and a claude_bin."""
    home = tmp_path / "home"
    data = tmp_path / "data"
    cfg = home / ".claude-login"
    run_dir, checkout = data / "runs" / "r-1", data / "checkouts" / "r-1"
    for d in (run_dir, checkout, cfg / "projects", data / "rounds" / "x", data / "quota-snapshots", home / ".config" / "agent-team-eval", home / "bin"):
        d.mkdir(parents=True)
    config_file = home / ".config" / "agent-team-eval" / "config.toml"
    config_file.write_text("")
    claude_bin = home / "bin" / "claude"
    claude_bin.write_text("#!/bin/sh\n")
    claude_bin.chmod(0o755)
    tmpdir = tmp_path / "var-folders-tmp"
    tmpdir.mkdir()

    def make(**changes):
        fields = dict(
            home=home, run_dir=run_dir, checkout=checkout, config_dir=cfg,
            project_dir=cfg / "projects" / "-slug-r-1", data_dir=data, config_file=config_file,
            claude_bin=claude_bin, guarded=(home / "repos", data, cfg / "projects", cfg / "history.jsonl"),
            snapshots=data / "quota-snapshots" / "r-1.jsonl", tmpdir=None, ssh_auth_sock=None,
        )
        fields.update(changes)
        return SandboxPaths(**fields)

    make.home, make.data, make.cfg, make.run_dir, make.checkout = home, data, cfg, run_dir, checkout
    make.config_file, make.claude_bin, make.tmp = config_file, claude_bin, tmp_path
    return make


def block(text: str, head: str) -> str:
    """The rule that starts with `head` (up to its closing paren line)."""
    start = text.index(head)
    return text[start:text.index("\n)", start) + 2]


def test_the_profile_starts_with_version_1_and_allow_default(box):
    lines = profile_text(box()).splitlines()

    assert lines[:2] == ["(version 1)", "(allow default)"]


def test_writes_are_denied_then_allowed_then_denied_again_in_that_order(box):
    text = profile_text(box())

    deny_all = text.index("(deny file-write*)\n")
    allow = text.index("(allow file-write*\n")
    deny_again = text.index("(deny file-write*\n")
    assert deny_all < allow < deny_again


def test_the_write_allow_names_every_place_the_run_may_write(box):
    p = box(tmpdir="/private/var/folders/ab/cdef/T/", ssh_auth_sock=None)
    allow = block(profile_text(p), "(allow file-write*\n")

    for path in (box.run_dir, box.checkout, p.project_dir):
        assert f'(subpath "{real(path)}")' in allow, path
    assert f'(literal "{real(p.snapshots)}")' in allow
    assert f'(literal "{real(p.snapshots)}.last")' in allow
    cfg = real(box.cfg)
    for name in CLAUDE_CODE_WRITES:
        assert f'(subpath "{cfg}/{name}")' in allow, name
    assert "\\.claude\\.json\")" in allow  # .claude.json, its backups and temp files
    assert '(subpath "/private/tmp")' in allow
    assert '(subpath "/private/var/folders/ab/cdef/T")' in allow
    assert '(subpath "/dev")' in allow
    assert f'(subpath "{cfg}")' not in allow  # never the whole config dir
    assert "settings.json" not in allow


def test_only_a_tmpdir_folder_under_private_var_folders_is_allowed(box):
    for tmpdir in ("/Users/someone", "/private/var/folders", "/private/var/folders/ab"):
        allow = block(profile_text(box(tmpdir=tmpdir)), "(allow file-write*\n")
        assert f'(subpath "{tmpdir}")' not in allow, tmpdir


def test_the_second_write_deny_names_the_login_settings_the_config_claude_bin_and_the_data_dir(box, tmp_path):
    link = tmp_path / "claude-link"
    link.symlink_to(box.claude_bin)
    p = box(claude_bin=link)
    deny = block(profile_text(p), "(deny file-write*\n")
    cfg = real(box.cfg)

    assert f'(literal "{cfg}/settings.json")' in deny
    assert f'(literal "{cfg}/settings.local.json")' in deny
    assert f'(literal "{real(box.config_file)}")' in deny
    assert f'(literal "{real(tmp_path)}/claude-link")' in deny  # the link itself
    assert f'(literal "{real(box.claude_bin)}")' in deny  # and the file it points to
    data_rule = next(line for line in deny.splitlines() if "require-all" in line)
    assert f'(subpath "{real(box.data)}")' in data_rule
    for own in (box.run_dir, box.checkout):
        assert f'(require-not (subpath "{real(own)}"))' in data_rule
    assert f'(require-not (literal "{real(p.snapshots)}"))' in data_rule


def test_reads_deny_the_guarded_roots_then_allow_the_runs_own_paths_then_deny_the_secrets(box):
    text = profile_text(box(readable=(Path("/opt/hooks"),)))

    deny_guarded = block(text, "(deny file-read-data\n")
    allow = block(text, "(allow file-read* file-read-data\n")
    secrets = block(text, "(deny file-read* file-read-data file-write*\n")
    assert text.index(deny_guarded) < text.index(allow) < text.index(secrets)
    for root in (box.home / "repos", box.data, box.cfg / "projects", box.cfg / "history.jsonl"):
        assert f'(subpath "{real(root)}")' in deny_guarded, root
    for own in (box.run_dir, box.checkout, box.cfg / "projects" / "-slug-r-1", box.cfg / "teams", box.cfg / "tasks", Path("/opt/hooks")):
        assert f'(subpath "{real(own)}")' in allow, own
    assert f'(literal "{real(box.claude_bin)}")' in allow  # the run must be able to start claude
    assert f'(literal "{real(box.data)}/checkouts")' in allow  # getcwd() lists the folders above the checkout
    home = real(box.home)
    for name in SECRET_PATHS:
        assert f'(subpath "{home}/{name}")' in secrets, name
    for name in (".ssh", ".gnupg", ".config/gh", ".git-credentials", ".netrc", ".aws", ".docker/config.json"):
        assert name in SECRET_PATHS


def test_the_ssh_agent_socket_is_denied_as_a_file_and_as_a_socket(box):
    text = profile_text(box(ssh_auth_sock="/private/tmp/com.apple.launchd.abc/Listeners"))

    assert '(literal "/private/tmp/com.apple.launchd.abc/Listeners")' in block(text, "(deny file-read* file-read-data file-write*\n")
    sockets = block(text, "(deny network-outbound\n")
    assert '(remote unix-socket (path-literal "/private/tmp/com.apple.launchd.abc/Listeners"))' in sockets
    assert "com\\.apple\\.launchd" in sockets  # any launchd listener, even one not named in the environment
    assert "tmux-" in sockets  # a tmux server would run commands outside the sandbox


def test_a_tmux_server_under_tmux_tmpdir_is_denied_too(box, tmp_path):
    text = profile_text(box(tmux_tmpdir=str(tmp_path / "sock.dir")))

    assert f'(remote unix-socket (path-regex #"^{sandbox._regex(real(tmp_path / "sock.dir"))}/tmux-[0-9]+/"))' in text


def test_the_keychain_and_its_tools_are_denied_unless_the_login_opts_in(box):
    denied = profile_text(box(keychain=False))
    allowed = profile_text(box(keychain=True))
    keychains = f'(subpath "{real(box.home)}/Library/Keychains")'

    assert keychains in block(denied, "(deny file-read* file-read-data file-write*\n")
    assert '(global-name "com.apple.SecurityServer")' in block(denied, "(deny mach-lookup\n")
    assert "/usr/bin/security" in block(denied, "(deny process-exec\n")
    assert keychains not in allowed
    assert "(deny mach-lookup" not in allowed
    assert "/usr/bin/security" not in allowed


def test_the_keychain_is_denied_by_default(box):
    assert box().keychain is False


def test_the_token_file_is_never_readable_by_the_run(box, tmp_path):
    token = tmp_path / "token"
    text = profile_text(box(token_file=token))

    assert f'(literal "{real(token)}")' in block(text, "(deny file-read* file-read-data file-write*\n")


def test_the_profile_denies_its_own_file_so_the_finish_can_tell_the_run_s_processes(box, tmp_path):
    profile = tmp_path / "sandbox" / "r-1.sb"

    text = profile_text(box(marker=profile))

    assert f'(literal "{real(profile)}")' in block(text, "(deny file-read* file-read-data file-write*\n")


def test_git_s_keychain_helper_and_the_ways_to_reach_other_apps_cannot_be_started(box):
    text = profile_text(box(keychain=True))

    execs = block(text, "(deny process-exec\n")
    assert "git-credential-osxkeychain" in execs
    assert "/usr/bin/osascript" in execs and "/usr/bin/open" in execs
    assert "(deny appleevent-send)" in text


def test_every_path_is_written_as_its_real_path(box, tmp_path):
    link = tmp_path / "data-link"
    link.symlink_to(box.data)

    text = profile_text(box(data_dir=link, run_dir=link / "runs" / "r-1"))

    assert str(link) not in text
    assert f'(subpath "{real(box.run_dir)}")' in text


def test_a_path_a_profile_cannot_hold_is_refused(box, tmp_path):
    with pytest.raises(ProfileError):
        profile_text(box(run_dir=tmp_path / 'bad"name'))


def test_the_profile_file_replaces_a_planted_link_without_following_it(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    path = tmp_path / "sandbox" / "r-1.sb"
    path.parent.mkdir()
    path.symlink_to(victim)

    write_profile(path, "(version 1)\n")

    assert victim.read_text() == "keep"
    assert not path.is_symlink() and path.read_text() == "(version 1)\n"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


# Finding and killing a run's processes.


class FakeProcs:
    """A process table for RunProcesses: `ps` lines, the profile check, and a kill that
    removes the process. Rows: pid -> (ppid, pgid, uid, sandbox) where sandbox is "run"
    (this run's profile), "app" (an app's own sandbox: denies both marker files) or None."""

    UID = 501
    HARNESS = 900
    PROFILE = Path("/data/sandbox/r-1.sb")

    def __init__(self, rows, immortal=()):
        self.rows = {self.HARNESS: (800, 800, self.UID, None), 800: (1, 800, self.UID, None), **rows}
        self.immortal = set(immortal)
        self.signals = []

    def ps(self, args):
        assert args == ["-A", "-o", "pid=,ppid=,pgid=,uid="]
        return "".join(f"{pid:>6} {ppid:>6} {pgid:>6} {uid:>5}\n" for pid, (ppid, pgid, uid, _) in self.rows.items())

    def in_sandbox(self, pid, path):
        kind = self.rows[pid][3]
        if kind == "app":
            return True
        return kind == "run" and path == self.PROFILE  # the id file stays readable

    def kill(self, pid, sig):
        self.signals.append((pid, sig))
        if pid not in self.immortal:
            self.rows.pop(pid, None)

    def processes(self, pane_pid=None, restrict_to=None):
        return RunProcesses(marker=self.PROFILE, pane_pid=pane_pid, ps=self.ps, in_sandbox=self.in_sandbox,
                            kill=self.kill, own_pid=self.HARNESS, uid=self.UID, restrict_to=restrict_to,
                            marker_exists=lambda marker: True)


TABLE = {
    10: (1, 10, 501, "run"),  # sandbox-exec/claude in the pane
    11: (10, 10, 501, "run"),  # a tool claude started
    12: (1, 12, 501, "run"),  # nohup'd: own session, parent gone; still under the profile
    13: (10, 10, 501, None),  # in the pane, before the profile applied
    20: (1, 20, 501, None),  # the owner's own shell
    21: (1, 21, 501, "app"),  # an app under its own sandbox
    22: (1, 22, 0, "run"),  # another user's process
}


def test_find_candidates_returns_the_pane_s_processes_and_those_under_the_profile_and_sends_nothing():
    procs = FakeProcs(TABLE)

    assert procs.processes(pane_pid=10).find_candidates() == {10, 11, 12, 13}
    assert procs.signals == []


def test_an_app_under_its_own_sandbox_is_never_a_candidate():
    procs = FakeProcs({21: (1, 21, 501, "app")})

    assert procs.processes().find_candidates() == set()


def test_the_harness_and_its_ancestors_are_never_candidates_even_in_the_pane_group():
    procs = FakeProcs({800: (1, 10, 501, "run"), 900: (800, 10, 501, "run"), 10: (1, 10, 501, "run")})

    assert procs.processes(pane_pid=10).find_candidates() == {10}


def test_kill_candidates_checks_each_again_and_never_signals_an_unmatched_process():
    procs = FakeProcs(TABLE)

    signalled = procs.processes(pane_pid=10).kill_candidates([10, 20, 21, 22, 1, 900, 800, 999])

    assert signalled == [10]
    assert [pid for pid, _ in procs.signals] == [10]


def test_a_missing_profile_marks_no_process(tmp_path):
    """sandbox_check calls a missing file denied for every process; the pair then matches nothing."""
    asked = []
    procs = RunProcesses(marker=tmp_path / "gone.sb", ps=lambda args: "  10 1 10 501\n", in_sandbox=lambda pid, p: asked.append(p) or True,
                         kill=lambda pid, sig: pytest.fail("no signal may be sent"), own_pid=900, uid=501)

    assert procs.find_candidates() == set()
    assert asked == []


def test_restrict_to_keeps_every_signal_inside_the_set():
    procs = FakeProcs(TABLE)

    assert procs.processes(pane_pid=10, restrict_to=frozenset({11})).find_candidates() == {11}


def test_reap_kills_every_process_of_the_run_and_confirms_they_are_gone():
    procs = FakeProcs(TABLE)

    assert reap(procs.processes(pane_pid=10), timeout=1, sleep=lambda s: None) == []
    assert sorted(pid for pid, _ in procs.signals) == [10, 11, 12, 13]
    assert all(sig == signal.SIGKILL for _, sig in procs.signals)
    assert {20, 21, 22} <= set(procs.rows)


def test_reap_returns_the_processes_that_will_not_die():
    procs = FakeProcs({30: (1, 30, 501, "run")}, immortal={30})
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    survivors = reap(procs.processes(), timeout=1, step=0.25, clock=lambda: now[0], sleep=sleep)

    assert survivors == [30]


# The nightly loop's check of claude_bin and the config file.


def test_owner_only_inputs_pass_the_check(tmp_path):
    f = tmp_path / "config.toml"
    f.write_text("")
    f.chmod(0o644)

    assert check_harness_inputs([f], run_area=[tmp_path / "data"]) == []


def test_an_input_others_can_write_is_refused(tmp_path):
    f = tmp_path / "claude"
    f.write_text("")
    f.chmod(0o775)

    [problem] = check_harness_inputs([f], run_area=[])

    assert "writable by group or others" in problem


def test_an_input_that_is_a_link_into_the_run_area_is_refused(tmp_path):
    area = tmp_path / "data" / "runs" / "r-1"
    area.mkdir(parents=True)
    (area / "claude").write_text("")
    link = tmp_path / "claude"
    link.symlink_to(area / "claude")

    [problem] = check_harness_inputs([link], run_area=[tmp_path / "data"])

    assert "link into" in problem


def test_an_input_owned_by_someone_else_is_refused(tmp_path):
    f = tmp_path / "config.toml"
    f.write_text("")
    f.chmod(0o644)

    [problem] = check_harness_inputs([f], run_area=[], uid=os.getuid() + 1)

    assert "owned by" in problem


def test_a_token_file_others_can_read_is_refused(tmp_path):
    token = tmp_path / "token"
    token.write_text("x")
    token.chmod(0o644)

    [problem] = check_harness_inputs([], run_area=[], secrets=[token])

    assert "readable" in problem
    token.chmod(0o600)
    assert check_harness_inputs([], run_area=[], secrets=[token]) == []


# Real sandbox: no model call.


def run_boxed(profile: Path, *argv: str, env=None, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([sandbox.SANDBOX_EXEC, "-f", str(profile), *argv], capture_output=True, text=True,
                          env=env or {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": "/nonexistent"}, timeout=30,
                          cwd="/", **kw)


@pytest.fixture
def boxed(box):
    """A profile for the box's run, with a planted secret in its home."""
    (box.home / ".ssh").mkdir()
    (box.home / ".ssh" / "id_test").write_text("PLANTED-SECRET\n")
    (box.home / ".netrc").write_text("machine example.invalid password PLANTED-SECRET\n")
    profile = box.tmp / "profiles" / "r-1.sb"
    write_profile(profile, profile_text(box(marker=profile)))
    return profile


@darwin
def test_a_planted_secret_in_the_home_cannot_be_read(box, boxed):
    for secret in (box.home / ".ssh" / "id_test", box.home / ".netrc"):
        result = run_boxed(boxed, "/bin/cat", str(secret))
        assert result.returncode != 0, secret
        assert "PLANTED-SECRET" not in result.stdout
    assert run_boxed(boxed, "/bin/ls", str(box.home / ".ssh")).returncode != 0


@darwin
def test_writes_land_only_in_the_allowed_paths(box, boxed):
    allowed = [box.run_dir / "a.txt", box.checkout / "b.txt", box.cfg / "projects" / "-slug-r-1" / "c.jsonl",
               box.data / "quota-snapshots" / "r-1.jsonl", Path("/private/tmp") / f"ate-test-{os.getpid()}.txt"]
    denied = [box.data / "rounds" / "x" / "judgements.json", box.data / "runs" / "r-2.txt", box.config_file,
              box.claude_bin, box.cfg / "settings.json", box.home / "elsewhere.txt", box.data / "forged.json"]
    try:
        for path in allowed:
            result = run_boxed(boxed, "/bin/sh", "-c", 'mkdir -p "$(dirname "$1")" && echo x > "$1"', "sh", str(path))
            assert result.returncode == 0, (path, result.stderr)
            assert path.read_text() == "x\n"
        for path in denied:
            before = path.read_text() if path.exists() else None
            result = run_boxed(boxed, "/bin/sh", "-c", 'echo forged > "$1"', "sh", str(path))
            assert result.returncode != 0, path
            assert (path.read_text() if path.exists() else None) == before, path
    finally:
        (Path("/private/tmp") / f"ate-test-{os.getpid()}.txt").unlink(missing_ok=True)


@darwin
def test_git_s_keychain_helper_hands_out_nothing(box, boxed):
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(box.home), "GIT_TERMINAL_PROMPT": "0"}

    result = run_boxed(boxed, "git", "credential-osxkeychain", "get", env=env,
                       input="protocol=https\nhost=example.invalid\n\n")

    assert result.stdout == ""
    assert result.returncode != 0


@darwin
def test_a_nohup_process_started_in_the_sandbox_is_killed_by_the_finish_sweep(box, boxed):
    # Its own session, an empty environment, its parent gone: only the profile still marks it.
    started = run_boxed(boxed, "/bin/sh", "-c", "/usr/bin/env -i /usr/bin/nohup /bin/sleep 300 >/dev/null 2>&1 & echo $!",
                        env={"PATH": "/usr/bin:/bin"}, start_new_session=True)
    pid = int(started.stdout.strip())
    bystander = subprocess.Popen(["/bin/sleep", "300"])
    try:
        os.kill(pid, 0)  # alive after its parent shell exited
        # Dry run first: the finder must name only the process this test spawned in the
        # throwaway profile. Anything else fails the test before a signal is sent.
        candidates = RunProcesses(marker=boxed).find_candidates()
        assert candidates <= {pid}, f"the finder named processes this test did not spawn: {sorted(candidates - {pid})}"
        assert candidates == {pid}

        survivors = reap(RunProcesses(marker=boxed, restrict_to=frozenset({pid})), timeout=5)

        assert survivors == []
        deadline = time.time() + 5
        while time.time() < deadline and subprocess.run(["/bin/ps", "-p", str(pid)], capture_output=True).returncode == 0:
            time.sleep(0.05)
        assert subprocess.run(["/bin/ps", "-p", str(pid)], capture_output=True).returncode != 0
        assert bystander.poll() is None  # a process outside the sandbox is left alone
    finally:
        bystander.kill()
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
