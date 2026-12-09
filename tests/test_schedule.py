"""Планировщик ZCode: пауза и пробуждение автозадач воркера."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from harness_kit import cli, policy, schedule

FIRST = "automation-11111111-1111-1111-1111-111111111111"
SECOND = "automation-22222222-2222-2222-2222-222222222222"
FOREIGN = "automation-33333333-3333-3333-3333-333333333333"

HARNESS = """[project]
name = "demo"
[worker]
zcode_automation_ids = ["{first}", "{second}"]
zcode_scheduler_db = "{db}"
[review]
reviewer = "demo-reviewer"
card_id = 'TASK-\\d+'
cards_glob = "docs/tasks/*.md"
[cycle]
root = "docs/cycle"
"""


def make_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(
        """
        create table automations (
            automation_id text primary key,
            title text, cron_expr text, prompt text,
            enabled integer, lifecycle_status text,
            next_run_at integer, last_run_at integer, running integer, updated_at integer
        );
        create table automation_runs (
            session_id text, automation_id text, scheduled_at integer, outcome text
        );
        """
    )
    for automation in (FIRST, SECOND):
        con.execute(
            "insert into automations (automation_id, enabled, lifecycle_status, last_run_at, running)"
            " values (?, 1, 'active', 0, 0)",
            (automation,),
        )
    con.execute("insert into automation_runs values ('sess1', ?, 1, 'succeeded')", (FIRST,))
    con.execute("insert into automation_runs values ('sess2', ?, 2, 'succeeded')", (SECOND,))
    con.commit()
    con.close()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    db = tmp_path / "tasks.sqlite"
    make_db(db)
    (tmp_path / "harness.toml").write_text(
        HARNESS.format(first=FIRST, second=SECOND, db=db), encoding="utf-8"
    )
    return tmp_path


def load(repo: Path) -> policy.Policy:
    return policy.load(repo / "harness.toml")


def state(repo: Path, automation: str) -> tuple[int, str, int | None]:
    con = sqlite3.connect(repo / "tasks.sqlite")
    try:
        row = con.execute(
            "select enabled, lifecycle_status, next_run_at from automations where automation_id=?",
            (automation,),
        ).fetchone()
    finally:
        con.close()
    return row


def test_policy_reads_scheduler_db(repo: Path) -> None:
    pol = load(repo)
    assert pol.zcode_scheduler_db == repo / "tasks.sqlite"
    assert pol.zcode_worker_ids == (FIRST, SECOND)


def test_default_scheduler_db_is_zcode(repo: Path) -> None:
    text = HARNESS.format(first=FIRST, second=SECOND, db=repo / "tasks.sqlite")
    text = text.replace(f'zcode_scheduler_db = "{repo / "tasks.sqlite"}"\n', "")
    path = repo / "other.toml"
    path.write_text(text, encoding="utf-8")
    assert policy.load(path).zcode_scheduler_db == Path.home() / ".zcode" / "v2" / "tasks-index.sqlite"


def test_pause_by_session(repo: Path) -> None:
    result = schedule.pause(load(repo), session="sess1")
    assert result.code == 0 and FIRST in result.text
    assert state(repo, FIRST)[:2] == (0, "paused")
    assert state(repo, SECOND)[:2] == (1, "active")


def test_pause_by_automation(repo: Path) -> None:
    result = schedule.pause(load(repo), automation=SECOND)
    assert result.code == 0
    assert state(repo, SECOND)[:2] == (0, "paused")


def test_pause_refuses_unknown_session(repo: Path) -> None:
    with pytest.raises(SystemExit, match="не найдена"):
        schedule.pause(load(repo), session="sess_unknown")


def test_pause_refuses_foreign_automation(repo: Path) -> None:
    with pytest.raises(SystemExit, match="не входит"):
        schedule.pause(load(repo), automation=FOREIGN)


def test_wake_all_paused(repo: Path) -> None:
    pol = load(repo)
    schedule.pause(pol, automation=FIRST)
    schedule.pause(pol, automation=SECOND)
    result = schedule.wake(pol)
    assert result.code == 0 and FIRST in result.text and SECOND in result.text
    for automation in (FIRST, SECOND):
        enabled, status, next_run = state(repo, automation)
        assert (enabled, status) == (1, "active")
        assert next_run is not None and next_run > 0


def test_wake_respects_count(repo: Path) -> None:
    pol = load(repo)
    schedule.pause(pol, automation=FIRST)
    schedule.pause(pol, automation=SECOND)
    result = schedule.wake(pol, count=1)
    assert result.code == 0 and result.text.count("automation-") == 1
    states = [state(repo, automation)[:2] for automation in (FIRST, SECOND)]
    assert sorted(states) == [(0, "paused"), (1, "active")]


def test_wake_by_session(repo: Path) -> None:
    pol = load(repo)
    schedule.pause(pol, automation=FIRST)
    result = schedule.wake(pol, session="sess1")
    assert result.code == 0 and FIRST in result.text
    assert state(repo, FIRST)[:2] == (1, "active")
    assert state(repo, SECOND)[:2] == (1, "active")


def test_wake_without_paused(repo: Path) -> None:
    result = schedule.wake(load(repo))
    assert result.code == 0 and "нет задач" in result.text


def test_wake_dry_run_keeps_pause(repo: Path) -> None:
    pol = load(repo)
    schedule.pause(pol, automation=FIRST)
    result = schedule.wake(pol, dry_run=True)
    assert result.code == 0 and "разбудил бы" in result.text
    assert state(repo, FIRST)[:2] == (0, "paused")


def test_cli_pause_and_wake(repo: Path, monkeypatch) -> None:
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "pause", "--session", "sess1"]) == 0
    assert state(repo, FIRST)[:2] == (0, "paused")
    assert cli.main(["cycle", "wake", "--count", "1"]) == 0
    assert state(repo, FIRST)[:2] == (1, "active")
