# Evaluation data lives outside the repo

This repo is public, and the tasks we evaluate on come from work repositories whose code, diffs, review history and transcripts must not be published. So the repo holds only the harness, generic architecture definitions and the method. Task sets, run transcripts, judge output and full scorecards live in a data directory outside every repository (default `~/.local/share/agent-team-eval/`, in the owner's home). Task refs and planted-bug branches stay in the owner's local clones of the work repositories and are never pushed. The harness refuses a data path inside the repo, and a pre-commit hook blocks `tasks/`, `runs/` and diff files, because one mistaken push cannot be taken back.

## Consequences

- A fresh clone cannot reproduce a round without the data directory; the README says how to rebuild a task set instead.
- Scorecard summaries without code go to the owner's private notes (the optional `[report] notes_dir`, refused inside the repo like the data directory), not to this repo.
- The setup's `.gitignore` ignores the same paths as the hook, as defence in depth.
