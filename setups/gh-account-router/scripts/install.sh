#!/bin/bash
# Install gh-router onto this machine: copy repo -> live, then link it in front of the real gh.
#
# Usage: scripts/install.sh            install or update
#        scripts/install.sh --uninstall remove the two links (the copy and the rules stay)
# - Copies bin/gh to ~/.local/share/gh-router/bin/gh (backing up a differing copy as
#   gh.bak-<timestamp>-<pid>). A copy, not a link into the repo: the repo lives in worktrees.
# - Links ~/.local/bin/gh and ~/.local/bin/gh-route to that copy. ~/.local/bin must come
#   before the real gh's folder on PATH, in shells and in Orca. Refuses to replace a gh
#   there that is not its own link.
# - Creates ~/.config/gh-router/rules from config/rules.example if it does not exist.
#   An existing rules file is never touched.
# Running apps pick it up when they next start gh; restart Orca if it cached gh's path.
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
TS="$(date +%Y%m%d-%H%M%S)-$$"
DEST="$HOME/.local/share/gh-router/bin/gh"
LINKDIR="$HOME/.local/bin"
RULES="${XDG_CONFIG_HOME:-$HOME/.config}/gh-router/rules"

link() {  # name
  local l="$LINKDIR/$1"
  if [ -L "$l" ] && [ "$(readlink "$l")" = "$DEST" ]; then echo "  current: $l"; return; fi
  if [ -e "$l" ] || [ -L "$l" ]; then
    echo "  error: $l exists and is not gh-router's link; move it aside and rerun" >&2
    exit 1
  fi
  ln -s "$DEST" "$l"; echo "  linked: $l -> $DEST"
}

unlink_ours() {  # name
  local l="$LINKDIR/$1"
  if [ -L "$l" ] && [ "$(readlink "$l")" = "$DEST" ]; then rm "$l"; echo "  removed: $l"
  else echo "  skipped: $l (not gh-router's link)"; fi
}

if [ "${1:-}" = "--uninstall" ]; then
  echo "gh-router: uninstall"
  unlink_ours gh
  unlink_ours gh-route
  echo "  kept: $DEST and $RULES"
  exit 0
fi

echo "gh-router"
mkdir -p "$(dirname "$DEST")" "$LINKDIR"
if [ -f "$DEST" ] && cmp -s "$HERE/bin/gh" "$DEST"; then
  echo "  current: $DEST"
else
  if [ -f "$DEST" ]; then cp -p "$DEST" "$DEST.bak-$TS"; echo "  backup: $DEST.bak-$TS"; fi
  cp "$HERE/bin/gh" "$DEST"; chmod 755 "$DEST"; echo "  installed: $DEST"
fi
link gh
link gh-route

if [ -e "$RULES" ]; then
  echo "  rules: $RULES (kept)"
else
  mkdir -p "$(dirname "$RULES")"; cp "$HERE/config/rules.example" "$RULES"; echo "  rules: $RULES (created)"
fi

first="$(command -v gh || true)"
if [ "$first" != "$LINKDIR/gh" ]; then
  echo "  warning: this shell finds gh at ${first:-nothing}, not $LINKDIR/gh; put $LINKDIR earlier on PATH" >&2
fi
echo "check: gh-route which ~/repos/<a work repo>   and   gh-route log"
