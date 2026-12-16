"""Контур design: approve, fix, ошибка, лимит, dry-run, устаревшая заявка."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from harness_kit import auto, policy, verify
from harness_kit import review as rg

CARD = """## TASK-12 — справочник статусов
- Файлы: `src/statuses.py`
"""

SPEC = """# TASK-12 — спека

## Критерии приёмки
- Статус IN_PROGRESS доступен.

## Открытые вопросы
- Нет.
"""


def answers_script(tmp_path: Path, count: int, *, fix: bool = False, marker: Path | None = None) -> Path:
    expected = [question.expected for question in verify.questions(verify.DESIGN)[:count]]
    if fix:
        expected[0] = "нет"
    path = tmp_path / "verifier.py"
    body = [
        "import json, sys",
        f"expected = {expected!r}",
        "fix = sys.argv[2] == 'fix'",
    ]
    if marker is not None:
        body.append(f"open({str(marker)!r}, 'w').write('called')")
    body += [
        "answers = [{'q': i, 'answer': expected[i - 1], 'evidence': 'x:1'} for i in range(1, len(expected) + 1)]",
        "print(json.dumps({'answers': answers, 'fixes': (['добавьте тест'] if fix else [])}))",
    ]
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path


def harness(tmp_path: Path, command: list[str], *, max_attempts: int = 3) -> str:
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
[verify]
command = {json.dumps(command)}
max_attempts = {max_attempts}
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
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    git(root, "checkout", "-q", "-b", "card/task-12")
    return root


def load(repo: Path) -> tuple[rg.Rules, policy.Policy]:
    pol = policy.load(repo / "harness.toml")
    return rg.rules_from(pol), pol


def artifacts(repo: Path) -> None:
    folder = repo / "docs/cycle/TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# TASK-12 — план\n\n## Шаги\n1. Добавить статус.\n", encoding="utf-8")
    git(repo, "add", "docs/cycle")
    git(repo, "commit", "-q", "-m", "TASK-12: spec и plan")


def setup(repo: Path, tmp_path: Path, command: list[str], **kwargs) -> tuple[rg.Rules, policy.Policy]:
    (repo / "harness.toml").write_text(harness(tmp_path, command, **kwargs), encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-q", "-m", "init: harness")
    artifacts(repo)
    rules, pol = load(repo)
    auto.submit(repo, "TASK-12", rules, pol)
    return rules, pol


def test_design_approve(repo: Path, tmp_path: Path) -> None:
    script = answers_script(tmp_path, 6)
    rules, pol = setup(repo, tmp_path, ["python3", str(script), "6", "ok"])
    out = auto.command(repo, rules, pol)
    assert "design принят" in out
    record = rg.read_record(rg.approval_path(repo, "TASK-12"))
    assert record is not None and record["mode"] == "auto"
    assert not rg.request_path(repo, "TASK-12").exists()
    assert list((repo / ".git/harness/auto/TASK-12").glob("*/answers.json"))


def test_design_fix(repo: Path, tmp_path: Path) -> None:
    script = answers_script(tmp_path, 6, fix=True)
    rules, pol = setup(repo, tmp_path, ["python3", str(script), "6", "fix"])
    out = auto.command(repo, rules, pol)
    assert "отказ авто-приёмки" in out
    record = rg.read_record(rg.rejection_path(repo, "TASK-12"))
    assert record is not None and record["fixes"] == ["добавьте тест"]
    assert not rg.approval_path(repo, "TASK-12").exists()
    assert not rg.request_path(repo, "TASK-12").exists()


def test_design_verifier_error_keeps_request(repo: Path, tmp_path: Path) -> None:
    script = tmp_path / "verifier.py"
    script.write_text("raise SystemExit(2)\n", encoding="utf-8")
    rules, pol = setup(repo, tmp_path, ["python3", str(script)])
    out = auto.command(repo, rules, pol)
    assert "ошибка приёмщика" in out
    record = rg.read_record(rg.request_path(repo, "TASK-12"))
    assert record is not None and record["attempt"] == 2


def test_design_error_limit_holds(repo: Path, tmp_path: Path) -> None:
    script = tmp_path / "verifier.py"
    script.write_text("raise SystemExit(2)\n", encoding="utf-8")
    rules, pol = setup(repo, tmp_path, ["python3", str(script)], max_attempts=1)
    out = auto.command(repo, rules, pol)
    assert "лимит попыток" in out
    assert not rg.request_path(repo, "TASK-12").exists()
    hold = rg.read_record(repo / ".git/harness/holds/TASK-12.json")
    assert hold is not None and "авто" in hold["note"]


def test_design_dry_run_does_not_call_verifier(repo: Path, tmp_path: Path) -> None:
    marker = tmp_path / "called"
    script = answers_script(tmp_path, 6, marker=marker)
    rules, pol = setup(repo, tmp_path, ["python3", str(script), "6", "ok"])
    out = auto.command(repo, rules, pol, dry_run=True)
    assert "design" in out
    assert "проверки" in out
    assert not marker.exists()
    assert rg.request_path(repo, "TASK-12").exists()


def test_stale_request_is_rejected(repo: Path, tmp_path: Path) -> None:
    script = answers_script(tmp_path, 6)
    rules, pol = setup(repo, tmp_path, ["python3", str(script), "6", "ok"])
    (repo / "docs/cycle/TASK-12/spec.md").write_text(SPEC + "\nдоп\n", encoding="utf-8")
    git(repo, "add", "docs/cycle")
    git(repo, "commit", "-q", "-m", "TASK-12: правка спеки")
    out = auto.command(repo, rules, pol)
    assert "заявка устарела" in out
    record = rg.read_record(rg.rejection_path(repo, "TASK-12"))
    assert record is not None and "устарела" in record["reason"]
    assert not rg.request_path(repo, "TASK-12").exists()
    assert auto.submit(repo, "TASK-12", rules, pol) == "TASK-12: заявка design, попытка 1"


def test_auto_off(repo: Path, tmp_path: Path) -> None:
    script = answers_script(tmp_path, 6)
    rules, pol = setup(repo, tmp_path, ["python3", str(script), "6", "ok"])
    wrong = harness(tmp_path, ["python3", str(script), "6", "ok"]).replace("auto = true", "auto = false")
    (repo / "harness.toml").write_text(wrong, encoding="utf-8")
    rules, pol = load(repo)
    assert auto.command(repo, rules, pol) == "авто-режим выключен"


def test_auto_refuses_worker_role(repo: Path, tmp_path: Path, monkeypatch) -> None:
    script = answers_script(tmp_path, 6)
    rules, pol = setup(repo, tmp_path, ["python3", str(script), "6", "ok"])
    monkeypatch.setenv("HARNESS_ROLE", "worker")
    with pytest.raises(SystemExit, match="владелец или кит"):
        auto.command(repo, rules, pol)


def test_error_attempt_survives_cancel(repo: Path, tmp_path: Path) -> None:
    script = tmp_path / "verifier.py"
    script.write_text("raise SystemExit(2)\n", encoding="utf-8")
    rules, pol = setup(repo, tmp_path, ["python3", str(script)])
    out = auto.command(repo, rules, pol)
    assert "ошибка приёмщика" in out
    auto.submit(repo, "TASK-12", rules, pol, cancel=True)
    assert auto.submit(repo, "TASK-12", rules, pol) == "TASK-12: заявка design, попытка 2"


def test_design_refuses_empty_files(repo: Path, tmp_path: Path) -> None:
    (repo / "docs/tasks/TASKS.md").write_text("## TASK-12 — без файлов\n- Суть: x\n", encoding="utf-8")
    git(repo, "add", "docs/tasks")
    git(repo, "commit", "-q", "-m", "карточка без файлов")
    script = answers_script(tmp_path, 6)
    rules, pol = setup(repo, tmp_path, ["python3", str(script), "6", "ok"])
    out = auto.command(repo, rules, pol)
    assert "поле файлов карточки пустое" in out
    assert rg.read_record(rg.rejection_path(repo, "TASK-12")) is not None


def test_missing_worktree_writes_error(repo: Path, tmp_path: Path) -> None:
    script = answers_script(tmp_path, 6)
    rules, pol = setup(repo, tmp_path, ["python3", str(script), "6", "ok"])
    git(repo, "checkout", "-q", "main")
    out = auto.command(repo, rules, pol)
    assert "нет рабочего дерева" in out
    assert rg.request_path(repo, "TASK-12").exists()
    assert list((repo / ".git/harness/auto/TASK-12").glob("*/error.txt"))


def test_design_failed_question_without_fixes_returns_to_worker_once(repo, tmp_path):
    items = [{"q": q.number, "answer": q.expected, "evidence": "spec.md:5"} for q in verify.DESIGN_QUESTIONS]
    items[2].update(answer="да", evidence="plan.md:7 — лишний src/app.py")
    marker = tmp_path / "calls"
    script = tmp_path / "verifier.py"
    payload = json.dumps({"answers": items, "fixes": []}, ensure_ascii=False)
    script.write_text(f"open({str(marker)!r},'a').write('x')\nprint({payload!r})\n")
    rules, pol = setup(repo, tmp_path, ["python3", str(script)])
    assert "отказ авто-приёмки" in auto.command(repo, rules, pol)
    assert "заявок нет" in auto.command(repo, rules, pol)
    assert marker.read_text() == "x"
    record = rg.read_record(rg.rejection_path(repo, "TASK-12"))
    assert record["attempt"] == 1 and len(record["fixes"]) == 1
    assert "plan.md:7 — лишний src/app.py" in record["fixes"][0]
    assert not rg.approval_path(repo, "TASK-12").exists()
    assert not rg.hold_path(repo, "TASK-12").exists()
