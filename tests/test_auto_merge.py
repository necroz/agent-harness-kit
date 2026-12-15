"""Авто-слияние: main двигается, ветка и дерево удаляются."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from harness_kit import auto, claims, cycle, policy, verify
from harness_kit import review as rg

CARD = """## TASK-12 — справочник статусов
- Файлы: `src/statuses.py`, `tests/test_statuses.py`

## TASK-13 — зависимая
- Файлы: `src/other.py`
- Зависимости: TASK-12
"""

SPEC = """# TASK-12 — спека

## Критерии приёмки
- Статус IN_PROGRESS доступен.

## Открытые вопросы
- Нет.
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def verifier(tmp_path: Path, *, race: Path | None = None) -> Path:
    expected = [question.expected for question in verify.questions(verify.RESULT)]
    path = tmp_path / "verifier.py"
    body = ["import json"]
    if race is not None:
        body.append(
            f"import subprocess; subprocess.run(['git', '-C', {str(race)!r},"
            " 'commit', '--allow-empty', '-m', 'race'], check=True)"
        )
    body += [
        f"expected = {expected!r}",
        "answers = [{'q': i, 'answer': expected[i - 1], 'evidence': 'x:1'} for i in range(1, len(expected) + 1)]",
        "print(json.dumps({'answers': answers, 'fixes': []}))",
    ]
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@t")
    git(root, "config", "user.name", "t")
    (root / "docs" / "tasks").mkdir(parents=True)
    (root / "docs" / "tasks" / "TASKS.md").write_text(CARD, encoding="utf-8")
    (root / "harness.toml").write_text(
        f"""[project]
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
[verify]
command = {json.dumps(["python3", str(verifier(tmp_path))])}
""",
        encoding="utf-8",
    )
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def load(repo: Path) -> tuple[rg.Rules, policy.Policy]:
    pol = policy.load(repo / "harness.toml")
    return rg.rules_from(pol), pol


def test_result_approve_merges_and_cleans(repo: Path, tmp_path: Path) -> None:
    tree = repo / ".worktrees" / "task-12"
    git(repo, "worktree", "add", "-q", "-b", "card/task-12", str(tree))
    git(tree, "config", "user.email", "t@t")
    git(tree, "config", "user.name", "t")
    folder = tree / "docs/cycle/TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    (tree / "src").mkdir()
    (tree / "tests").mkdir()
    (tree / "src" / "statuses.py").write_text("STATUSES = ['IN_PROGRESS']\n", encoding="utf-8")
    (tree / "tests" / "test_statuses.py").write_text("def test():\n    assert True\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "TASK-12: spec, plan и код")
    rules, pol = load(repo)
    cycle.approve_auto(tree, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    auto.submit(tree, "TASK-12", rules, pol)
    tip = git(tree, "rev-parse", "HEAD").strip()
    out = auto.command(repo, rules, pol)
    assert "результат принят" in out and "main = " in out
    assert git(repo, "rev-parse", "main").strip() == tip
    assert not (repo / ".worktrees" / "task-12").exists()
    assert (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "-q", "refs/heads/card/task-12"],
            capture_output=True,
        ).returncode
        != 0
    )
    record = rg.read_record(rg.acceptance_path(repo, "TASK-12"))
    assert record is not None and record["merge_sha"] == tip and record["tip"] == tip


def add_tree(repo: Path, card: str) -> Path:
    tree = repo / ".worktrees" / card.lower()
    git(repo, "worktree", "add", "-q", "-b", f"card/{card.lower()}", str(tree))
    git(tree, "config", "user.email", "t@t")
    git(tree, "config", "user.name", "t")
    return tree


def commit_card(tree: Path, card: str) -> None:
    folder = tree / "docs/cycle" / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    (tree / "src").mkdir(exist_ok=True)
    (tree / "tests").mkdir(exist_ok=True)
    (tree / "src" / "statuses.py").write_text("STATUSES = ['IN_PROGRESS']\n", encoding="utf-8")
    (tree / "tests" / "test_statuses.py").write_text("def test():\n    assert True\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", f"{card}: spec, plan и код")


def test_result_waits_unmerged_dependency(repo: Path, tmp_path: Path) -> None:
    add_tree(repo, "TASK-12")
    tree13 = add_tree(repo, "TASK-13")
    commit_card(tree13, "TASK-13")
    rules, pol = load(repo)
    cycle.approve_auto(tree13, "TASK-13", rules, verifier=["python3"], evidence="auto/TASK-13/1-design")
    auto.submit(tree13, "TASK-13", rules, pol)
    out = auto.command(repo, rules, pol, cards=["TASK-13"])
    assert "цепочка не готова: TASK-12" in out
    assert rg.request_path(repo, "TASK-13").exists()


def test_card_changed_on_main_holds(repo: Path, tmp_path: Path) -> None:
    tree = add_tree(repo, "TASK-12")
    commit_card(tree, "TASK-12")
    rules, pol = load(repo)
    cycle.approve_auto(tree, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    auto.submit(tree, "TASK-12", rules, pol)
    tasks = repo / "docs/tasks/TASKS.md"
    tasks.write_text(
        CARD.replace(
            "- Файлы: `src/statuses.py`, `tests/test_statuses.py`",
            "- Файлы: `src/statuses.py`, `tests/test_statuses.py`\n- Суть: изменено владельцем",
        ),
        encoding="utf-8",
    )
    git(repo, "add", "docs/tasks")
    git(repo, "commit", "-q", "-m", "владелец: правка карточки")
    out = auto.command(repo, rules, pol)
    assert "карточка изменилась после приёмки" in out
    assert not rg.request_path(repo, "TASK-12").exists()
    hold = rg.read_record(repo / ".git/harness/holds/TASK-12.json")
    assert hold is not None and "изменилась" in hold["note"]


def test_main_moved_during_verification(repo: Path, tmp_path: Path) -> None:
    tree = add_tree(repo, "TASK-12")
    commit_card(tree, "TASK-12")
    rules, pol = load(repo)
    cycle.approve_auto(tree, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    auto.submit(tree, "TASK-12", rules, pol)
    verifier(tmp_path, race=repo)
    out = auto.command(repo, rules, pol)
    assert "ушёл вперёд" in out
    assert rg.request_path(repo, "TASK-12").exists()
    assert not rg.acceptance_path(repo, "TASK-12").exists()


def test_untracked_gate_artifact_keeps_worktree(repo: Path, tmp_path: Path) -> None:
    text = (repo / "harness.toml").read_text(encoding="utf-8")
    text = text.replace(
        "[verify]",
        '[gates]\nfast = [["python3", "-c", "open(\'artifact.txt\', \'w\').write(\'x\')"]]\n\n[verify]',
    )
    (repo / "harness.toml").write_text(text, encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-q", "-m", "init: gates")
    tree = add_tree(repo, "TASK-12")
    commit_card(tree, "TASK-12")
    rules, pol = load(repo)
    cycle.approve_auto(tree, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    auto.submit(tree, "TASK-12", rules, pol)
    out = auto.command(repo, rules, pol)
    assert "результат принят" in out
    assert (tree / "artifact.txt").exists()
    assert (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "-q", "refs/heads/card/task-12"],
            capture_output=True,
        ).returncode
        != 0
    )
    record = rg.read_record(rg.acceptance_path(repo, "TASK-12"))
    assert record is not None and "рабочее дерево" in str(record.get("note", ""))


def test_late_commit_after_verifier_blocks_merge(repo: Path, tmp_path: Path) -> None:
    tree = add_tree(repo, "TASK-12")
    commit_card(tree, "TASK-12")
    rules, pol = load(repo)
    cycle.approve_auto(tree, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    auto.submit(tree, "TASK-12", rules, pol)
    main_before = git(repo, "rev-parse", "main").strip()
    expected = [question.expected for question in verify.questions(verify.RESULT)]
    script = tmp_path / "verifier.py"
    script.write_text(
        "import json, subprocess\n"
        f"subprocess.run(['git', '-C', {str(tree)!r}, 'commit', '--allow-empty', '-m', 'late'], check=True)\n"
        f"expected = {expected!r}\n"
        "answers = [{'q': i, 'answer': expected[i - 1], 'evidence': 'x:1'} for i in range(1, len(expected) + 1)]\n"
        "print(json.dumps({'answers': answers, 'fixes': []}))\n",
        encoding="utf-8",
    )
    out = auto.command(repo, rules, pol)
    assert "изменилась после проверки" in out
    assert git(repo, "rev-parse", "main").strip() == main_before
    assert rg.request_path(repo, "TASK-12").exists()
    assert not rg.acceptance_path(repo, "TASK-12").exists()


def test_result_waits_for_worker_to_leave_tree(repo: Path) -> None:
    rules, pol = load(repo)
    card = "TASK-12"
    assert claims.claim(repo, card, rules, pol, session="worker").code == 0
    tree = repo / ".worktrees" / card.lower()
    commit_card(tree, card)
    cycle.approve_auto(tree, card, rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    auto.submit(tree, card, rules, pol)
    before = git(repo, "rev-parse", "main")
    request = rg.request_path(repo, card)
    original = request.read_bytes()
    assert "аренд" in auto.command(repo, rules, pol)
    assert git(repo, "rev-parse", "main") == before
    assert request.read_bytes() == original
    assert tree.is_dir()
    assert claims.unclaim(tree, card, rules, pol, session="worker").code == claims.SKIP
    assert claims.unclaim(repo, card, rules, pol, session="worker").code == 0
    assert claims.claim(repo, card, rules, pol, session="other").code == claims.SKIP
    assert "результат принят" in auto.command(repo, rules, pol)
    assert not tree.exists()
    assert not request.exists()


def test_waiting_worker_does_not_consume_auto_limit(repo: Path) -> None:
    rules, pol = load(repo)
    assert claims.claim(repo, "TASK-12", rules, pol, session="worker").code == 0
    tree = repo / ".worktrees" / "task-12"
    commit_card(tree, "TASK-12")
    cycle.approve_auto(tree, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    auto.submit(tree, "TASK-12", rules, pol)
    other = add_tree(repo, "TASK-13")
    commit_card(other, "TASK-13")
    cycle.approve_auto(other, "TASK-13", rules, verifier=["python3"], evidence="auto/TASK-13/1-design")
    auto.submit(other, "TASK-13", rules, pol)
    out = auto.command(repo, rules, pol)
    assert "TASK-12: ждёт снятия аренды" in out
    assert "TASK-13: сначала заявка TASK-12" in out


def test_expired_lease_does_not_strand_result(repo: Path) -> None:
    rules, pol = load(repo)
    card = "TASK-12"
    old = datetime.now(UTC) - timedelta(minutes=claims.TTL_MINUTES + 1)
    assert claims.claim(repo, card, rules, pol, session="worker", now=old).code == 0
    tree = repo / ".worktrees" / card.lower()
    commit_card(tree, card)
    cycle.approve_auto(tree, card, rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    auto.submit(tree, card, rules, pol)
    assert "результат принят" in auto.command(repo, rules, pol)
    assert not tree.exists()
