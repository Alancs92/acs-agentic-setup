#!/bin/sh
# Install the agent-team-eval pre-commit hook for this repository.
#
# Usage: sh setups/agent-team-eval/hooks/install.sh   (from anywhere inside the repo)
#
# Writes a small shim to the repo's hooks directory, which every worktree shares. The shim
# runs setups/agent-team-eval/hooks/pre-commit from the worktree being committed, so each
# branch uses its own copy and a branch without the setup is not blocked. Does not set
# core.hooksPath. Refuses to replace a different pre-commit hook: merge the two by hand.
set -eu

hooks_dir=$(git rev-parse --git-path hooks)
target="$hooks_dir/pre-commit"

shim() {
  cat <<'SHIM'
#!/bin/sh
# agent-team-eval: run this worktree's pre-commit hook (from setups/agent-team-eval/hooks/install.sh).
hook="$(git rev-parse --show-toplevel)/setups/agent-team-eval/hooks/pre-commit"
if [ -f "$hook" ]; then exec sh "$hook" "$@"; fi
SHIM
}

if [ -e "$target" ] || [ -L "$target" ]; then
  if shim | cmp -s - "$target"; then
    echo "agent-team-eval pre-commit hook: already installed at $target"
    exit 0
  fi
  echo "refusing to overwrite $target: a different pre-commit hook is already there." >&2
  echo "Add this line to it instead:" >&2
  echo '  sh "$(git rev-parse --show-toplevel)/setups/agent-team-eval/hooks/pre-commit" || exit 1' >&2
  exit 1
fi

mkdir -p "$hooks_dir"
shim > "$target"
chmod 755 "$target"
echo "agent-team-eval pre-commit hook: installed at $target"
