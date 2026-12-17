"""Цепочки карточек: зависимости, база ветки, цепочка приёмки."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from harness_kit import board, chains, policy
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
code_paths = '^(src|tests)/'
[cycle]
root = "docs/cycle"
"""

CARDS = """# Карточки

## TASK-12 — база
- Файлы: `src/a.py`

## TASK-13 — середина
- Зависимости: TASK-12
- Файлы: `src/a.py`

## TASK-14 — хвост
- Зависимости: TASK-13
- Файлы: `src/a.py`

## TASK-20 — одиночная
- Файлы: `src/b.py`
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


@pytest.fixture
def rules(repo: Path) -> rg.Rules:
    return rg.rules_from(policy.load(repo / "harness.toml"))


@pytest.fixture
def pol(repo: Path) -> policy.Policy:
    return policy.load(repo / "harness.toml")


def branch(repo: Path, card: str, base: str = "main") -> None:
    git(repo, "branch", f"card/{card.lower()}", base)


def commit_code(repo: Path, name: str = "a.py") -> None:
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / name).write_text("X = 1\n", encoding="utf-8")
    git(repo, "add", f"src/{name}")
    git(repo, "commit", "-q", "-m", "код")


def test_deps_read_field(repo: Path, rules: rg.Rules) -> None:
    assert chains.deps(repo, "TASK-14", rules) == ["TASK-13"]
    assert chains.deps(repo, "TASK-12", rules) == []


def test_branch_of_lowercases(repo: Path, pol: policy.Policy) -> None:
    assert chains.branch_of("TASK-14", pol) == "card/task-14"


def test_base_of_without_deps_is_main(repo: Path, rules: rg.Rules, pol: policy.Policy) -> None:
    assert chains.base_of(repo, "TASK-12", rules, pol) == "main"


def test_base_of_last_existing_dep_branch(repo: Path, rules: rg.Rules, pol: policy.Policy) -> None:
    branch(repo, "TASK-12")
    branch(repo, "TASK-13", "card/task-12")
    assert chains.base_of(repo, "TASK-14", rules, pol) == "card/task-13"


def test_base_of_skips_deleted_branch(repo: Path, rules: rg.Rules, pol: policy.Policy) -> None:
    branch(repo, "TASK-12")
    assert chains.base_of(repo, "TASK-14", rules, pol) == "card/task-12"


def test_acceptance_chain_full(repo: Path, rules: rg.Rules, pol: policy.Policy) -> None:
    branch(repo, "TASK-12")
    branch(repo, "TASK-13", "card/task-12")
    branch(repo, "TASK-14", "card/task-13")
    assert chains.acceptance_chain(repo, "TASK-14", rules, pol) == ["TASK-12", "TASK-13", "TASK-14"]


def test_acceptance_chain_skips_deleted_branch(repo: Path, rules: rg.Rules, pol: policy.Policy) -> None:
    branch(repo, "TASK-13")
    branch(repo, "TASK-14", "card/task-13")
    assert chains.acceptance_chain(repo, "TASK-14", rules, pol) == ["TASK-13", "TASK-14"]


def test_acceptance_chain_single(repo: Path, rules: rg.Rules, pol: policy.Policy) -> None:
    assert chains.acceptance_chain(repo, "TASK-20", rules, pol) == ["TASK-20"]


def test_acceptance_chain_cycle_refused(repo: Path, rules: rg.Rules, pol: policy.Policy) -> None:
    (repo / "docs" / "tasks" / "TASKS.md").write_text(
        CARDS.replace("## TASK-12 — база\n- Файлы:", "## TASK-12 — база\n- Зависимости: TASK-14\n- Файлы:"),
        encoding="utf-8",
    )
    branch(repo, "TASK-12")
    branch(repo, "TASK-13", "card/task-12")
    branch(repo, "TASK-14", "card/task-13")
    with pytest.raises(SystemExit, match="циклическая"):
        chains.acceptance_chain(repo, "TASK-14", rules, pol)


def test_dependents_transitive(repo: Path, rules: rg.Rules, pol: policy.Policy) -> None:
    branch(repo, "TASK-13")
    branch(repo, "TASK-14", "card/task-13")
    assert chains.dependents(repo, "TASK-12", rules, pol) == ["TASK-13", "TASK-14"]


def test_dependents_without_branches_empty(repo: Path, rules: rg.Rules, pol: policy.Policy) -> None:
    assert chains.dependents(repo, "TASK-12", rules, pol) == []


def test_worktree_of_substitutes_lowercase_id(repo: Path, pol: policy.Policy) -> None:
    assert chains.worktree_of("TASK-13", pol) == repo / ".worktrees" / "task-13"


def test_worktree_setting_may_be_absolute(repo: Path, tmp_path: Path) -> None:
    text = (repo / "harness.toml").read_text(encoding="utf-8")
    target = tmp_path / "trees" / "<ID>"
    (repo / "harness.toml").write_text(text + f'[worker]\nworktree = "{target}"\n', encoding="utf-8")
    loaded = policy.load(repo / "harness.toml")
    assert chains.worktree_of("TASK-13", loaded) == tmp_path / "trees" / "task-13"


def test_canonical_restores_heading_case(repo: Path, rules: rg.Rules) -> None:
    assert chains.canonical(repo, "task-13", rules) == "TASK-13"
    assert chains.canonical(repo, "TASK-99", rules) == "TASK-99"


def test_code_committed_ignores_code_of_tip_base(repo: Path, rules: rg.Rules) -> None:
    tree12 = repo / ".worktrees" / "task-12"
    git(repo, "worktree", "add", "-q", "-b", "card/task-12", str(tree12))
    commit_code(tree12, "a.py")
    tree13 = repo / ".worktrees" / "task-13"
    git(repo, "worktree", "add", "-q", "-b", "card/task-13", str(tree13), "main")
    folder = tree13 / "docs" / "cycle" / "TASK-13"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("# спека\n", encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    git(tree13, "add", "docs/cycle/TASK-13")
    git(tree13, "commit", "-q", "-m", "TASK-13: артефакты")
    # Ветка TASK-13 не содержит кода: src/a.py есть только в базе.
    assert chains.code_committed(tree13, rules, "card/task-12") is False


def test_fresh_and_stale(repo: Path, pol: policy.Policy) -> None:
    branch(repo, "TASK-12")
    branch(repo, "TASK-13", "card/task-12")
    assert chains.fresh(repo, "card/task-12", "card/task-13") is True
    git(repo, "checkout", "-q", "card/task-12")
    commit_code(repo)
    git(repo, "checkout", "-q", "main")
    assert chains.fresh(repo, "card/task-12", "card/task-13") is False


def test_code_committed(repo: Path, rules: rg.Rules) -> None:
    git(repo, "checkout", "-q", "-b", "card/task-12")
    assert chains.code_committed(repo, rules, "main") is False
    commit_code(repo)
    assert chains.code_committed(repo, rules, "main") is True


def test_code_committed_ignores_artifacts(repo: Path, rules: rg.Rules) -> None:
    git(repo, "checkout", "-q", "-b", "card/task-12")
    folder = repo / "docs" / "cycle" / "TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("# спека\n", encoding="utf-8")
    git(repo, "add", "docs/cycle")
    git(repo, "commit", "-q", "-m", "TASK-12: спека")
    assert chains.code_committed(repo, rules, "main") is False


def test_work_committed_counts_documentation(repo: Path, rules: rg.Rules) -> None:
    git(repo, "checkout", "-q", "-b", "card/task-12")
    assert chains.work_committed(repo, rules, "main") is False
    (repo / "docs" / "notes.md").write_text("# заметки\n", encoding="utf-8")
    git(repo, "add", "docs/notes.md")
    git(repo, "commit", "-q", "-m", "TASK-12: документ")
    assert chains.work_committed(repo, rules, "main") is True


def test_work_committed_ignores_artifacts(repo: Path, rules: rg.Rules) -> None:
    git(repo, "checkout", "-q", "-b", "card/task-12")
    folder = repo / "docs" / "cycle" / "TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("# спека\n", encoding="utf-8")
    git(repo, "add", "docs/cycle")
    git(repo, "commit", "-q", "-m", "TASK-12: спека")
    assert chains.work_committed(repo, rules, "main") is False


def test_board_card_ids_still_available(repo: Path, rules: rg.Rules) -> None:
    assert board.card_ids(repo, rules)["task-12"] == "TASK-12"
