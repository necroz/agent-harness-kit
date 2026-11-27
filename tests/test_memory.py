"""Память воркера: длинный журнал — индекс плюс одна запись на файл."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness_kit import memory as wm

DECISIONS = """# Принятые решения

Формат: вопрос → варианты → решение и почему.

## D-1. Хранение секретов
- Решение: (в).

## D-116
- первая запись с этим номером

## D-116
- вторая запись с тем же номером

## 2026-10-06 (воркер, задача TASK-195) — D-183: красный baseline
```
## это не заголовок, а строка в блоке кода
```
- текст

## D-243 (2026-11-03, сессия владельца): разделение
окружений на стенде
"""

QUESTIONS = """# Открытые вопросы

## РЕШЕНО ПОЛЬЗОВАТЕЛЕМ (2026-09-03)
- **Q-1** → РЕШЕНО.

## Q-7. Миграция схемы — СНЯТО (2026-09-03)
- Вопрос закрыт.

## Q-52. Лимит источника. Статус: ОТКРЫТ (наблюдение, не блокер).

## Q-53. Единицы измерения. Статус: ОТКРЫТ.
- Ответ получен. Статус: ЗАКРЫТ (ответ владельца 2026-10-01).

## Q-55. Справочник
- текст без статуса
"""


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "DECISIONS.md").write_text(DECISIONS, encoding="utf-8")
    (tmp_path / "OPEN_QUESTIONS.md").write_text(QUESTIONS, encoding="utf-8")
    return tmp_path


def run(root: Path, *args: str) -> int:
    out = wm.run(root, *args)
    if out:
        print(out)
    return 0


def files(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def rebuilt(folder: Path) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in sorted(folder.iterdir()))


def test_split_puts_each_entry_in_its_own_file(root: Path) -> None:
    assert run(root, "split", "decisions") == 0
    folder = root / "decisions"
    assert files(folder) == [
        "0000-preamble.md",
        "0001-D-1.md",
        "0002-D-116.md",
        "0003-D-116.md",
        "0004-note.md",
        "0005-D-243.md",
    ]
    assert rebuilt(folder) == DECISIONS
    assert (folder / "0005-D-243.md").read_text(encoding="utf-8").endswith("окружений на стенде\n")


def test_split_keeps_backup_and_writes_index(root: Path) -> None:
    run(root, "split", "decisions")
    (backup,) = root.glob("DECISIONS.md.bak-*")
    assert backup.read_text(encoding="utf-8") == DECISIONS
    index = (root / "DECISIONS.md").read_text(encoding="utf-8")
    assert "Формат: вопрос → варианты → решение и почему." in index
    assert "- [D-1](decisions/0001-D-1.md) — D-1. Хранение секретов" in index
    assert "- [D-116](decisions/0003-D-116.md) — D-116" in index
    assert "- [без номера](decisions/0004-note.md) — 2026-10-06 (воркер, задача TASK-195) — D-183" in index
    assert "## это не заголовок" not in index
    assert "harness-kit memory add decisions" in index


def test_split_twice_is_refused_and_changes_nothing(root: Path) -> None:
    run(root, "split", "decisions")
    index = (root / "DECISIONS.md").read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="уже разбит"):
        run(root, "split", "decisions")
    assert (root / "DECISIONS.md").read_text(encoding="utf-8") == index
    assert len(list(root.glob("DECISIONS.md.bak-*"))) == 1


def test_question_status_comes_from_last_status_mark(root: Path) -> None:
    run(root, "split", "questions")
    index = (root / "OPEN_QUESTIONS.md").read_text(encoding="utf-8")
    assert "- [Q-52](questions/0003-Q-52.md) — ОТКРЫТ — Q-52. Лимит источника." in index
    assert "- [Q-53](questions/0004-Q-53.md) — ЗАКРЫТ —" in index
    assert "- [Q-7](questions/0002-Q-7.md) — СНЯТО —" in index
    assert "- [Q-55](questions/0005-Q-55.md) — не указан —" in index
    assert "- [без номера](questions/0001-note.md) — РЕШЕНО —" in index
    assert "Открытые: Q-52." in index
    assert rebuilt(root / "questions") == QUESTIONS


def test_long_heading_is_shortened_in_index(root: Path) -> None:
    (root / "DECISIONS.md").write_text("## D-9. " + "очень длинно " * 30 + "\n", encoding="utf-8")
    run(root, "split", "decisions")
    line = next(s for s in (root / "DECISIONS.md").read_text(encoding="utf-8").splitlines() if s.startswith("- [D-9]"))
    assert line.endswith("…") and len(line) < 200


def test_add_decision_takes_next_number(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(root, "split", "decisions")
    assert run(root, "add", "decisions", "Ветка воркера (2026-11-09)") == 0
    path = root / "decisions" / "0006-D-244.md"
    assert capsys.readouterr().out.strip().endswith("decisions/0006-D-244.md")
    assert path.read_text(encoding="utf-8").startswith("## D-244. Ветка воркера (2026-11-09)\n")
    assert "- [D-244](decisions/0006-D-244.md) — D-244. Ветка воркера" in (root / "DECISIONS.md").read_text(
        encoding="utf-8"
    )


def test_added_question_is_open(root: Path) -> None:
    run(root, "split", "questions")
    run(root, "add", "questions", "Формат дат")
    path = root / "questions" / "0006-Q-56.md"
    assert "Статус: ОТКРЫТ" in path.read_text(encoding="utf-8")
    assert "Открытые: Q-52, Q-56." in (root / "OPEN_QUESTIONS.md").read_text(encoding="utf-8")


def test_index_follows_edited_files(root: Path) -> None:
    run(root, "split", "questions")
    entry = root / "questions" / "0003-Q-52.md"
    entry.write_text(
        entry.read_text(encoding="utf-8") + "- Статус: ЗАКРЫТ (владелец 2026-11-09).\n",
        encoding="utf-8",
    )
    run(root, "index", "questions")
    index = (root / "OPEN_QUESTIONS.md").read_text(encoding="utf-8")
    assert "- [Q-52](questions/0003-Q-52.md) — ЗАКРЫТ —" in index
    assert "Открытые: нет." in index


def test_add_or_index_before_split_is_refused(root: Path) -> None:
    for args in (("add", "decisions", "x"), ("index", "decisions")):
        with pytest.raises(SystemExit, match="не разбит"):
            run(root, *args)


# --- Виды памяти из harness.toml -------------------------------------------------

RISKS = {
    "risks": {
        "index": "RISKS.md",
        "prefix": "R-",
        "title": "Риски",
        "template": "\n- Меры:\n- Статус: АКТИВЕН\n",
        "statuses": ["АКТИВЕН", "СНЯТ"],
        "open_status": "АКТИВЕН",
    }
}


def test_without_kinds_section_defaults_apply() -> None:
    assert wm.kinds_from({}) == wm.DEFAULT_KINDS


def test_custom_kind_is_split_and_indexed(tmp_path: Path) -> None:
    kinds = wm.kinds_from({"kinds": RISKS})
    assert list(kinds) == ["risks"]
    (tmp_path / "RISKS.md").write_text("# Риски\n\n## R-1. Сбой сети\n- Статус: СНЯТ\n", encoding="utf-8")
    wm.run(tmp_path, "split", "risks", kinds=kinds)
    path = Path(wm.run(tmp_path, "add", "risks", "Нет бэкапа", kinds=kinds))
    assert path == tmp_path / "risks" / "0002-R-2.md"
    index = (tmp_path / "RISKS.md").read_text(encoding="utf-8")
    assert "- [R-1](risks/0001-R-1.md) — СНЯТ — R-1. Сбой сети" in index
    assert "Открытые: R-2." in index


def test_default_kind_fields_can_be_overridden() -> None:
    kinds = wm.kinds_from({"kinds": {"questions": {"prefix": "О"}, "decisions": {}}})
    assert kinds["questions"].prefix == "О" and kinds["questions"].index == "OPEN_QUESTIONS.md"
    assert kinds["decisions"] == wm.DEFAULT_KINDS["decisions"]


@pytest.mark.parametrize(
    ("cfg", "message"),
    [
        ({"risks": {"index": "RISKS.md"}}, "index и prefix"),
        ({"decisions": {"colour": "red"}}, "неизвестные поля"),
        ({"questions": {"open_status": "НОВЫЙ"}}, "open_status"),
    ],
)
def test_bad_kind_config_is_refused(cfg: dict, message: str) -> None:
    with pytest.raises(SystemExit, match=message):
        wm.kinds_from({"kinds": cfg})


def test_unknown_kind_is_refused(root: Path) -> None:
    with pytest.raises(SystemExit, match="нет вида памяти «risks»"):
        run(root, "split", "risks")


def test_cli_reads_kinds_and_root_from_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from harness_kit import cli

    policy_text = '[memory]\nroot = "notes"\n[memory.kinds.risks]\nindex = "RISKS.md"\nprefix = "R-"\n'
    (tmp_path / "harness.toml").write_text(policy_text, encoding="utf-8")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "RISKS.md").write_text("## R-4. Старый риск\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["memory", "split", "risks"]) == 0
    assert cli.main(["memory", "add", "risks", "Новый риск"]) == 0
    assert capsys.readouterr().out.strip().endswith("risks/0002-R-5.md")
