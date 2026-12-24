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
#   source is, then the mirror is synced with mirror_account.py. Each changed settings.json
#   is backed up as settings.json.bak-<timestamp>-<pid> first. Re-runs change nothing.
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
import json, os, shutil, subprocess, sys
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
        shutil.copy2(path, f"{path}.bak-{ts}")
        with open(path, "w", encoding="utf-8") as fh:   # in place: keeps a symlinked file a symlink
            json.dump(doc, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    say(acct, f"hook {how}")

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
    if not os.path.isfile(mirror_script):
        why = f"{mirror_script} not found"
    else:
        p = subprocess.run([sys.executable, "-I", mirror_script, "--store", store, mirror],
                           capture_output=True, text=True)
        lines = (p.stdout + p.stderr).strip().splitlines() or [f"exit {p.returncode}"]
        why = lines[-1] if p.returncode else None
        try:
            if why is None and not wanted(load(path)):
                why = "the mirror still differs after the sync"
        except (OSError, ValueError) as exc:
            why = str(exc)
    if why:
        say(mirror, f"error: mirror sync failed ({why}); run: claude-acs mirror {mirror}")
        failed = True
    else:
        say(mirror, f"via mirror of {source} (synced)")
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
