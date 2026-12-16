"""Приоритеты таблицы «Карточка | Этап» для cycle next."""

from __future__ import annotations

import re
from pathlib import Path

from harness_kit import review

PRIORITY = {"на доработке": 1, "конфликт": 1, "в работе": 2, "на автоприёмке": 3, "открыта": 4}
INACTIVE = {"влита", "отклонена", "вопросы владельцу", "ждёт решения", "заблокирована"}


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip()[1:-1].split("|")]


def stages(path: Path, rules: review.Rules) -> dict[str, str]:
    """Проверить таблицу целиком, сохранить порядок внутри группы."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise SystemExit(f"cycle next: {path}: {exc}") from exc
    headers = []
    for i, line in enumerate(lines):
        cells = _cells(line)
        if "Карточка" in cells and "Этап" in cells:
            headers.append((i, cells))
    if len(headers) != 1:
        raise SystemExit(f"{path}: нужна одна таблица с колонками «Карточка» и «Этап»")
    start, header = headers[0]
    card_col, stage_col = header.index("Карточка"), header.index("Этап")
    seen: set[str] = set()
    rows = {}
    for i, line in enumerate(lines[start + 1 :], start + 2):
        line = line.strip()
        if not line:
            continue
        if line.startswith("#") or (not line.startswith("|") and not lines[i - 2].strip() and "|" not in line):
            break
        fields = _cells(line)
        if not line.startswith("|") or not line.endswith("|") or len(fields) != len(header):
            raise SystemExit(f"{path}:{i}: неверное число колонок")
        if i == start + 2:
            if not all(re.fullmatch(r":?-+:?", x) for x in fields):
                raise SystemExit(f"{path}:{i}: нет разделителя таблицы")
            continue
        card = fields[card_col].partition(" ")[0]
        stage = fields[stage_col]
        if not rules.card_id.fullmatch(card) or card.casefold() in seen:
            raise SystemExit(f"{path}:{i}: неверный или повторный номер карточки {card!r}")
        seen.add(card.casefold())
        rows[card] = stage
        if stage not in PRIORITY and stage not in INACTIVE:
            raise SystemExit(f"{path}:{i}: неизвестный этап {stage!r}")
    if not seen:
        raise SystemExit(f"{path}: таблица без карточек")
    return rows


def candidates(path: Path, rules: review.Rules) -> list[tuple[str, str]]:
    active = (row for row in stages(path, rules).items() if row[1] in PRIORITY)
    return sorted(active, key=lambda row: PRIORITY[row[1]])
