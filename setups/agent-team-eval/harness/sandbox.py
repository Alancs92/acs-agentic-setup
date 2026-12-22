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
  reads    deny the whole home and the shared places outside it (SHARED_READ_DENIED, the
           per-user folder, $TMPDIR) and the contents of the guarded roots
           (settings.guarded_roots: ~/repos, the work repos, the review-record folders, the
           data dir, past session state); allow this run's own paths, its config copy, the
           login's setup (SETUP_ENTRIES), claude_bin, the hooks and the Python that runs
           them; let the folders on the way be stat'ed, never listed; then deny every read
           and write of the credential stores (SECRET_PATHS), the token files, the SSH agent
           socket, the logins' state and settings, and the profile itself. The user's
           terminals (/dev/ttys*) cannot be opened.
  mach     deny every lookup, then allow MACH_SERVICES only: a system service acts for its
           caller outside the sandbox (WindowServer with the TCC rights of the app that
           started the loop, cfprefsd, LaunchServices). Preferences: none. No Mach name
           of the run's own (mach-register), no IOKit user client (iokit-open), no POSIX
           shared memory or semaphores (ipc-posix*).
  keychain denied unless the login opts in (`keychain = true`): ~/Library/Keychains, the
           Keychain daemons (KEYCHAIN_SERVICES) and /usr/bin/security. That tool also hands
           out other items (gh's token) with no prompt, so a run's login comes from a token
           file instead.
  exec     deny git-credential-osxkeychain (wherever git keeps it), osascript, open,
           shortcuts and launchctl; deny lsopen and sending Apple events.
  sockets  deny connecting to any unix socket but the run's own and DNS (the SSH agent,
           launchd's listeners and the user's tmux servers named again); deny loopback and
           outbound IPv6 TCP and UDP (a mapped address reaches loopback).

`RunProcesses` finds every process of a run: the descendants and process group of the
run's tmux pane, and every process of the user that carries this run's profile. The
profile denies reading its own file and allows reading its id file next to it, so
`sandbox_check` tells a process under this profile (denied one, allowed the other) from an
app under its own sandbox (denied both) and from an unsandboxed one (allowed both), and no
process can leave its sandbox. (An environment marker variable cannot be used: a process
can drop a variable, and any process of the user can read another's environment through
KERN_PROCARGS2, so a marker proves nothing. That read is also why runs get no shell at all:
ADR 0004.) Finding sends no
signal; killing checks each candidate again. The finish also kills the run's own tmux
server. `reap` kills them all and returns any still alive, so the finish can refuse to
touch the run dir while the run could still write it.

`check_harness_inputs` is the nightly loop's check at start: claude_bin and the config file
must be owned by the user, writable by no one else, and not links into a place a run can
write; a token file must be readable by the user only.
"""

from __future__ import annotations

import ctypes
import functools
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

HOME_READABLE = (".CFUserTextEncoding",)
"""Files in the home the run may read: macOS's text-encoding preference, which CoreFoundation
reads in every process. Everything else in the home is denied unless the run needs it."""

KEYCHAINS = "Library/Keychains"
SECURITY_TOOL = r"^/usr/bin/security$"

MACH_SERVICES = (
    "com.apple.system.opendirectoryd.libinfo",
    "com.apple.system.notification_center",
    "com.apple.logd",
)
"""The only Mach services a run may look up. Every other system service runs outside the
sandbox and acts for its caller: WindowServer hands over the TCC rights (Accessibility,
Input Monitoring, Screen Recording) of the app that started the loop, cfprefsd reads and
writes every preferences domain of the owner, LaunchServices opens apps outside the sandbox.
Each name here was taken from a kernel denial of a real run (claude, its hooks, git, Python,
curl) under `(deny mach-lookup)`, and acts for no one: user and group lookups (getpwuid: git,
Python, zsh), libnotify, and os_log. DNS goes through the mDNSResponder socket, TLS needs none.
Denied and not needed: com.apple.FSEvents (claude's file watcher falls back), configd (curl's
proxy lookup), the Keychain daemons. Add a name only when a denial shows a run needs it, and
never one matching MACH_NEVER (ADR 0003)."""

MACH_NEVER = (
    r"^com\.apple\.windowserver", r"^com\.apple\.CARenderServer$", r"^com\.apple\.tccd", r"^com\.apple\.axserver",
    r"^com\.apple\.coreservices\.launchservicesd", r"^com\.apple\.lsd\.", r"^com\.apple\.SecurityServer$",
    r"^com\.apple\.securityd", r"^com\.apple\.cfprefsd\.",
)
"""Services MACH_SERVICES may never name, whatever a denial shows."""

KEYCHAIN_SERVICES = ("com.apple.SecurityServer", "com.apple.securityd", "com.apple.securityd.xpc")
"""The Keychain daemons: looked up only by a login that opts in (`keychain = true`, unsafe)."""

TTYS = r"^/dev/ttys[0-9]+$"
"""The user's terminals: never readable by path. The pane's own is an inherited fd, and
/dev/tty is separate; a process reading another terminal would race its shell for what the
owner types."""

SHARED_READ_DENIED = ("/private/tmp", "/private/var/tmp", "/Users/Shared", "/Volumes")
"""Places outside the home that hold the owner's files: other Claude Code sessions' tool
output (/private/tmp/claude-<uid>), shared and older temp files, external drives and network
shares. Unreadable, like the per-user folder and $TMPDIR (harness_temp_roots)."""

CLAUDE_CODE_WRITES = (
    "session-env", "sessions", "shell-snapshots", "todos", "file-history", "plans",
    "tasks", "teams", "debug", "statsig", "telemetry", "cache", "paste-cache", "backups", "ide",
    "history.jsonl", ".last-cleanup",
)
"""What Claude Code itself writes in a config dir during a session (besides .claude.json,
its backups and temp files, and projects/)."""

LOGIN_STATE = (".claude.json", ".credentials.json", "projects", *CLAUDE_CODE_WRITES)
"""A login's own state: never linked into a run's config copy (harness/launch.py), and never
readable or writable in the login's real config dir, even if a setup entry pointed into it."""

SETUP_ENTRIES = ("CLAUDE.md",)
"""An allowlist: the only entries of a login's config dir (and of ~/.claude) a run may read,
and the only one its config copy links: the owner's CLAUDE.md, which is prompt text. The
owner's hooks, agents, commands and skills do not load in a run (review 5, B1); the review
skill the briefs read is copied into the config copy before the run starts
(launch.copy_review_skill). Everything else there (transcripts, history, memory, downloads,
backups, debug logs, and the settings files, which may hold tokens in `env`) stays
unreadable. The run reads its config copy's settings instead, which keep only harmless keys
(launch.SETTINGS_KEPT). Add an entry only when a kernel denial shows a run needs it."""

MDNS_SOCKET = "/private/var/run/mDNSResponder"
"""The system's DNS resolver: claude cannot reach its API without it."""

CONFIG_PROTECTED = ("settings.json", "settings.local.json")
"""The settings in a run's config copy: never writable by the run."""

DENIED_PROGRAMS = (r"/git-credential-osxkeychain$", r"^/usr/bin/osascript$", r"^/usr/bin/open$",
                   r"^/usr/bin/shortcuts$", r"^/bin/launchctl$")
"""Programs no run may start: the Keychain helper git uses for HTTPS logins, and the ways to
hand a command to something that runs outside the sandbox (another app, a shortcut, launchd)."""

DEV_WRITES = ['(literal "/dev/null")', '(literal "/dev/tty")', '(subpath "/dev/fd")', '(literal "/dev/dtracehelper")']
"""The devices a run may open for writing: never all of /dev, where the owner's other
terminals (/dev/ttys*) are writable by the owner. The pane's own terminal is already open."""

READ_ALL = "file-read*"
READ_DATA = "file-read-data"

LAUNCHD_LISTENERS = r"^/private/(tmp|var/run)/com\.apple\.launchd\.[^/]+/Listeners$"
TMUX_SOCKETS = r"^/private/tmp/tmux-[0-9]+/"


class ProfileError(ValueError):
    """A path cannot be written into a profile."""


@functools.lru_cache(maxsize=1)
def harness_temp_roots() -> tuple[Path, ...]:
    """The harness user's own temp and cache folders: $TMPDIR, macOS's per-user
    DARWIN_USER_TEMP_DIR and DARWIN_USER_CACHE_DIR, and the whole per-user folder they lie in
    (/private/var/folders/<x>/<y>, the parent of DARWIN_USER_DIR). A run reads none of them;
    it has its own tmp/ in the run dir."""
    found = []
    for name in ("DARWIN_USER_TEMP_DIR", "DARWIN_USER_CACHE_DIR", "DARWIN_USER_DIR"):
        try:
            out = subprocess.run(["/usr/bin/getconf", name], capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            out = ""
        if out:
            found.append(out)
            per_user = os.path.dirname(real(out).rstrip("/"))
            if name == "DARWIN_USER_DIR" and per_user.count("/") >= TEMP_PARENT.count("/") + 2:
                found.append(per_user)  # /private/var/folders/<x>/<y>: never /private/var/folders itself
    if os.environ.get("TMPDIR"):
        found.append(os.environ["TMPDIR"])
    roots = []
    for path in found:
        resolved = real(path).rstrip("/")
        if resolved and resolved != "/":
            roots.append(Path(resolved))
    return tuple(dict.fromkeys(roots))


@dataclass(frozen=True)
class SandboxPaths:
    """Everything one run's profile names. Paths are made real (no links, /private/...)
    by `profile_text`; SBPL matches the real path."""

    home: Path
    run_dir: Path
    checkout: Path
    config_dir: Path
    """The run's own throwaway copy of the login's config dir (CLAUDE_CONFIG_DIR)."""
    project_dir: Path
    data_dir: Path
    config_file: Path
    claude_bin: Path
    guarded: tuple[Path, ...] = ()
    snapshots: Path | None = None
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
    secrets: tuple[Path, ...] = ()
    """Every other secret file the harness knows of (each configured login's token_file)."""
    login_config_dir: Path | None = None
    """The login's real config dir: readable (the owner's setup), never writable, its state denied."""
    temp_roots: tuple[Path, ...] = field(default_factory=lambda: harness_temp_roots())
    """The harness's own temp and cache folders: unreadable, like /private/tmp, except the run's own places."""
    login_dirs: tuple[Path, ...] = ()
    """Every configured login's real config dir: a setup link may not open one."""
    read_only: tuple[Path, ...] = ()
    """Files in the run's own places the harness wrote for it (change.diff): readable, never written."""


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


def temp_dirs() -> list[str]:
    """The shared temp folders a run may write: none. The run's $TMPDIR and Claude Code's own
    temp folder (CLAUDE_CODE_TMPDIR) are <run dir>/tmp. Neither /private/tmp (tmux sockets,
    other users of the machine's files) nor the harness's $TMPDIR (the judge's and the probe's
    working dirs) is writable, so nothing can be planted there."""
    return []


def _own_files(p: SandboxPaths) -> list[str]:
    files = [subpath(real(p.run_dir)), subpath(real(p.checkout))]
    if p.snapshots is not None:
        files += [literal(real(p.snapshots)), literal(real(p.snapshots) + ".last")]
    return files


def write_allowed(p: SandboxPaths) -> list[str]:
    """The filters of the write allow rule, in the profile's order."""
    filters = _own_files(p)
    filters.insert(2, subpath(real(p.project_dir)))
    filters.append(subpath(real(p.config_dir)))  # the run's config copy, never the login's real dir
    filters += [subpath(d) for d in temp_dirs()]
    filters += DEV_WRITES
    return filters


def claude_bin_paths(claude_bin: Path) -> list[str]:
    """claude_bin as named (a link, often) and the file it ends at."""
    named = Path(claude_bin).expanduser()
    return list(dict.fromkeys([os.path.join(real(named.parent), named.name), real(named)]))


def tmux_dirs(p: SandboxPaths) -> list[str]:
    """The tmux socket folders of the user: /private/tmp/tmux-<uid>/ and $TMUX_TMPDIR/tmux-<uid>/."""
    dirs = ['(regex #"^/private/tmp/tmux-[0-9]+(/|$)")']
    if p.tmux_tmpdir:
        _quote(real(p.tmux_tmpdir))  # refuses a path a profile cannot hold
        dirs.append(f'(regex #"^{_regex(real(p.tmux_tmpdir))}/tmux-[0-9]+(/|$)")')
    return dirs


def write_denied_again(p: SandboxPaths) -> list[str]:
    """The filters of the second write deny: the harness's own inputs and the rest of the data dir."""
    cfg = real(p.config_dir)
    filters = [literal(f"{cfg}/{name}") for name in CONFIG_PROTECTED]
    filters.append(literal(real(p.config_file)))
    filters += [literal(path) for path in claude_bin_paths(p.claude_bin)]
    filters += tmux_dirs(p)  # unlinking a server's socket would end the run's session or break the loop's
    filters += [literal(real(path)) for path in p.read_only]  # the change the harness wrote for the run
    # The checkout's .git: one write to .git/config (core.fsmonitor, core.hooksPath) or a hook
    # would make Claude Code's own git calls in the checkout run code (review 6, S4). Its
    # .claude: claude auto-allows agent memory there (R-D); a permission rule denies it first.
    filters += [subpath(real(p.checkout) + "/" + name) for name in (".git", ".claude")]
    own =[*_own_files(p), subpath(real(p.config_dir))]
    filters.append("(require-all " + subpath(real(p.data_dir)) + " "
                   + " ".join(f"(require-not {f})" for f in own) + ")")
    return filters


def read_denied(p: SandboxPaths) -> list[str]:
    return [subpath(real(root)) for root in p.guarded]


def _temp_roots(p: SandboxPaths) -> list[str]:
    return list(dict.fromkeys([*SHARED_READ_DENIED, *[real(root) for root in p.temp_roots]]))


def temp_read_denied(p: SandboxPaths) -> list[str]:
    """/private/tmp, the other shared places (SHARED_READ_DENIED) and the harness's own temp
    and cache folders. The run's own places that lie inside them (a test's tmp dir) are
    allowed back by the read allow that follows."""
    return [subpath(root) for root in _temp_roots(p)]


def setup_dirs(p: SandboxPaths) -> list[Path]:
    """The config dirs whose SETUP_ENTRIES the run reads but never writes: the login's real one
    and the default ~/.claude, where a login's hooks and skills often live. Nothing else in
    them is readable, and their state (LOGIN_STATE) is denied again on top."""
    dirs = [Path(p.home) / ".claude"]
    if p.login_config_dir is not None:
        dirs.insert(0, Path(p.login_config_dir))
    return list(dict.fromkeys(dirs))


def _too_broad(p: SandboxPaths, target: str) -> str | None:
    """Why a link target may not be allowed, or None if it may. Refused: the home or a folder
    above it; anything inside a guarded root; anything inside a configured login's config dir
    or ~/.claude but outside its SETUP_ENTRIES (another login's projects, plans or history:
    review 4, N4-link); and anything that is, or holds, a login's config dir, ~/.claude, a
    temp root or a credential store (SECRET_PATHS)."""
    home = real(p.home)

    def holds(path: str) -> bool:
        return target == path or path.startswith(target.rstrip("/") + "/")

    if holds(home):
        return "the home or a folder above it"
    for root in p.guarded:
        g = real(root)
        if target == g or target.startswith(g + "/"):
            return f"inside the guarded root {g}"
    logins = [*setup_dirs(p), *p.login_dirs]
    for login in dict.fromkeys(real(d) for d in logins):  # inside a login dir: only its setup entries
        if target.startswith(login + "/"):
            entry = target[len(login) + 1:].split("/", 1)[0]
            if entry not in SETUP_ENTRIES or entry in LOGIN_STATE or entry in CONFIG_PROTECTED:
                return f"inside a login's config dir ({login}) but not in one of its setup entries"
    for path, what in ([(real(d), "a login's config dir") for d in logins]
                       + [(root, "a temp folder") for root in _temp_roots(p)]
                       + [(f"{home}/{name}", "a credential store") for name in SECRET_PATHS]):
        if holds(path):
            return f"{what} ({path}) or a folder holding one"
    return None


def linked_setup(p: SandboxPaths) -> list[str]:
    """The real targets of setup links. SBPL matches real paths, so a link is readable only
    if its target is allowed.

    - A setup entry that is itself a link (`skills` -> a dotfiles folder): its target is
      allowed, or, if that target is too broad (the home, a folder above it, a guarded root),
      the profile is refused with the reason, rather than the owner's setup silently failing
      to load.
    - A link directly inside an entry (a skill linked to ~/.agents/skills/x): its target is
      allowed unless too broad, in which case it is skipped."""
    found = []
    for setup in setup_dirs(p):
        for name in SETUP_ENTRIES:
            entry = Path(setup) / name
            if entry.is_symlink():
                target = real(entry)
                why = _too_broad(p, target)
                if why:
                    raise ProfileError(f"{entry} is a link to {target}, which is {why}: a run may not read it. "
                                       "Point the link at a folder of its own, or copy the entries in.")
                found.append(target)
            if not entry.is_dir():
                continue
            for link in sorted(entry.iterdir()):
                if link.is_symlink() and not _too_broad(p, real(link)):
                    found.append(real(link))
    return list(dict.fromkeys(found))


def _readable(p: SandboxPaths) -> list[tuple[str, str]]:
    """(kind, real path) of everything the run may read in the home or a guarded root."""
    found = [("subpath", real(p.run_dir)), ("subpath", real(p.checkout)), ("subpath", real(p.project_dir)),
             ("subpath", real(p.config_dir))]
    if p.snapshots is not None:
        found += [("literal", real(p.snapshots)), ("literal", real(p.snapshots) + ".last")]
    found += [("subpath", f"{real(d)}/{name}") for d in setup_dirs(p) for name in SETUP_ENTRIES]
    found += [("subpath", target) for target in linked_setup(p)]
    named, target = claude_bin_paths(p.claude_bin)[0], real(p.claude_bin)
    found += [("literal", named), ("subpath", os.path.dirname(target))]  # claude and its install folder
    found += [("subpath", real(path)) for path in p.readable]
    found += [("literal", f"{real(p.home)}/{name}") for name in HOME_READABLE]
    if p.keychain:  # the opt-in: the login lives in the Keychain (unsafe; ADR 0003)
        found.append(("subpath", f"{real(p.home)}/{KEYCHAINS}"))
    if p.marker is not None:
        found.append(("literal", real(id_file(p.marker))))
    return list(dict.fromkeys(found))


def read_allowed(p: SandboxPaths) -> list[str]:
    return [f"({kind} {_quote(path)})" for kind, path in _readable(p)]


def link_hops(path: str | Path, limit: int = 64) -> list[str]:
    """Every link met while resolving `path`, component by component (the links themselves,
    not their targets). Looking a path up needs the metadata of each: a venv's python links
    to a uv python folder that is itself a link."""
    hops: list[str] = []
    current = "/"
    queue = list(Path(os.path.abspath(os.path.expanduser(str(path)))).parts[1:])
    while queue and len(hops) < limit:
        name = queue.pop(0)
        candidate = os.path.join(current, name)
        if os.path.islink(candidate):
            hops.append(candidate)
            target = os.readlink(candidate)
            if os.path.isabs(target):
                current = "/"
            queue = list(Path(target).parts[1 if os.path.isabs(target) else 0:]) + queue
        else:
            current = os.path.normpath(candidate)
    return hops


def ancestors(p: SandboxPaths) -> list[str]:
    """The folders on the way to each readable path, and the links met on the way, that lie in
    the home or a guarded root. The run may stat them and list the folders (names only):
    getcwd() and every path lookup need that, never their files."""
    roots = [real(p.home), *[real(root) for root in p.guarded], *_temp_roots(p)]

    def inside(path: str) -> bool:
        return any(path == r or path.startswith(r + "/") for r in roots)

    paths = [path for _, path in _readable(p)]
    for raw in (*p.readable, p.claude_bin):
        paths += link_hops(raw)
    found = [literal(real(p.home))]
    for path in paths:
        if os.path.islink(path) and inside(path):
            found.append(literal(path))
        parent = os.path.dirname(path)
        while parent != "/":
            if inside(parent):
                found.append(literal(parent))
            parent = os.path.dirname(parent)
    return list(dict.fromkeys(found))


def secret_filters(p: SandboxPaths) -> list[str]:
    home = real(p.home)
    filters = [subpath(f"{home}/{name}") for name in SECRET_PATHS]
    for secret in (p.token_file, *p.secrets):
        if secret is not None:
            filters.append(literal(real(secret)))
    if p.ssh_auth_sock:
        filters.append(literal(real(p.ssh_auth_sock)))
    if not p.keychain:
        filters.append(subpath(f"{home}/{KEYCHAINS}"))
    if p.marker is not None:
        filters.append(literal(real(p.marker)))
    # The login dirs, and every linked setup target (it may hold a login's state of its own).
    for login in dict.fromkeys([*(real(setup) for setup in setup_dirs(p)), *linked_setup(p)]):
        filters += [subpath(f"{login}/{name}") for name in LOGIN_STATE]
        filters += [literal(f"{login}/{name}") for name in CONFIG_PROTECTED]  # the run reads its copy's
        filters.append(f'(regex #"^{_regex(login)}/\\.claude\\.json")')  # its backups and temp files too
    filters.append(literal(f"{real(p.home)}/.claude.json"))  # the default login's state, beside ~/.claude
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
    lines += _rule("deny", f"{READ_ALL} {READ_DATA}", [subpath(real(p.home))],
                   "reads: nothing in the home (every credential store, history and the owner's files), then what the run needs")
    lines += _rule("deny", f"{READ_ALL} {READ_DATA}", temp_read_denied(p),
                   "shared and harness temp folders (other Claude Code sessions' tool output in /private/tmp/claude-<uid>)")
    lines += _rule("deny", READ_DATA, read_denied(p), "the contents of the guarded roots (other runs, repos, known answers, past sessions)")
    lines += _rule("allow", f"{READ_ALL} {READ_DATA}", read_allowed(p),
                   "this run's own paths, its config copy, the login's setup (read-only), claude and its install folder, the hooks and their Python")
    lines += _rule("allow", "file-read-metadata", [*ancestors(p), literal(TEMP_ROOT)],
                   "the folders on the way to those, and /private/tmp itself (claude and Python stat it): "
                   "stat only, never their list or their files")
    lines += _rule("deny", f"{READ_ALL} {READ_DATA} file-write*", secret_filters(p),
                   "credential stores, the token file, the SSH agent and this profile: never, whatever is allowed above")
    lines += [";; the user's other terminals: never opened by path (the pane's own is an inherited fd)",
              f'(deny {READ_DATA} (regex #"{TTYS}"))']
    lines.append("")
    # Mach and XPC: a system service runs outside this sandbox and acts for its caller
    # (WindowServer with the TCC rights of the app that started the loop, cfprefsd on every
    # preferences domain, LaunchServices). So none, then the allowlist (MACH_SERVICES).
    services = list(MACH_SERVICES) + (list(KEYCHAIN_SERVICES) if p.keychain else [])
    lines += [";; Mach services: none, then the ones a run was seen to need", "(deny mach-lookup)"]
    lines += _rule("allow", "mach-lookup", [f'(global-name "{name}")' for name in services],
                   "user and group lookups, libnotify, os_log" + (" and the Keychain (the login opts in)" if p.keychain else ""))
    lines += [";; no Mach service of the run's own: another process could look it up and trust it",
              "(deny mach-register)",
              ";; IOKit: a user client reaches a driver outside this sandbox",
              "(deny iokit-open)",
              ";; POSIX shared memory and semaphores: shared by name with every process of the user",
              "(deny ipc-posix*)"]
    lines += [";; preferences: cfprefsd would read and write every domain of the owner for the run",
              "(deny user-preference-read user-preference-write)"]
    programs = list(DENIED_PROGRAMS)
    if not p.keychain:
        programs.append(SECURITY_TOOL)
    lines += _rule("deny", "process-exec", [f'(regex #"{rx}")' for rx in programs],
                   "programs that hand out credentials or run commands outside the sandbox")
    lines += ["(deny appleevent-send)",
              ";; LaunchServices: an app opened through it is started by launchd, outside this sandbox",
              "(deny lsopen)"]
    lines += [";; signals: only to the run's own processes, never to the harness or anything else of the user",
              "(deny signal)", "(allow signal (target same-sandbox))"]
    # Unix sockets: none, then the run's own places. Every local service of the user (Docker,
    # the SSH agent, tmux, launchd's listeners, other apps) runs outside the sandbox and
    # would do what it is asked. TCP stays open: claude needs its API.
    lines += [";; unix sockets: none outside the run's own places", "(deny network-outbound (remote unix-socket))"]
    lines += _rule("allow", "network-outbound",
                   [f'(remote unix-socket (path-regex #"^{_regex(path)}/"))' for path in own_socket_dirs(p)]
                   + [f'(remote unix-socket (path-literal "{MDNS_SOCKET}"))'],
                   "sockets the run makes itself, and the system's DNS resolver")
    sockets = [f'(remote unix-socket (path-regex #"{LAUNCHD_LISTENERS}"))',
               f'(remote unix-socket (path-regex #"{TMUX_SOCKETS}"))']
    if p.tmux_tmpdir:
        _quote(real(p.tmux_tmpdir))  # refuses a path a profile cannot hold
        sockets.append(f'(remote unix-socket (path-regex #"^{_regex(real(p.tmux_tmpdir))}/tmux-[0-9]+/"))')
    if p.ssh_auth_sock:
        sockets.insert(0, f"(remote unix-socket (path-literal {_quote(real(p.ssh_auth_sock))}))")
    lines += _rule("deny", "network-outbound", sockets, "the SSH agent, launchd's listeners and tmux servers, wherever the run's places are")
    # Loopback TCP: the user's local services (other Claude Code sessions, GUI automation
    # apps, model servers) run outside this sandbox. On macOS this also stops connects to the
    # machine's own LAN address (tests/test_sandbox.py). An IPv4-mapped IPv6 address
    # (::ffff:127.0.0.1) gets past it, so outbound IPv6 TCP and UDP are denied too; the API is
    # reached over IPv4. Not `(remote ip6 ...)`: on macOS 26 that rule switches the IPv4
    # `localhost` rule above off (probed). Remote IPv4 stays open for the API.
    lines += [";; loopback: none; IPv6: none (a mapped address reaches loopback)",
              '(deny network-outbound (remote ip "localhost:*"))',
              '(deny network-outbound (remote tcp6 "*:*") (remote udp6 "*:*"))']
    return "\n".join(lines) + "\n"


def own_socket_dirs(p: SandboxPaths) -> list[str]:
    """Where the run may connect to unix sockets: only places it alone writes."""
    dirs = [real(p.run_dir), real(p.checkout)]
    for path in dirs:
        _quote(path)
    return dirs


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


def link_chain(path: Path, limit: int = 40) -> list[str]:
    """Every name a path passes through on the way to its file: the path itself and each link
    it follows, each with its folder made real. A run that can write any of them could repoint it."""
    hops: list[str] = []
    current = os.path.join(real(os.path.dirname(os.path.abspath(str(path)))), os.path.basename(str(path)))
    while len(hops) < limit:
        hops.append(current)
        try:
            if not stat.S_ISLNK(os.lstat(current).st_mode):
                break
            target = os.readlink(current)
        except OSError:
            break
        target = os.path.join(os.path.dirname(current), target)
        current = os.path.join(real(os.path.dirname(target)), os.path.basename(target))
    return hops


def check_harness_inputs(paths: Iterable[Path], run_area: Iterable[Path], *, secrets: Iterable[Path] = (),
                         uid: int | None = None) -> list[str]:
    """Problems that would let a run change what the harness runs or reads: a path (or the
    file its links end at) owned by someone else or writable by group or others, or a link
    that ends inside the run area; and a secret (a token file) group or others can read.
    Empty when all is well."""
    uid = os.getuid() if uid is None else uid
    area = [real(p) for p in run_area]

    def inside(path: str) -> bool:
        return any(path == a or path.startswith(a + "/") for a in area)

    problems = []
    checks = [(Path(p), stat.S_IWGRP | stat.S_IWOTH, "writable") for p in paths]
    checks += [(Path(p), 0o077, "readable or writable") for p in secrets]
    for path, forbidden, what in checks:
        path = path.expanduser()
        try:
            path.lstat()
        except OSError as exc:
            problems.append(f"{path}: cannot be checked ({exc.strerror or exc})")
            continue
        target = real(path)
        chain = link_chain(path)
        hops = [hop for hop in chain[1:-1] if inside(hop)]  # the links between; the last is the file
        if inside(chain[0]):
            problems.append(f"{path} is inside a place a run can write")
            continue
        if hops:
            problems.append(f"{path} passes through {hops[0]}, which a run can write")
            continue
        if inside(target):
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


def run_area(data_dir: Path, config_dirs: Iterable[Path]) -> list[Path]:
    """Places a run can write (or could once, for a login's config dir) that a harness input
    must never be in or pass through. The harness's own $TMPDIR is not one: no run writes it."""
    return [Path(data_dir), *[Path(d) for d in config_dirs], Path(TEMP_ROOT)]


def hooks_python_paths() -> tuple[Path, ...]:
    """What the hooks need to read: harness/hooks/ and the Python that runs them."""
    from harness.settings import HOOKS_DIR

    found = [Path(real(p)) for p in (HOOKS_DIR, sys.prefix, sys.base_prefix, Path(sys.executable).parent)]
    found.append(Path(sys.executable))  # as named: the profile lets the run stat each link on its way
    return tuple(dict.fromkeys(found))
