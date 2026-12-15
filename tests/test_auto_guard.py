"""Сторож авто-приёмки: заявка блокирует воркера, verifier только читает."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from harness_kit import guard, policy

HARNESS = """[project]
name = "demo"
level = "strict"
[branches]
worker = "worker"
[review]
reviewer = "demo-reviewer"
[cycle]
owner_session_approves = true
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "worker")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "harness.toml").write_text(HARNESS, encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def decide(repo: Path, event: dict, *, worker: bool, verifier: bool = False) -> str | None:
    return guard.decide(event, policy.load(repo / "harness.toml"), is_automation=worker, verifier=verifier)


def bash(repo: Path, command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo)}


def test_worker_cannot_run_auto(repo: Path) -> None:
    reason = decide(repo, bash(repo, "harness-kit cycle auto"), worker=True)
    assert reason is not None and "владелец" in reason


def test_worker_may_submit(repo: Path) -> None:
    assert decide(repo, bash(repo, "harness-kit cycle submit TASK-12"), worker=True) is None


def test_pending_request_blocks_worker(repo: Path) -> None:
    requests = repo / ".git" / "harness" / "requests"
    requests.mkdir(parents=True)
    (requests / "TASK-12.json").write_text('{"card": "TASK-12"}', encoding="utf-8")
    assert decide(repo, bash(repo, "git commit -m 'TASK-12: код'"), worker=True) is not None
    assert decide(repo, bash(repo, "harness-kit cycle draft TASK-12"), worker=True) is not None
    assert decide(repo, bash(repo, "harness-kit cycle status TASK-12"), worker=True) is None
    assert decide(repo, bash(repo, "harness-kit cycle submit TASK-12 --cancel"), worker=True) is None


def request_mark(repo: Path) -> None:
    requests = repo / ".git" / "harness" / "requests"
    requests.mkdir(parents=True, exist_ok=True)
    (requests / "TASK-12.json").write_text('{"card": "TASK-12"}', encoding="utf-8")


def test_pending_request_allows_unclaim(repo: Path) -> None:
    request_mark(repo)
    assert decide(repo, bash(repo, "harness-kit cycle unclaim TASK-12 --session x"), worker=True) is None
    assert (
        decide(repo, bash(repo, "cd .worktrees/task-12 && harness-kit cycle unclaim TASK-12 --session x"), worker=True)
        is None
    )


def test_pending_request_allows_readonly_with_cd(repo: Path) -> None:
    request_mark(repo)
    assert decide(repo, bash(repo, "cd .worktrees/task-12 && harness-kit cycle status TASK-12"), worker=True) is None
    assert decide(repo, bash(repo, "cd .worktrees/task-12 && harness-kit cycle show TASK-12"), worker=True) is None


def test_pending_request_blocks_code_with_cd(repo: Path) -> None:
    request_mark(repo)
    assert decide(repo, bash(repo, "cd .worktrees/task-12 && git commit -m 'TASK-12: код'"), worker=True) is not None
    assert decide(repo, bash(repo, "cd .worktrees/task-12 && make test"), worker=True) is not None


def test_leading_assignment_does_not_crash(repo: Path) -> None:
    request_mark(repo)
    assert guard.drop_redirects(()) == ()
    assert decide(repo, bash(repo, "out=log; harness-kit cycle auto"), worker=True) is not None
    assert decide(repo, bash(repo, "out=1; harness-kit cycle status TASK-12"), worker=True) is None


def test_held_card_readonly_with_cd(repo: Path) -> None:
    holds = repo / ".git" / "harness" / "holds"
    holds.mkdir(parents=True)
    (holds / "TASK-12.json").write_text('{"card": "TASK-12"}', encoding="utf-8")
    assert decide(repo, bash(repo, "cd .worktrees/task-12 && harness-kit cycle status TASK-12"), worker=True) is None
    assert decide(repo, bash(repo, "harness-kit cycle unclaim TASK-12 --session x"), worker=True) is not None


def test_nobody_writes_request_records(repo: Path) -> None:
    assert decide(repo, bash(repo, "echo '{}' > .git/harness/requests/TASK-12.json"), worker=False) is not None


def test_verifier_reads_only(repo: Path) -> None:
    event = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(repo / "docs/cycle/TASK-12/spec.md")},
        "cwd": str(repo),
    }
    assert decide(repo, event, worker=False, verifier=True) is not None
    assert decide(repo, bash(repo, "git commit -m x"), worker=False, verifier=True) is not None
    read = {
        "tool_name": "Read",
        "tool_input": {"file_path": str(repo / "docs/cycle/TASK-12/spec.md")},
        "cwd": str(repo),
    }
    assert decide(repo, read, worker=False, verifier=True) is None


def test_pending_worker_can_read_and_return_to_main(repo: Path) -> None:
    request_mark(repo)
    tree = repo / ".worktrees" / "task-12"
    tree.mkdir(parents=True)
    for action in ("status", "show"):
        cmd = f"cd .worktrees/task-12 && harness-kit cycle {action} TASK-12"
        assert decide(repo, bash(repo, cmd), worker=True) is None
        assert decide(repo, bash(repo, cmd + " && touch file"), worker=True) is not None
        assert decide(repo, bash(repo, cmd + " > file"), worker=True) is not None
    assert decide(repo, bash(tree, f"cd {repo}"), worker=True) is None
    assert decide(repo, bash(tree, "cd ../.. && harness-kit cycle unclaim TASK-12"), worker=True) is None
    assert decide(repo, bash(repo, "harness-kit cycle unclaim TASK-12 --force"), worker=True) is not None
    assert decide(repo, bash(repo, "harness-kit cycle claim TASK-12"), worker=True) is not None
    assert decide(repo, bash(tree, "touch file"), worker=True) is not None


def test_worker_can_finish_after_submit(repo: Path) -> None:
    cmd = (
        "cd .worktrees/task-12 && harness-kit cycle submit TASK-12 && cd ../.."
        " && .venv/bin/python scripts/queue_stage.py TASK-12 'на автоприёмке'"
    )
    assert decide(repo, bash(repo, cmd), worker=True) is None
    request_mark(repo)
    for step in (
        'harness-kit cycle unclaim TASK-12 --session "$ZCODE_SESSION_ID"',
        ".venv/bin/python scripts/worker_slots.py --release",
        ".venv/bin/python scripts/notes_append.py journal --text-file - --rotate 400 <<'EOF'\nTASK-12\nEOF",
        ".venv/bin/python scripts/notes_append.py progress --text-file - --rotate 400 <<'EOF'\nTASK-12\nEOF",
        'harness-kit cycle wake --session "$ZCODE_SESSION_ID"',
    ):
        assert decide(repo, bash(repo, step), worker=True) is None
    assert decide(repo, bash(repo, cmd), worker=True) is not None
