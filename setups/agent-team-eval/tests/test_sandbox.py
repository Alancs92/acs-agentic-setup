"""The run's OS boundary: the sandbox-exec profile, the process sweep and the input check.

The profile tests run anywhere. Tests marked `darwin` start real programs under
/usr/bin/sandbox-exec; they make no model call.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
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
    """A home, a data dir with one run, the login's real config dir and the run's copy of it,
    a config file and a claude_bin."""
    home = tmp_path / "home"
    data = tmp_path / "data"
    login = home / ".claude-login"
    cfg = data / "run-config" / "r-1"
    run_dir, checkout = data / "runs" / "r-1", data / "checkouts" / "r-1"
    for d in (run_dir, checkout, cfg / "projects", login / "projects", data / "rounds" / "x", data / "quota-snapshots",
              home / ".config" / "agent-team-eval", home / "bin"):
        d.mkdir(parents=True)
    config_file = home / ".config" / "agent-team-eval" / "config.toml"
    config_file.write_text("")
    claude_bin = home / "bin" / "claude"
    claude_bin.write_text("#!/bin/sh\n")
    claude_bin.chmod(0o755)

    def make(**changes):
        fields = dict(
            home=home, run_dir=run_dir, checkout=checkout, config_dir=cfg, login_config_dir=login,
            project_dir=cfg / "projects" / "-slug-r-1", data_dir=data, config_file=config_file,
            claude_bin=claude_bin, guarded=(home / "repos", data, login / "projects", login / "history.jsonl"),
            snapshots=data / "quota-snapshots" / "r-1.jsonl", ssh_auth_sock=None,
        )
        fields.update(changes)
        return SandboxPaths(**fields)

    make.home, make.data, make.cfg, make.run_dir, make.checkout = home, data, cfg, run_dir, checkout
    make.login = login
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
    p = box(ssh_auth_sock=None)
    allow = block(profile_text(p), "(allow file-write*\n")

    for path in (box.run_dir, box.checkout, p.project_dir):
        assert f'(subpath "{real(path)}")' in allow, path
    assert f'(literal "{real(p.snapshots)}")' in allow
    assert f'(literal "{real(p.snapshots)}.last")' in allow
    assert f'(subpath "{real(box.cfg)}")' in allow  # the run's whole config copy
    assert str(real(box.login)) not in allow  # never the login's real config dir
    assert f'(subpath "{real(tempfile.gettempdir())}")' not in allow  # never the harness's $TMPDIR
    assert '(subpath "/dev")' not in allow  # never the owner's other terminals
    for dev in ('(literal "/dev/null")', '(literal "/dev/tty")', '(subpath "/dev/fd")', '(literal "/dev/dtracehelper")'):
        assert dev in allow, dev
    assert "settings.json" not in allow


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
    for root in (box.home / "repos", box.data, box.login / "projects", box.login / "history.jsonl"):
        assert f'(subpath "{real(root)}")' in deny_guarded, root
    for own in (box.run_dir, box.checkout, box.cfg / "projects" / "-slug-r-1", box.cfg, box.login / "skills", Path("/opt/hooks")):
        assert f'(subpath "{real(own)}")' in allow, own
    for state in sandbox.LOGIN_STATE:  # the login's real dir is read-only, and its state not even that
        assert f'(subpath "{real(box.login)}/{state}")' in secrets, state
    assert f'(subpath "{real(box.claude_bin.parent)}")' in allow  # the run must be able to start claude
    ancestors = block(text, "(allow file-read-metadata file-read-data\n")
    assert f'(literal "{real(box.data)}/checkouts")' in ancestors  # getcwd() lists the folders above the checkout
    home = real(box.home)
    for name in SECRET_PATHS:
        assert f'(subpath "{home}/{name}")' in secrets, name
    for name in (".ssh", ".gnupg", ".config/gh", ".git-credentials", ".netrc", ".aws", ".docker/config.json"):
        assert name in SECRET_PATHS


def test_the_whole_home_is_unreadable_then_only_the_run_s_needs_are_allowed_back(box, tmp_path):
    versions = box.home / ".local" / "share" / "claude" / "versions"
    versions.mkdir(parents=True)
    (versions / "9.9.9").write_text("#!/bin/sh\n")
    link = box.home / ".local" / "bin" / "claude"
    link.parent.mkdir(parents=True)
    link.symlink_to(versions / "9.9.9")
    text = profile_text(box(claude_bin=link, readable=(Path("/opt/hooks"),)))
    home = real(box.home)

    deny_home = block(text, "(deny file-read* file-read-data\n")
    assert f'(subpath "{home}")' in deny_home
    allow = block(text, "(allow file-read* file-read-data\n")
    assert text.index(deny_home) < text.index(allow)
    for path in (box.run_dir, box.checkout, box.cfg, box.login / "skills", versions, Path("/opt/hooks")):
        assert f'(subpath "{real(path)}")' in allow, path  # claude's install folder, not the whole home
    assert f'(literal "{os.path.join(real(link.parent), link.name)}")' in allow  # the link claude_bin names
    assert f'(subpath "{home}")' not in allow
    # getcwd() and path lookups stat the folders on the way: their names, never their files.
    ancestors = block(text, "(allow file-read-metadata file-read-data\n")
    for folder in (box.home, box.home / ".local", box.home / ".local" / "share"):
        assert f'(literal "{real(folder)}")' in ancestors, folder
    assert text.index(allow) < text.index(ancestors) < text.index("(deny file-read* file-read-data file-write*\n")


def test_only_the_setup_of_the_claude_dirs_is_readable_by_allowlist(box):
    """A login's hooks and skills often live in ~/.claude, beside private state (transcripts,
    history, memory, downloads...). Only named setup entries are allowed, never the dir."""
    allow = block(profile_text(box()), "(allow file-read* file-read-data\n")

    for setup in (box.home / ".claude", box.login):
        assert f'(subpath "{real(setup)}")' not in allow, setup
        for name in sandbox.SETUP_ENTRIES:
            assert f'(subpath "{real(setup)}/{name}")' in allow, (setup, name)
    for private in ("projects", "history.jsonl", "file-history", "paste-cache", "memory", "backups", "debug", "downloads"):
        assert private not in sandbox.SETUP_ENTRIES
        assert f'/.claude/{private}"' not in allow


def test_the_login_s_own_settings_are_not_readable_only_the_run_s_copy_is(box):
    """Owner settings may hold tokens in `env`; the run reads its copy, which drops them."""
    text = profile_text(box())
    allow = block(text, "(allow file-read* file-read-data\n")

    assert "settings.json" not in sandbox.SETUP_ENTRIES
    for setup in (box.home / ".claude", box.login):
        for name in ("settings.json", "settings.local.json"):
            assert f"{real(setup)}/{name}" not in allow
            assert f'(literal "{real(setup)}/{name}")' in block(text, "(deny file-read* file-read-data file-write*\n")


@darwin
def test_the_original_settings_cannot_be_read_but_the_copy_s_can(box):
    for folder in (box.login, box.home / ".claude"):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "settings.json").write_text('{"env": {"TOKEN": "PLANTED-SECRET"}}')
    (box.cfg / "settings.json").write_text('{"model": "x"}')
    profile = box.tmp / "profiles" / "r-1.sb"
    write_profile(profile, profile_text(box(marker=profile)))

    for folder in (box.login, box.home / ".claude"):
        result = run_boxed(profile, "/bin/cat", str(folder / "settings.json"))
        assert result.returncode != 0 and "PLANTED" not in result.stdout, folder
    assert run_boxed(profile, "/bin/cat", str(box.cfg / "settings.json")).stdout == '{"model": "x"}'


def test_a_skill_linked_from_elsewhere_is_readable_but_a_link_to_the_home_or_a_guarded_root_is_not(box):
    """Skills are often links to a shared folder (~/.agents/skills/x). The link's target is the
    skill, so it is allowed; a link that would open the home, a folder above it or a guarded
    root is not followed."""
    shared = box.home / ".agents" / "skills" / "x"
    shared.mkdir(parents=True)
    skills = box.home / ".claude" / "skills"
    skills.mkdir(parents=True)
    (skills / "x").symlink_to(shared)
    (skills / "all").symlink_to(box.home)
    (skills / "up").symlink_to(box.home.parent)
    (skills / "repos").symlink_to(box.home / "repos")
    allow = block(profile_text(box()), "(allow file-read* file-read-data\n")

    assert f'(subpath "{real(shared)}")' in allow
    for opened in (box.home, box.home.parent, box.home / "repos"):
        assert f'(subpath "{real(opened)}")' not in allow, opened


def test_a_setup_entry_that_is_a_link_is_allowed_by_its_target_and_its_inner_links_are_followed(box):
    """SBPL matches real paths: a `skills` link is allowed only if its target is."""
    shared = box.home / "dotfiles" / "skills"
    (shared / "own").mkdir(parents=True)
    inner = box.home / ".agents" / "skills" / "x"
    inner.mkdir(parents=True)
    (shared / "x").symlink_to(inner)
    (box.login / "skills").symlink_to(shared)
    allow = block(profile_text(box()), "(allow file-read* file-read-data\n")

    assert f'(subpath "{real(shared)}")' in allow
    assert f'(subpath "{real(inner)}")' in allow


@pytest.mark.parametrize("where", ["guarded", "home"])
def test_a_setup_entry_linked_into_a_guarded_root_or_the_home_is_refused_with_the_reason(box, where):
    target = box.home / "repos" / "dotfiles" / "commands" if where == "guarded" else box.home
    target.mkdir(parents=True, exist_ok=True)
    (box.login / "commands").symlink_to(target)

    with pytest.raises(ProfileError, match="commands") as refused:
        profile_text(box())
    assert "link" in str(refused.value)


def test_shared_temp_folders_are_not_writable_and_claude_s_own_temp_files_go_to_the_run(box):
    allow = block(profile_text(box()), "(allow file-write*\n")

    assert "/private/tmp" not in allow


def test_shared_and_harness_temp_folders_are_unreadable_before_the_run_s_own_places_are_allowed(box, tmp_path):
    """Other Claude Code sessions keep tool output in /private/tmp/claude-<uid>/; the harness's
    $TMPDIR and cache hold its own files. The run has its own tmp/ in the run dir."""
    temp, cache = tmp_path / "T", tmp_path / "C"
    text = profile_text(box(temp_roots=(temp, cache)))

    deny = block(text, "(deny file-read* file-read-data\n  (subpath \"/private/tmp\")")
    for root in ("/private/tmp", real(temp), real(cache)):
        assert f'(subpath "{root}")' in deny, root
    assert text.index(deny) < text.index("(allow file-read* file-read-data\n")
    # claude and Python stat /private/tmp itself (seen in the kernel log): its metadata, never its list
    assert '(literal "/private/tmp")' in block(text, "(allow file-read-metadata\n")
    assert '(literal "/private/tmp")' not in block(text, "(allow file-read-metadata file-read-data\n")


def test_the_harness_temp_roots_are_its_tmpdir_and_darwin_user_folders(monkeypatch, tmp_path):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    sandbox.harness_temp_roots.cache_clear()
    try:
        roots = sandbox.harness_temp_roots()
    finally:
        sandbox.harness_temp_roots.cache_clear()

    assert Path(real(tmp_path)) in roots
    if sys.platform == "darwin":
        cache = subprocess.run(["/usr/bin/getconf", "DARWIN_USER_CACHE_DIR"], capture_output=True, text=True).stdout.strip()
        assert Path(real(cache)) in roots


@darwin
def test_planted_files_in_shared_and_harness_temp_folders_cannot_be_read_but_the_run_s_tmp_can(box, tmp_path):
    shared = Path(tempfile.mkdtemp(prefix=f"claude-{os.getuid()}-ate-test-", dir="/private/tmp"))
    try:
        (shared / "tool-output.txt").write_text("PLANTED-SECRET\n")
        harness_file = tmp_path / "harness-temp.txt"  # tmp_path lies in the harness's $TMPDIR
        harness_file.write_text("PLANTED-SECRET\n")
        (box.run_dir / "tmp").mkdir(exist_ok=True)
        (box.run_dir / "tmp" / "own.txt").write_text("own\n")
        profile = box.tmp / "profiles" / "r-1.sb"
        write_profile(profile, profile_text(box(marker=profile, temp_roots=(Path(tempfile.gettempdir()),))))

        for planted in (shared / "tool-output.txt", harness_file):
            result = run_boxed(profile, "/bin/cat", str(planted))
            assert result.returncode != 0 and "PLANTED" not in result.stdout, planted
        assert run_boxed(profile, "/bin/ls", str(shared)).returncode != 0
        assert run_boxed(profile, "/bin/cat", str(box.run_dir / "tmp" / "own.txt")).stdout == "own\n"
    finally:
        shutil.rmtree(shared, ignore_errors=True)


def test_dns_still_resolves_through_mdnsresponder(box):
    allow = block(profile_text(box()), "(allow network-outbound\n")

    assert '(remote unix-socket (path-literal "/private/var/run/mDNSResponder"))' in allow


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


def test_the_tmux_socket_dirs_cannot_be_written(box, tmp_path):
    deny = block(profile_text(box(tmux_tmpdir=str(tmp_path / "sock.dir"))), "(deny file-write*\n")

    assert '(regex #"^/private/tmp/tmux-[0-9]+(/|$)")' in deny
    assert f'(regex #"^{sandbox._regex(real(tmp_path / "sock.dir"))}/tmux-[0-9]+(/|$)")' in deny


@darwin
def test_the_run_cannot_remove_a_tmux_socket(box):
    root = Path(tempfile.mkdtemp(prefix="ate-tm-", dir="/private/tmp"))
    try:
        sockets = root / f"tmux-{os.getuid()}"
        sockets.mkdir()
        (sockets / "ate").write_text("")
        (root / "other").write_text("")
        profile = box.tmp / "profiles" / "r-1.sb"
        write_profile(profile, profile_text(box(marker=profile, tmux_tmpdir=str(root))))

        result = run_boxed(profile, "/bin/rm", "-f", str(sockets / "ate"))
        control = run_boxed(profile, "/bin/rm", "-f", str(root / "other"))

        assert result.returncode != 0
        assert (sockets / "ate").exists()
        assert control.returncode != 0 and (root / "other").exists()  # nothing in /private/tmp is the run's
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_the_keychain_and_its_tools_are_denied_unless_the_login_opts_in(box):
    denied = profile_text(box(keychain=False))
    allowed = profile_text(box(keychain=True))
    keychains = f'(subpath "{real(box.home)}/Library/Keychains")'

    assert keychains in block(denied, "(deny file-read* file-read-data file-write*\n")
    assert '(global-name "com.apple.SecurityServer")' in block(denied, "(deny mach-lookup\n")
    assert "/usr/bin/security" in block(denied, "(deny process-exec\n")
    assert keychains not in block(allowed, "(deny file-read* file-read-data file-write*\n")
    assert "(deny mach-lookup" not in allowed
    assert "/usr/bin/security" not in allowed
    # The home is unreadable by default, so an opted-in login gets the Keychain files back
    # (seen in the login check: claude stats ~/Library/Keychains/login.keychain-db).
    assert keychains in block(allowed, "(allow file-read* file-read-data\n")
    assert keychains not in block(denied, "(allow file-read* file-read-data\n")


def test_the_keychain_is_denied_by_default(box):
    assert box().keychain is False


def test_the_token_file_is_never_readable_by_the_run(box, tmp_path):
    token = tmp_path / "token"
    text = profile_text(box(token_file=token))

    assert f'(literal "{real(token)}")' in block(text, "(deny file-read* file-read-data file-write*\n")


def test_every_other_secret_file_is_denied_too(box, tmp_path):
    others = (tmp_path / "a.token", tmp_path / "b.token")
    text = profile_text(box(token_file=tmp_path / "own.token", secrets=others))

    secrets = block(text, "(deny file-read* file-read-data file-write*\n")
    for path in (tmp_path / "own.token", *others):
        assert f'(literal "{real(path)}")' in secrets, path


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


def test_signals_reach_only_the_run_s_own_processes(box):
    text = profile_text(box())

    deny = text.index("(deny signal)\n")
    allow = text.index("(allow signal (target same-sandbox))\n")
    assert deny < allow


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


def test_an_input_that_is_a_plain_file_inside_the_run_area_is_refused(tmp_path):
    area = tmp_path / "tmp-area"
    area.mkdir()
    claude = area / "claude"
    claude.write_text("")
    claude.chmod(0o755)

    [problem] = check_harness_inputs([claude], run_area=[area])

    assert "inside" in problem and "a run can write" in problem


def test_an_input_whose_link_chain_passes_through_the_run_area_is_refused(tmp_path):
    area, safe = tmp_path / "area", tmp_path / "safe"
    area.mkdir()
    safe.mkdir()
    (safe / "claude").write_text("")
    (area / "hop").symlink_to(safe / "claude")  # a run could repoint this hop
    link = tmp_path / "claude"
    link.symlink_to(area / "hop")

    [problem] = check_harness_inputs([link], run_area=[area])

    assert str(area / "hop") in problem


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


def run_boxed(profile: Path, *argv: str, env=None, cwd="/", **kw) -> subprocess.CompletedProcess:
    return subprocess.run([sandbox.SANDBOX_EXEC, "-f", str(profile), *argv], capture_output=True, text=True,
                          env=env or {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": "/nonexistent"}, timeout=30,
                          cwd=cwd, **kw)


def listening_socket(folder: Path, name: str):
    """A unix socket server in `folder`, bound by a relative name (tmp paths exceed sun_path)."""
    import socket

    folder.mkdir(parents=True, exist_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    here = os.getcwd()
    os.chdir(folder)
    try:
        server.bind(name)
    finally:
        os.chdir(here)
    server.listen(4)
    return server


CONNECT = ("/usr/bin/perl -MIO::Socket::UNIX -e 'exit(IO::Socket::UNIX->new(Peer => shift) ? 0 : 1)' \"$1\" 2>/dev/null; "
           'echo "rc=$?"')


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


PLANTED_STORES = (
    ".config/gcloud/application_default_credentials.json", ".config/gcloud/credentials.db", ".npmrc", ".pypirc",
    ".kube/config", ".docker/contexts/meta/x/meta.json", ".docker/config.json", ".config/op/config", ".azure/token",
    ".zsh_history", ".bash_history", ".claude.json", ".someapp/token", "Documents/notes.txt",
)


@darwin
def test_no_credential_store_or_other_file_in_the_home_can_be_read(box):
    for name in PLANTED_STORES:
        (box.home / name).parent.mkdir(parents=True, exist_ok=True)
        (box.home / name).write_text("PLANTED-SECRET\n")
    profile = box.tmp / "profiles" / "r-1.sb"
    write_profile(profile, profile_text(box(marker=profile)))

    for name in PLANTED_STORES:
        result = run_boxed(profile, "/bin/cat", str(box.home / name))
        assert result.returncode != 0 and "PLANTED-SECRET" not in result.stdout, name
    copied = run_boxed(profile, "/bin/sh", "-c", 'cp -R "$1" "$2"/stolen', "sh", str(box.home), str(box.run_dir))
    assert "PLANTED-SECRET" not in "".join(p.read_text(errors="replace") for p in box.run_dir.rglob("*") if p.is_file()), copied


@darwin
def test_the_default_claude_dir_s_sessions_are_unreadable_but_its_skills_are_not(box):
    default = box.home / ".claude"
    for name, text in (("projects/-work-repo/s.jsonl", "PLANTED-SECRET\n"), ("history.jsonl", "PLANTED-SECRET\n"),
                       ("memory/notes.md", "PLANTED-SECRET\n"), ("skills/s/SKILL.md", "skill\n")):
        (default / name).parent.mkdir(parents=True, exist_ok=True)
        (default / name).write_text(text)
    profile = box.tmp / "profiles" / "r-1.sb"
    write_profile(profile, profile_text(box(marker=profile)))

    for name in ("projects/-work-repo/s.jsonl", "history.jsonl", "memory/notes.md"):
        result = run_boxed(profile, "/bin/cat", str(default / name))
        assert result.returncode != 0 and "PLANTED" not in result.stdout, name
    assert run_boxed(profile, "/bin/cat", str(default / "skills" / "s" / "SKILL.md")).stdout == "skill\n"


@darwin
def test_the_run_s_own_places_and_claude_bin_stay_usable(box):
    (box.run_dir / "brief.md").write_text("hello\n")
    (box.cfg / "CLAUDE.md").write_text("setup\n")
    profile = box.tmp / "profiles" / "r-1.sb"
    write_profile(profile, profile_text(box(marker=profile)))

    assert run_boxed(profile, "/bin/cat", str(box.run_dir / "brief.md")).stdout == "hello\n"
    assert run_boxed(profile, "/bin/cat", str(box.cfg / "CLAUDE.md")).stdout == "setup\n"
    assert run_boxed(profile, str(box.claude_bin)).returncode == 0  # claude_bin lives in the home


REAL_CLAUDE = Path.home() / ".local" / "bin" / "claude"


@darwin
@pytest.mark.skipif(not REAL_CLAUDE.exists(), reason="no claude installed at ~/.local/bin/claude")
def test_the_real_claude_starts_under_the_profile(box):
    """No model call: `claude --version` only, with the real home and claude, a fake config dir."""
    home = Path.home()
    profile = box.tmp / "profiles" / "r-1.sb"
    write_profile(profile, profile_text(box(home=home, claude_bin=REAL_CLAUDE, marker=profile,
                                            guarded=(home / "repos", box.data))))

    result = run_boxed(profile, str(REAL_CLAUDE), "--version",
                       env={"PATH": "/usr/bin:/bin", "HOME": str(home), "CLAUDE_CONFIG_DIR": str(box.cfg),
                            "DISABLE_AUTOUPDATER": "1", "TMPDIR": str(box.run_dir)}, cwd=str(box.checkout))

    assert result.returncode == 0, result.stderr[-500:]
    assert "Claude Code" in result.stdout


@darwin
def test_writes_land_only_in_the_allowed_paths(box, boxed):
    allowed = [box.run_dir / "a.txt", box.checkout / "b.txt", box.cfg / "projects" / "-slug-r-1" / "c.jsonl",
               box.data / "quota-snapshots" / "r-1.jsonl", box.run_dir / "tmp" / "t.txt"]
    denied = [box.data / "rounds" / "x" / "judgements.json", box.data / "runs" / "r-2.txt", box.config_file,
              box.claude_bin, box.cfg / "settings.json", box.home / "elsewhere.txt", box.data / "forged.json",
              Path("/private/tmp") / f"ate-test-{os.getpid()}.txt"]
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


def _osxkeychain_helper() -> Path | None:
    try:
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    helper = Path(exec_path) / "git-credential-osxkeychain"
    return helper if helper.is_file() else None


@darwin
def test_the_run_writes_its_config_copy_never_the_login_s_real_config_dir(box, boxed):
    (box.login / ".claude.json").write_text("{}")
    (box.login / "skills").mkdir()
    (box.cfg / "skills").symlink_to(box.login / "skills")  # as make_config_copy links the owner's setup
    write = 'echo x > "$1"'

    assert run_boxed(boxed, "/bin/sh", "-c", write, "sh", str(box.cfg / ".claude.json")).returncode == 0
    for path in (box.login / ".claude.json", box.login / ".claude.json.tmp.1", box.login / "settings.json",
                 box.login / "mcp-anything.json", box.cfg / "skills" / "planted.md"):
        before = path.read_text() if path.exists() else None
        assert run_boxed(boxed, "/bin/sh", "-c", write, "sh", str(path)).returncode != 0, path
        assert (path.read_text() if path.exists() else None) == before, path


@darwin
@pytest.mark.parametrize("denied", [True, False])
def test_git_s_keychain_helper_cannot_even_start(box, monkeypatch, denied):
    """The exec itself must fail (126, not permitted): an empty answer alone proves nothing,
    since the helper finds no item for a made-up host anyway. The second case drops the deny
    to show the check can tell the two apart."""
    helper = _osxkeychain_helper()
    if helper is None:
        pytest.skip("git has no osxkeychain helper here")
    if not denied:
        monkeypatch.setattr(sandbox, "DENIED_PROGRAMS", ())
    profile = box.tmp / "profiles" / "r-1.sb"
    write_profile(profile, profile_text(box(marker=profile)))

    # stdin is /dev/null: the helper is never asked for a real item.
    result = run_boxed(profile, "/bin/sh", "-c", '"$1" get </dev/null >/dev/null 2>&1; echo "rc=$?"', "sh", str(helper),
                       env={"PATH": "/usr/bin:/bin", "HOME": str(box.home)})

    assert ("rc=126" in result.stdout) is denied, result


@darwin
@pytest.mark.parametrize("where", ["docker", "outside"])
def test_unix_sockets_outside_the_run_cannot_be_reached(box, boxed, where):
    folder = box.home / ".docker" / "run" if where == "docker" else box.tmp / "elsewhere"
    name = "docker.sock" if where == "docker" else "service.sock"
    server = listening_socket(folder, name)
    try:
        control = subprocess.run(["/bin/sh", "-c", CONNECT, "sh", name], cwd=folder, capture_output=True, text=True, timeout=30)
        assert "rc=0" in control.stdout  # reachable without the sandbox

        result = run_boxed(boxed, "/bin/sh", "-c", CONNECT, "sh", name, cwd=folder)

        assert "rc=0" not in result.stdout, result
    finally:
        server.close()


def test_unix_socket_connects_are_denied_by_default_then_allowed_only_in_the_run_s_own_places(box):
    text = profile_text(box())

    deny = text.index("(deny network-outbound (remote unix-socket))\n")
    allow = block(text, "(allow network-outbound\n")
    assert deny < text.index(allow)
    for own in (box.run_dir, box.checkout):
        assert f'(remote unix-socket (path-regex #"^{sandbox._regex(real(own))}/"))' in allow
    assert str(box.home) not in allow


def test_loopback_tcp_is_denied(box):
    assert '(deny network-outbound (remote ip "localhost:*"))\n' in profile_text(box())


TCP_CONNECT = ("import socket, sys\ntry:\n    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5).close()\n"
               "    print('rc=0')\nexcept OSError as exc:\n    print('rc=%s' % exc.errno)\n")


def _lan_address() -> str | None:
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # sends nothing; picks the outgoing interface
        address = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return None if address.startswith("127.") or address == "0.0.0.0" else address


@darwin
@pytest.mark.parametrize("where", ["127.0.0.1", "lan"])
def test_a_local_tcp_listener_cannot_be_reached_from_the_run(box, boxed, where):
    import socket

    host = "127.0.0.1" if where == "127.0.0.1" else _lan_address()
    if host is None:
        pytest.skip("no LAN address")
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)  # this test's own listener
    server.bind((host, 0))
    server.listen(4)
    port = str(server.getsockname()[1])
    try:
        control = subprocess.run([sys.executable, "-I", "-c", TCP_CONNECT, host, port], capture_output=True, text=True, timeout=30)
        assert "rc=0" in control.stdout  # reachable without the sandbox

        result = run_boxed(boxed, sys.executable, "-I", "-c", TCP_CONNECT, host, port)

        assert "rc=0" not in result.stdout, result
    finally:
        server.close()


def test_launch_services_shortcuts_and_launchctl_are_denied(box):
    """An app opened through LaunchServices runs outside the sandbox and the reaper."""
    text = profile_text(box())

    assert "(deny lsopen)\n" in text
    execs = block(text, "(deny process-exec\n")
    assert "/usr/bin/shortcuts" in execs and "launchctl" in execs


LSOPEN = """
import ctypes, sys
cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
cs = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
cf.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
cs.LSOpenCFURLRef.restype = ctypes.c_int32
cs.LSOpenCFURLRef.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
path = sys.argv[1].encode()
url = cf.CFURLCreateFromFileSystemRepresentation(None, path, len(path), True)
print("ls=%d" % cs.LSOpenCFURLRef(url, None))
"""
LSREGISTER = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"


def _probe_app(folder: Path, name: str, marker: Path) -> Path:
    """A minimal app whose only act is to write `marker`."""
    app = folder / f"{name}.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>'
        f"<key>CFBundleExecutable</key><string>{name}</string>"
        f"<key>CFBundleIdentifier</key><string>invalid.ate.{name.lower()}</string>"
        f"<key>CFBundleName</key><string>{name}</string>"
        "<key>CFBundlePackageType</key><string>APPL</string></dict></plist>\n")
    exe = app / "Contents" / "MacOS" / name
    exe.write_text(f"#!/bin/sh\necho escaped > '{marker}'\n")
    exe.chmod(0o755)
    return app


def _end_probe_app(app: Path, name: str) -> None:
    """Kill only a process of this test's own app (its unique name), then unregister and delete it."""
    found = subprocess.run(["/usr/bin/pgrep", "-f", name], capture_output=True, text=True)
    for pid in (int(p) for p in found.stdout.split()):
        cmd = subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
        if name in cmd and str(app) in cmd:  # checked again before any signal
            os.kill(pid, signal.SIGKILL)
    if Path(LSREGISTER).exists():
        subprocess.run([LSREGISTER, "-u", str(app)], capture_output=True, timeout=30)
    shutil.rmtree(app, ignore_errors=True)
    assert subprocess.run(["/usr/bin/pgrep", "-f", name], capture_output=True).returncode != 0


@darwin
@pytest.mark.parametrize("denied", [True, False])
def test_an_app_the_run_builds_cannot_be_opened_through_launch_services(box, denied):
    name = f"ATEProbe{os.getpid()}{time.time_ns() % 10**9}{int(denied)}"
    marker = box.tmp / f"{name}.marker"  # outside the run area: only an escaped app could write it
    (box.run_dir / "tmp").mkdir(exist_ok=True)
    app = _probe_app(box.run_dir / "tmp", name, marker)
    profile = box.tmp / "profiles" / "r-1.sb"
    text = profile_text(box(marker=profile))
    write_profile(profile, text if denied else text.replace("(deny lsopen)\n", ""))
    try:
        result = run_boxed(profile, sys.executable, "-I", "-c", LSOPEN, str(app))
        deadline = time.time() + (5 if denied else 20)
        while time.time() < deadline and not marker.exists():
            time.sleep(0.2)

        if denied:
            assert "ls=0" not in result.stdout, result
            assert not marker.exists()
        else:  # the control: without the rule the app escapes, and writes only into this test's tmp
            assert "ls=0" in result.stdout, result
            assert marker.read_text() == "escaped\n"
    finally:
        _end_probe_app(app, name)


@darwin
def test_the_run_can_write_dev_null_but_not_another_terminal(box, boxed):
    result = run_boxed(boxed, "/bin/sh", "-c", 'echo x > /dev/null && echo null-ok; for t in /dev/ttys*; do '
                       '[ -O "$t" ] && { (: > "$t") 2>/dev/null && echo "wrote $t"; }; done; true')

    assert "null-ok" in result.stdout, result
    assert "wrote" not in result.stdout


@darwin
def test_the_run_cannot_signal_a_process_outside_its_sandbox(box, boxed):
    bystander = subprocess.Popen(["/bin/sleep", "300"])  # this test's own process, outside the profile
    try:
        # SIGCONT: harmless if it got through. The run may still signal its own children.
        result = run_boxed(boxed, "/bin/sh", "-c", 'kill -CONT "$1"; echo "outside=$?"; /bin/sleep 30 & kill $!; echo "own=$?"',
                           "sh", str(bystander.pid))

        assert "outside=1" in result.stdout, result
        assert "Operation not permitted" in result.stderr
        assert "own=0" in result.stdout
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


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
