# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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

### Fixed

- Auto-acceptance no longer rejects a verifier answer that fails questions but
  leaves `fixes` empty: the loop builds the return from the failed questions and
  their evidence without a second verifier call. Missing or duplicate answers,
  non-string evidence and non-string fixes are still errors.

- A pending request prevents a new lease. Auto-acceptance defers a result while
  the worker still holds the lease. Release it from the main checkout.
- Resubmission after an auto-rejection now also accepts a commit that changes the
  card's `report.md`: a documentation-only reviewer fix no longer deadlocks the
  resubmit gate (`cycle submit`).
- Guard: a worker can end its run on a card with an open request — `cycle unclaim`
  is allowed, and `cd` into the card worktree no longer blocks read-only
  `cycle status`/`show`. Fixed a guard crash on Bash segments that are pure
  variable assignments.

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
