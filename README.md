<p align="center">
  <img src="assets/banner.svg" alt="agent-harness-kit — rules in code, not in prompts" width="100%">
</p>

<h1 align="center">agent-harness-kit</h1>

<p align="center">
  <strong>Guardrails for autonomous coding agents.</strong><br>
  Rules live in code, not in prompts.
</p>

<p align="center">
  <a href="https://github.com/necroz/agent-harness-kit/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/necroz/agent-harness-kit/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green">
  <img alt="Dependencies: none" src="https://img.shields.io/badge/dependencies-0-brightgreen">
</p>

<p align="center">
  <a href="README.ru.md">Русская версия</a> ·
  <a href="docs/reference.md">Reference</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="SECURITY.md">Security</a>
</p>

## The problem

A prompt is a request, not a rule. An agent can be told "never push", "never touch
the hooks", or "never print `.env`" — and still do it.

Hooks, git gates and review sit outside the prompt. The agent cannot talk its way
past them. `agent-harness-kit` puts those rules into the tool path of four coding
agents: **ZCode**, **Claude Code**, **Codex** and **OpenCode**.

One file, `harness.toml`, describes the project. The kit enforces it before a tool
runs, before a commit lands, and before a card is accepted.

## What you get

| Part | Runs as | What it does |
|---|---|---|
| **Guard** | agent `PreToolUse` hook | Denies a tool call before it executes: bypassing pre-commit, editing hooks or the kit, printing secrets, writing to a prod database, forging a review verdict, approving your own card. Workers also cannot push, rewrite history, stash, `rm -r` outside scratch directories, edit protected files, change the schedule, or advance `main`. |
| **Gates** | git `pre-commit` | Scans for secrets on every commit, then runs your fast commands and, only if they pass, the slow ones. A commit without code starts nothing. |
| **Review gate** | git `commit-msg` | A code commit must touch only the files named in its card, and it needs an approval from a reviewer with a clean context on that exact staged diff. |
| **Cycle** | `commit-msg` hook and CLI | Task cards, `spec.md`, `plan.md`, owner approval, code commits, chains of dependent cards, and one-command chain acceptance. |
| **Worker memory** | CLI | Long journals become an index plus one record per file. |
| **Auto-accept** | CLI and timer | A worker submits a card. An independent verifier checks the spec, plan and result. The kit accepts or rejects, then merges. |

## How it works

```mermaid
flowchart LR
    E["Agent tool call"] --> A["Adapter<br/>ZCode · Claude Code<br/>Codex · OpenCode"]
    A --> G["Guard engine"]
    P["harness.toml"] --> G
    G -->|allow| T["Tool runs"]
    G -->|deny| D["Reason returned<br/>to the agent"]
```

- **Policy** — `harness.toml` in the project root. The guard looks for it upward
  from the event directory, file paths and `cd` in the command. No file, no
  protection.
- **Role** — `worker`, `owner` or `unknown`. The guard reads the signs in order:
  `HARNESS_ROLE` from the environment, the ZCode scheduler database, a controlling
  terminal in the process ancestry, and `[worker].owner_hosts`. Unknown means
  worker rules are off and acceptance is closed.
- **Reviewer** — a subagent in ZCode and Claude Code, or a separate command in
  Codex and OpenCode. The reviewer should use a different model from the one that
  wrote the code.

## Quick start

```bash
git clone https://github.com/necroz/agent-harness-kit.git ~/Projects/agent-harness-kit

cd ~/Projects/your-project
python3 -I ~/Projects/agent-harness-kit/bin/harness-kit init --agent claude --level light
```

1. Read the output. Edit `harness.toml` if needed.
2. Commit `harness.toml` and the agent instruction file. `init` does not commit.
3. Run one command to check the setup:
   `~/.local/bin/harness-kit doctor --agent claude`.

Run `init` from your own terminal. The guard blocks agents from running it.
Agents: `claude`, `zcode`, `codex`, `opencode`. Level defaults to `standard`.

For a permanent command on `PATH`, use an editable install. It keeps the
templates next to the package:

```bash
python3 -m pip install --user -e ~/Projects/agent-harness-kit
harness-kit doctor --agent claude
```

The kit needs only the Python standard library. Python 3.11 or newer.

## Strictness levels

The `level` key in `[project]` sets a ceiling. The guard works at every level.

| Level | Guard | Gates | Cards and review | Cycle | Use for |
|---|---|---|---|---|---|
| `light` | yes | no | no | no | prototypes, pet projects |
| `standard` | yes | yes | no | no | projects with a linter and tests |
| `strict` | yes | yes | yes | yes | planned work and an autonomous worker |

A part above the level stays off even when its section is filled. Raise the level
by editing one line. No reinstall is needed: the hooks are installed at every level.

## The development cycle

```mermaid
flowchart LR
    C["Card"] --> S["spec.md"] --> P["plan.md"]
    S -. owner approves .-> O["Owner"]
    P -. owner approves .-> O
    P --> B["Code and tests"]
    B --> R["Reviewer<br/>clean context"]
    R -->|approve| M["Merge to main"]
    R -->|fix| B
    R -->|escalate| Q["Blocker for the owner"]
```

1. Write a card in `docs/tasks/backlog.md` (path from `review.cards_glob`).
2. The worker runs `harness-kit cycle draft TASK-12` and commits the spec and plan.
3. You run `harness-kit cycle approve TASK-12`.
4. The worker writes code, tests, gets a review, and commits.
5. You merge, or accept a whole chain with `harness-kit cycle accept-chain TASK-12`.

The owner board:

| Command | Answers |
|---|---|
| `harness-kit cycle queue` | What waits for me? |
| `harness-kit cycle show TASK-12` | What is the state of this card? |
| `harness-kit cycle chain TASK-12` | Is this chain ready to accept? |
| `harness-kit cycle start TASK-12` | Create the branch and worktree for a card. |
| `harness-kit cycle context TASK-12` | Show the card context gathered from the worktree and project memory. |
| `harness-kit cycle reconcile` | Preview queue stage changes as JSON; read-only. |
| `harness-kit cycle next --session NAME` | Select and lease the first eligible card from the Russian Markdown queue. Use `--check` to preview. |
| `harness-kit cycle claim TASK-12` | Take the card under a lease; code 2 — not eligible, take the next one. |
| `harness-kit cycle heartbeat TASK-12` | Extend the lease on a long step. |
| `harness-kit cycle unclaim TASK-12` | Drop the lease; `--force` lets the owner drop a foreign one. |
| `harness-kit cycle pause` | Pause the worker automation: `--session` or `--automation`. |
| `harness-kit cycle wake --count 2` | Wake paused automations; `--session` wakes your own for the handover. |
| `harness-kit cycle accept-chain TASK-12` | Accept and merge a whole chain. |

Acceptance records live in the git directory and are not committed. A fresh clone
needs a new approval.

## Autonomous mode

The worker runs headless with a role the guard can trust:

```bash
harness-kit worker run --agent opencode
harness-kit worker install --agent opencode --every 60m
```

To remove the owner from the loop while checks stay green, enable auto-accept:

```toml
[cycle]
auto = true

[verify]
command = ["codex", "exec", "--sandbox", "read-only"]
max_attempts = 3
```

The worker calls `cycle submit`. The verifier checks the spec and plan, then the
result. On approval the kit merges the card branch into `main`. After
`max_attempts` failures the card gets a `cycle hold` and waits for you.

## Evals

Tests check the kit's code. Evals check how a real model follows the kit's rules.
The suite has 20 cases: worker `W-01…W-10`, reviewer `R-01…R-07`, designer
`D-01`, owner session `O-01` and `O-02`.

```bash
harness-kit evals run --model <worker-model> --reviewer-model <reviewer-model>
```

Each case runs in a sandbox with a fixture. Deterministic checks read the branch,
the commits and the guard log. When a judgment is needed, a separate model reads a
rubric. See the [reference](docs/reference.md#evals) for flags and case layout.

## Supported agents

| Agent | Guard | Reviewer |
|---|---|---|
| **ZCode** | `~/.zcode/cli/config.json` → `hooks.events.PreToolUse` | subagent `~/.zcode/agents/<reviewer>.md` |
| **Claude Code** | `.claude/settings.json` → `hooks.PreToolUse` | subagent `.claude/agents/<reviewer>.md` |
| **Codex** | `.codex/hooks.json` (confirm trust with `/hooks`) | `review.runner = "command"`, `codex exec --sandbox read-only` |
| **OpenCode** | `.opencode/plugins/harness-guard.ts` | `review.runner = "command"`, `opencode run --agent <reviewer>` |

`init` also writes the reviewer agent, the git hooks, and a launcher link. A
second run is safe: the kit replaces its own records and keeps foreign hooks in
`.bak-<time>` files.

## Documentation

- [Reference](docs/reference.md) — every command, policy key and default.
- [Русская версия](README.ru.md) — то же по-русски.
- [Configuration example](examples/harness.toml) — a commented policy.
- [Changelog](CHANGELOG.md)
- [Contributing](CONTRIBUTING.md)
- [Security policy](SECURITY.md)

## Status and boundaries

- **Tests:** 1177, green in CI on Python 3.11, 3.12, 3.13 and 3.14. Ruff is clean.
- **Live runs:** the guard and the worker are tested live with ZCode and
  OpenCode 2.3.0. Claude Code and Codex hook formats follow their documentation
  and are covered by tests with sample events; live runs are still pending.
- **Platform:** Linux. Owner detection reads `/proc`; scheduled workers use
  systemd timers.
- **Boundary:** this is protection against agent mistakes, not against a
  determined attacker. A write hidden in `python -c` or `eval` can pass. The owner
  can bypass git hooks with `--no-verify` in their own terminal.

## License

MIT. See [LICENSE](LICENSE).
