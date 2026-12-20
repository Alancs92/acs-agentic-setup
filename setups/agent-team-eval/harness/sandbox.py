"""The OS boundary around each run: a macOS `sandbox-exec` profile, and the finish's sweep of
every process the run started (ADR 0003).

The guards in harness/hooks/ match text and paths; a run that tries hard gets past them. The
sandbox is the boundary. `profile_text` writes one SBPL profile per run, and launch.sh starts
claude as `/usr/bin/sandbox-exec -f <profile> ...`, so claude and everything it starts (its
tools, hooks, teammates, background jobs) carry the profile, and no child can drop it.

The profile starts `(version 1)` and `(allow default)`. SBPL applies rules in order and a
later rule wins over an earlier one, except that a rule naming one operation
(file-read-data) always wins over a wildcard one (file-read*); so every allow and deny below
names the operations it overrides.

  writes   deny every file write; allow the run dir, the checkout, the run's project folder
           under the login's projects/, the status line's snapshot file, the files and
           folders Claude Code itself writes in the login's config dir (CLAUDE_CODE_WRITES),
           /private/tmp, the harness's $TMPDIR (under /private/var/folders) and /dev; then
           deny again the login's settings.json and settings.local.json, the harness config
           file, claude_bin (the link and its target) and the data dir outside this run's
           own paths.
  reads    deny the contents of the guarded roots (settings.guarded_roots: ~/repos, the
           work repos, the review-record folders, the data dir, past session state); allow
           this run's own paths, claude_bin, the hooks and the Python that runs them, the
           login's teams/ and tasks/ (an agent team keeps its state there) and the folders
           above the working dir (getcwd lists them); then deny every read and write of the
           credential stores (SECRET_PATHS), the login's token file, the SSH agent socket
           and the profile itself.
  keychain denied unless the login opts in (`keychain = true`): ~/Library/Keychains, the
           security daemon and /usr/bin/security. Claude Code reads its own login from the
           Keychain through /usr/bin/security, and that tool also hands out other items
           (gh's token) with no prompt, so a run's login comes from a token file instead.
  exec     deny git-credential-osxkeychain (wherever git keeps it), osascript and open,
           and sending Apple events.
  sockets  deny connecting to the SSH agent, launchd's per-user listeners and any tmux
           server of the user (a tmux server runs outside the sandbox and would run any
           command it is sent).

`RunProcesses` finds every process of a run: the descendants and process group of the
run's tmux pane, and every process of the user that carries this run's profile. The
profile denies reading its own file and allows reading its id file next to it, so
`sandbox_check` tells a process under this profile (denied one, allowed the other) from an
app under its own sandbox (denied both) and from an unsandboxed one (allowed both), and no
process can leave its sandbox. (An environment marker variable cannot be used: macOS shows
no other process's environment, and a process can drop a variable.) Finding sends no
signal; killing checks each candidate again. The finish also kills the run's own tmux
server. `reap` kills them all and returns any still alive, so the finish can refuse to
touch the run dir while the run could still write it.

`check_harness_inputs` is the nightly loop's check at start: claude_bin and the config file
must be owned by the user, writable by no one else, and not links into a place a run can
write; a token file must be readable by the user only.
"""

from __future__ import annotations

import ctypes
import os
import re
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PROFILES_DIR = "sandbox"
"""<data_dir>/sandbox/<run-id>.sb: outside the run dir, the checkout and every other path a run may write."""

TEMP_ROOT = "/private/tmp"
TEMP_PARENT = "/private/var/folders"

SECRET_PATHS = (
    ".ssh",
    ".gnupg",
    ".config/gh",
    ".git-credentials",
    ".netrc",
    ".aws",
    ".docker/config.json",
)
"""Credential stores under the home dir no run may read."""

KEYCHAINS = "Library/Keychains"
SECURITY_SERVICES = ("com.apple.SecurityServer", "com.apple.securityd")
SECURITY_TOOL = r"^/usr/bin/security$"

CLAUDE_CODE_WRITES = (
    "session-env", "sessions", "shell-snapshots", "todos", "file-history", "plans",
    "tasks", "teams", "debug", "statsig", "telemetry", "cache", "paste-cache", "backups", "ide",
    "history.jsonl", ".last-cleanup",
)
"""What Claude Code itself writes in the login's config dir during a session (besides
.claude.json and its backups and temp files, and the run's own projects/<slug>/)."""

CONFIG_PROTECTED = ("settings.json", "settings.local.json")
"""The login's own settings: never writable by a run, even if CLAUDE_CODE_WRITES grows."""

TEAM_STATE = ("teams", "tasks")

DENIED_PROGRAMS = (r"/git-credential-osxkeychain$", r"^/usr/bin/osascript$", r"^/usr/bin/open$")
"""Programs no run may start: the Keychain helper git uses for HTTPS logins, and the two
ways to hand a command to another app (which runs outside the sandbox)."""

READ_ALL = "file-read*"
READ_DATA = "file-read-data"

LAUNCHD_LISTENERS = r"^/private/(tmp|var/run)/com\.apple\.launchd\.[^/]+/Listeners$"
TMUX_SOCKETS = r"^/private/tmp/tmux-[0-9]+/"


class ProfileError(ValueError):
    """A path cannot be written into a profile."""


@dataclass(frozen=True)
class SandboxPaths:
    """Everything one run's profile names. Paths are made real (no links, /private/...)
    by `profile_text`; SBPL matches the real path."""

    home: Path
    run_dir: Path
    checkout: Path
    config_dir: Path
    project_dir: Path
    data_dir: Path
    config_file: Path
    claude_bin: Path
    guarded: tuple[Path, ...] = ()
    snapshots: Path | None = None
    tmpdir: str | None = None
    ssh_auth_sock: str | None = None
    readable: tuple[Path, ...] = field(default=())
    """Read-only paths the run's own processes need inside guarded roots (the hooks, the Python
    that runs them)."""
    keychain: bool = False
    """True only for a login that opts in: the Keychain stays readable (unsafe; see ADR 0003)."""
    token_file: Path | None = None
    """The login's token file: read by launch.sh before the sandbox starts, never by the run."""
    tmux_tmpdir: str | None = None
    """$TMUX_TMPDIR, if the harness sets one: tmux servers there are denied too."""
    marker: Path | None = None
    """The profile's own path: denied to the run, so `sandbox_check` can tell the run's processes."""


def real(path: str | Path) -> str:
    """The path as the kernel sees it: links resolved, so /tmp is /private/tmp."""
    return os.path.realpath(os.path.expanduser(str(path)))


def _quote(path: str) -> str:
    if any(ch in path for ch in '"\\\n\0'):
        raise ProfileError(f"path {path!r} has a character a sandbox profile cannot hold")
    return f'"{path}"'


def _regex(path: str) -> str:
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", path)


def literal(path: str) -> str:
    return f"(literal {_quote(path)})"


def subpath(path: str) -> str:
    return f"(subpath {_quote(path)})"


def _rule(action: str, operation: str, filters: Iterable[str], comment: str) -> list[str]:
    filters = list(dict.fromkeys(filters))
    if not filters:
        return []
    return [f";; {comment}", f"({action} {operation}", *(f"  {f}" for f in filters), ")"]


def temp_dirs(tmpdir: str | None) -> list[str]:
    """/private/tmp, and $TMPDIR when it is a folder under /private/var/folders (never the
    whole of /private/var/folders, which holds other users' and apps' folders)."""
    dirs = [TEMP_ROOT]
    if tmpdir:
        resolved = real(tmpdir)
        if resolved.startswith(TEMP_PARENT + "/") and resolved.count("/") > TEMP_PARENT.count("/") + 1:
            dirs.append(resolved)
    return dirs


def _own_files(p: SandboxPaths) -> list[str]:
    files = [subpath(real(p.run_dir)), subpath(real(p.checkout))]
    if p.snapshots is not None:
        files += [literal(real(p.snapshots)), literal(real(p.snapshots) + ".last")]
    return files


def write_allowed(p: SandboxPaths) -> list[str]:
    """The filters of the write allow rule, in the profile's order."""
    cfg = real(p.config_dir)
    filters = _own_files(p)
    filters.insert(2, subpath(real(p.project_dir)))
    filters.append(f'(regex #"^{_regex(cfg)}/\\.claude\\.json")')  # .claude.json, its backups and temp files
    filters += [subpath(f"{cfg}/{name}") for name in CLAUDE_CODE_WRITES]
    filters += [subpath(d) for d in temp_dirs(p.tmpdir)]
    filters.append(subpath("/dev"))
    return filters


def claude_bin_paths(claude_bin: Path) -> list[str]:
    """claude_bin as named (a link, often) and the file it ends at."""
    named = Path(claude_bin).expanduser()
    return list(dict.fromkeys([os.path.join(real(named.parent), named.name), real(named)]))


def write_denied_again(p: SandboxPaths) -> list[str]:
    """The filters of the second write deny: the harness's own inputs and the rest of the data dir."""
    cfg = real(p.config_dir)
    filters = [literal(f"{cfg}/{name}") for name in CONFIG_PROTECTED]
    filters.append(literal(real(p.config_file)))
    filters += [literal(path) for path in claude_bin_paths(p.claude_bin)]
    filters.append("(require-all " + subpath(real(p.data_dir)) + " "
                   + " ".join(f"(require-not {f})" for f in _own_files(p)) + ")")
    return filters


def read_denied(p: SandboxPaths) -> list[str]:
    return [subpath(real(root)) for root in p.guarded]


def cwd_ancestors(p: SandboxPaths) -> list[str]:
    """The folders above the run dir and the checkout that lie in a guarded root. The run
    may list them (names only): getcwd() reads each folder above the working dir."""
    guarded = [real(root) for root in p.guarded]
    found = []
    for path in (real(p.checkout), real(p.run_dir)):
        parent = os.path.dirname(path)
        while parent != "/":
            if any(parent == g or parent.startswith(g + "/") for g in guarded):
                found.append(literal(parent))
            parent = os.path.dirname(parent)
    return found


def read_allowed(p: SandboxPaths) -> list[str]:
    cfg = real(p.config_dir)
    filters = _own_files(p)
    filters.insert(2, subpath(real(p.project_dir)))
    filters += [subpath(f"{cfg}/{name}") for name in TEAM_STATE]
    filters += [literal(real(p.claude_bin))]
    filters += [subpath(real(path)) for path in p.readable]
    if p.marker is not None:
        filters.append(literal(real(id_file(p.marker))))
    return filters + cwd_ancestors(p)


def secret_filters(p: SandboxPaths) -> list[str]:
    home = real(p.home)
    filters = [subpath(f"{home}/{name}") for name in SECRET_PATHS]
    if p.token_file is not None:
        filters.append(literal(real(p.token_file)))
    if p.ssh_auth_sock:
        filters.append(literal(real(p.ssh_auth_sock)))
    if not p.keychain:
        filters.append(subpath(f"{home}/{KEYCHAINS}"))
    if p.marker is not None:
        filters.append(literal(real(p.marker)))
    return filters


def profile_text(p: SandboxPaths) -> str:
    """The SBPL profile for one run. Every path is made real first."""
    lines = ["(version 1)", "(allow default)", ""]
    lines += [";; Writes: nothing, then the run's own places, then the harness's files again.", "(deny file-write*)"]
    lines += _rule("allow", "file-write*", write_allowed(p), "what the run and Claude Code itself may write")
    lines += _rule("deny", "file-write*", write_denied_again(p), "never, even inside an allowed folder")
    lines.append("")
    # A rule naming one operation (file-read-data) wins over a wildcard one (file-read*),
    # whatever their order, so each allow and deny below names the operations it overrides.
    lines += _rule("deny", READ_DATA, read_denied(p), "reads: the contents of the guarded roots (other runs, repos, known answers, past sessions)")
    lines += _rule("allow", f"{READ_ALL} {READ_DATA}", read_allowed(p),
                   "this run's own paths, claude, the hooks and their Python, agent-team state, the folders above the working dir")
    lines += _rule("deny", f"{READ_ALL} {READ_DATA} file-write*", secret_filters(p),
                   "credential stores, the token file, the SSH agent and this profile: never, whatever is allowed above")
    lines.append("")
    programs = list(DENIED_PROGRAMS)
    if not p.keychain:
        lines += _rule("deny", "mach-lookup", [f'(global-name "{name}")' for name in SECURITY_SERVICES], "the Keychain's daemon")
        programs.append(SECURITY_TOOL)
    lines += _rule("deny", "process-exec", [f'(regex #"{rx}")' for rx in programs],
                   "programs that hand out credentials or run commands outside the sandbox")
    lines += ["(deny appleevent-send)"]
    sockets = [f'(remote unix-socket (path-regex #"{LAUNCHD_LISTENERS}"))',
               f'(remote unix-socket (path-regex #"{TMUX_SOCKETS}"))']
    if p.tmux_tmpdir:
        _quote(real(p.tmux_tmpdir))  # refuses a path a profile cannot hold
        sockets.append(f'(remote unix-socket (path-regex #"^{_regex(real(p.tmux_tmpdir))}/tmux-[0-9]+/"))')
    if p.ssh_auth_sock:
        sockets.insert(0, f"(remote unix-socket (path-literal {_quote(real(p.ssh_auth_sock))}))")
    lines += _rule("deny", "network-outbound", sockets, "the SSH agent, launchd's listeners and tmux servers")
    return "\n".join(lines) + "\n"


def profile_path(data_dir: Path, run_id: str) -> Path:
    return Path(data_dir) / PROFILES_DIR / f"{run_id}.sb"


def id_file(profile: Path) -> Path:
    """The file next to the profile that the profile lets the run read. With the profile
    itself (denied), it marks the run's processes: an app's own sandbox denies both, and an
    unsandboxed process may read both."""
    return Path(profile).with_suffix(".id")


def _write_owner_only(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(text)
    os.replace(tmp, path)


def write_profile(path: Path, text: str) -> None:
    """Write the profile and its id file owner-only, replacing any file (or link) at either
    path without following it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_owner_only(id_file(path), path.stem + "\n")
    _write_owner_only(path, text)


def remove_profile(path: Path) -> None:
    for name in (path, id_file(path)):
        Path(name).unlink(missing_ok=True)


def command(profile: Path) -> list[str]:
    """The prefix that starts a program under the profile."""
    return [SANDBOX_EXEC, "-f", str(profile)]


# Finding and killing a run's processes.


_SANDBOX_FILTER_PATH = 1
_SANDBOX_CHECK_NO_REPORT = 0x40000000


def _load_sandbox_check():
    if sys.platform != "darwin":
        return None
    try:
        fn = ctypes.CDLL("/usr/lib/libSystem.dylib").sandbox_check
    except (OSError, AttributeError):
        return None
    fn.restype = ctypes.c_int
    # sandbox_check(pid, operation, type, ...) is variadic. On arm64 macOS a variadic argument
    # goes on the stack, so five unused register arguments push the path there; on x86_64 it
    # is the fourth argument, in a register. `sandbox_denies` fills the slot each one reads.
    word = ctypes.c_long
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, word, word, word, word, word, ctypes.c_char_p]
    return fn


_sandbox_check = _load_sandbox_check()


def sandbox_denies(pid: int, path: Path) -> bool:
    """True if process `pid` runs under a sandbox that denies reading `path` (an existing
    file). False when it cannot be told (not macOS)."""
    if _sandbox_check is None:
        return False
    encoded = real(path).encode()
    if os.uname().machine == "arm64":
        result = _sandbox_check(pid, b"file-read-data", _SANDBOX_FILTER_PATH | _SANDBOX_CHECK_NO_REPORT, 0, 0, 0, 0, 0, encoded)
    else:
        result = _sandbox_check(pid, b"file-read-data", _SANDBOX_FILTER_PATH | _SANDBOX_CHECK_NO_REPORT,
                                ctypes.cast(ctypes.c_char_p(encoded), ctypes.c_void_p).value or 0, 0, 0, 0, 0, encoded)
    return result == 1


PsRunner = Callable[[list[str]], str]


def _ps(args: list[str]) -> str:
    return subprocess.run(["/bin/ps", *args], capture_output=True, text=True, check=False).stdout


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    pgid: int
    uid: int


@dataclass
class RunProcesses:
    """The processes one run started, found in two steps so that nothing else is ever
    signalled:

    1. `find_candidates` (no side effects): every process of the harness's user that
       descends from the run's tmux pane, is in the pane's process group, or carries this
       run's profile (denied the profile file and allowed its id file; see `id_file`).
    2. `kill_candidates` signals a candidate only after checking it again: the harness's
       uid, not pid 1, not the harness or one of its ancestors, and still matched by
       step 1's pane or profile check. An unmatched process is never signalled.

    `ps`, `in_sandbox` and `kill` are injectable for tests; `restrict_to` (tests) is a set
    no signal may leave."""

    marker: Path | None = None
    pane_pid: int | None = None
    ps: PsRunner = _ps
    in_sandbox: Callable[[int, Path], bool] = sandbox_denies
    kill: Callable[[int, int], None] = os.kill
    own_pid: int = field(default_factory=os.getpid)
    uid: int = field(default_factory=os.getuid)
    restrict_to: frozenset[int] | None = None
    marker_exists: Callable[[Path], bool] = lambda marker: Path(marker).is_file() and id_file(marker).is_file()

    def table(self) -> dict[int, Proc]:
        procs: dict[int, Proc] = {}
        for line in self.ps(["-A", "-o", "pid=,ppid=,pgid=,uid="]).splitlines():
            parts = line.split()
            if len(parts) == 4 and all(part.isdigit() for part in parts):
                proc = Proc(*map(int, parts))
                procs[proc.pid] = proc
        return procs

    def _ancestors(self, pid: int, procs: dict[int, Proc]) -> set[int]:
        seen: set[int] = set()
        while pid in procs and pid not in seen and pid > 1:
            seen.add(pid)
            pid = procs[pid].ppid
        return seen

    def _protected(self, procs: dict[int, Proc]) -> set[int]:
        return {0, 1} | self._ancestors(self.own_pid, procs) | {self.own_pid}

    def _of_pane(self, proc: Proc, procs: dict[int, Proc]) -> bool:
        if self.pane_pid is None or self.pane_pid <= 1:
            return False
        return proc.pgid == self.pane_pid or self.pane_pid in self._ancestors(proc.pid, procs)

    def _under_profile(self, pid: int) -> bool:
        """Denied the profile but allowed its id file: only this run's profile does both."""
        if self.marker is None or not self.marker_exists(self.marker):
            return False  # sandbox_check calls a missing file denied to everyone
        return self.in_sandbox(pid, self.marker) and not self.in_sandbox(pid, id_file(self.marker))

    def _matches(self, proc: Proc, procs: dict[int, Proc], protected: set[int]) -> bool:
        if proc.uid != self.uid or proc.pid in protected:
            return False
        if self.restrict_to is not None and proc.pid not in self.restrict_to:
            return False
        return self._of_pane(proc, procs) or self._under_profile(proc.pid)

    def find_candidates(self) -> set[int]:
        """Step 1: the run's processes. Sends no signal."""
        procs = self.table()
        protected = self._protected(procs)
        return {pid for pid, proc in procs.items()
                if proc.uid == self.uid and pid not in protected and self._matches(proc, procs, protected)}

    def kill_candidates(self, candidates: Iterable[int], sig: int = signal.SIGKILL) -> list[int]:
        """Step 2: signal each candidate that passes every check again. Returns those signalled."""
        procs = self.table()
        protected = self._protected(procs)
        signalled = []
        for pid in sorted(set(candidates)):
            proc = procs.get(pid)
            if proc is None or not self._matches(proc, procs, protected):
                continue
            try:
                self.kill(pid, sig)
                signalled.append(pid)
            except (ProcessLookupError, PermissionError):
                pass
        return signalled


def reap(processes: RunProcesses, *, timeout: float = 5.0, step: float = 0.1,
         clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> list[int]:
    """Kill every process of the run, then look again until none is left or `timeout`
    passes. Return the pids still alive (empty: the run is gone)."""
    deadline = clock() + timeout
    while True:
        alive = processes.find_candidates()
        if not alive:
            return []
        if clock() >= deadline:
            return sorted(alive)
        processes.kill_candidates(alive)
        sleep(step)


# The nightly loop's check of its own inputs.


def check_harness_inputs(paths: Iterable[Path], run_area: Iterable[Path], *, secrets: Iterable[Path] = (),
                         uid: int | None = None) -> list[str]:
    """Problems that would let a run change what the harness runs or reads: a path (or the
    file its links end at) owned by someone else or writable by group or others, or a link
    that ends inside the run area; and a secret (a token file) group or others can read.
    Empty when all is well."""
    uid = os.getuid() if uid is None else uid
    area = [real(p) for p in run_area]
    problems = []
    checks = [(Path(p), stat.S_IWGRP | stat.S_IWOTH, "writable") for p in paths]
    checks += [(Path(p), 0o077, "readable or writable") for p in secrets]
    for path, forbidden, what in checks:
        path = path.expanduser()
        try:
            link = path.lstat()
        except OSError as exc:
            problems.append(f"{path}: cannot be checked ({exc.strerror or exc})")
            continue
        target = real(path)
        if stat.S_ISLNK(link.st_mode) and any(target == a or target.startswith(a + "/") for a in area):
            problems.append(f"{path} is a link into {target}, which a run can write")
            continue
        try:
            info = os.stat(target)
        except OSError as exc:
            problems.append(f"{path}: its target {target} cannot be checked ({exc.strerror or exc})")
            continue
        if info.st_mode & forbidden:
            problems.append(f"{path} ({target}) is {what} by group or others (mode {stat.S_IMODE(info.st_mode):o})")
        if info.st_uid != uid:
            problems.append(f"{path} ({target}) is owned by uid {info.st_uid}, not you")
    return problems


def run_area(data_dir: Path, config_dirs: Iterable[Path], tmpdir: str | None = None) -> list[Path]:
    """Places a run can write that a harness input must never point into."""
    return [Path(data_dir), *[Path(d) for d in config_dirs], *map(Path, temp_dirs(tmpdir))]


def hooks_python_paths() -> tuple[Path, ...]:
    """What the hooks need to read: harness/hooks/ and the Python that runs them."""
    from harness.settings import HOOKS_DIR

    return tuple(dict.fromkeys(Path(real(p)) for p in (HOOKS_DIR, sys.prefix, sys.base_prefix, Path(sys.executable).parent)))
