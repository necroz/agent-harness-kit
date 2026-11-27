# Security policy

## Supported versions

The project is at `0.1.x`. Security fixes go to the latest release on `main`.

## Report a vulnerability

Report privately through GitHub Security Advisories:

https://github.com/necroz/agent-harness-kit/security/advisories/new

Do not open a public issue for a vulnerability.

Please include:

- the affected version or commit;
- the agent and its version (ZCode, Claude Code, Codex or OpenCode);
- a minimal `harness.toml` and the command or event that bypasses the guard;
- what you expected and what happened.

I answer on a best-effort basis. There is no bug bounty.

## Threat model

The kit is a guardrail for coding agents. It reduces the chance that an agent
takes a destructive or dishonest action. It is **not** a security boundary
against a determined attacker.

- A command can hide a write inside `python -c`, `eval` or a similar construct.
  The guard does not execute or fully parse shell code.
- The owner can always bypass git hooks with `git commit --no-verify` in their own
  terminal. That is intentional: the owner is the root of trust.
- The terminal check and the systemd timers are Linux-only. A worker started by
  hand in a terminal without `HARNESS_ROLE=worker` gets the owner role.
- Approval records live in the git directory. A fresh clone needs a new approval;
  this is a protection against stale copies, not a signature scheme.

The full boundary is described in the [reference](docs/reference.md#boundary).

## Secrets

The pre-commit hook scans the index for secrets on every commit. It checks
configured secret files, known key formats and gitleaks findings when gitleaks is
installed. A line with the `gitleaks:allow` marker is skipped.

If you find a secret in the repository history, report it privately. Do not open a
public issue with the value.
