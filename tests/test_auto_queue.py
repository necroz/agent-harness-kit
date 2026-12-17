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


def add_card(
    repo: Path,
    rules: rg.Rules,
    pol: policy.Policy,
    card: str,
    *,
    deps: str = "",
    result: bool = False,
    command: list[str] | None = None,
) -> Path:
    """Вторая карточка: текст в main, дерево со спекой и планом; result — с кодом и приёмкой design."""
    num = card.split("-")[1]
    dep_line = f"- Зависимости: {deps}.\n" if deps else ""
    text = f"## {card} — карточка {num}\n- Файлы: `src/mod{num}.py`, `tests/test_mod{num}.py`\n{dep_line}"
    tasks = repo / "docs" / "tasks" / "TASKS.md"
    tasks.write_text(tasks.read_text(encoding="utf-8") + "\n" + text, encoding="utf-8")
    git(repo, "add", "docs/tasks/TASKS.md")
    git(repo, "commit", "-q", "-m", f"docs: карточка {card}")
    tree = repo / ".worktrees" / card.lower()
    git(repo, "worktree", "add", "-q", "-b", f"card/{card.lower()}", str(tree))
    git(tree, "config", "user.email", "t@t")
    git(tree, "config", "user.name", "t")
    folder = tree / "docs/cycle" / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC.replace("TASK-12", card), encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    if result:
        (tree / "src").mkdir()
        (tree / "tests").mkdir()
        (tree / "src" / f"mod{num}.py").write_text("VALUE = 1\n", encoding="utf-8")
        (tree / "tests" / f"test_mod{num}.py").write_text("def test():\n    assert True\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", f"{card}: спека, план" + (" и код" if result else ""))
    if result:
        cycle.approve_auto(tree, card, rules, verifier=command or [], evidence=f"auto/{card}/1-design")
    auto.submit(tree, card, rules, pol)
    return tree


def test_wait_main_does_not_consume_card_slot(repo: Path, tmp_path: Path) -> None:
    """Грязный main держит result-заявку, но design за ней получает ход при max_cards=1."""
    script = verifier(tmp_path, verify.DESIGN)
    rules, pol, _tree = submit_result(repo, tmp_path, ["python3", str(script)])
    add_card(repo, rules, pol, "TASK-13")
    harness_toml = repo / "harness.toml"
    harness_toml.write_text(harness_toml.read_text(encoding="utf-8") + "\n# dirty\n", encoding="utf-8")
    out = auto.command(repo, rules, pol)
    assert "ждёт main" in out
    assert "TASK-13: design принят автоматически" in out
    assert rg.request_path(repo, "TASK-12").exists()
    assert not rg.request_path(repo, "TASK-13").exists()


def test_wait_main_names_dirty_files(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, verify.RESULT)
    rules, pol, _tree = submit_result(repo, tmp_path, ["python3", str(script)])
    harness_toml = repo / "harness.toml"
    harness_toml.write_text(harness_toml.read_text(encoding="utf-8") + "\n# dirty\n", encoding="utf-8")
    out = auto.command(repo, rules, pol)
    assert "ждёт main" in out
    assert "harness.toml" in out


def test_wait_main_names_branch(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, verify.RESULT)
    rules, pol, _tree = submit_result(repo, tmp_path, ["python3", str(script)])
    git(repo, "switch", "-q", "-c", "other")
    out = auto.command(repo, rules, pol)
    assert "ждёт main" in out
    assert "other" in out


def test_wait_main_names_untracked_files_that_block_merge(repo: Path, tmp_path: Path) -> None:
    """Неотслеженный каркас в корне мешает fast-forward: заявка ждёт без гейтов и называет файлы."""
    script = verifier(tmp_path, verify.RESULT)
    rules, pol, tree = submit_result(repo, tmp_path, ["python3", str(script)])
    skeleton = repo / "docs/cycle/TASK-12"
    skeleton.mkdir(parents=True)
    (skeleton / "spec.md").write_text("каркас из cycle draft\n", encoding="utf-8")
    main_before = git(repo, "rev-parse", "main")
    out = auto.command(repo, rules, pol)
    assert "ждёт main" in out
    assert "docs/cycle/TASK-12/spec.md" in out
    assert git(repo, "rev-parse", "main") == main_before
    assert rg.request_path(repo, "TASK-12").exists()
    assert not list((pol.auto_dir / "TASK-12").glob("*-result"))  # до гейтов и приёмщика дело не дошло
    assert "docs/cycle/TASK-12/spec.md" in cycle.status(tree, "TASK-12", rules, pol)
    (skeleton / "spec.md").unlink()
    assert "результат принят" in auto.command(repo, rules, pol)


def test_failed_fast_forward_names_git_error(repo: Path, tmp_path: Path) -> None:
    """Fast-forward в main упал по другой причине: ошибка git — в сообщении, попытка посчитана."""
    script = verifier(tmp_path, verify.RESULT)
    rules, pol, _tree = submit_result(repo, tmp_path, ["python3", str(script)])
    (repo / ".git" / "index.lock").write_text("", encoding="utf-8")
    out = auto.command(repo, rules, pol)
    assert "main не продвинулся" in out
    assert "index.lock" in out
    assert "попытка 2" in out
    assert rg.request_path(repo, "TASK-12").exists()


def test_failed_fast_forward_holds_after_attempt_limit(repo: Path, tmp_path: Path) -> None:
    """Fast-forward падает на последней попытке: карточка ждёт владельца, причина — в отметке."""
    script = verifier(tmp_path, verify.RESULT)
    rules, pol, _tree = submit_result(repo, tmp_path, ["python3", str(script)])
    path = rg.request_path(repo, "TASK-12")
    request = rg.read_record(path)
    assert request is not None
    request["attempt"] = 3  # [verify] max_attempts = 3 по умолчанию
    rg.write_record(path, request)
    (repo / ".git" / "index.lock").write_text("", encoding="utf-8")
    out = auto.command(repo, rules, pol)
    assert "лимит попыток" in out
    assert "index.lock" in out
    assert not path.exists()
    hold = rg.read_record(repo / ".git/harness/holds/TASK-12.json")
    assert hold is not None
    assert "index.lock" in str(hold["note"])


def test_chain_wait_does_not_consume_card_slot(repo: Path, tmp_path: Path) -> None:
    """Неготовая цепочка не занимает слот: design с той же зависимостью получает ход."""
    script = verifier(tmp_path, verify.DESIGN)
    rules, pol, tree = submit_result(repo, tmp_path, ["python3", str(script)])
    git(repo, "worktree", "remove", str(tree))
    rg.request_path(repo, "TASK-12").unlink()
    add_card(repo, rules, pol, "TASK-13", deps="TASK-12", result=True, command=["python3", str(script)])
    add_card(repo, rules, pol, "TASK-14", deps="TASK-12")
    out = auto.command(repo, rules, pol)
    assert "TASK-13: цепочка не готова: TASK-12" in out
    assert "TASK-14: design принят автоматически" in out
    assert rg.request_path(repo, "TASK-13").exists()


def test_held_card_does_not_consume_card_slot(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, verify.DESIGN)
    rules, pol, _tree = submit_result(repo, tmp_path, ["python3", str(script)])
    cycle.hold(repo, ["TASK-12"], rules)
    add_card(repo, rules, pol, "TASK-13")
    out = auto.command(repo, rules, pol)
    assert "TASK-12: на приёмке у владельца — пропуск" in out
    assert "TASK-13: design принят автоматически" in out


def test_missing_tree_does_not_consume_card_slot(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, verify.DESIGN)
    rules, pol, tree = submit_result(repo, tmp_path, ["python3", str(script)])
    git(repo, "worktree", "remove", str(tree))
    add_card(repo, rules, pol, "TASK-13")
    out = auto.command(repo, rules, pol)
    assert "TASK-12: нет рабочего дерева — заявка ждёт" in out
    assert "TASK-13: design принят автоматически" in out


def test_design_runs_while_result_gates_block_and_both_are_singletons(repo, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    # Добавление соседней карточки не должно менять пробелы в принятой TASK-12.
    (repo / "docs/tasks/TASKS.md").write_text(CARD + "## Другие карточки\n")
    git(repo, "commit", "-qam", "разделитель")
    script = verifier(tmp_path, verify.RESULT)
    rules, pol, _ = submit_result(repo, tmp_path, ["python3", str(script)])
    tree = add_card(repo, rules, pol, "TASK-13")
    add_card(repo, rules, pol, "TASK-14")
    entered, finish = Event(), Event()
    original = verify.run

    def slow_gate(*args):
        entered.set()
        assert finish.wait(15)
        return []

    def check(root, packet, settings, check_rules, stage):
        if stage == verify.DESIGN:
            import dataclasses

            assert "пропущен" in auto.command(repo, rules, pol, stage=verify.DESIGN)
            settings = dataclasses.replace(settings, command=("python3", str(verifier(tmp_path, stage))))
        return original(root, packet, settings, check_rules, stage)

    monkeypatch.setattr(auto.gates, "run_all", slow_gate)
    monkeypatch.setattr(verify, "run", check)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(auto.command, repo, rules, pol, stage=verify.RESULT)
        try:
            assert entered.wait(3), future.result(timeout=1)
            assert "пропущен" in auto.command(repo, rules, pol, stage=verify.RESULT)
            assert "пропущен" in auto.command(repo, rules, pol)
            head = git(repo, "rev-parse", "HEAD")
            (repo / QUEUE).write_text("# обновление этапов\n")
            assert "TASK-13: design принят" in auto.command(repo, rules, pol, stage=verify.DESIGN)
            assert not future.done()
            assert rg.approval_path(tree, "TASK-13").is_file()
            assert rg.request_path(repo, "TASK-14").is_file()
            assert git(repo, "rev-parse", "HEAD") == head
        finally:
            finish.set()
        assert "результат принят" in future.result(timeout=10)
    assert not rg.request_path(repo, "TASK-12").exists()
    assert (repo / QUEUE).read_text() == "# обновление этапов\n"


def test_auto_stage_cli_filter_and_worker_lock(repo, tmp_path, monkeypatch, capsys):
    from harness_kit import cli

    script = verifier(tmp_path, verify.DESIGN)
    rules, pol, _ = submit_result(repo, tmp_path, ["python3", str(script)])
    add_card(repo, rules, pol, "TASK-13")
    monkeypatch.chdir(repo)
    for stage, card, other in [("design", "TASK-13", "TASK-12"), ("result", "TASK-12", "TASK-13")]:
        assert cli.main(["cycle", "auto", "--stage", stage, "--dry-run"]) == 0
        out = capsys.readouterr().out
        assert card in out and other not in out
        with auto._locked(repo) as locked:
            assert locked
            assert "пропущен" in auto.command(repo, rules, pol, stage=stage)
    assert rg.request_path(repo, "TASK-12").exists() and rg.request_path(repo, "TASK-13").exists()


def test_submit_releases_lease_and_result_accepts_without_wait(repo, tmp_path):
    from harness_kit import claims

    script = verifier(tmp_path, verify.RESULT)
    rules, pol, tree = prepare(repo, tmp_path, ["python3", str(script)])
    cycle.approve_auto(tree, "TASK-12", rules, verifier=["python3", str(script)], evidence="auto/TASK-12/1-design")
    claims.claim(repo, "TASK-12", rules, pol, session="s1")
    out = auto.submit(tree, "TASK-12", rules, pol, session="s1")
    assert "аренда снята" in out
    assert not claims.claim_path(repo, "TASK-12").exists()
    assert "TASK-12: результат принят" in auto.command(repo, rules, pol)
