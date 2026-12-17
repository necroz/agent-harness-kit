"""Контур result без слияния: approve, fix, красный гейт, main грязный."""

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


def verifier(tmp_path: Path, count: int, *, fix: bool = False, marker: Path | None = None) -> Path:
    expected = [question.expected for question in verify.questions(verify.RESULT)[:count]]
    if fix:
        expected[3] = "нет"
    path = tmp_path / "verifier.py"
    body = ["import json", f"expected = {expected!r}", f"fix = {fix!r}"]
    if marker is not None:
        body.append(f"open({str(marker)!r}, 'w').write('called')")
    body += [
        "answers = [{'q': i, 'answer': expected[i - 1], 'evidence': 'x:1'} for i in range(1, len(expected) + 1)]",
        "print(json.dumps({'answers': answers, 'fixes': (['добавьте тест'] if fix else [])}))",
    ]
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path


def harness(tmp_path: Path, command: list[str], *, gates: bool = False) -> str:
    gate = '\n[gates]\nfast = [["python3", "-c", "raise SystemExit(1)"]]\n' if gates else ""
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
{gate}"""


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
    return root


def load(repo: Path) -> tuple[rg.Rules, policy.Policy]:
    pol = policy.load(repo / "harness.toml")
    return rg.rules_from(pol), pol


def add_tree(repo: Path) -> Path:
    tree = repo / ".worktrees" / "task-12"
    git(repo, "worktree", "add", "-q", "-b", "card/task-12", str(tree))
    git(tree, "config", "user.email", "t@t")
    git(tree, "config", "user.name", "t")
    return tree


def setup(
    repo: Path, tmp_path: Path, command: list[str], *, gates: bool = False
) -> tuple[rg.Rules, policy.Policy, Path]:
    (repo / "harness.toml").write_text(harness(tmp_path, command, gates=gates), encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-q", "-m", "init: harness")
    tree = add_tree(repo)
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
    cycle.approve_auto(tree, "TASK-12", rules, verifier=command, evidence="auto/TASK-12/1-design")
    auto.submit(tree, "TASK-12", rules, pol)
    return rules, pol, tree


def test_result_approve_writes_acceptance(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, 7)
    rules, pol, _tree = setup(repo, tmp_path, ["python3", str(script)])
    out = auto.command(repo, rules, pol)
    assert "результат принят" in out and "main = " in out
    record = rg.read_record(rg.acceptance_path(repo, "TASK-12"))
    assert record is not None and record["mode"] == "auto" and record["verdict"] == "approve"
    assert record["merge_sha"] is not None
    assert not rg.request_path(repo, "TASK-12").exists()


def test_result_approves_docs_only_card(repo: Path, tmp_path: Path) -> None:
    """Документная карточка: работа вне code_paths проходит подачу и приёмку result."""
    script = verifier(tmp_path, 7)
    (repo / "harness.toml").write_text(harness(tmp_path, ["python3", str(script)]), encoding="utf-8")
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-q", "-m", "init: harness")
    tree = add_tree(repo)
    folder = tree / "docs/cycle/TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    (tree / "ARCHITECTURE.md").write_text("# архитектура\n\nНовый раздел.\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "TASK-12: spec, plan и документ")
    rules, pol = load(repo)
    cycle.approve_auto(tree, "TASK-12", rules, verifier=["python3", str(script)], evidence="auto/TASK-12/1-design")
    assert auto.submit(tree, "TASK-12", rules, pol) == "TASK-12: заявка result, попытка 1"
    out = auto.command(repo, rules, pol)
    assert "результат принят" in out
    record = rg.read_record(rg.acceptance_path(repo, "TASK-12"))
    assert record is not None and record["verdict"] == "approve"
    assert (repo / "ARCHITECTURE.md").read_text(encoding="utf-8").startswith("# архитектура")


def test_result_fix(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, 7, fix=True)
    rules, pol, tree = setup(repo, tmp_path, ["python3", str(script)])
    out = auto.command(repo, rules, pol)
    assert "отказ авто-приёмки" in out
    record = rg.read_record(rg.rejection_path(tree, "TASK-12"))
    assert record is not None and record["stage"] == "result" and record["fixes"] == ["добавьте тест"]
    assert not rg.acceptance_path(repo, "TASK-12").exists()


def test_result_gate_red_skips_verifier(repo: Path, tmp_path: Path) -> None:
    marker = tmp_path / "called"
    script = verifier(tmp_path, 7, marker=marker)
    rules, pol, tree = setup(repo, tmp_path, ["python3", str(script)], gates=True)
    out = auto.command(repo, rules, pol)
    assert "детерминированные проверки красные" in out
    assert not marker.exists()
    assert not rg.acceptance_path(repo, "TASK-12").exists()
    record = rg.read_record(rg.rejection_path(tree, "TASK-12"))
    assert record is not None and any(".log" in str(fix) for fix in record["fixes"])


def test_result_waits_dirty_main(repo: Path, tmp_path: Path) -> None:
    script = verifier(tmp_path, 7)
    rules, pol, _tree = setup(repo, tmp_path, ["python3", str(script)])
    (repo / "harness.toml").write_text(
        (repo / "harness.toml").read_text(encoding="utf-8") + "\n# dirty\n", encoding="utf-8"
    )
    out = auto.command(repo, rules, pol)
    assert "ждёт main" in out
    assert rg.request_path(repo, "TASK-12").exists()


def test_result_only_folds_identical_new_artifacts(repo: Path, tmp_path: Path) -> None:
    rules, _, tree = setup(repo, tmp_path, ["python3"])
    (tree / "docs/cycle/TASK-12/plan.md").write_text("# план")
    for name in ("TASK-12/report.md", "TASK-13/spec.md"):
        path = tree / "docs/cycle" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(SPEC)
    git(tree, "add", "docs")
    diff = rg.git(tree, "diff", "--binary", "main")
    spec = SPEC.encode()
    plan = "# план".encode()
    artifacts = dict(zip(rules.cycle.rel_paths("TASK-12"), (spec, plan), strict=True))
    compact = auto._packet_diff(diff, artifacts)
    assert compact.count(rg.sha(spec).encode()) == 1
    assert compact.count(rg.sha(plan).encode()) == 1
    assert compact.count(b"+# TASK-12") == 2
    assert b"new file mode 100644" in compact and b"+STATUSES" in compact
    assert auto._packet_diff(diff, {key: data + b" " for key, data in artifacts.items()}) == diff
    for change in (b"deleted file mode 100644", b"new file mode 100755", b"old mode 100644"):
        altered = diff.replace(b"new file mode 100644", change)
        assert auto._packet_diff(altered, artifacts) == altered
