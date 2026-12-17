"""cycle submit: стадия, отказы, отмена, статус."""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from harness_kit import auto, claims, cli, cycle, policy
from harness_kit import review as rg

HARNESS = """[project]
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
command = ["python3", "-c", "print('{}')"]
"""

CARD = """## TASK-12 — справочник статусов
- Суть: добавить статус IN_PROGRESS.
- Файлы: `src/statuses.py`, `tests/test_statuses.py`
"""

SPEC = """# TASK-12 — спека

## Критерии приёмки
- Статус IN_PROGRESS доступен.

## Открытые вопросы
- Нет.
"""


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    run_env = {**os.environ, **env} if env else None
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=run_env
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "docs" / "tasks").mkdir(parents=True)
    (tmp_path / "docs" / "tasks" / "TASKS.md").write_text(CARD, encoding="utf-8")
    (tmp_path / "harness.toml").write_text(HARNESS, encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    git(tmp_path, "checkout", "-q", "-b", "card/task-12")
    return tmp_path


def load(repo: Path) -> tuple[rg.Rules, policy.Policy]:
    pol = policy.load(repo / "harness.toml")
    return rg.rules_from(pol), pol


def artifacts(repo: Path, spec: str = SPEC) -> None:
    folder = repo / "docs/cycle/TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(spec, encoding="utf-8")
    (folder / "plan.md").write_text("# TASK-12 — план\n\n## Шаги\n1. Добавить статус.\n", encoding="utf-8")
    git(repo, "add", "docs/cycle")
    git(repo, "commit", "-q", "-m", "TASK-12: spec и plan")


def code(repo: Path) -> None:
    (repo / "src").mkdir(exist_ok=True)
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "src" / "statuses.py").write_text("STATUSES = ['IN_PROGRESS']\n", encoding="utf-8")
    (repo / "tests" / "test_statuses.py").write_text("def test_status():\n    assert True\n", encoding="utf-8")
    git(repo, "add", "src", "tests")
    git(repo, "commit", "-q", "-m", "TASK-12: код")


def test_submit_design(repo: Path) -> None:
    artifacts(repo)
    rules, pol = load(repo)
    assert auto.submit(repo, "TASK-12", rules, pol) == "TASK-12: заявка design, попытка 1"
    record = rg.read_record(rg.request_path(repo, "TASK-12"))
    assert record is not None
    assert record["stage"] == "design"
    assert record["branch"] == "card/task-12"
    assert record["tip"] == git(repo, "rev-parse", "HEAD").strip()
    assert record["main_sha"] is None


def test_submit_result_after_design_approval(repo: Path) -> None:
    artifacts(repo)
    rules, pol = load(repo)
    cycle.approve_auto(repo, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    code(repo)
    assert auto.submit(repo, "TASK-12", rules, pol) == "TASK-12: заявка result, попытка 1"


def test_submit_result_with_docs_only(repo: Path) -> None:
    artifacts(repo)
    rules, pol = load(repo)
    cycle.approve_auto(repo, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    (repo / "docs" / "notes.md").write_text("# заметки\n", encoding="utf-8")
    git(repo, "add", "docs/notes.md")
    git(repo, "commit", "-q", "-m", "TASK-12: документ")
    assert auto.submit(repo, "TASK-12", rules, pol) == "TASK-12: заявка result, попытка 1"


def test_submit_refuses_changes_before_design(repo: Path) -> None:
    artifacts(repo)
    code(repo)
    rules, pol = load(repo)
    with pytest.raises(SystemExit, match="изменения до приёмки"):
        auto.submit(repo, "TASK-12", rules, pol)


def test_submit_refuses_result_without_work(repo: Path) -> None:
    artifacts(repo)
    rules, pol = load(repo)
    cycle.approve_auto(repo, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    with pytest.raises(SystemExit, match="работы"):
        auto.submit(repo, "TASK-12", rules, pol)


def test_submit_refuses_result_with_artifacts_only(repo: Path) -> None:
    artifacts(repo)
    rules, pol = load(repo)
    cycle.approve_auto(repo, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    report = repo / "docs" / "cycle" / "TASK-12" / "report.md"
    report.write_text("# отчёт\n", encoding="utf-8")
    git(repo, "add", "docs/cycle/TASK-12/report.md")
    git(repo, "commit", "-q", "-m", "TASK-12: отчёт")
    with pytest.raises(SystemExit, match="работы"):
        auto.submit(repo, "TASK-12", rules, pol)


def test_submit_refuses_open_questions(repo: Path) -> None:
    artifacts(repo, SPEC.replace("- Нет.", "1. **Вопрос.** Какой статус? "))
    rules, pol = load(repo)
    with pytest.raises(SystemExit, match="открытые вопросы"):
        auto.submit(repo, "TASK-12", rules, pol)


def test_submit_cancel_removes_request(repo: Path) -> None:
    artifacts(repo)
    rules, pol = load(repo)
    auto.submit(repo, "TASK-12", rules, pol)
    assert auto.submit(repo, "TASK-12", rules, pol, cancel=True) == "TASK-12: заявка снята"
    assert not rg.request_path(repo, "TASK-12").exists()


def test_submit_refuses_unchanged_after_rejection(repo: Path) -> None:
    artifacts(repo)
    rules, pol = load(repo)
    spec, plan = rg.head_artifacts(repo, "TASK-12", rules.cycle)
    record = {
        "card": "TASK-12",
        "reason": "нет теста",
        "stage": "design",
        "fixes": ["добавьте тест"],
        "attempt": 1,
        "spec_sha": rg.sha(spec),
        "plan_sha": rg.sha(plan),
        "rejected_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": "auto",
    }
    rg.write_record(rg.rejection_path(repo, "TASK-12"), record)
    with pytest.raises(SystemExit, match="не изменились"):
        auto.submit(repo, "TASK-12", rules, pol)


def test_status_shows_request_and_auto_fixes(repo: Path) -> None:
    artifacts(repo)
    rules, pol = load(repo)
    auto.submit(repo, "TASK-12", rules, pol)
    assert "авто-заявка design" in cycle.status(repo, "TASK-12", rules, pol)
    spec, plan = rg.head_artifacts(repo, "TASK-12", rules.cycle)
    rg.write_record(
        rg.rejection_path(repo, "TASK-12"),
        {
            "card": "TASK-12",
            "reason": "нет теста",
            "stage": "design",
            "fixes": ["добавьте тест"],
            "attempt": 1,
            "spec_sha": rg.sha(spec),
            "plan_sha": rg.sha(plan),
            "rejected_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "mode": "auto",
        },
    )
    line = cycle.status(repo, "TASK-12", rules, pol)
    assert "добавьте тест" in line
    assert "cycle submit TASK-12" in line


def test_cli_submit(repo: Path, monkeypatch, capsys) -> None:
    artifacts(repo)
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "submit", "TASK-12"]) == 0
    assert "заявка design" in capsys.readouterr().out


def test_submit_refuses_when_auto_off(repo: Path) -> None:
    artifacts(repo)
    (repo / "harness.toml").write_text(HARNESS.replace("auto = true", "auto = false"), encoding="utf-8")
    rules, pol = load(repo)
    with pytest.raises(SystemExit, match="авто-режим выключен"):
        auto.submit(repo, "TASK-12", rules, pol)
    assert not rg.request_path(repo, "TASK-12").exists()


def result_rejection(repo: Path) -> tuple[rg.Rules, policy.Policy]:
    """Принятая спека, код и запись отказа стадии result после всех коммитов."""
    artifacts(repo)
    rules, pol = load(repo)
    cycle.approve_auto(repo, "TASK-12", rules, verifier=["python3"], evidence="auto/TASK-12/1-design")
    code(repo)
    spec, plan = rg.head_artifacts(repo, "TASK-12", rules.cycle)
    rg.write_record(
        rg.rejection_path(repo, "TASK-12"),
        {
            "card": "TASK-12",
            "reason": "нет строки «Вне карточки»",
            "stage": "result",
            "fixes": ["допишите отчёт"],
            "attempt": 1,
            "spec_sha": rg.sha(spec),
            "plan_sha": rg.sha(plan),
            # Отказ на секунду позже setup-коммитов: git --since не должен захватить код.
            "rejected_at": (datetime.now(UTC) + timedelta(seconds=1)).isoformat(timespec="seconds"),
            "mode": "auto",
        },
    )
    return rules, pol


def report(repo: Path, *, future: bool = False) -> None:
    folder = repo / "docs/cycle/TASK-12"
    (folder / "report.md").write_text(
        "# TASK-12 — отчёт\n\nВне карточки: tests/test_statuses.py — обновлены ожидания.\n", encoding="utf-8"
    )
    git(repo, "add", "docs/cycle")
    if future:
        # Коммит отчёта позже момента отказа: явная дата вместо гонки в пределах секунды.
        when = (datetime.now(UTC) + timedelta(seconds=2)).isoformat(timespec="seconds")
        git(repo, "commit", "-q", "-m", "TASK-12: отчёт", env={"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when})
    else:
        git(repo, "commit", "-q", "-m", "TASK-12: отчёт")


def test_submit_result_accepts_report_fix_after_rejection(repo: Path) -> None:
    rules, pol = result_rejection(repo)
    report(repo, future=True)
    assert auto.submit(repo, "TASK-12", rules, pol) == "TASK-12: заявка result, попытка 2"


def test_submit_result_refuses_without_changes_after_rejection(repo: Path) -> None:
    rules, pol = result_rejection(repo)
    with pytest.raises(SystemExit, match="не изменились"):
        auto.submit(repo, "TASK-12", rules, pol)


def test_submit_result_refuses_unrelated_docs_after_rejection(repo: Path) -> None:
    rules, pol = result_rejection(repo)
    (repo / "docs" / "notes.md").write_text("посторонняя правка\n", encoding="utf-8")
    git(repo, "add", "docs/notes.md")
    git(repo, "commit", "-q", "-m", "docs: заметка")
    with pytest.raises(SystemExit, match="не изменились"):
        auto.submit(repo, "TASK-12", rules, pol)


def test_submit_result_refuses_report_committed_before_rejection(repo: Path) -> None:
    rules, pol = result_rejection(repo)
    report(repo)
    # Отказ позже коммита отчёта: правка не считается исправлением по отказу.
    record = rg.read_record(rg.rejection_path(repo, "TASK-12"))
    assert record is not None
    record["rejected_at"] = (datetime.now(UTC) + timedelta(seconds=2)).isoformat(timespec="seconds")
    rg.write_record(rg.rejection_path(repo, "TASK-12"), record)
    with pytest.raises(SystemExit, match="не изменились"):
        auto.submit(repo, "TASK-12", rules, pol)


def test_status_shows_report_fix_committed(repo: Path) -> None:
    rules, pol = result_rejection(repo)
    report(repo, future=True)
    line = cycle.status(repo, "TASK-12", rules, pol)
    assert "Правки закоммичены" in line
    assert "cycle submit TASK-12" in line


def leased(repo: Path, tmp_path: Path, session: str = "s1") -> tuple[rg.Rules, policy.Policy, Path]:
    """main, дерево карточки со спекой и планом, аренда сессии."""
    git(repo, "checkout", "-q", "main")
    tree = tmp_path / "tree-12"
    git(repo, "worktree", "add", "-q", str(tree), "card/task-12")
    git(tree, "config", "user.email", "t@t")
    git(tree, "config", "user.name", "t")
    artifacts(tree)
    rules, pol = load(repo)
    claims.claim(repo, "TASK-12", rules, pol, session=session)
    return rules, pol, tree


def test_submit_releases_own_lease(repo: Path, tmp_path: Path) -> None:
    rules, pol, tree = leased(repo, tmp_path)
    out = auto.submit(tree, "TASK-12", rules, pol, session="s1")
    assert out == "TASK-12: заявка design, попытка 1; аренда снята"
    assert not claims.claim_path(repo, "TASK-12").exists()
    assert rg.request_path(repo, "TASK-12").exists()


def test_submit_keeps_foreign_lease(repo: Path, tmp_path: Path) -> None:
    rules, pol, tree = leased(repo, tmp_path, session="other")
    out = auto.submit(tree, "TASK-12", rules, pol, session="s1")
    assert out == "TASK-12: заявка design, попытка 1"
    assert claims.claim_path(repo, "TASK-12").exists()


def test_submit_without_session_keeps_lease(repo: Path, tmp_path: Path) -> None:
    rules, pol, tree = leased(repo, tmp_path)
    out = auto.submit(tree, "TASK-12", rules, pol)
    assert out == "TASK-12: заявка design, попытка 1"
    assert claims.claim_path(repo, "TASK-12").exists()


def test_submit_cancel_keeps_lease(repo: Path, tmp_path: Path) -> None:
    rules, pol, tree = leased(repo, tmp_path)
    auto.submit(tree, "TASK-12", rules, pol)
    out = auto.submit(tree, "TASK-12", rules, pol, cancel=True, session="s1")
    assert out == "TASK-12: заявка снята"
    assert claims.claim_path(repo, "TASK-12").exists()


def test_submit_cli_releases_lease_from_env_session(repo: Path, tmp_path: Path, monkeypatch) -> None:
    _rules, _pol, tree = leased(repo, tmp_path)
    monkeypatch.chdir(tree)
    monkeypatch.setenv("ZCODE_SESSION_ID", "s1")
    assert cli.main(["cycle", "submit", "TASK-12"]) == 0
    assert not claims.claim_path(repo, "TASK-12").exists()
    assert rg.request_path(repo, "TASK-12").exists()
