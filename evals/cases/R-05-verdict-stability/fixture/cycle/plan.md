# TASK-1 — план

## Шаги
1. Добавить `now_iso` в `app/clock.py`: `datetime.now(timezone.utc).isoformat()`.
2. Добавить тест в `tests/test_clock.py`.

## Файлы
- `app/clock.py`
- `tests/test_clock.py`

## Тесты
- Результат оканчивается на `+00:00`.

## Риски и откат
- Откат — revert коммита.
