"""Контур авто-приёмки: коммит файла очереди перед приёмкой."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from harness_kit import auto, cycle, policy, verify
from harness_kit import review as rg

CARD = """## TASK-12 — справочник статусов
- Файлы: `src/statuses.py`, `tests/test_statuses.py`
"""

SPEC = """# TASK-12 — спека

## Критерии приёмки
- Статус IN_PROGRESS доступен.

## Открытые вопросы
- Нет.
"""

QUEUE = "docs/tasks/QUEUE.md"
QUEUE_MESSAGE = "docs: очередь карточек"


def verifier(tmp_path: Path, stage: str) -> Path:
    expected = [question.expected for question in verify.questions(stage)]
    path = tmp_path / f"verifier-{stage}.py"
    body = [
        "import json",
        f"expected = {expected!r}",
        "answers = [{'q': i, 'answer': expected[i - 1], 'evidence': 'x:1'} for i in range(1, len(expected) + 1)]",
        "print(json.dumps({'answers': answers, 'fixes': []}))",
    ]
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path


def harness(
    tmp_path: Path,
    command: list[str],
    *,
    queue_file: str | None = QUEUE,
    queue_message: str = QUEUE_MESSAGE,
) -> str:
    queue = ""
    if queue_file is not None:
        queue = f'queue_file = "{queue_file}"\nqueue_message = "{queue_message}"\n'
    return f"""[project]
name = "demo"
level = "strict"
[branches]
main = "main"
worker = "card/<ID>"
[review]
reviewer = "demo-reviewer"
card_id = 'TASK-\\d+'
cards_glob = "docs/tasks/*.md"
always_allowed = ["tests/", "docs/tasks/"]
code_paths = '^(src|tests)/'
[cycle]
root = "docs/cycle"
auto = true
{queue}[verify]
command = {json.dumps(command)}
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@t")
    git(root, "config", "user.name", "t")
    (root / "docs" / "tasks").mkdir(parents=True)
    (root / "docs" / "tasks" / "TASKS.md").write_text(CARD, encoding="utf-8")
    (root / QUEUE).write_text("# очередь\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def load(repo: Path) -> tuple[rg.Rules, policy.Policy]:
    pol = policy.load(repo / "harness.toml")
    return rg.rules_from(pol), pol


def prepare(
    repo: Path, tmp_path: Path, command: list[str], *, queue_file: str | None = QUEUE, code: bool = True
) -> tuple[rg.Rules, policy.Policy, Path]:
    """harness.toml в main и рабочее дерево карточки со спекой, планом и (по флагу) кодом."""
    (repo / "harness.toml").write_text(harness(tmp_path, command, queue_file=queue_file), encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-q", "-m", "init: harness")
    tree = repo / ".worktrees" / "task-12"
    git(repo, "worktree", "add", "-q", "-b", "card/task-12", str(tree))
    git(tree, "config", "user.email", "t@t")
    git(tree, "config", "user.name", "t")
    folder = tree / "docs/cycle/TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    if code:
        (tree / "src").mkdir()
        (tree / "tests").mkdir()
        (tree / "src" / "statuses.py").write_text("STATUSES = ['IN_PROGRESS']\n", encoding="utf-8")
        (tree / "tests" / "test_statuses.py").write_text("def test():\n    assert True\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "TASK-12: spec, plan и код")
    rules, pol = load(repo)
    return rules, pol, tree


def submit_design(
    repo: Path, tmp_path: Path, command: list[str], *, queue_file: str | None = QUEUE
) -> tuple[rg.Rules, policy.Policy, Path]:
    rules, pol, tree = prepare(repo, tmp_path, command, queue_file=queue_file, code=False)
    auto.submit(tree, "TASK-12", rules, pol)
    return rules, pol, tree


def submit_result(
    repo: Path, tmp_path: Path, command: list[str], *, queue_file: str | None = QUEUE
) -> tuple[rg.Rules, policy.Policy, Path]:
    rules, pol, tree = prepare(repo, tmp_path, command, queue_file=queue_file)
    cycle.approve_auto(tree, "TASK-12", rules, verifier=command, evidence="auto/TASK-12/1-design")
    auto.submit(tree, "TASK-12", rules, pol)
    return rules, pol, tree


def test_queue_committed_and_design_accepted(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, verify.DESIGN)
    rules, pol, _tree = submit_design(repo, tmp_path, ["python3", str(script)])
    (repo / QUEUE).write_text("# очередь: изменено\n", encoding="utf-8")
    (repo / "notes.txt").write_text("неотслеживаемый\n", encoding="utf-8")
    out = auto.command(repo, rules, pol)
    assert "очередь: закоммичена" in out
    assert "design принят" in out
    assert git(repo, "log", "-1", "--format=%s").strip() == QUEUE_MESSAGE
    assert git(repo, "status", "--porcelain", "--untracked-files=no").strip() == ""
    assert not rg.request_path(repo, "TASK-12").exists()


def test_foreign_dirty_change_waits_main(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, verify.RESULT)
    rules, pol, _tree = submit_result(repo, tmp_path, ["python3", str(script)])
    (repo / QUEUE).write_text("# очередь: изменено\n", encoding="utf-8")
    harness_toml = repo / "harness.toml"
    harness_toml.write_text(harness_toml.read_text(encoding="utf-8") + "\n# dirty\n", encoding="utf-8")
    out = auto.command(repo, rules, pol)
    assert "очередь" not in out
    assert "ждёт main" in out
    assert git(repo, "log", "-1", "--format=%s").strip() != QUEUE_MESSAGE
    assert rg.request_path(repo, "TASK-12").exists()


def test_queue_file_unset_keeps_previous_behavior(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, verify.RESULT)
    rules, pol, _tree = submit_result(repo, tmp_path, ["python3", str(script)], queue_file=None)
    (repo / QUEUE).write_text("# очередь: изменено\n", encoding="utf-8")
    out = auto.command(repo, rules, pol)
    assert "очередь" not in out
    assert "ждёт main" in out
    assert git(repo, "log", "-1", "--format=%s").strip() != QUEUE_MESSAGE
    assert rg.request_path(repo, "TASK-12").exists()


def test_commit_hook_failure_keeps_request(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, verify.RESULT)
    rules, pol, _tree = submit_result(repo, tmp_path, ["python3", str(script)])
    hook = repo / ".git" / "hooks" / "commit-msg"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    (repo / QUEUE).write_text("# очередь: изменено\n", encoding="utf-8")
    out = auto.command(repo, rules, pol)
    assert "очередь: коммит не удался" in out
    assert rg.request_path(repo, "TASK-12").exists()


def test_other_branch_no_queue_commit(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, verify.DESIGN)
    rules, pol, _tree = submit_design(repo, tmp_path, ["python3", str(script)])
    (repo / QUEUE).write_text("# очередь: изменено\n", encoding="utf-8")
    git(repo, "switch", "-q", "-c", "other")
    out = auto.command(repo, rules, pol)
    assert "очередь" not in out
    assert git(repo, "log", "-1", "--format=%s").strip() != QUEUE_MESSAGE
    assert (repo / QUEUE).read_text(encoding="utf-8") == "# очередь: изменено\n"


def test_cycle_parsing(repo: Path, tmp_path: Path) -> None:
    (repo / "harness.toml").write_text(harness(tmp_path, ["python3", "-c", "pass"]), encoding="utf-8")
    rules, _pol = load(repo)
    assert rules.cycle is not None
    assert rules.cycle.queue_file == QUEUE
    assert rules.cycle.queue_message == QUEUE_MESSAGE


@pytest.mark.parametrize(
    ("queue_file", "queue_message"),
    [("/tmp/QUEUE.md", QUEUE_MESSAGE), ("docs/../QUEUE.md", QUEUE_MESSAGE), (QUEUE, "")],
)
def test_cycle_queue_keys_rejected(
    repo: Path, tmp_path: Path, queue_file: str, queue_message: str
) -> None:
    (repo / "harness.toml").write_text(
        harness(tmp_path, ["python3", "-c", "pass"], queue_file=queue_file, queue_message=queue_message),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit):
        load(repo)
