"""Планировщик ZCode: пауза и пробуждение автозадач воркера.

Кит не создаёт задачи. Он ставит на паузу и будит задачи из
`[worker] zcode_automation_ids`. Режим событийный: воркер спит, пока нет
работы, и просыпается по действию владельца или эстафете.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from harness_kit.policy import Policy

WAKE_DELAY_MS = 90_000  # через сколько секунд после пробуждения запускать задачу


@dataclass(frozen=True)
class Result:
    """Итог команды: код выхода и строка для агента."""

    code: int
    text: str


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def _db(pol: Policy) -> Path:
    if not pol.zcode_worker_ids:
        raise SystemExit("нет [worker] zcode_automation_ids: планировщик не настроен")
    if pol.zcode_scheduler_db is None:
        raise SystemExit("нет [worker] zcode_scheduler_db: укажите путь к базе планировщика")
    path = pol.zcode_scheduler_db
    if not path.is_file():
        raise SystemExit(f"нет базы планировщика: {path}")
    return path


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=rw", uri=True, timeout=10)


def _session_task(db: sqlite3.Connection, session: str) -> str:
    """Автозадача, которая запустила сессию."""
    row = db.execute(
        "select automation_id from automation_runs where session_id=? order by scheduled_at desc limit 1",
        (session,),
    ).fetchone()
    if row is None:
        raise SystemExit(f"сессия {session} не найдена в automation_runs")
    return str(row[0])


def _checked(pol: Policy, automation: str) -> str:
    if automation not in pol.zcode_worker_ids:
        raise SystemExit(f"{automation}: задача не входит в [worker] zcode_automation_ids")
    return automation


def pause(pol: Policy, *, session: str = "", automation: str = "") -> Result:
    """Поставить задачу на паузу: сессию или явный id."""
    path = _db(pol)
    db = _connect(path)
    try:
        target = _checked(pol, automation) if automation else ""
        if not target:
            if not session:
                raise SystemExit("cycle pause: нужен --session или --automation")
            target = _checked(pol, _session_task(db, session))
        db.execute(
            "update automations set enabled=0, lifecycle_status='paused', updated_at=? where automation_id=?",
            (_now_ms(), target),
        )
        db.commit()
        return Result(0, f"{target}: пауза")
    finally:
        db.close()


def wake(
    pol: Policy, *, count: int | None = None, session: str = "", dry_run: bool = False
) -> Result:
    """Разбудить задачи: свои по сессии, иначе задачи на паузе (не больше count)."""
    path = _db(pol)
    db = _connect(path)
    try:
        if session:
            targets = [_checked(pol, _session_task(db, session))]
        else:
            marks = ",".join("?" for _ in pol.zcode_worker_ids)
            rows = db.execute(
                "select automation_id from automations"
                f" where automation_id in ({marks}) and (enabled=0 or lifecycle_status='paused')"
                " order by coalesce(last_run_at, 0)",
                pol.zcode_worker_ids,
            ).fetchall()
            targets = [str(row[0]) for row in rows]
            if count is not None:
                targets = targets[:count]
        if not targets:
            return Result(0, "нет задач на паузе")
        if dry_run:
            return Result(0, "разбудил бы: " + ", ".join(targets))
        now = _now_ms()
        for target in targets:
            db.execute(
                "update automations set enabled=1, lifecycle_status='active', updated_at=?, next_run_at=?"
                " where automation_id=?",
                (now, now + WAKE_DELAY_MS, target),
            )
        db.commit()
        return Result(0, "разбужены: " + ", ".join(targets))
    finally:
        db.close()
