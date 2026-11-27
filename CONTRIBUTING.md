# Contributing

Thanks for taking a look. This project is a small, dependency-free Python kit.
Bug reports, reproducible evals, documentation fixes and code changes are welcome.

## Requirements

- Python 3.11 or newer.
- git.
- Linux for the full test suite: owner detection reads `/proc`, and scheduled
  workers use systemd.

## Set up

```bash
git clone https://github.com/necroz/agent-harness-kit.git
cd agent-harness-kit
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -e ".[dev]"
```

The editable install keeps `templates/` next to the package, so `harness-kit init`
works from the clone.

## Check your change

```bash
python3 -m pytest -q      # 1059 tests
ruff check .              # lint
```

Both commands must pass before you open a pull request. The CI runs the same
checks on Python 3.11, 3.12, 3.13 and 3.14.

## Layout

| Path | What lives there |
|---|---|
| `harness_kit/` | the package: guard, policy, git hooks, cycle, review, worker, evals |
| `templates/` | files written into a project by `init` and `install` |
| `tests/` | pytest suite; tests build real git repositories in temporary directories |
| `evals/` | model-behavior cases, fixtures and rubrics |
| `examples/harness.toml` | the commented policy example |
| `bin/harness-kit` | launcher for an uninstalled clone |

## Code style

- Use only the Python standard library. Do not add a runtime dependency.
- Keep the code compatible with Python 3.11. In particular, do not put a backslash
  inside an f-string expression.
- Match the surrounding code. Comments and docstrings are in Russian; keep the
  same language in the files you edit. New documentation may be in English or
  Russian.
- Prefer small functions with one purpose. The guard rules are separate functions;
  a new rule is one more function in the rule list.
- Run `ruff check .`; the project uses the rules from `pyproject.toml`.

## Tests

- Add a regression test for every behavior change. A bug fix starts with a test
  that fails before the fix.
- Use temporary directories and real `git` commands, as the existing tests do.
  Do not touch the network or the user's home directory.
- A test that depends on the environment must clear or set the variable it needs.
  For example, `CLAUDE_PROJECT_DIR` is set inside a ZCode session.
- Keep test names descriptive: `test_<behavior>_<condition>`.

## Commit messages

Use a short imperative subject with a prefix:

```
feat: add memory kind for risks
fix: keep the worker role after a restart
docs: describe chain acceptance
test: cover a denied push
```

Russian or English is fine; the existing history is mostly Russian. One commit is
one topic.

## Pull requests

1. Fork the repository and create a branch from `main`.
2. Make the change and add tests.
3. Run `pytest` and `ruff check .`.
4. Update the documentation when behavior or settings change.
5. Open a pull request. Describe what changed, why, and what you ran.

Do not include secrets, tokens or personal paths in a pull request. The
pre-commit secret check will stop a real key, but it cannot catch everything.

## Security

Do not report a vulnerability in a public issue. Follow [SECURITY.md](SECURITY.md).
