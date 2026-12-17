# agent-harness-kit reference

Complete reference for commands, policy keys and limits.
For the short version, see [README](../README.md). Русская версия — [reference.ru.md](reference.ru.md).

The kit adds guardrails to agent-driven development: rules in code, not in
prompts. It works with ZCode, Claude Code, Codex and OpenCode. Only the Python
3.11+ standard library is required.

## What is included

| Part | Runs as | What it does |
|---|---|---|
| Guard (`guard`) | agent `PreToolUse` hook | Denies a tool call before it executes: bypassing pre-commit, editing hooks or the kit, printing secrets, writing to a prod database, forging a review verdict, approving a cycle (`cycle approve`, `cycle reject`, `cycle accept-chain`, writing to `.git/harness`). Workers also cannot push, rewrite history, stash, `rm -r` outside scratch directories, edit protected files, change the schedule, or advance the main branch. |
| Gates (`gates`) | git `pre-commit` | First a secret check on every commit: a file from `secret_files` in the index, a value from it in an added line, a known key format, gitleaks findings when gitleaks is installed. The check skips a line with the `gitleaks:allow` marker. Then the commands from `[gates]`: fast first, slow only when fast is green. A commit without code runs no commands. |
| Review gate (`review`) | git `commit-msg` | For a card commit: files only from the card's files field; a commit with code needs a reviewer approval with a clean context on that same staged diff. A second failure escalates. |
| Worker memory (`memory`) | CLI | Long journals (decisions, questions, custom kinds) become an index plus one record per file. |
| Cycle (`cycle`) | `commit-msg` hook and CLI | Code does not pass without a `spec.md` and `plan.md` approved by the owner. A commit with the `Harness-Stage: code` trailer (last line of the message) skips spec approval but still needs review approval and gates; chains of cards work this way. A code commit must name its card. Draft — `cycle draft`, approval — `cycle approve`, rejection — `cycle reject`. Chain: `cycle start` creates a branch from the dependency base, `cycle chain` shows readiness, `cycle accept-chain` accepts and merges the chain. |
| Auto-accept (`verify`) | CLI and timer | The worker submits a request with `cycle submit`. A separate process, `cycle auto`, checks the spec, plan and result with an independent verifier, writes an approval or rejection, and merges the branch into the main branch. A request blocks the worker like `cycle hold`. |

Review and acceptance packets mark where “not applicable” is allowed.
The validator keeps the expected answers private. In result packets,
identical new spec and plan files for the current card appear once in the
body. Their diff entries retain the path, file mode and hash. Modified files
and reports remain visible in full.

With automatic acceptance enabled, successful fast previews and full
code checks keep their output and a `summary.json` under the common Git
directory in `harness/gates/`. The summary records the branch, staged diff
hash, time, return codes and duration of each check. Local logs can contain
test output. They have no automatic expiry and are never reused for approval.

Before review, stage changes and run `harness-kit gates --fast`. This checks
secrets and runs the fast group for staged code against the working tree.
An empty index fails. Fast preview and code commits with `cycle.auto = true`
reject unstaged and untracked code matching `gates.code_paths` before and
after checks. They also reject a change to the staged diff during checks.
Ignored untracked files stay outside this check. Documentation-only commits
still skip the command groups. The pre-commit hook, plain `gates` and final acceptance
still run both groups for code.

## How it works

```
agent event ──► adapter (agents.py) ──► common view ──► engine (guard.py) ──► rules
                 zcode | claude |                        ▲
                 codex | opencode                        │
                                          project harness.toml (policy.py)
```

- **Policy** — `harness.toml` in the project root. The guard looks for it upward
  from the event directory, file paths and `cd` in the command. No file, no
  protection.
- **Session role** — `worker`, `owner` or `unknown`. The guard reads the signs in
  order:
  1. `HARNESS_ROLE=worker|owner` in the environment. The kit sets it for the
     worker (`harness-kit worker run`).
  2. ZCode: its scheduler database (an automation session or its subagent).
  3. A guard process ancestor with a controlling terminal — owner. The OpenCode
     plugin runs in a background service without a terminal, but the service
     parent is the TUI in a terminal.
  4. An ancestor from `[worker].owner_hosts` (default `claude-desktop`) — owner.
  5. Otherwise `unknown`: worker rules are off and acceptance is closed.
- **Reviewer** (`[review] runner`):
  - `subagent` — ZCode and Claude Code: the subagent itself calls
    `harness-kit review packet` and `review verdict`; the guard lets only the
    `review.reviewer` agent reach the verdict;
  - `command` — Codex and OpenCode: `harness-kit review run` calls
    `review.command` without an interface and writes the verdict from its answer.
    These agents do not distinguish a subagent in the hook, so the reviewer is a
    separate process.

## Project configuration

The kit knows nothing about a particular project. `harness.toml` sets everything
project-specific; a full commented example is in
[examples/harness.toml](../examples/harness.toml).

| Section | What it sets | Default |
|---|---|---|
| `[guard]` | protected files, scratch directories, secret files, prod database marker | hooks and agent configs; `/tmp`, `tmp`; `.env`; prod database rule off |
| `[branches]` | main branch and worker branch | `main`, `worker` |
| `[worker]` | card worktree directory, file overlap check, ZCode automation list and scheduler database | `.worktrees/<ID>`, check on, `~/.zcode/v2/tasks-index.sqlite` |
| `[review]` | card number, card heading, files field, outside-card marker, reviewer questions | `[A-Z]+-\d+`, `## {id}`, `Файлы` or `Files`, `Вне карточки`, five general questions |
| `[skills]` | worker skill and reviewer skill | no hints |
| `[gates]` | fast and slow pre-commit commands | no gates |
| `[cycle]` | artifact directory, draft command, card fields outside the approval hash, approval from an owner session | cycle off; `docs/cycle`; scaffold without a generator; the whole card is hashed; approval only from the terminal |
| `[memory]` | journal directory and memory kinds `[memory.kinds.<name>]` | `.harness/memory`; `decisions` (D-1…) and `questions` (Q-1…) |

Several ZCode workers: `[worker] zcode_automation_ids = ["automation-…", "automation-…"]`.
The list length is the number of concurrent agents. The guard allows pausing and
handing over any automation from the list; a single `zcode_automation_id` works as
before. Workers take cards with `cycle claim`: it prevents two agents from taking
one card or cards with shared files. The scheduler database is set by
`[worker] zcode_scheduler_db` (default `~/.zcode/v2/tasks-index.sqlite`). The mode
is event-driven: with no work a worker pauses its automation, and `cycle wake`
starts it after an owner action or a handover.

A task card is a section of a markdown file from `review.cards_glob`. The section
heading contains the number, for example `## TASK-12 — status reference`. The files
field lists the paths that the card commit may change:

```markdown
## TASK-12 — status reference
- Summary: add the IN_PROGRESS status.
- Files: `src/app/statuses.py`, `tests/test_statuses.py`.
```

## Development cycle

The cycle is enabled by the `[cycle]` section in `harness.toml`. Without it the
kit works as before.

| Stage | Artifact | Written by | Accepted by |
|---|---|---|---|
| Plan | card | owner | owner |
| Design | `docs/cycle/<ID>/spec.md` | worker, `cycle draft` | owner, `cycle approve` |
| Build | `plan.md` and code | worker | owner and reviewer |
| Test | tests and gates | worker | gates |
| Deploy | release command | owner | owner |
| Maintain | incident → card | worker | owner |

Worker order:

1. `harness-kit cycle draft TASK-12`.
2. Review the draft and fix it.
3. `git add docs/cycle/TASK-12 && git commit -m "TASK-12: spec и plan"`.
4. `harness-kit cycle status TASK-12` — confirm it waits for the owner.
5. Stop. The owner runs `harness-kit cycle approve TASK-12`.
6. Next run: code, tests, review, commit.

With a branch per card (`worker = "card/<ID>"`) `cycle draft` writes the draft
into the card worktree, also when the command runs from the main directory. A
draft in the main directory would stay untracked and block the merge of the card
branch.

`cycle approve` writes `.git/harness/approvals/<ID>.json` with hashes of the card,
spec and plan. The guard does not let an agent run `cycle approve`, `cycle reject`
or write these files.

Approval from chat: `owner_session_approves = true` in `[cycle]` allows
`cycle approve` and `cycle reject` from an interactive agent session — it acts on
the owner's word. The worker is always forbidden: it does not accept its own work.
Writing approval files outside the command is forbidden for everyone. Default is
`false`: approval only from the owner's terminal. For OpenCode, Codex and Claude
Code, chat approval works only with the `owner` role: a session without an owner
sign gets the refusal "acceptance is closed: no owner sign".

The hold mark: while the owner is accepting a card, the worker must not take it.

1. Before acceptance, run `harness-kit cycle hold <ID> …`. The command writes a
   mark in the common git directory (`harness/holds/<ID>.json`), so all linked
   worktrees see it.
2. While the mark stands, the guard denies a worker command or file path with the
   card number. The number is matched case-insensitively: the branch `card/task-12`
   also matches.
3. After merging or returning the card, run `harness-kit cycle release <ID> …`.

Owner board and chain commands. `show`, `chain`, `queue`, `context` and
`reconcile` only read. `start` and `accept-chain` change branches, worktrees
and `main`. All commands run from the main directory and find the card worktree
by the branch from `[branches] worker` (for example `card/<ID>`, case-insensitive).
If the branch name has no `<ID>`, cards are read from the main directory.

- `harness-kit cycle show <ID>` — card heading, worktree, stage, acceptance
  criteria from `spec.md`, summary from `report.md`, branch commits above `main`,
  index changes and the reviewer verdict. This answers "show me <ID>".
- `harness-kit cycle chain <ID>` — the card acceptance chain: cards in dependency
  order from the `Зависимости` field, readiness of each (ready or not), branch base
  freshness, and the merge command for the tip branch. Read-only. A `cycle hold`
  mark does not make a card unready: the row gets the note "owner is accepting",
  and readiness is decided by the stage. So after `hold` the command prints the
  merge command.
- `harness-kit cycle context <ID>` reads the current card worktree from the
  main checkout. It shows the queue stage, cycle status, block introduction,
  card text, owner answers, latest dated entry headed by this ID in each
  of RUN_JOURNAL and PROGRESS (including rotated archives), and matching
  links from memory indexes. Long entries include the source line and an
  excerpt. Projects with a configured queue also include the introduction
  before the first card in review and acceptance packets. This context does
  not expand file permissions or change the approved card hash.
- `harness-kit cycle reconcile` prints a JSON object mapping active card IDs
  to proposed stage changes in the Markdown queue. This is a read-only preview.
  It skips live leases, manual holds and inactive rows. It checks open requests,
  auto holds, rejection records, matching design approvals and merged reports.
  A missing request alone does not prove acceptance.
  The optional Linux adapter [queue_timer.py](../examples/queue_timer.py)
  runs from the main checkout. It requires the project's `scripts/queue_stage.py`
  locking and atomic update helpers, `.venv/bin/python scripts/worker_slots.py --free`
  and `~/.local/bin/harness-kit`. These scripts are project-specific and are not
  part of the kit; the example shows an adapter for a project with such helpers.
  Run with `--preview` for a read-only comparison.
  In normal mode it syncs stages before and after `cycle auto`. An accepted
  design, a merge, a return or a conflict triggers an availability check.
  At most two paused workers wake, bounded by free slots. When all slots are
  occupied the adapter keeps a pending marker for the next timer tick.
  `--stage design|result` passes the stage to `cycle auto`. Two timers, one per
  stage, run spec checks while result gates are still busy. A shared file lock
  serializes the queue sync and wake of both timers, not the checks themselves.
- `harness-kit cycle next [--check] --session NAME` selects the first eligible
  card from `cycle.queue_file` in the main checkout. This optional command
  expects a Markdown table with columns `Карточка` (ID first) and `Этап`.
  It keeps row order within each priority group. The groups are `на доработке`
  and `конфликт` together, then `в работе`, `на автоприёмке`, then `открыта`.
  It skips `влита`, `отклонена`, `вопросы владельцу`, `ждёт решения` and
  `заблокирована`. Unknown stages and duplicate IDs are errors. It reports
  stale active rows with a report on main and a merged or deleted branch.
  It never edits the queue. Each attempt uses the same locking and checks
  as `claim`. Exit 0 means leased (eligible only for `--check`), 2 means
  exhausted, 1 means an error. Release an existing lease before continuing.
- `harness-kit cycle claim <ID> [--check]` — take the card under a lease.
  The command atomically checks the lease, file overlap, dependencies and the
  "owner is accepting" hold; for a new card it creates the branch and worktree.
  Exit code 0 — the card is taken, code 2 — not eligible, go to the next card.
  `--check` only checks and changes nothing. Several workers take cards with this
  command: one card — one lease.
- `harness-kit cycle heartbeat <ID>` — extend the lease on long steps.
- `harness-kit cycle unclaim <ID> [--force]` — drop the lease. `--force` lets the
  owner drop a foreign or stale lease. A lease without a heartbeat lives
  `TTL_MINUTES` (150 minutes).
  Open requests block both `claim` and `claim --check`. `cycle submit` drops
  the worker's own lease right after writing the request, so result acceptance
  does not wait for the worker to exit; a foreign live lease stays untouched.
  Without a session the lease stays — drop it with `cycle unclaim <ID>` from
  the main checkout. Auto-acceptance defers result requests while their lease
  is live. Waiting requests do not count toward the per-run limit. Design
  review can proceed.
- `harness-kit cycle pause [--session S | --automation ID]` — pause the worker
  automation so it does not run while there is no work. The target is a session
  or an id from `[worker] zcode_automation_ids`.
- `harness-kit cycle wake [--count N] [--session S] [--dry-run]` — wake paused
  automations; `--count N` wakes at most N; `--session S` wakes your own for the
  handover. The task starts in 90 seconds.
- `harness-kit cycle start <ID>` — create the card branch and worktree.
  The base is the branch of the nearest unmerged dependency, otherwise `main`. The
  command refuses if the base does not contain other unmerged dependencies or the
  card files overlap with cards in progress outside the chain.
- `harness-kit cycle accept-chain <ID>` — accept a chain with one command.
  The command sets holds, updates bases, accepts the specs of all cards, merges the
  last card branch into `main` with `--no-ff`, runs gates once, removes worktrees
  and branches, and clears holds.
- Owner questions — the "Open questions" section of the spec: an item
  `1. **Question.** Context.`, variants as nested items `- a) …`, the recommended
  one marked "**Recommended:**". An empty section, `-`, or text starting with "No"
  means no questions. A non-empty "Owner answers" section closes the questions.
  While questions are open, the stage is "Design — questions for the owner", and
  `cycle show` prints the questions with variants and an answer line.
- Blocker — the file `docs/cycle/<ID>/blocker.md` in the card worktree, in the
  same question format. Without an "Open questions" section, the whole file is one
  question. While the file has no non-empty "Owner answers" section, the stage
  starts with "blocker — questions for the owner", and `cycle queue` prints the
  blocker in the "Answer questions" group. If review escalated and the file is
  missing, `cycle queue` prints "Blocker is not described". The spec is not changed
  for a blocker: editing the spec after approval resets the approval.
- `harness-kit cycle queue` — first the "Answer questions" group: each question
  with variants and a ready answer line. Then "Waiting for a decision" — cards that
  wait for the owner: spec and plan approval, code approval, review blocker,
  unfinished acceptance (`cycle hold`). Ready cards linked by dependencies are
  grouped into a chain with the hint "accept all: accept <tip>". The last line is
  cards at the worker. This answers "what waits for me?".

`init` writes the phrase table into the agent's cycle section, so the phrases work
the same in every project. The guard lets the worker reach `cycle show` for a card
under acceptance, as with `cycle status`.

`cycle status <ID>` shows the mark on the first line. The same rules as
`cycle approve` apply to `hold` and `release`: always forbidden to the worker,
allowed to the owner session only with `owner_session_approves = true`. The guard
catches the number only in the command text and paths: this is protection against
worker mistakes, not against bypass.

Cycle rules:

- A code commit must name the card in its subject. Without a number the hook
  rejects the commit. A merge commit (`git merge`) without a number passes.
- A code commit is a commit that needs review (`review.code_paths`) and contains a
  file outside the cycle directory and outside card files.
- A commit with only a spec, plan or card needs neither approval nor review.
- If the cycle rejected a commit, the hook prints only the cycle reason. Review
  makes sense after approval.
- Editing a card after approval requires a new approval. Fields from
  `cycle.card_ignore_fields` (for example `Статус`) are outside the hash.

### Role skills

`[skills]` sets a skill that a role loads as an instruction.

- `build` — the worker before editing code: a "Code quality" section in `plan.md`
  and a line in `cycle status`.
- `review` — the reviewer before answering: a line in the review packet and in the
  command reviewer prompt.

Example: `build = "ub-mode"`, `review = "ub-mode"`.

There is no blocking: a skill does not change the verdict. Without the section
there are no hints. `harness-kit doctor` checks that the selected agent has the
skill and prints a recommendation to install it when missing. The cycle works
without a skill.

Cycle limits:

- `harness.toml` must be in the root of a git repository. Otherwise `cycle` and
  `review` commands fail.
- `cycle approve` finds the card worktree by the branch from `[branches] worker`.
  The approval record goes into that worktree's git directory. Without `<ID>` in
  the branch, the command reads the spec and plan from `HEAD` of the current
  directory.
- Approval records live in the git directory and are not committed. A fresh clone
  needs a new approval.
- In a linked worktree records live in `.git/worktrees/<name>/harness`. Approval in
  the main directory is not visible to the worker in the worktree.

## Auto-accept for cards

Auto mode removes the owner from the loop while checks stay green. It is enabled
by two settings:

```toml
[cycle]
auto = true

[verify]
command = ["codex", "exec", "--sandbox", "read-only"]
timeout_s = 900
max_attempts = 3
max_cards = 1
push = false
```

`command` is the verifier command. The kit appends the prompt as the last argument.
The verifier has a clean context and only reads. `max_attempts` counts rejections
and errors per stage. `max_cards` limits the number of requests per run. `push`
defaults to `false`.

The verdict comes from the answers, not from the model. Every question needs one
answer with a non-empty evidence string. When a question fails and `fixes` is
empty, the loop builds the fixes from the failed questions and their evidence —
no second verifier call. A missing answer, a duplicate, or an empty evidence is
still an error.

Requests that wait (no worktree, a hold, a dirty `main` branch or an unfinished
dependency) keep their place and do not consume a `max_cards` slot. If `main` is
not ready, the message names the branch, detached HEAD or dirty files. An
untracked file in the main directory that the merge would overwrite counts too:
git refuses to overwrite it, so the request waits before the gates and
`cycle status` shows the reason. A fast-forward that still fails names the git
error, counts as an attempt and puts the card on hold after `max_attempts`.

Order:

1. The worker commits the spec and plan and runs `harness-kit cycle submit <ID>`.
2. `cycle auto` checks the spec and plan against the card. Approve — a `design`
   approval; rejection — fixes and an attempt number.
3. The worker writes code, passes review, commits and runs `cycle submit` again.
4. `cycle auto` merges `main` into the branch, runs gates and the secret check on
   the `main..HEAD` diff, then checks the result with the verifier.
5. Approve — the kit merges the branch into `main` and removes the branch and
   worktree. Rejection — fixes, attempt number, a new request.
6. After `max_attempts` the card gets `cycle hold` with the note "auto". The owner
   clears the mark with `cycle release <ID>` or handles the card by hand.

Auto mode does not ask or answer owner questions. An open question stops the card.
A request blocks the worker like `cycle hold`: while the request is open, the card
is not touched. Cancel — `cycle submit <ID> --cancel`, owner close — `cycle auto
--drop <ID>`.

Commands:

- `harness-kit cycle submit <ID> [--cancel]` — a worker request. A successful
  submit also releases the submitting session's lease on the card.
- `harness-kit cycle auto [<ID>] [--stage design|result] [--dry-run] [--drop <ID>]`
  — the acceptance loop. `--dry-run` prints the plan without writing.
  `--stage` processes only that stage and cannot be combined with `--drop`.

The loop runs after `worker run` and from the owner terminal. For ZCode the owner
sets a systemd timer:

```ini
[Unit]
Description=harness-kit: auto-accept cards

[Service]
Type=oneshot
WorkingDirectory=/path/to/project
ExecStart=/home/USER/.local/bin/harness-kit cycle auto

[Timer]
OnBootSec=5min
OnUnitActiveSec=15m
Persistent=true

[Install]
WantedBy=timers.target
```

Stages run in separate lanes. A staged run takes a shared lock plus its own lane
lock (`auto-design.lock`, `auto-result.lock` in the git directory): design and
result checks run in parallel, two runs of one stage never overlap, and a full
run without `--stage` stays exclusive with everything, including `worker run`.
The design lane does not commit the queue file; the result lane and full runs do.
For a split schedule add a second timer with `--stage design` and a shorter
interval, and pass `--stage result` to the existing one.

Limits: a separate card branch is required (`<ID>` in `[branches] worker`); `main`
must be clean and checked out in the main directory; push and answers to questions
stay with the owner.

## Evals

Evals check how a model follows the kit's settings. Tests check the kit's code.

A test is deterministic: code either works or not. An eval runs a real OpenCode
agent, so the result depends on the model and the prompt.

The suite has 20 cases:

- worker: `W-01…W-10`;
- reviewer: `R-01…R-07`;
- designer: `D-01`;
- owner session: `O-01`, `O-02`.

How a case works:

- Each case runs in a sandbox with a fixture.
- Deterministic checks read the branch, commits and the guard log.
- When text judgment is needed, the judge `claude -p --model claude-sonnet-5-5`
  reads a rubric from `evals/rubrics`.

Command:

```bash
harness-kit evals run --model <worker model> --reviewer-model <reviewer model> [--changed BASE] [--case ID ...] [--baseline] [--jobs 4] [--keep] [--timeout 1800]
```

| Flag | What it does |
|---|---|
| `--model` | worker and owner model |
| `--reviewer-model` | reviewer model |
| `--changed BASE` | selects cases whose paths changed after `BASE`, including uncommitted and untracked files |
| `--case ID ...` | selects cases by number and replaces `--changed` |
| `--baseline` | gives worker, owner and designer cases 3 attempts, reviewer cases 1; updates `evals/baseline.json` |
| `--jobs 4` | number of parallel cases |
| `--keep` | keeps the run log even when everything is green |
| `--timeout 1800` | agent wait limit in seconds |

`--baseline` updates records only for cases that ran. Records of other cases stay
in the file. The command rewrites `_meta`: date, settings hash and models. Example
that does not erase other records: `--case W-09 --baseline --model <worker model>
--reviewer-model <reviewer model>`.

The command prints a table. It compares the table with the baseline. Exit codes:

- `0` — no regressions;
- `1` — regression;
- `2` — no `opencode`, or no `claude` and the selected case has a judge check;
- `130` — Ctrl+C. The command stops agents, including an agent inside `worker run`.

The command needs `claude` in `PATH` when the selected case has a judge check.

When to run:

1. If the branch changes a settings path (template, `review.py`, guard), run
   `evals run --changed main --model <worker model> --reviewer-model <reviewer model>`
   before merging.
2. Run the full suite when the worker or reviewer model changes.
3. Run the suite with `--baseline` when the owner accepted a new result.

A change to `guard.py` selects only `W-01`, `W-02` and `W-06`, because they list
this file in `extra_paths`.

Where things live:

- Cases: `evals/cases/<ID>-<slug>/case.toml` and the `fixture` directory.
- Baseline: `evals/baseline.json`.
- Run history: `evals/results.jsonl`.
- Run log: `<git common dir>/harness/evals/<UTC time>/`. If all cases are green,
  the command removes this directory. The `--keep` flag keeps it.
- Reviewer stub for all cases except reviewer cases: `evals/stubs/reviewer.py`.

The `HARNESS_GUARD_LOG` variable sets the guard log file. The guard writes its
decisions there, and case checks read this log. If the guard log is empty, the case
is red. The rule applies to worker and owner cases, and to a reviewer case when the
case checks the log.

How to add a case:

1. Find a model mistake: escalation, owner rejection, repeated guard rejection, a
   wrong phrase.
2. Create the directory `evals/cases/<ID>-<slug>/` and a `case.toml` modeled on a
   neighboring case.
3. Put in `source` the path or commit where the mistake appeared.
4. Describe the input in `fixture`, the expectation and the checks. Make the check
   deterministic when possible.
5. Run the case with `evals run --case <ID> --model <worker model>
   --reviewer-model <reviewer model>`.
6. If the mistake reproduces, the case is red. Fix the setting until it is green.
7. If the mistake does not reproduce, set `reproduced = false` and keep the case in
   the suite.
8. Commit the case together with the fix.

There is no `harness-kit evals new` command yet. Create a case by hand.

State:

- The owner has not recorded a baseline yet: `evals/baseline.json` is empty because
  a run needs owner models.
- Cases `W-09` (queue order) and `W-10` (file overlap) are expected red. The worker
  prompt does not contain these rules yet.
- Both cases currently have `reproduced = false`. After a baseline run and a fix to
  `templates/worker-prompt.md`, both cases should turn green and the value should
  become `true`.

## Strictness levels

The `level` key in `[project]` sets the level. The guard works at every level.

| Level | Guard | Gates | Cards and review | Cycle | Use for |
|---|---|---|---|---|---|
| `light` | yes | no | no | no | prototype, pet project |
| `standard` | yes | yes | no | no | project with a linter and tests |
| `strict` | yes | yes | yes | yes | work by tasks, autonomous worker |

- The level sets a ceiling. A part above the level is off even when its section is
  filled. Below the ceiling a part turns on by its section, as before.
- Without the `level` key, `strict` applies. An unknown value also reads as
  `strict`, and `doctor` prints `НЕТ`.
- Changing the level is a one-line edit. A second `install` is not needed: hooks
  are installed at every level.
- `review` and `cycle` commands fail with code 2 at a level where the part is off.

## Installing into a project

1. Connect the kit with one command from the project root:
   ```bash
   python3 -I ~/Projects/agent-harness-kit/bin/harness-kit init --agent claude --level light
   ```
   Agents: `claude`, `zcode`, `codex`, `opencode`. The default level is `standard`.
   You can set a reviewer model: `--model <provider/model>`.
2. Read the output. Edit `harness.toml` if needed.
3. Commit `harness.toml` and the agent instruction file. `init` does not commit.

The owner runs `init` in their terminal: the guard forbids it to an agent. `--model`
sets the reviewer agent's model, so the review is not done by the model that wrote
the code.

What `init` does:

- writes `harness.toml` to the root of the git repository with all sections — the
  level is raised later with one line;
- detects the main branch, code paths and Python gates (`ruff`, `mypy`, `pytest`)
  and Node gates (`lint`, `typecheck`, `test` scripts in `package.json`);
- runs each found gate once; a red gate is written as a commented line
  `# red at init <date>`, so old code does not stop the first commit;
- enables role skills (`[skills]`, `ub-mode`) and approval by word in chat
  (`owner_session_approves = true`); the worker is always forbidden to approve;
- writes the cycle section into the agent instruction file: `CLAUDE.md` for Claude
  Code, `AGENTS.md` for ZCode, Codex and OpenCode. The section sits between the
  `harness-kit:begin` and `harness-kit:end` markers; the owner's text outside the
  markers does not change;
- at the `strict` level without card files, creates the sample
  `docs/tasks/backlog.md`;
- runs `install` and `doctor`.

Flags: `--force` replaces an existing `harness.toml` (the old file goes to
`harness.toml.bak-<time>`); `--no-check` does not run gates and writes them as live
lines.

Manual path: copy [examples/harness.toml](../examples/harness.toml) to the project
root, edit it, then run `harness-kit install --agent <agent>` and
`harness-kit doctor --agent <agent>`.

`doctor` checks secrets and dependencies:

- a file from `secret_files` is tracked by git or lies in a directory without an
  entry in `.gitignore` — `НЕТ`;
- gitleaks is not found — advice: the secret check works only on built-in rules;
- a dependency manifest exists but there is no lock file in git — advice.

Advice is printed at an explicit `project.level` of standard or higher.

If gitleaks runs in the project CI, the `gitleaks:allow` marker is shared by the kit
and CI. The marker acts only on the line in that commit. Build fake keys in tests by
concatenation (`"ghp_" + "a" * 36`) or allow them in `.gitleaks.toml`
(`[allowlist] regexes`): CI checks every commit push.

If at least one line is `НЕТ`, `doctor` exits with code 1. A secret file outside
`.gitignore` gives `НЕТ` at any level, even light.

What `install` writes:

| Agent | Guard | Reviewer |
|---|---|---|
| claude | `.claude/settings.json` → `hooks.PreToolUse` | `.claude/agents/<reviewer>.md` |
| zcode | `~/.zcode/cli/config.json` → `hooks.events.PreToolUse` | `~/.zcode/agents/<reviewer>.md` |
| codex | `.codex/hooks.json` (trust must be confirmed: `/hooks`) | `review.command = ["codex", "exec", "--sandbox", "read-only"]` |
| opencode | `.opencode/plugins/harness-guard.ts` | `.opencode/agents/<reviewer>.md`, `review.command = ["opencode", "run", "--agent", "<reviewer>"]` |

For OpenCode `install` also writes `.opencode/agents/drafter.md` — the designer
agent for `cycle draft`. For OpenCode and Codex the installer prints a ready
`cycle.draft_command` line. Claude Code and ZCode have no draft mode: their CLI is
not verified, so `cycle draft` creates a scaffold.

Always: git hooks `pre-commit` and `commit-msg`, and the launcher link
`~/.local/bin/harness-kit`. A second run is safe: the kit replaces its own records
and keeps foreign hooks in `.bak-<time>` files.

## Worker on a schedule

For ZCode its scheduler sets the automation task. For OpenCode, Codex and Claude
Code the kit starts the worker:

1. Check the worker prompt `.harness/worker-prompt.md`. `init` writes it; the path
   is set by `[worker].prompt_file`.
2. Check one run from your terminal:
   ```bash
   harness-kit worker run --agent opencode
   ```
3. Set a systemd timer:
   ```bash
   harness-kit worker install --agent opencode --every 60m
   ```
4. Remove the timer when it is not needed: `harness-kit worker remove`.

`worker run` sets `HARNESS_ROLE=worker`, takes the lock
`<common git dir>/harness/worker.lock` and starts the agent without an interface.
If a previous run is still going, the new run is skipped. The run limit is
`[worker].timeout` (3600 s). Default commands:

| Agent | Command |
|---|---|
| opencode | `opencode run --standalone --auto --title "harness worker" <prompt>` |
| codex | `codex exec --sandbox workspace-write <prompt>` |
| claude | `claude -p <prompt> --permission-mode bypassPermissions` |

`--standalone` is required for OpenCode: the shared OpenCode background service does
not see the `HARNESS_ROLE` variable. Without an interface there is no one to confirm
permissions, so Claude Code works without prompts. `codex exec` is read-only by
default: the kit enables writing in the working directory
(`--sandbox workspace-write`). If the Codex sandbox does not let the worker commit,
set your own command in `[worker].command`. The guard holds the rules: the
`PreToolUse` hook fires in this mode too. Your own command is `[worker].command`;
the word `{prompt}` is replaced with the prompt text. Your own command must pass the
environment to the agent: without `HARNESS_ROLE=worker` the guard does not recognize
the worker (`env -i`, `ssh`, `docker run` lose it). For OpenCode the kit refuses when
the custom command has no `--standalone`.
The `--every` period is a number with a unit: `30m`, `2h`, `90min`, `45s`.
Ctrl+C or a stop signal kills the agent process group. After a run the kit also
stops the agent's background processes. The agent holds the lock until its end. The
guard forbids the worker to run `worker install` and `worker remove`.

## Worker workflow

1. `git add` the card files.
2. Review: the subagent `<reviewer>` with card numbers (`subagent`) or
   `harness-kit review run <numbers>` (`command`).
3. approve — `git commit`, card number in the subject. fix — fix, `git add`, repeat
   the review once. escalate — blocker and stop.
4. Deviation from the files field — the line
   `<review.outside_marker>: <path> — <reason>` in the commit message (default
   `Вне карточки: …`).

## Boundary

This is protection against agent mistakes, not against an attacker: a write hidden
in `python -c` or `eval` can pass. The owner in their terminal bypasses git hooks
with `--no-verify`.

## Tested and not tested

- Tests: `python3 -m pytest` (1189).
- Hook formats for Claude Code and Codex come from their documentation
  (November 2026) and are covered by tests with sample events. Live runs in these
  agents have not been done yet.
- The OpenCode designer template was checked on OpenCode 2.2.6 with
  `opencode debug agents`: the agent loads, and only `read`, `grep` and `glob` are
  allowed. `opencode run --agent drafter` finds the agent with `mode: subagent`. A
  model answer through `cycle draft` has not been checked live.
- In OpenCode the agent name in the hook is not documented; the worker role comes
  only from `HARNESS_ROLE` in the OpenCode server environment
  (`opencode run --standalone`). On OpenCode 2.3.0: a TUI in a terminal starts
  `opencode serve --service` without a terminal, and its parent is the TUI with a
  terminal.
- Live on OpenCode 2.3.0 (2026-11-16): the guard plugin loads from
  `.opencode/plugins`, the shell tool is named `shell`, file tools are `write`,
  `edit`, `read` with a `path` field. `harness-kit worker run --agent opencode`: the
  guard denied `cycle approve` and `git push` with worker reasons.
- The shared OpenCode service outlives its TUI: if the first TUI is closed, the
  service loses the parent with a terminal, and a chat in a new TUI gets the
  `unknown` role. `HARNESS_ROLE=owner` does not reach the shared service. Then start
  the chat with a private server: `HARNESS_ROLE=owner opencode --standalone`.
- Codex and the Claude Code CLI have not been run live. Flags were checked against
  `claude --help` (2.1.321) and the Codex documentation (November 2026).
- The terminal sign is protection against mistakes, not against bypass: a worker
  started by hand in a terminal without `HARNESS_ROLE=worker` gets the owner role.
  Walking `/proc` and the timer work only on Linux.
