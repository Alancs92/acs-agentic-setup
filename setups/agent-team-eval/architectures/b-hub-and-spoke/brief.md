# Review this change

## The change

Task `{{task_id}}`. Your working directory is a fresh git checkout at `{{checkout}}`.

{{task}}

Branch `review` holds the change and is checked out. Branch `base` is where the change
starts. Read any file in the checkout for context. If the project has its own review or
coding rules (for example `REVIEW.md`, `CLAUDE.md`, `CONTRIBUTING.md` or its docs), follow
them.

Review guide: `{{review_guide}}` (blank when there is none). If a path is given, read that file before you review, and follow it.

## How to work

You lead the review and use two one-shot helpers, each started with the Agent tool.
Do not start an agent team. Run the helpers in the foreground, one after another: start
each with the Agent tool's `run_in_background` set to false, and wait for its answer
before you go on. If the tool still says the helper was launched in the background, end
your turn: its answer arrives as a new turn. Never wait with `sleep`, a shell loop or any
other tool call.

1. Quick review, by you. Load the `pr-code-review` skill and follow its review method on
   `git diff base...review`, as a quick review: the skill's own single pass.
   - Skip every step of the skill that fetches or checks out a pull request, reads its description or prior findings, loads review context from outside the checkout, opens or saves a review record, makes a board task, or posts anything: the change is not a pull request here.
   - Keep the rest of the skill's method. Where the skill and this brief differ, this
     brief wins.
   - If the skill is not available, review with your own method and say so in
     `assumptions`.
2. No-context review. Start a `no-context-reviewer` agent. Give it only the checkout
   path, the diff command and the review guide path, if one is given: not your findings
   and not your notes. It returns its own findings.
3. Merge. Put your findings and its findings in one list, each with an id. Where two
   describe the same problem at the same place, keep one, with the higher severity and
   the clearer description.
4. Refute. Start a `refuter` agent with the checkout path, the diff command and the
   merged list. It tries to disprove each finding. Drop a finding only when the refuter
   shows its mechanism is wrong and you agree after reading the code. A doc or comment
   that warns about a problem later does not disprove it.
   List every dropped finding as `D1`, `D2` and so on, with the reason, under a `## Dropped` heading in review.md, and leave it out of result.json.
5. Number the findings you kept `F1` to `Fn`, then write review.md and result.json as
   described below.

## Rules

- No one is available to answer questions. When something is unclear, decide, write the
  assumption in `assumptions` in result.json, and continue. Do not stop to ask.
- Stay inside this run: read and write only in the checkout and the run directory,
  `{{run_dir}}`. Loading a skill and its own reference files is fine.
- No GitHub: the `gh` command and network git (fetch, pull, push, clone) are off. No web:
  no WebFetch or WebSearch. No MCP tools. A guard blocks these calls and says why. Do not
  try to get around it.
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
- Write the file in one go: write `{{run_dir}}/result.json.tmp`, check it with
  `python3 -m json.tool {{run_dir}}/result.json.tmp`, then rename it to `result.json`.
