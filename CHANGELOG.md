# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-17

Parallel workers and autonomous card handling: atomic card leases, event-driven
ZCode automation, separate design and result acceptance lanes, queue selection
and reconciliation, and documentation-only cards in the autonomous cycle.

### Added

- `cycle claim`, `cycle heartbeat` and `cycle unclaim`: atomic card leases for
  parallel workers. A lease prevents two agents from taking one card or cards
  with shared files; `--check` only tests eligibility, exit code 2 means "go to
  the next card".
- `[worker] zcode_automation_ids`: several ZCode worker automations. The guard
  allows pausing and handing over any automation from the list. A single
  `zcode_automation_id` still works.
- `cycle accept-chain` refuses to accept a chain while a live worker lease holds
  any card in it.
- `cycle pause` and `cycle wake`: event-driven worker runs. A worker pauses its
  ZCode automation when there is no work; `wake` starts paused automations after
  an owner action or a handover. `[worker] zcode_scheduler_db` sets the scheduler
  database path.
- `cycle next [--check] --session NAME`: select the first eligible card from the
  Markdown queue and take it under a lease. It keeps row order within priority
  groups, reports stale rows, and uses exit code 2 when no card is eligible.
- `cycle context <ID>`: gather card context from the worktree and main project
  memory: queue stage, status, card text, owner answers, recent journal entries
  and matching memory index links.
- `cycle reconcile`: read-only JSON preview of proposed queue stage changes from
  open requests, auto holds, rejections, design approvals and merged reports.
- `gates --fast`: run the secret check and fast gates only for staged code before
  review. An empty index fails; the pre-commit hook and final acceptance still
  run both groups.
- `[cycle] queue_file` and `queue_message`: the auto-acceptance loop commits the
  queue file before processing requests when it is the only dirty tracked file on
  the main branch. Empty `queue_file` (the default) keeps the previous behavior.
- `cycle submit` releases the worker's own lease right after writing the
  request: result acceptance no longer waits for the worker to exit, and a
  worker that dies after submit no longer leaks the lease. A foreign live
  lease and `--cancel` stay untouched.
- `cycle auto --stage design|result`: separate acceptance lanes. Design and
  result checks run in parallel under a shared worker lock plus per-stage lane
  locks; two runs of one stage never overlap, and a full run stays exclusive.
  The design lane does not commit the queue file. `queue_timer.py --stage`
  passes the stage through, so spec checks no longer wait for result gates.
- `examples/queue_timer.py`: optional systemd adapter that syncs queue stages
  through `cycle reconcile` and wakes paused workers after a return or a free
  slot. It expects project-specific `scripts/queue_stage.py` and
  `scripts/worker_slots.py`; those scripts are not part of the kit.

### Changed

- Review and acceptance packets no longer show expected answers. New `spec.md`
  and `plan.md` files for the current card appear once in a result packet body,
  and their diff entries keep the path, mode and hash.
- Successful gate checks with `cycle.auto = true` archive logs and a
  `summary.json` under `harness/gates/`. The summary records the branch, staged
  diff hash, time, return codes and duration of each check.

### Fixed

- Auto-acceptance no longer rejects a verifier answer that fails questions but
  leaves `fixes` empty: the loop builds the return from the failed questions and
  their evidence without a second verifier call. Missing or duplicate answers,
  non-string evidence and non-string fixes are still errors.
- Waiting requests (no worktree, a hold, a dirty `main` branch or an unfinished
  dependency) no longer consume a `max_cards` slot. The wait message names the
  branch, detached HEAD or dirty files when `main` is not ready.
- `cycle draft` writes the draft into the card worktree when branches are per
  card, also when the command runs from the main directory. Before, the draft
  stayed in the main directory as untracked files and blocked the merge of the
  card branch.
- A result request waits before the gates when an untracked file in the main
  directory would be overwritten by the merge. Before, every timer run spent a
  full gate pass and reported "main не продвинулся" without a reason, forever.
  The reason is stored in the request and shown by `cycle status` and
  `cycle queue`. A fast-forward that still fails names the git error, counts as
  an attempt and puts the card on hold after `max_attempts`.
- A pending request prevents a new lease. Auto-acceptance defers a result while
  the worker still holds the lease. Release it from the main checkout.
- Resubmission after an auto-rejection now also accepts a commit that changes the
  card's `report.md`: a documentation-only reviewer fix no longer deadlocks the
  resubmit gate (`cycle submit`).
- `gates` checks that all modified and untracked code matching `gates.code_paths`
  is staged before and after checks when `cycle.auto = true`, and rejects a diff
  change during the checks.
- Guard: a worker can end its run on a card with an open request — `cycle unclaim`
  is allowed, and `cd` into the card worktree no longer blocks read-only
  `cycle status`/`show`. Fixed a guard crash on Bash segments that are pure
  variable assignments.
- Documentation-only cards pass the cycle: `chains.work_committed` counts
  committed files outside cycle artifacts, `harness.toml` and the queue file
  as the card's work. `cycle submit`, `cycle ready`, `cycle accept-chain`, the
  `Design`/`Build` status and the post-rejection fix check no longer require a
  `[review] code_paths` match, so a documentation card reaches the result stage
  and a ready acceptance chain instead of failing with no code in the diff.

## [0.1.0] - 2026-11-27

First public release.

### Added

- `guard`: a `PreToolUse` hook that denies dangerous tool calls before they run,
  for ZCode, Claude Code, Codex and OpenCode.
- `gates`: a git `pre-commit` hook with a secret scan and fast/slow project
  commands.
- `review`: a git `commit-msg` gate that requires a reviewer approval on the exact
  staged diff and limits a card commit to the card's files.
- `cycle`: task cards, `spec.md` and `plan.md` approval, owner holds, a card board
  (`queue`, `show`, `chain`), chains of dependent cards and `accept-chain`.
- `verify`: auto-accept for cards, with an independent verifier and automatic merge
  into the main branch.
- `memory`: an index plus one record per file for worker journals.
- `worker`: headless agent runs with the `worker` role, a lock and a systemd timer.
- `evals`: 20 model-behavior cases in a sandbox, with deterministic checks and
  rubric-based judgments.
- `init` and `doctor`: one-command project setup and health checks.
- Strictness levels: `light`, `standard` and `strict`.
- Templates for reviewers, drafters, cards, git hooks and the worker prompt.
