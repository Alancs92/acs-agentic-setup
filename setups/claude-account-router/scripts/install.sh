#!/bin/bash
# Install claude-router onto this machine: copy repo -> live.
#
# Usage: scripts/install.sh [--remove-history-link]
# - Copies bin/ and lib/ to ~/.local/share/claude-router (backing up any differing file
#   as <file>.bak-<timestamp>-<pid>). Copies, not symlinks: the repo lives in worktrees.
# - Creates ~/.config/claude-router/rules from config/rules.example if it does not exist.
#   An existing rules file is never touched.
# - Writes the managed claude-router block into ~/.zshrc: appended the first time, replaced
#   in place later. It must come after `source ~/claude_code_toggle.sh`; appending does that.
# - Adds the claude-history-link Stop hook to every account in $CLAUDE_ACCOUNT_STORE that has
#   a settings.json, except the default account (.default) and `minimal`. A mirror account
#   (claude-code-account-profiles/profiles.json "mirrors") is never edited directly: its
#   source is, then the mirror is synced with mirror_account.py, but only when the hook entry
#   is all the sync would change (otherwise it lists the rest and stops). Each changed settings.json
#   is backed up as settings.json.bak-<timestamp>-<pid> first, then replaced whole by a new file
#   written beside it (a symlink's target is replaced; a file with other hard links is left
#   alone). Re-runs change nothing.
# Open shells pick it up when they restart. Undo: delete the block, or CLAUDE_ROUTER_DISABLE=1.
# --remove-history-link removes only that hook entry from those accounts and changes
# nothing else. Exits non-zero if an account or a mirror could not be updated.
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
TS="$(date +%Y%m%d-%H%M%S)-$$"
DEST="$HOME/.local/share/claude-router"
RULES="${XDG_CONFIG_HOME:-$HOME/.config}/claude-router/rules"
STORE="${CLAUDE_ACCOUNT_STORE:-$HOME/.claude-accounts}"
PROFILES="$HERE/../claude-code-account-profiles/profiles.json"
MIRROR_SCRIPT="${CLAUDE_ACS_MIRROR_SCRIPT:-$HERE/../claude-code-account-profiles/scripts/mirror_account.py}"
case "${1:-}" in
  "") MODE=add ;;
  --remove-history-link) MODE=remove ;;
  *) echo "usage: scripts/install.sh [--remove-history-link]" >&2; exit 2 ;;
esac

install_file() {  # src dst mode
  local src="$1" dst="$2" mode="$3"
  mkdir -p "$(dirname "$dst")"
  if [ -f "$dst" ] && cmp -s "$src" "$dst"; then echo "  current: $dst"; return; fi
  if [ -f "$dst" ]; then cp -p "$dst" "$dst.bak-$TS"; echo "  backup: $dst.bak-$TS"; fi
  cp "$src" "$dst"; chmod "$mode" "$dst"; echo "  installed: $dst"
}

history_link() {  # add|remove: the claude-history-link Stop hook in each target account
  python3 -I - "$1" "$STORE" "$PROFILES" "$MIRROR_SCRIPT" "$DEST/bin/claude-history-link" "$TS" <<'PY'
import json, os, shutil, stat, subprocess, sys, tempfile
mode, store, profiles, mirror_script, linker, ts = sys.argv[1:7]
MARK = "claude-history-link"
WANT = {"type": "command", "command": f"python3 -I {linker} hook", "timeout": 10, "async": True}
failed = False

def say(acct, msg):
    print(f"  {acct}: {msg}")

def ours(h):
    return isinstance(h, dict) and MARK in str(h.get("command", ""))

def load(path):
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict):
        raise ValueError("not a JSON object")
    return doc

def stop_list(doc):
    hooks = doc.get("hooks", {})
    if not isinstance(hooks, dict) or not isinstance(hooks.get("Stop", []), list):
        raise ValueError("'hooks' or 'hooks.Stop' has an unexpected shape")
    return hooks.get("Stop", [])

def entries(doc):
    return [h for g in stop_list(doc) if isinstance(g, dict)
            for h in (g.get("hooks") if isinstance(g.get("hooks"), list) else []) if ours(h)]

def edit(doc):
    # Returns how: added / updated / current (add) or removed / absent (remove).
    found = changed = False
    new_stop = []
    for group in stop_list(doc):
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            new_stop.append(group)
            continue
        kept = []
        for h in group["hooks"]:
            if not ours(h):
                kept.append(h)
            elif mode == "add" and not found:
                found, changed = True, changed or h != WANT
                kept.append(WANT)
            else:
                changed = True           # a duplicate, or remove mode
        if kept or not any(ours(h) for h in group["hooks"]):
            new_stop.append(dict(group, hooks=kept))
    if mode == "add" and not found:
        new_stop.append({"hooks": [WANT]})
        changed = True
    if changed:
        if new_stop:
            doc.setdefault("hooks", {})["Stop"] = new_stop
        else:
            doc["hooks"].pop("Stop", None)
    if mode == "add":
        return "added" if not found else "updated" if changed else "current"
    return "removed" if changed else "absent"

def wanted(doc):
    return entries(doc) == ([WANT] if mode == "add" else [])

def swap_target(path):
    # The real file behind path (a symlink's target) and its stat. A file with other hard
    # links is refused: swapping in a new file would leave the other names on the old one.
    real = os.path.realpath(path)
    st = os.stat(real)
    if st.st_nlink > 1:
        raise OSError(f"it has {st.st_nlink} hard links, and a new file would split them")
    return real, st

def write_whole(real, st, doc):
    # Write a temp file beside the real one, then swap it in: anything reading settings.json,
    # or a run cut off halfway, sees the old file or the new one, never a half-written one.
    fd, tmp = tempfile.mkstemp(prefix=".settings.json.", suffix=".tmp", dir=os.path.dirname(real))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, stat.S_IMODE(st.st_mode))
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

try:
    default = open(os.path.join(store, ".default"), encoding="utf-8").read().strip()
except OSError:
    default = ""
try:
    mirrors = {k: v for k, v in load(profiles).get("mirrors", {}).items() if not k.startswith("_")}
except (OSError, ValueError, AttributeError) as exc:
    print(f"  error: cannot read the mirror list in {profiles} ({exc}); no account changed", file=sys.stderr)
    sys.exit(1)
if not default or "/" in default or default.startswith(".") or not os.path.isdir(os.path.join(store, default)):
    print(f"  error: no usable default account in {store}/.default; no account changed", file=sys.stderr)
    sys.exit(1)

names = sorted(n for n in os.listdir(store) if not n.startswith(".") and n != "bin"
               and os.path.isfile(os.path.join(store, n, "settings.json")))
targets = [n for n in names if n not in (default, "minimal") and n not in mirrors]
for acct in targets:
    path = os.path.join(store, acct, "settings.json")
    try:
        doc = load(path)
        how = edit(doc)
    except (OSError, ValueError) as exc:
        say(acct, f"error: {path} ({exc}); left unchanged")
        failed = True
        continue
    if how not in ("current", "absent"):
        try:
            real, st = swap_target(path)
            shutil.copy2(path, f"{path}.bak-{ts}")
            write_whole(real, st, doc)
        except (OSError, ValueError) as exc:     # ValueError: text UTF-8 can't encode
            say(acct, f"error: {path} ({exc}); left unchanged")
            failed = True
            continue
    say(acct, f"hook {how}")

def run_mirror(mirror, *flags):
    p = subprocess.run([sys.executable, "-I", mirror_script, "--store", store, *flags, mirror],
                       capture_output=True, text=True)
    lines = (p.stdout + p.stderr).strip().splitlines()
    if p.returncode:
        raise RuntimeError((lines or [f"exit {p.returncode}"])[-1])
    return lines

def side_effects(mirror, source):
    # (other changes, conflicts) a sync of the mirror would bring besides the hook entry: from a
    # dry run of the mirror script (its change lines start with "·"; its conflicts start with
    # "⚠️" and are left alone by a sync), and its settings.json compared with what it would get
    # (paths rewritten as mirror_account.rewrite_paths does).
    lines = [l.strip() for l in run_mirror(mirror, "--dry-run")]
    conflicts = [l for l in lines if l.startswith("⚠️")]
    other = [l for l in lines if l.startswith("·")
             and not l.startswith(("· update settings.json", "· create settings.json"))]
    with open(os.path.join(store, source, "settings.json"), encoding="utf-8") as fh:
        text = fh.read()
    want = json.loads(text.replace(os.path.join(store, source) + os.sep,
                                   os.path.join(store, mirror) + os.sep))
    have = load(os.path.join(store, mirror, "settings.json"))
    edit(have)
    keys = sorted(k for k in set(want) | set(have) if want.get(k) != have.get(k))
    if keys:
        other.append(f"settings.json keys besides the hook: {', '.join(keys)}")
    return other, conflicts

# A mirror is synced only when the hook entry is all a sync would change. Otherwise the list
# goes to the person, who runs `claude-acs mirror` if that is all right.
for mirror in sorted(m for m in mirrors if m in names):
    source = mirrors[mirror]
    if source not in targets:
        say(mirror, f"skipped: its source {source} does not get the hook")
        continue
    path = os.path.join(store, mirror, "settings.json")
    try:
        if wanted(load(path)):
            say(mirror, f"via mirror of {source} (current)")
            continue
    except (OSError, ValueError):
        pass
    try:
        if not os.path.isfile(mirror_script):
            raise RuntimeError(f"{mirror_script} not found")
        other, conflicts = side_effects(mirror, source)
        if other:
            say(mirror, f"not synced: syncing it from {source} would also change:")
            for note in other + conflicts:
                print(f"      {note}")
            say(mirror, f"run: claude-acs mirror {mirror} if that is all right, then re-run install.sh")
            failed = True
            continue
        run_mirror(mirror)
        if not wanted(load(path)):
            raise RuntimeError("the mirror still differs after the sync")
        say(mirror, f"via mirror of {source} (synced its settings.json)")
        for note in conflicts:
            print(f"      {note} (left alone)")
    except (OSError, ValueError, RuntimeError) as exc:
        say(mirror, f"error: mirror sync failed ({exc}); run: claude-acs mirror {mirror}")
        failed = True
sys.exit(1 if failed else 0)
PY
}

if [ "$MODE" = remove ]; then
  echo "claude-history-link: removing the hook"
  history_link remove
  exit
fi

echo "claude-router"
install_file "$HERE/lib/claude-router.zsh" "$DEST/lib/claude-router.zsh" 644
install_file "$HERE/bin/claude" "$DEST/bin/claude" 755
install_file "$HERE/bin/claude-route" "$DEST/bin/claude-route" 755
install_file "$HERE/bin/claude-history-link" "$DEST/bin/claude-history-link" 755
if [ -e "$RULES" ]; then
  echo "  rules: $RULES (kept)"
else
  mkdir -p "$(dirname "$RULES")"; cp "$HERE/config/rules.example" "$RULES"; echo "  rules: $RULES (created, all commented out)"
fi

echo "zsh"
python3 -I - "$HOME/.zshrc" "$HERE/config/zsh/claude-router.zsh" "$TS" <<'PY'
import os, shutil, sys
path, block_path, ts = sys.argv[1:4]
BEGIN, END = "# >>> claude-router >>>", "# <<< claude-router <<<"
TOGGLE = "claude_code_toggle.sh"
block = open(block_path, encoding="utf-8").read()
if not block.endswith("\n"):
    block += "\n"
try:
    text = open(path, encoding="utf-8").read()
except FileNotFoundError:
    text = ""
lines = text.splitlines(keepends=True)
start = next((i for i, l in enumerate(lines) if l.startswith(BEGIN)), None)
if start is not None:
    end = next((i for i in range(start, len(lines)) if lines[i].rstrip("\n") == END), None)
    if end is None:
        sys.exit(f"  error: {path} has '{BEGIN}' but no '{END}'; fix it by hand, nothing changed")
    before = "".join(lines[:start])
    new, how = before + block + "".join(lines[end + 1:]), "block updated"
else:
    before = text
    sep = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
    new, how = text + sep + block, "block appended"
if TOGGLE not in before:
    print(f"  warning: no 'source ~/{TOGGLE}' above the block; the router's `claude-acs sw` hook stays off", file=sys.stderr)
if new == text:
    print("  ~/.zshrc: block up to date")
else:
    if os.path.exists(path):
        shutil.copy2(path, f"{path}.bak-{ts}")
    with open(path, "w", encoding="utf-8") as fh:  # in place: keeps a symlinked ~/.zshrc a symlink
        fh.write(new)
    print(f"  ~/.zshrc: {how} (open shells pick it up when they restart)")
PY

echo "claude-history-link"
status=0
history_link add || status=$?
echo "check: zsh -ic 'claude-route which'; claude-history-link check"
exit "$status"
