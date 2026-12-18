# Ubiquitous language — agent-team-eval

Terms used in this setup. A glossary only: no implementation details.

| Term | Meaning | Not to be confused with |
|---|---|---|
| **Agent team** | Any arrangement of more than one agent working on one task. | **Claude Code agent team**, which is one specific way to build one. |
| **Claude Code agent team** | Claude Code's experimental feature: a lead session plus teammate sessions that share a task list and message each other. | A **hub and spoke** setup, where helpers report only to the lead. |
| **Architecture** | How agents are arranged for a task: their roles, how long they live, and how they coordinate. | A **run** (one use of an architecture). |
| **Solo** | An architecture with one agent and no helpers. The control every other architecture is compared against. | |
| **Hub and spoke** | An architecture where a lead sends one-shot helpers out and merges what they return. Helpers do not talk to each other. | **Claude Code agent team**. |
| **Generalist** | A teammate that can do any part of the task; generalists split the work by area (for example, by files). | **Specialist**. |
| **Specialist** | A teammate that looks at the whole task for one kind of problem (for example, security); specialists split the work by concern. | **Generalist**. |
| **Lead** | The agent the owner (or the harness) talks to; it splits the work, merges results and writes the outcome. | |
| **Incumbent** | The architecture the owner uses today for a use case. | |
| **Use case** | A kind of work an architecture is judged on: code review, support, or requirements. | |
| **Task** | One piece of finished work given to every architecture, with a **known answer**. | A Claude Code team's internal task list entry. |
| **Known answer** | What a correct outcome for a task contains, taken from what really happened (the issues a past review of that work found) or from a **planted bug**. | |
| **Planted bug** | A bug deliberately added to finished work, so one finding of the known answer is certain. | |
| **Task set** | The tasks for one use case. The owner approves it before a round. | |
| **Run** | One architecture working on one task once. | |
| **Round** | Every architecture working on the same task set. A round may take several **nights**. | |
| **Night** | One overnight part of a round. Each night may spend only a set share of a **login**'s weekly limit, then the round resumes the next night. | |
| **Judge** | A separate agent that scores runs against the known answer without knowing which architecture produced them. | A reviewer inside an architecture. |
| **Finding** | One claim a run makes (for code review: an issue at a place in the code). The judge marks each as **matched**, **valid extra** or **invalid**. | |
| **Interruption** | A point where a run needed the owner: a question, a permission prompt, or the whole run waiting idle after its lead stopped without a result. | The folder trust dialog every new checkout shows: the harness answers it, and it is not counted. |
| **Stuck** | A run that needed the owner a second time, or hit its time limit. | |
| **Scorecard** | A round's results, ranked by quality (the share of runs that pass), then interruptions, then time, then token cost. | |
| **Login** | A Claude account's separate usage pool (5-hour and weekly limits). Several account names can share one login. | Account name. |
