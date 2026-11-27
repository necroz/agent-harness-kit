"""Разработка и приёмка цепочки: cycle start и cycle accept-chain."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from harness_kit import chainflow, cycle, policy
from harness_kit import review as rg

HARNESS = """[project]
name = "demo"
[branches]
main = "main"
worker = "card/<ID>"
[review]
reviewer = "demo-reviewer"
card_id = 'TASK-\\d+'
cards_glob = "docs/tasks/*.md"
always_allowed = ["docs/"]
code_paths = '^(src|tests)/'
[cycle]
root = "docs/cycle"
"""

CARDS = """# Карточки

## TASK-12 — база
- Файлы: `src/a.py`

## TASK-13 — середина
- Зависимости: TASK-12
- Файлы: `src/b.py`

## TASK-20 — чужая
- Файлы: `src/b.py`
"""

SPEC = """# спека

## Критерии приёмки
- Готово.

## Открытые вопросы
- Нет.
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "docs" / "tasks").mkdir(parents=True)
    (tmp_path / "docs" / "tasks" / "TASKS.md").write_text(CARDS, encoding="utf-8")
    (tmp_path / "harness.toml").write_text(HARNESS, encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def load(repo: Path) -> tuple[rg.Rules, policy.Policy]:
    pol = policy.load(repo / "harness.toml")
    return rg.rules_from(pol), pol


def add_card(repo: Path, card: str, file: str, base: str = "main") -> Path:
    """Рабочее дерево карточки с закоммиченными спекой, планом и кодом."""
    tree = repo / ".worktrees" / card.lower()
    git(repo, "worktree", "add", "-q", "-b", f"card/{card.lower()}", str(tree), base)
    git(tree, "config", "user.email", "t@t")
    git(tree, "config", "user.name", "t")
    folder = tree / "docs" / "cycle" / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    target = tree / file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"VALUE = {card!r}\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", f"{card}: артефакты и код\n\nHarness-Stage: code")
    return tree


def bare_card(repo: Path, card: str, base: str = "main") -> Path:
    """Рабочее дерево карточки только со спекой и планом, без своего кода."""
    tree = repo / ".worktrees" / card.lower()
    git(repo, "worktree", "add", "-q", "-b", f"card/{card.lower()}", str(tree), base)
    folder = tree / "docs" / "cycle" / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", f"{card}: артефакты")
    return tree


def test_start_creates_worktree_from_dependency_branch(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    out = chainflow.start(repo, "TASK-13", rules, pol)
    tree = repo / ".worktrees" / "task-13"
    assert tree.is_dir()
    assert out.startswith("TASK-13: рабочее дерево")
    assert "база card/task-12" in out
    assert "VALUE = 'TASK-12'" in (tree / "src/a.py").read_text(encoding="utf-8")


def test_start_refuses_base_without_dependency(repo: Path) -> None:
    rules, pol = load(repo)
    cards = (repo / "docs/tasks/TASKS.md").read_text(encoding="utf-8")
    cards = cards.replace("- Зависимости: TASK-12", "- Зависимости: TASK-12, TASK-20")
    (repo / "docs/tasks/TASKS.md").write_text(cards, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "карточка 13 зависит от 12 и 20")
    add_card(repo, "TASK-12", "src/a.py")
    add_card(repo, "TASK-20", "src/c.py")
    # База — последняя зависимость с веткой: card/task-20. Ветка TASK-12 в неё не входит.
    with pytest.raises(SystemExit, match="база card/task-20 не содержит: TASK-12"):
        chainflow.start(repo, "TASK-13", rules, pol)


def test_start_refuses_existing_branch(repo: Path) -> None:
    rules, pol = load(repo)
    git(repo, "branch", "card/task-13")
    with pytest.raises(SystemExit, match="уже есть"):
        chainflow.start(repo, "TASK-13", rules, pol)


def test_start_refuses_file_overlap_outside_chain(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-20", "src/b.py")
    with pytest.raises(SystemExit, match="пересекаются с карточками в работе"):
        chainflow.start(repo, "TASK-13", rules, pol)


def test_start_ignores_overlap_inside_chain(repo: Path) -> None:
    rules, pol = load(repo)
    cards = (repo / "docs/tasks/TASKS.md").read_text(encoding="utf-8")
    cards = cards.replace("- Файлы: `src/a.py`", "- Файлы: `src/b.py`")
    (repo / "docs/tasks/TASKS.md").write_text(cards, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "общий файл у цепочки")
    add_card(repo, "TASK-12", "src/b.py")
    chainflow.start(repo, "TASK-13", rules, pol)
    assert (repo / ".worktrees" / "task-13").is_dir()


def test_start_refuses_outside_main(repo: Path) -> None:
    rules, pol = load(repo)
    tree = add_card(repo, "TASK-12", "src/a.py")
    with pytest.raises(SystemExit, match="из основного каталога"):
        chainflow.start(tree, "TASK-13", rules, pol)


def test_start_refuses_branch_without_placeholder(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS.replace('worker = "card/<ID>"', 'worker = "worker"'), encoding="utf-8")
    rules, pol = load(repo)
    with pytest.raises(SystemExit, match="нужны отдельные ветки"):
        chainflow.start(repo, "TASK-13", rules, pol)


def test_accept_chain_merges_tip_and_cleans(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    add_card(repo, "TASK-13", "src/b.py", base="card/task-12")
    out = chainflow.accept(repo, "TASK-13", rules, pol)
    assert "TASK-12" in out and "TASK-13" in out
    assert (repo / "src/a.py").is_file() and (repo / "src/b.py").is_file()
    assert not (repo / ".worktrees" / "task-12").exists()
    assert not (repo / ".worktrees" / "task-13").exists()
    assert not (repo / ".git" / "refs" / "heads" / "card").exists()
    assert pol.held_cards() == {}


def test_accept_single_card(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    chainflow.accept(repo, "TASK-12", rules, pol)
    assert (repo / "src/a.py").is_file()
    assert not (repo / ".worktrees" / "task-12").exists()


def test_accept_refuses_not_ready_and_keeps_main(repo: Path) -> None:
    rules, pol = load(repo)
    tree = add_card(repo, "TASK-12", "src/a.py")
    git(tree, "rm", "-q", "src/a.py")
    git(tree, "commit", "-q", "-m", "TASK-12: убрать код")
    before = git(repo, "rev-parse", "HEAD")
    with pytest.raises(SystemExit, match="принимать нельзя: TASK-12"):
        chainflow.accept(repo, "TASK-12", rules, pol)
    assert git(repo, "rev-parse", "HEAD") == before
    assert pol.held_cards() == {}


def test_accept_refuses_dirty_tree(repo: Path) -> None:
    rules, pol = load(repo)
    tree = add_card(repo, "TASK-12", "src/a.py")
    (tree / "src" / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="незакоммиченные изменения"):
        chainflow.accept(repo, "TASK-12", rules, pol)
    assert pol.held_cards() == {}


def test_accept_refreshes_stale_base(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    add_card(repo, "TASK-13", "src/b.py", base="main")
    chainflow.accept(repo, "TASK-13", rules, pol)
    assert "VALUE = 'TASK-12'" in (repo / "src/a.py").read_text(encoding="utf-8")
    assert (repo / "src/b.py").is_file()


def test_accept_refuses_branching_chain(repo: Path) -> None:
    rules, pol = load(repo)
    cards = (repo / "docs/tasks/TASKS.md").read_text(encoding="utf-8")
    cards = cards.replace("- Зависимости: TASK-12", "- Зависимости: TASK-12, TASK-20")
    (repo / "docs/tasks/TASKS.md").write_text(cards, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "карточка 13 зависит от 12 и 20")
    add_card(repo, "TASK-12", "src/a.py")
    add_card(repo, "TASK-20", "src/c.py")
    # 13 создана от main: база card/task-20 вольётся, а card/task-12 останется вне tip.
    add_card(repo, "TASK-13", "src/b.py", base="main")
    before = git(repo, "rev-parse", "HEAD")
    with pytest.raises(SystemExit, match="цепочка ветвится"):
        chainflow.accept(repo, "TASK-13", rules, pol)
    assert git(repo, "rev-parse", "HEAD") == before
    assert pol.held_cards() == {}


def test_accept_conflict_releases_holds(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    add_card(repo, "TASK-13", "src/a.py", base="main")
    with pytest.raises(SystemExit, match="не влилась"):
        chainflow.accept(repo, "TASK-13", rules, pol)
    assert pol.held_cards() == {}
    assert (repo / ".worktrees" / "task-13").is_dir()


def test_accept_red_gates_keeps_holds(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[gates]\nfast = [["false"]]\n', encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-q", "-m", "гейты")
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    with pytest.raises(SystemExit, match="гейты красные"):
        chainflow.accept(repo, "TASK-12", rules, pol)
    assert (repo / "src/a.py").is_file()
    assert pol.held_cards() != {}
    assert (repo / ".worktrees" / "task-12").is_dir()


def test_accept_refuses_open_auto_request(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    pol.requests_dir.mkdir(parents=True)
    (pol.requests_dir / "TASK-12.json").write_text('{"card": "TASK-12", "stage": "result"}\n', encoding="utf-8")
    with pytest.raises(SystemExit, match="ждёт авто-приёмки"):
        chainflow.accept(repo, "TASK-12", rules, pol)
    assert pol.held_cards() == {}


def test_accept_refuses_outside_main(repo: Path) -> None:
    rules, pol = load(repo)
    tree = add_card(repo, "TASK-12", "src/a.py")
    with pytest.raises(SystemExit, match="из основного каталога"):
        chainflow.accept(tree, "TASK-12", rules, pol)


def test_accept_refuses_card_without_own_code(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    bare_card(repo, "TASK-13")
    with pytest.raises(SystemExit, match="принимать нельзя: TASK-13"):
        chainflow.accept(repo, "TASK-13", rules, pol)
    assert pol.held_cards() == {}


def test_accept_refuses_untracked_file(repo: Path) -> None:
    rules, pol = load(repo)
    tree = add_card(repo, "TASK-12", "src/a.py")
    (tree / "src" / "b.py").write_text("B = 2\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="незакоммиченные изменения"):
        chainflow.accept(repo, "TASK-12", rules, pol)
    assert pol.held_cards() == {}
    assert (repo / ".git" / "refs" / "heads" / "card" / "task-12").exists()


def test_accept_refuses_rejected_card(repo: Path) -> None:
    rules, pol = load(repo)
    tree = add_card(repo, "TASK-12", "src/a.py")
    time.sleep(1.1)  # отказ позже коммита кода: «правки закоммичены» не должно сработать
    cycle.reject(tree, "TASK-12", "нет", rules)
    with pytest.raises(SystemExit, match="принимать нельзя: TASK-12"):
        chainflow.accept(repo, "TASK-12", rules, pol)
    assert pol.held_cards() == {}
