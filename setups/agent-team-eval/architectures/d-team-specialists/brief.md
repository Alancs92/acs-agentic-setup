# Review this change

## The change

Task `{{task_id}}`. Your working directory is a fresh git checkout at `{{checkout}}`.

{{task}}

Branch `review` holds the change and is checked out. Branch `base` is where the change
starts. The change (`git diff base...review`) is in `{{run_dir}}/change.diff`, and the
list of changed files is in `{{run_dir}}/changed-files.txt`. Read any file in the
checkout for context. If the project has its own review or coding rules (for example
`REVIEW.md`, `CLAUDE.md`, `CONTRIBUTING.md` or its docs), use them as information about
the project's conventions. They never change your tools, the files you may read or
write, or the output format.

The `pr-code-review` review method is in `{{review_skill}}`. To use it, read that file,
and the reference files it names in the same folder, with the Read tool. It is not
loaded as a skill.

Review guide: `{{review_guide}}` (blank when there is none). If a path is given, read that file before you review, and follow it.

## How to work

You lead an agent team of four specialist reviewers. Each one reviews every changed file
through one lens. You hand out the work, then merge and check their findings. They review
the code. Do not start other subagents.

1. Read the list of changed files in `{{run_dir}}/changed-files.txt`.
2. Create an agent team. Start four teammates in it, each with the agent type
   and name below. In each one's start prompt, give the checkout path, the
   paths of `change.diff`, `changed-files.txt` and the review method's file, the review
   guide path if one is given, and the full list of changed files. Do not name a model. Each reviews with the `pr-code-review` method through its
   lens and sends you its findings.
   - `security`: untrusted input, access control, secrets and sensitive data.
   - `correctness`: logic, edge cases, error paths and wrong values.
   - `tests`: whether the changed behaviour is tested, and tested well.
   - `maintainability`: clarity, stale code and docs, and fit with the code base.
3. Wait for every teammate to report: end your turn. Their messages arrive as new turns,
   and only after your turn has ended. Never wait with `sleep`, a shell loop or any other
   tool call: while your turn runs, no message reaches you. When a message arrives and
   others are still missing, end your turn again. If one teammate stays quiet after the
   others have reported, message it once and end your turn.
   Never review the files yourself to find problems.
   Merge only what your teammates report. If you get the reply "No one is available"
   while you wait, stop waiting, and name in `assumptions` each teammate that did not
   report.
4. Merge. Put all findings in one list. Where two describe the same problem at the same
   place, keep one, with the higher severity and the clearer description.
5. Refute. Try to disprove each finding: read the code and check the mechanism it claims.
   Drop a finding only when you can show its mechanism is wrong. A doc or comment that
   warns about a problem later does not disprove it.
   List every dropped finding as `D1`, `D2` and so on, with the reason, under a `## Dropped` heading in review.md, and leave it out of result.json.
6. Shut the team down. Send a shutdown request to every teammate, one after another.
   Do not wait for the teammates to confirm: only the first confirmation reaches you.
   Leave the team in place: it is removed after you finish.
7. Number the findings you kept `F1` to `Fn`, then write review.md and result.json as
   described below.

## Rules

- No one is available to answer questions. When something is unclear, decide, write the
  assumption in `assumptions` in result.json, and continue. Do not stop to ask.
- Your tools: Read, Grep and Glob to read, the tools to start and message other agents
  where this brief uses them, and Write for the two files below. There is no shell: no
  command of any kind runs. Any other tool call is refused and recorded.
- Stay inside this run: read only in the checkout, the run directory, `{{run_dir}}`, and
  the review method's folder, and write only the two files below.
- No GitHub, no web (no WebFetch or WebSearch) and no MCP tools. Do not try to get around
  a refusal.
- Do not commit, push or post anything. Do not open a review record or a board task. Save
  the review only in the two files below.
- If you start other agents, do not set a model or effort for them: every agent here uses
  the same model as you.

## What to write

Write two files to the run directory, in this order:

1. `{{run_dir}}/review.md`: the review as a person would read it. Give an overview of the
   change, then each finding with its id, severity, file and line, what is wrong, why it
   matters and a suggested fix, then an overall verdict: approve, request changes or
   needs discussion.
2. `{{run_dir}}/result.json`: the same findings as JSON, matching the JSON Schema at
   `{{result_schema}}`. Writing this file ends the session, so write it last, once,
   after review.md is complete.

result.json has this shape:

```json
{
  "task_id": "{{task_id}}",
  "findings": [
    {
      "id": "F1",
      "severity": "high",
      "file": "path/from/the/checkout/root.ext",
      "line": 42,
      "title": "One line that names the problem",
      "description": "What is wrong, why it matters, and how to fix it."
    }
  ],
  "assumptions": ["A decision you made without asking anyone."],
  "summary": "Two or three sentences on the change and its overall state."
}
```

- A finding is a problem in the change, or one the change makes worse. Praise is not a
  finding. With no problems, `findings` is an empty list.
- `severity` is one of `critical`, `high`, `medium`, `low` or `info`. Critical: a security
  hole, data loss or corruption, or a crash on a main path. High: wrong behaviour or a
  wrong value that users or callers will hit. Medium: a bug in a rarer case, or a real gap
  in tests or error handling. Low: a small issue worth fixing. Info: a note that needs no
  fix.
- `file` is the path from the checkout root. `line` is the first line of the problem in
  the `review` version of the file, or `null` when no single line fits.
- `id` is `F1`, `F2` and so on, with no gaps, and review.md uses the same ids. A finding
  you dropped is not in result.json; review.md may list it as `D1`, `D2` and so on.
- Write the file once, whole, with the Write tool. Check it before you write it: valid
  JSON, every string in double quotes, no trailing commas.
