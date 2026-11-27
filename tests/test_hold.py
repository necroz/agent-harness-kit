"""Отметка «на приёмке»: cycle hold и release, правило сторожа для воркера."""

import subprocess
from pathlib import Path

import pytest

from harness_kit import cli, cycle, guard, policy
from harness_kit import review as rg


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


HARNESS = """[project]
name = "demo"
level = "strict"
[review]
reviewer = "demo-reviewer"
cards_glob = "docs/tasks/*.md"
[cycle]
owner_session_approves = {chat}
"""

CARDS = """# Карточки

## TASK-12 — справочник статусов
- Файлы: `src/statuses.py`

## TASK-13 — другое
- Файлы: `src/other.py`
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "worker")  # воркеру коммит в main запрещён другим правилом
    git(root, "config", "user.email", "t@t")
    git(root, "config", "user.name", "Владелец")
    (root / "docs" / "tasks").mkdir(parents=True)
    (root / "docs" / "tasks" / "TASKS.md").write_text(CARDS, encoding="utf-8")
    (root / "harness.toml").write_text(HARNESS.format(chat="true"), encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def rules(repo: Path) -> rg.Rules:
    return rg.rules_from(policy.load(repo / "harness.toml"))


# --- Команды -----------------------------------------------------------------------


def test_hold_writes_record_in_common_git_dir(repo):
    assert cycle.hold(repo, ["TASK-12"], rules(repo), note="приёмка") == ["TASK-12: на приёмке"]
    record = rg.read_record(repo / ".git" / "harness" / "holds" / "TASK-12.json")
    assert record is not None and record["card"] == "TASK-12" and record["by"] == "Владелец"
    assert record["note"] == "приёмка" and record["at"]


def test_hold_is_visible_from_linked_worktree(repo):
    git(repo, "worktree", "add", "-q", "-b", "card/task-12", str(repo / ".worktrees" / "task-12"))
    cycle.hold(repo, ["TASK-12"], rules(repo))
    linked = policy.load(repo / ".worktrees" / "task-12" / "harness.toml")
    assert set(linked.held_cards()) == {"TASK-12"}


def test_release_removes_hold(repo):
    cycle.hold(repo, ["TASK-12", "TASK-13"], rules(repo))
    assert cycle.release(repo, ["TASK-12"], rules(repo)) == ["TASK-12: снята с приёмки"]
    assert set(policy.load(repo / "harness.toml").held_cards()) == {"TASK-13"}
    assert cycle.release(repo, ["TASK-12"], rules(repo)) == ["TASK-12: не на приёмке"]


def test_hold_unknown_card_is_refused(repo):
    with pytest.raises(SystemExit, match="TASK-99"):
        cycle.hold(repo, ["TASK-99"], rules(repo))


def test_status_shows_hold_first(repo):
    cycle.hold(repo, ["TASK-12"], rules(repo))
    first = cycle.status(repo, "TASK-12", rules(repo)).splitlines()[0]
    assert first.startswith("TASK-12: на приёмке у владельца с ") and "(Владелец)" in first


def test_cli_hold_and_release(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "hold", "TASK-12", "TASK-13"]) == 0
    assert cli.main(["cycle", "release", "TASK-13"]) == 0
    out = capsys.readouterr().out
    assert "TASK-12: на приёмке" in out and "TASK-13: снята с приёмки" in out


def test_broken_hold_record_does_not_hide_card(repo):
    holds = repo / ".git" / "harness" / "holds"
    holds.mkdir(parents=True)
    (holds / "TASK-12.json").write_text("{не json", encoding="utf-8")
    assert set(policy.load(repo / "harness.toml").held_cards()) == {"TASK-12"}


# --- Сторож ------------------------------------------------------------------------


def bash(repo: Path, command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo)}


def decide(repo: Path, event: dict, *, worker: bool):
    return guard.decide(event, policy.load(repo / "harness.toml"), is_automation=worker)


@pytest.mark.parametrize(
    "command",
    [
        "git worktree add .worktrees/task-12 -b card/task-12",
        "git commit -m 'TASK-12: код'",
        "harness-kit cycle draft TASK-12",
        "harness-kit review run TASK-12",
        "cd .worktrees/task-12 && git status",
    ],
)
def test_worker_cannot_touch_held_card(repo, command):
    cycle.hold(repo, ["TASK-12"], rules(repo))
    reason = decide(repo, bash(repo, command), worker=True)
    assert reason is not None and "TASK-12 на приёмке у владельца" in reason


def test_worker_cannot_edit_files_of_held_card(repo):
    cycle.hold(repo, ["TASK-12"], rules(repo))
    event = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(repo / "docs/cycle/TASK-12/spec.md")},
        "cwd": str(repo),
    }
    assert decide(repo, event, worker=True) is not None


@pytest.mark.parametrize(
    "command", ["harness-kit cycle draft TASK-13", "git commit -m 'TASK-120: другое'", "git status"]
)
def test_worker_may_take_other_cards(repo, command):
    cycle.hold(repo, ["TASK-12"], rules(repo))
    assert decide(repo, bash(repo, command), worker=True) is None


def test_owner_session_may_work_on_held_card(repo):
    cycle.hold(repo, ["TASK-12"], rules(repo))
    assert decide(repo, bash(repo, "git commit -m 'TASK-12: код'"), worker=False) is None


def test_without_hold_worker_may_take_card(repo):
    assert decide(repo, bash(repo, "harness-kit cycle draft TASK-12"), worker=True) is None


@pytest.mark.parametrize("command", ["harness-kit cycle hold TASK-12", "harness-kit cycle release TASK-12"])
def test_hold_commands_follow_approve_rules(repo, command):
    assert decide(repo, bash(repo, command), worker=True) is not None
    assert decide(repo, bash(repo, command), worker=False) is None
    (repo / "harness.toml").write_text(HARNESS.format(chat="false"), encoding="utf-8")
    assert decide(repo, bash(repo, command), worker=False) is not None


def test_nobody_writes_hold_records_directly(repo):
    command = "echo '{}' > .git/harness/holds/TASK-12.json"
    assert decide(repo, bash(repo, command), worker=False) is not None


def test_worker_may_read_held_card(repo):
    cycle.hold(repo, ["TASK-12"], rules(repo))
    assert decide(repo, bash(repo, "harness-kit cycle status TASK-12"), worker=True) is None
    assert decide(repo, bash(repo, "harness-kit cycle show TASK-12"), worker=True) is None
    event = {
        "tool_name": "Read",
        "tool_input": {"file_path": str(repo / "docs/cycle/TASK-12/spec.md")},
        "cwd": str(repo),
    }
    assert decide(repo, event, worker=True) is None
    assert decide(repo, bash(repo, "harness-kit cycle status TASK-12 && git branch -D card/task-12"), worker=True)
