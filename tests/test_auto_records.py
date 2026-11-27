"""Записи авто-приёмки: общий каталог, приёмка design, отказ result."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from harness_kit import cycle, policy
from harness_kit import review as rg

HARNESS = """[project]
name = "demo"
level = "strict"
[branches]
main = "main"
worker = "card/<ID>"
[review]
reviewer = "demo-reviewer"
cards_glob = "docs/tasks/*.md"
[cycle]
root = "docs/cycle"
auto = true
"""

CARD = """## TASK-12 — справочник статусов
- Файлы: `src/statuses.py`
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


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


def rules(repo: Path) -> rg.Rules:
    return rg.rules_from(policy.load(repo / "harness.toml"))


def commit_artifacts(repo: Path, card: str = "TASK-12") -> None:
    folder = repo / "docs" / "cycle" / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("# спека\n", encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    git(repo, "add", "docs/cycle")
    git(repo, "commit", "-q", "-m", f"{card}: spec и plan")


def test_request_path_is_shared_between_worktrees(repo: Path) -> None:
    linked = repo / ".worktrees" / "task-12"
    git(repo, "worktree", "add", "-q", "-b", "card/task-13", str(linked))
    expected = repo / ".git" / "harness" / "requests" / "TASK-12.json"
    assert rg.request_path(repo, "TASK-12") == expected
    assert rg.request_path(linked, "TASK-12") == expected


def test_approve_auto_writes_mode_and_evidence(repo: Path) -> None:
    commit_artifacts(repo)
    cycle.approve_auto(
        repo, "TASK-12", rules(repo), verifier=["codex", "exec"], evidence="auto/TASK-12/1-design"
    )
    record = rg.read_record(rg.approval_path(repo, "TASK-12"))
    assert record is not None
    assert record["mode"] == "auto"
    assert record["by"] == "verifier"
    assert record["verifier"] == {"command": ["codex", "exec"]}
    assert record["evidence"] == "auto/TASK-12/1-design"


def test_reject_auto_keeps_design_approval(repo: Path) -> None:
    commit_artifacts(repo)
    cycle.approve_auto(repo, "TASK-12", rules(repo), verifier=["codex"], evidence="auto/TASK-12/1-design")
    cycle.reject_auto(repo, "TASK-12", "нет теста", ["добавьте тест"], "result", 1, rules(repo))
    assert rg.approval_path(repo, "TASK-12").exists()
    record = rg.read_record(rg.rejection_path(repo, "TASK-12"))
    assert record is not None
    assert record["stage"] == "result"
    assert record["fixes"] == ["добавьте тест"]
    assert record["attempt"] == 1
    assert record["mode"] == "auto"


def test_hold_auto_writes_note(repo: Path) -> None:
    cycle.hold_auto(policy.load(repo / "harness.toml"), "TASK-12", "авто: 3 попыток")
    record = rg.read_record(repo / ".git" / "harness" / "holds" / "TASK-12.json")
    assert record is not None
    assert record["note"] == "авто: 3 попыток"
    assert record["by"] == "harness-kit"


def test_requested_cards_reads_broken_record_by_name(repo: Path) -> None:
    requests = repo / ".git" / "harness" / "requests"
    requests.mkdir(parents=True)
    (requests / "TASK-12.json").write_text("{не json", encoding="utf-8")
    assert set(policy.load(repo / "harness.toml").requested_cards()) == {"TASK-12"}
