# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
