# Runs are interactive sessions in tmux, not delegate-hub workers

The owner already has `delegate-hub` (`dh`) for supervised, multi-account background workers, so it is the obvious runner. We do not use it for runs: `dh` starts Claude Code headless (`claude -p`), and Claude Code agent teams do not start in `-p` mode, so architectures C and D could not run at all. Every run, A–D alike, is an interactive Claude Code session in a detached tmux session, with the login chosen by `CLAUDE_CONFIG_DIR`, so all architectures start the same way and the comparison stays fair. The judge, the task planter and the quota probe need no team, so they run headless.

## Considered options

- `dh` for A and B, tmux for C and D: rejected, because two launch paths would differ in more than the architecture.
- Orca agent launch: rejected for runs, because Orca applies one global account selection; Orca stays the nightly scheduler.

## Consequences

- No one watches a run, and an interactive session can wait on a person. Questions, prompts and stops are caught by hooks, and a lead that stopped with no result counts as waiting only after every transcript of the run has been quiet for a while (the idle check). The harness does not read the screen for these.
- Every run has a new checkout, so Claude Code shows its folder trust dialog every time, and `--dangerously-skip-permissions` does not skip it. The watcher reads the screen for this one dialog and answers it. It is not counted as an interruption.
