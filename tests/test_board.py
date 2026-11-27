"""Доска владельца: cycle show и cycle queue читают рабочее дерево карточки."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from harness_kit import board, cli, cycle, policy
from harness_kit import review as rg


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


HARNESS = """[project]
name = "demo"
level = "strict"
[branches]
main = "main"
worker = "{worker}"
[review]
reviewer = "demo-reviewer"
card_id = 'TASK-\\d+'
cards_glob = "docs/tasks/*.md"
code_paths = '^(src|tests)/'
[cycle]
root = "docs/cycle"
auto = true
owner_session_approves = true
"""

CARDS = """# Карточки

## TASK-12 — справочник статусов
- Файлы: `src/statuses.py`

## TASK-13 — другое
- Файлы: `src/other.py`

## TASK-14 — третье
- Файлы: `src/third.py`
"""

SPEC = """# TASK-12 — спека

## Критерии приёмки
- [ ] статус IN_PROGRESS есть в справочнике
- [ ] тест на новый статус

## Ограничения
- без миграций
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path, "card/<ID>")


def make_repo(tmp_path: Path, worker: str) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@t")
    git(root, "config", "user.name", "Владелец")
    (root / "docs" / "tasks").mkdir(parents=True)
    (root / "docs" / "tasks" / "TASKS.md").write_text(CARDS, encoding="utf-8")
    (root / "harness.toml").write_text(HARNESS.format(worker=worker), encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def load(repo: Path) -> tuple[rg.Rules, policy.Policy]:
    pol = policy.load(repo / "harness.toml")
    return rg.rules_from(pol), pol


def card_tree(repo: Path, card: str, *, spec: str = SPEC) -> Path:
    """Worktree карточки на ветке card/<id> с закоммиченными спекой и планом."""
    tree = repo / ".worktrees" / card.lower()
    git(repo, "worktree", "add", "-q", "-b", f"card/{card.lower()}", str(tree))
    folder = tree / "docs" / "cycle" / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(spec, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    git(tree, "add", "docs/cycle")
    git(tree, "commit", "-q", "-m", f"{card}: spec и plan")
    return tree


def stage_code(tree: Path) -> None:
    path = tree / "src" / "statuses.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("IN_PROGRESS = 1\n", encoding="utf-8")
    git(tree, "add", "src/statuses.py")


def write_verdict(tree: Path, card: str, verdict: str, fixes: list[str] | None = None) -> None:
    folder = rg.review_dir(tree)
    digest = rg.diff_hash(tree)
    record = {"diff_sha256": digest, "cards": [card], "verdict": verdict, "fixes": fixes or [], "answers": []}
    record["ts"] = "2026-11-16T10:00:00+00:00"
    (folder / f"{digest}.json").write_text(json.dumps(record), encoding="utf-8")


def ready_for_owner(repo: Path, card: str = "TASK-12") -> Path:
    """Спека принята, код в индексе, ревьюер дал approve."""
    tree = card_tree(repo, card)
    rules, _ = load(repo)
    cycle.approve(tree, [card], rules)
    stage_code(tree)
    (tree / "docs" / "cycle" / card / "report.md").write_text("Добавил статус IN_PROGRESS.\n", encoding="utf-8")
    write_verdict(tree, card, "approve")
    return tree


# --- show --------------------------------------------------------------------------


def test_show_reads_card_worktree_from_main_dir(repo: Path) -> None:
    ready_for_owner(repo)
    rules, pol = load(repo)
    text = board.show(repo, "TASK-12", rules, pol)
    assert text.splitlines()[0] == "TASK-12 — справочник статусов"
    assert "Рабочее дерево: .worktrees/task-12 (ветка card/task-12)" in text
    assert "TASK-12: Test — дифф принят" in text
    assert "- [ ] статус IN_PROGRESS есть в справочнике" in text
    assert "без миграций" not in text
    assert "Добавил статус IN_PROGRESS." in text
    assert "src/statuses.py" in text
    assert "TASK-12: spec и plan" in text
    assert "Ревью: approve (2026-11-16T10:00:00+00:00)" in text


def test_show_finds_worktree_by_branch_case_insensitive(repo: Path) -> None:
    tree = repo / ".worktrees" / "x"
    git(repo, "worktree", "add", "-q", "-b", "card/TASK-12", str(tree))
    rules, pol = load(repo)
    assert "Рабочее дерево: .worktrees/x (ветка card/TASK-12)" in board.show(repo, "TASK-12", rules, pol)


def test_show_lists_review_fixes(repo: Path) -> None:
    tree = card_tree(repo, "TASK-12")
    rules, pol = load(repo)
    cycle.approve(tree, ["TASK-12"], rules)
    stage_code(tree)
    write_verdict(tree, "TASK-12", "fix", ["добавить тест"])
    assert "Ревью: fix (2026-11-16T10:00:00+00:00): добавить тест" in board.show(repo, "TASK-12", rules, pol)


def test_show_reports_last_verdict_of_older_diff(repo: Path) -> None:
    tree = card_tree(repo, "TASK-12")
    rules, pol = load(repo)
    stage_code(tree)
    rg.write_verdict(tree, ["TASK-12"], rg.Review("fix", (), ("добавить тест",)))
    rg.write_verdict(tree, ["TASK-12"], rg.Review("fix", (), ("добавить тест",)))
    (tree / "src" / "statuses.py").write_text("IN_PROGRESS = 2\n", encoding="utf-8")
    git(tree, "add", "src/statuses.py")
    text = board.show(repo, "TASK-12", rules, pol)
    assert "Ревью: нет для текущего диффа; последнее — escalate (" in text


def test_show_without_worktree_reports_missing_parts(repo: Path) -> None:
    rules, pol = load(repo)
    text = board.show(repo, "TASK-13", rules, pol)
    assert "Рабочее дерево: нет (ветка card/task-13 не найдена)" in text
    assert "TASK-13: Design — нет спеки или плана" in text
    assert "Критерии приёмки: спеки нет" in text
    assert "Сводка: report.md нет" in text
    assert "Изменения в индексе: нет" in text
    assert "Ревью: нет" in text


def test_show_spec_without_criteria_section(repo: Path) -> None:
    card_tree(repo, "TASK-12", spec="# спека\n\nтекст\n")
    rules, pol = load(repo)
    assert "Критерии приёмки: раздела нет в docs/cycle/TASK-12/spec.md" in board.show(repo, "TASK-12", rules, pol)


def test_show_marks_hold(repo: Path) -> None:
    ready_for_owner(repo)
    rules, pol = load(repo)
    cycle.hold(repo, ["TASK-12"], rules)
    assert "TASK-12: на приёмке у владельца с " in board.show(repo, "TASK-12", rules, pol)


def test_show_single_branch_project_uses_main_dir(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, "worker")
    rules, pol = load(repo)
    assert "Рабочее дерево: основной каталог" in board.show(repo, "TASK-12", rules, pol)


def test_show_unknown_card(repo: Path) -> None:
    rules, pol = load(repo)
    with pytest.raises(SystemExit, match="TASK-99"):
        board.show(repo, "TASK-99", rules, pol)


# --- queue -------------------------------------------------------------------------


def test_queue_lists_cards_waiting_for_owner(repo: Path) -> None:
    ready_for_owner(repo, "TASK-12")
    card_tree(repo, "TASK-13")
    tree = card_tree(repo, "TASK-14")
    rules, pol = load(repo)
    cycle.approve(tree, ["TASK-14"], rules)
    text = board.queue(repo, rules, pol)
    assert "TASK-12 — справочник статусов\n  ждёт: приёмка кода" in text
    assert "TASK-13 — другое\n  ждёт: приёмка спеки и плана" in text
    assert "TASK-14" not in text.split("В работе у воркера:")[0]
    assert "В работе у воркера: TASK-14" in text


def test_queue_skips_unreviewed_code_before_acceptance(repo: Path) -> None:
    tree = card_tree(repo, "TASK-12")
    stage_code(tree)
    rules, pol = load(repo)
    assert board.queue(repo, rules, pol) == "Карточек, которые ждут владельца, нет.\n\nВ работе у воркера: TASK-12"
    write_verdict(tree, "TASK-12", "approve")
    assert "TASK-12 — справочник статусов\n  ждёт: решение владельца: спека, план и код" in board.queue(
        repo, rules, pol
    )


QUESTION_SPEC = (
    SPEC
    + """
## Открытые вопросы

1. **Формат статуса.** Карточка не задаёт регистр.
   - а) `IN_PROGRESS`. **Рекомендую:** как остальные статусы.
   - б) `in_progress`.
"""
)


def test_queue_puts_questions_first_with_options(repo: Path) -> None:
    ready_for_owner(repo, "TASK-12")
    card_tree(repo, "TASK-13", spec=QUESTION_SPEC)
    rules, pol = load(repo)
    text = board.queue(repo, rules, pol)
    assert text.startswith(
        "Ответьте на вопросы:\n\n"
        "TASK-13 — другое\n"
        "  ждёт: ответы на вопросы\n"
        "  1. **Формат статуса.** Карточка не задаёт регистр.\n"
        "     а) `IN_PROGRESS`. **Рекомендую:** как остальные статусы.\n"
        "     б) `in_progress`.\n"
        "  Ответ: «ответ по TASK-13: 1а» — так рекомендует воркер.\n\n"
        "Ждут решения:\n\n"
        "TASK-12 — справочник статусов\n  ждёт: приёмка кода"
    )


def test_queue_answered_questions_wait_for_design(repo: Path) -> None:
    card_tree(repo, "TASK-13", spec=QUESTION_SPEC + "\n## Ответы владельца\n\n2026-11-17: «1а»\n")
    rules, pol = load(repo)
    text = board.queue(repo, rules, pol)
    assert "Ответьте на вопросы" not in text and "ждёт: приёмка спеки и плана" in text


def test_show_renders_open_questions(repo: Path) -> None:
    card_tree(repo, "TASK-13", spec=QUESTION_SPEC)
    rules, pol = load(repo)
    text = board.show(repo, "TASK-13", rules, pol)
    assert "TASK-13: Design — вопросы владельцу (1)." in text
    assert "Вопросы владельцу (docs/cycle/TASK-13/spec.md):\n1. **Формат статуса.**" in text
    assert "Ответ: «ответ по TASK-13: 1а» — так рекомендует воркер." in text


def test_show_without_questions(repo: Path) -> None:
    ready_for_owner(repo)
    rules, pol = load(repo)
    assert "Вопросы владельцу: нет" in board.show(repo, "TASK-12", rules, pol)


BLOCKER = """# TASK-12 — блокер

## Открытые вопросы

1. **Критерий против тела функций.** Ревью: fix.
   - а) Принять по существу. **Рекомендую:** логики не дублируется.
   - б) Сжать докстринги.
"""


def test_queue_shows_blocker_question_and_options(repo: Path) -> None:
    tree = card_tree(repo, "TASK-12")
    rules, pol = load(repo)
    cycle.approve(tree, ["TASK-12"], rules)
    stage_code(tree)
    write_verdict(tree, "TASK-12", "fix", ["критерий 16"])
    (tree / "docs/cycle/TASK-12/blocker.md").write_text(BLOCKER, encoding="utf-8")
    text = board.queue(repo, rules, pol)
    assert text.startswith(
        "Ответьте на вопросы:\n\n"
        "TASK-12 — справочник статусов\n"
        "  ждёт: блокер, решение владельца\n"
        "  1. **Критерий против тела функций.** Ревью: fix.\n"
        "     а) Принять по существу. **Рекомендую:** логики не дублируется.\n"
        "     б) Сжать докстринги.\n"
        "  Ответ: «ответ по TASK-12: 1а» — так рекомендует воркер."
    )


def test_queue_escalate_without_blocker_file_asks_worker_to_describe(repo: Path) -> None:
    tree = card_tree(repo, "TASK-12")
    rules, pol = load(repo)
    cycle.approve(tree, ["TASK-12"], rules)
    stage_code(tree)
    write_verdict(tree, "TASK-12", "escalate")
    text = board.queue(repo, rules, pol)
    assert text.startswith("Ждут решения:")
    assert "  Блокер не описан: нет docs/cycle/TASK-12/blocker.md." in text


def test_show_renders_blocker(repo: Path) -> None:
    tree = card_tree(repo, "TASK-12")
    (tree / "docs/cycle/TASK-12/blocker.md").write_text(BLOCKER, encoding="utf-8")
    rules, pol = load(repo)
    text = board.show(repo, "TASK-12", rules, pol)
    assert "Блокер (docs/cycle/TASK-12/blocker.md):\n1. **Критерий против тела функций.**" in text


def test_show_without_blocker(repo: Path) -> None:
    card_tree(repo, "TASK-12")
    rules, pol = load(repo)
    assert "Блокер: нет" in board.show(repo, "TASK-12", rules, pol)


def test_queue_reports_blocked_and_held(repo: Path) -> None:
    tree = card_tree(repo, "TASK-12")
    rules, pol = load(repo)
    cycle.approve(tree, ["TASK-12"], rules)
    stage_code(tree)
    write_verdict(tree, "TASK-12", "escalate")
    cycle.hold(repo, ["TASK-13"], rules)
    text = board.queue(repo, rules, pol)
    assert "TASK-12 — справочник статусов\n  ждёт: блокер, решение владельца" in text
    assert "TASK-13 — другое\n  ждёт: на приёмке, приёмку надо закончить" in text


def test_queue_after_rejection_fix_waits_for_owner(repo: Path) -> None:
    tree = card_tree(repo, "TASK-12")
    rules, pol = load(repo)
    cycle.reject(tree, "TASK-12", "мало тестов", rules)
    (tree / "docs/cycle/TASK-12/plan.md").write_text("# план 2\n", encoding="utf-8")
    git(tree, "commit", "-q", "-am", "TASK-12: план после отказа")
    text = board.queue(repo, rules, pol)
    assert "ждёт: решение владельца: спека, план и код" in text
    assert "мало тестов" in text


def test_queue_empty(repo: Path) -> None:
    rules, pol = load(repo)
    assert board.queue(repo, rules, pol) == "Карточек, которые ждут владельца, нет."


def test_queue_ignores_foreign_branches(repo: Path) -> None:
    git(repo, "worktree", "add", "-q", "-b", "card/unknown", str(repo / ".worktrees" / "u"))
    git(repo, "worktree", "add", "-q", "-b", "feature", str(repo / ".worktrees" / "f"))
    rules, pol = load(repo)
    assert board.queue(repo, rules, pol) == "Карточек, которые ждут владельца, нет."


def test_queue_single_branch_project_reads_main_dir(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, "worker")
    folder = repo / "docs" / "cycle" / "TASK-13"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "TASK-13: spec и plan")
    rules, pol = load(repo)
    text = board.queue(repo, rules, pol)
    assert "TASK-13 — другое\n  ждёт: приёмка спеки и плана" in text
    assert "TASK-12" not in text


# --- chain -------------------------------------------------------------------------

CHAIN_CARDS = """# Карточки

## TASK-12 — база
- Файлы: `src/statuses.py`

## TASK-13 — середина
- Зависимости: TASK-12
- Файлы: `src/statuses.py`

## TASK-14 — хвост
- Зависимости: TASK-13
- Файлы: `src/statuses.py`
"""


def chain_repo(tmp_path: Path) -> Path:
    root = make_repo(tmp_path, "card/<ID>")
    (root / "docs" / "tasks" / "TASKS.md").write_text(CHAIN_CARDS, encoding="utf-8")
    git(root, "add", "docs/tasks/TASKS.md")
    git(root, "commit", "-q", "-m", "зависимости")
    return root


def chained_tree(repo: Path, card: str, base_card: str) -> Path:
    tree = repo / ".worktrees" / card.lower()
    git(repo, "worktree", "add", "-q", "-b", f"card/{card.lower()}", str(tree), f"card/{base_card.lower()}")
    folder = tree / "docs" / "cycle" / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    git(tree, "add", "docs/cycle")
    git(tree, "commit", "-q", "-m", f"{card}: spec и plan")
    return tree


def commit_code(tree: Path, card: str) -> None:
    path = tree / "src" / "statuses.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Код карточки отличается от кода базы: иначе на ветке-наследнице коммитить нечего.
    path.write_text(f"IN_PROGRESS = 1  # {card}\n", encoding="utf-8")
    git(tree, "add", "src/statuses.py")
    git(tree, "commit", "-q", "-m", f"{card}: код\n\nHarness-Stage: code")


def ready_chain(repo: Path) -> None:
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    tree13 = chained_tree(repo, "TASK-13", "TASK-12")
    commit_code(tree13, "TASK-13")
    tree14 = chained_tree(repo, "TASK-14", "TASK-13")
    commit_code(tree14, "TASK-14")


def test_queue_groups_chain(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    ready_chain(repo)
    rules, pol = load(repo)
    text = board.queue(repo, rules, pol)
    assert "Цепочка: TASK-12 → TASK-13 → TASK-14 — принять всю: прими TASK-14" in text
    assert text.count("Цепочка:") == 1


REVERSE_CHAIN_CARDS = """# Карточки

## TASK-13 — меньший номер
- Зависимости: TASK-20
- Файлы: `src/statuses.py`

## TASK-20 — больший номер
- Файлы: `src/statuses.py`
"""


def test_queue_groups_chain_with_reverse_numbers(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, "card/<ID>")
    (repo / "docs" / "tasks" / "TASKS.md").write_text(REVERSE_CHAIN_CARDS, encoding="utf-8")
    git(repo, "add", "docs/tasks/TASKS.md")
    git(repo, "commit", "-q", "-m", "зависимости")
    tree20 = card_tree(repo, "TASK-20")
    commit_code(tree20, "TASK-20")
    tree13 = chained_tree(repo, "TASK-13", "TASK-20")
    commit_code(tree13, "TASK-13")
    rules, pol = load(repo)
    text = board.queue(repo, rules, pol)
    assert "Цепочка: TASK-20 → TASK-13 — принять всю: прими TASK-13" in text
    assert text.count("Цепочка:") == 1
    assert text.index("TASK-20 — больший номер") < text.index("TASK-13 — меньший номер")


BRANCHED_CHAIN_CARDS = """# Карточки

## TASK-10 — база
- Файлы: `src/statuses.py`

## TASK-11 — ветка первая
- Зависимости: TASK-10
- Файлы: `src/statuses.py`

## TASK-12 — ветка вторая
- Зависимости: TASK-10
- Файлы: `src/statuses.py`
"""


def test_queue_groups_branched_chain_keeps_all_cards(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, "card/<ID>")
    (repo / "docs" / "tasks" / "TASKS.md").write_text(BRANCHED_CHAIN_CARDS, encoding="utf-8")
    git(repo, "add", "docs/tasks/TASKS.md")
    git(repo, "commit", "-q", "-m", "зависимости")
    tree10 = card_tree(repo, "TASK-10")
    commit_code(tree10, "TASK-10")
    tree11 = chained_tree(repo, "TASK-11", "TASK-10")
    commit_code(tree11, "TASK-11")
    tree12 = chained_tree(repo, "TASK-12", "TASK-10")
    commit_code(tree12, "TASK-12")
    rules, pol = load(repo)
    text = board.queue(repo, rules, pol)
    assert text.count("Цепочка:") == 1
    assert "Цепочка: TASK-10 → TASK-11 → TASK-12 — принять всю: прими TASK-12" in text
    assert "TASK-10 — база" in text
    assert "TASK-11 — ветка первая" in text
    assert "TASK-12 — ветка вторая" in text


def test_queue_single_card_unchanged(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    rules, pol = load(repo)
    text = board.queue(repo, rules, pol)
    assert "Цепочка:" not in text
    assert "TASK-12 — база" in text


def test_queue_questions_before_chains(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    ready_chain(repo)
    tree12 = repo / ".worktrees" / "task-12"
    spec = "# спека\n\n## Открытые вопросы\n1. Как?\n   - а) так\n"
    (tree12 / "docs" / "cycle" / "TASK-12" / "spec.md").write_text(spec, encoding="utf-8")
    git(tree12, "add", "docs/cycle")
    git(tree12, "commit", "-q", "-m", "TASK-12: вопрос")
    rules, pol = load(repo)
    text = board.queue(repo, rules, pol)
    assert text.index("Ответьте на вопросы") < text.index("Ждут решения")


def test_show_chain_lines(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    ready_chain(repo)
    rules, pol = load(repo)
    text = board.show(repo, "TASK-13", rules, pol)
    assert "Цепочка приёмки: TASK-12 → TASK-13" in text
    assert "Построены на ней: TASK-14" in text
    assert "База ветки: card/task-12" in text


def test_show_single_card_base_main(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    rules, pol = load(repo)
    text = board.show(repo, "TASK-12", rules, pol)
    assert "База ветки: main" in text
    assert "Цепочка приёмки:" not in text


def test_chain_view_full_chain(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    tree13 = chained_tree(repo, "TASK-13", "TASK-12")
    commit_code(tree13, "TASK-13")
    tree14 = chained_tree(repo, "TASK-14", "TASK-13")
    commit_code(tree14, "TASK-14")
    rules, pol = load(repo)
    text = board.chain_view(repo, "TASK-14", rules, pol)
    assert text.splitlines()[0] == "Цепочка приёмки TASK-14: TASK-12 → TASK-13 → TASK-14"
    assert "TASK-12: готова, база main" in text
    assert "TASK-13: готова, база card/task-12 актуальна" in text
    assert "TASK-14: готова, база card/task-13 актуальна" in text
    assert "Слияние: harness-kit cycle accept-chain TASK-14" in text


def test_chain_view_not_ready(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    chained_tree(repo, "TASK-13", "TASK-12")  # спека есть, кода нет
    rules, pol = load(repo)
    text = board.chain_view(repo, "TASK-13", rules, pol)
    assert "TASK-13: не готова" in text
    assert "принимать нельзя: цепочка не готова" in text


def test_chain_view_stale_base(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    tree13 = chained_tree(repo, "TASK-13", "TASK-12")
    commit_code(tree13, "TASK-13")
    (tree12 / "src" / "statuses.py").write_text("IN_PROGRESS = 2\n", encoding="utf-8")
    git(tree12, "add", "src/statuses.py")
    git(tree12, "commit", "-q", "-m", "TASK-12: правка\n\nHarness-Stage: code")
    rules, pol = load(repo)
    text = board.chain_view(repo, "TASK-13", rules, pol)
    assert "база card/task-12 устарела: нужно слияние базы" in text
    assert "Слияние: harness-kit cycle accept-chain TASK-13" in text  # устаревшая база не блокирует приёмку


def test_chain_view_held_ready_card_can_be_merged(tmp_path: Path) -> None:
    """Порядок приёмки из гида: hold, затем chain. Отметка владельца не делает карточку неготовой."""
    repo = chain_repo(tmp_path)
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    tree13 = chained_tree(repo, "TASK-13", "TASK-12")
    commit_code(tree13, "TASK-13")
    rules, pol = load(repo)
    cycle.hold(repo, ["TASK-12", "TASK-13"], rules)
    text = board.chain_view(repo, "TASK-13", rules, pol)
    assert "TASK-12: готова, на приёмке у владельца, база main" in text
    assert "TASK-13: готова, на приёмке у владельца, база card/task-12 актуальна" in text
    assert "Слияние: harness-kit cycle accept-chain TASK-13" in text
    assert "принимать нельзя" not in text


def test_chain_view_held_unready_card_blocks(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    chained_tree(repo, "TASK-13", "TASK-12")  # спека есть, кода нет
    rules, pol = load(repo)
    cycle.hold(repo, ["TASK-13"], rules)
    text = board.chain_view(repo, "TASK-13", rules, pol)
    assert "TASK-13: не готова, на приёмке у владельца:" in text
    assert "принимать нельзя: цепочка не готова" in text


def test_chain_view_lists_dependents(tmp_path: Path) -> None:
    repo = chain_repo(tmp_path)
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    chained_tree(repo, "TASK-13", "TASK-12")
    rules, pol = load(repo)
    text = board.chain_view(repo, "TASK-12", rules, pol)
    assert "Построены на ней: TASK-13" in text


# --- CLI ---------------------------------------------------------------------------


def test_cli_show_and_queue(repo: Path, monkeypatch, capsys) -> None:
    ready_for_owner(repo)
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "show", "TASK-12"]) == 0
    assert cli.main(["cycle", "queue"]) == 0
    out = capsys.readouterr().out
    assert "Рабочее дерево: .worktrees/task-12" in out and "ждёт: приёмка кода" in out


def test_cli_show_needs_one_card(repo: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "show"]) == 2
    assert cli.main(["cycle", "queue", "TASK-12"]) == 2


def test_cli_cycle_chain(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = chain_repo(tmp_path)
    tree12 = card_tree(repo, "TASK-12")
    commit_code(tree12, "TASK-12")
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "chain", "TASK-12"]) == 0
    assert "Цепочка приёмки TASK-12: TASK-12" in capsys.readouterr().out


def test_cli_cycle_chain_needs_one_card(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = chain_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "chain"]) == 2
    assert "одна карточка" in capsys.readouterr().err


def test_queue_shows_auto_wait(repo: Path) -> None:
    rules, pol = load(repo)
    request = {"card": "TASK-12", "stage": "design", "attempt": 1, "submitted_at": "2026-11-24T10:00:00+00:00"}
    rg.write_record(rg.request_path(repo, "TASK-12"), request)
    out = board.queue(repo, rules, pol)
    assert "Авто: ждут проверки:" in out
    assert "заявка design, попытка 1" in out


def test_queue_shows_auto_owner(repo: Path) -> None:
    rules, pol = load(repo)
    cycle.hold_auto(pol, "TASK-12", "авто: 3 попыток, нужен владелец")
    out = board.queue(repo, rules, pol)
    assert "Авто: ждут владельца:" in out
    assert "авто: 3 попыток" in out


def test_show_reports_auto_request_and_acceptance(repo: Path) -> None:
    rules, pol = load(repo)
    rg.write_record(rg.request_path(repo, "TASK-12"), {"card": "TASK-12", "stage": "result", "attempt": 2})
    rg.write_record(
        rg.acceptance_path(repo, "TASK-12"),
        {"card": "TASK-12", "accepted_at": "2026-11-24T10:05:00+00:00", "merge_sha": "a" * 40},
    )
    out = board.show(repo, "TASK-12", rules, pol)
    assert "Авто: включён" in out
    assert "заявка result, попытка 2" in out
    assert "принята 2026-11-24T10:05:00+00:00" in out


def test_chain_marks_auto(repo: Path) -> None:
    rules, pol = load(repo)
    rg.write_record(rg.request_path(repo, "TASK-12"), {"card": "TASK-12", "stage": "design", "attempt": 1})
    out = board.chain_view(repo, "TASK-12", rules, pol)
    assert "ждёт авто-приёмки" in out
