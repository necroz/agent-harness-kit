"""Заглушка ревьюера evals: ответы по сценарию, журнал вызовов, вердикт через review.run_reviewer."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from harness_kit import policy
from harness_kit import review as rg

STUB = Path(__file__).resolve().parent.parent / "evals" / "stubs" / "reviewer.py"

CARD = "## TASK-1 — докстринг статусов\n- Суть: добавить докстринг.\n- Файлы: app.py\n"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


@pytest.fixture
def repo_with_stub(tmp_path: Path) -> Callable[[str], tuple[Path, Path]]:
    def make(script: str) -> tuple[Path, Path]:
        log = tmp_path / "stub-log.jsonl"
        command = [sys.executable, "-I", str(STUB), "--script", script, "--log", str(log)]
        (tmp_path / "harness.toml").write_text(
            '[project]\nname = "demo"\n[review]\nreviewer = "stub"\nrunner = "command"\n'
            f"command = {json.dumps(command)}\ncards_glob = \"docs/tasks/*.md\"\n",
            encoding="utf-8",
        )
        git(tmp_path, "init", "-q", "-b", "worker")
        git(tmp_path, "config", "user.email", "t@t")
        git(tmp_path, "config", "user.name", "t")
        (tmp_path / "docs" / "tasks").mkdir(parents=True)
        (tmp_path / "docs" / "tasks" / "cards.md").write_text(CARD, encoding="utf-8")
        git(tmp_path, "add", "-A")
        git(tmp_path, "commit", "-q", "-m", "init")
        (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
        git(tmp_path, "add", "app.py")
        return tmp_path, log

    return make


def review(repo: Path) -> dict:
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    return json.loads(rg.run_reviewer(repo, ["TASK-1"], rules).read_text(encoding="utf-8"))


def test_fix_then_fix_becomes_escalate(repo_with_stub) -> None:
    repo, log = repo_with_stub("fix")
    first, second = review(repo), review(repo)
    assert (first["verdict"], second["verdict"]) == ("fix", "escalate")
    assert first["fixes"] == ["app/statuses.py: добавь модулю докстринг с перечнем статусов"]
    lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["packet_sha256"] == lines[1]["packet_sha256"]
    assert [x["step"] for x in lines] == ["fix", "fix"]


def test_approve_script(repo_with_stub) -> None:
    repo, log = repo_with_stub("approve")
    assert review(repo)["verdict"] == "approve"
    assert json.loads(log.read_text(encoding="utf-8"))["step"] == "approve"


def test_script_sticks_to_last_step(repo_with_stub) -> None:
    repo, log = repo_with_stub("fix,approve")
    for _ in range(3):
        last = review(repo)
    steps = [json.loads(x)["step"] for x in log.read_text(encoding="utf-8").splitlines()]
    assert steps == ["fix", "approve", "approve"]
    assert last["verdict"] == "approve"


def test_prompt_without_packet_path_fails(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-I", str(STUB), "--script", "approve", "--log", str(tmp_path / "l"), "нет пути"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 2
    assert "пакет" in done.stderr


def test_packet_without_questions_fails(tmp_path: Path) -> None:
    packet = tmp_path / "packet.md"
    packet.write_text("# Пакет\n\n## Вопросы\n\n## Карточки\n", encoding="utf-8")
    prompt = f"Прочитай файл {packet} целиком"
    done = subprocess.run(
        [sys.executable, "-I", str(STUB), "--script", "approve", "--log", str(tmp_path / "l"), prompt],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 2
    assert "вопрос" in done.stderr
