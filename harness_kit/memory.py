"""Память воркера: длинный журнал — короткий индекс плюс одна запись на файл.

Зачем. Журналы решений и вопросов растут до тысяч строк. Воркер на дешёвой
модели читает их целиком и тратит контекст. Здесь главный файл — короткий
индекс (номер → файл → заголовок), а сама запись лежит в своём каталоге.
Воркер читает только те записи, на которые ссылается задача.

Виды памяти задаёт [memory.kinds.<имя>] в harness.toml. Без этой секции
действуют два вида: decisions (DECISIONS.md, номера D-1…) и questions
(OPEN_QUESTIONS.md, номера Q-1…, со статусом).

Команды (каталог — [memory].root в harness.toml или --root):
  split <вид>          — разовое разбиение (резервная копия .bak-<время>);
  add <вид> "текст"    — новая запись со следующим номером, путь в stdout;
  index <вид>          — пересобрать индекс после правки записей.
Индекс собирается только из файлов: один источник истины.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

TITLE_LIMIT = 140
PREAMBLE = "0000-preamble.md"
ENTRY_FILE = re.compile(r"^(\d{4})-.+\.md$")
UNSAFE_NAME = re.compile(r"[^\w.-]")


@dataclass(frozen=True)
class Kind:
    """Вид памяти: например решения или открытые вопросы."""

    index: str  # файл индекса, например DECISIONS.md
    folder: str  # каталог записей
    title: str  # заголовок индекса
    prefix: str  # как пишется номер: D-12, Q-3
    template: str  # тело новой записи
    statuses: tuple[str, ...] = ()  # пусто — у записей нет статуса
    open_status: str = ""  # статус новой записи; такие записи перечислены в индексе
    status_field: str = "Статус"  # «Статус: ОТКРЫТ» в теле записи

    @property
    def ident(self) -> re.Pattern[str]:
        """Номер записи в заголовке: «## D-12…» → (D-12, 12)."""
        return re.compile(rf"^## ({re.escape(self.prefix)}(\d+))\b")

    @property
    def with_status(self) -> bool:
        return bool(self.statuses)

    def status_words(self) -> str:
        return "|".join(map(re.escape, sorted(self.statuses, key=len, reverse=True)))


DEFAULT_KINDS: dict[str, Kind] = {
    "decisions": Kind(
        index="DECISIONS.md",
        folder="decisions",
        title="Принятые решения",
        prefix="D-",
        template="\n- Варианты:\n- Решение:\n- Почему:\n",
    ),
    "questions": Kind(
        index="OPEN_QUESTIONS.md",
        folder="questions",
        title="Открытые вопросы",
        prefix="Q-",
        template="\n- Контекст:\n- Вопрос владельцу:\n- Статус: ОТКРЫТ\n",
        statuses=("ОТКРЫТ", "РЕШЕНО", "СНЯТО", "ЗАКРЫТ"),
        open_status="ОТКРЫТ",
    ),
}


def kind_from(name: str, cfg: Mapping[str, Any]) -> Kind:
    """Секция [memory.kinds.<имя>] → Kind. Не заданные поля — как у вида с тем же именем по умолчанию."""
    base = DEFAULT_KINDS.get(name)
    if base is None and not {"index", "prefix"} <= cfg.keys():
        raise SystemExit(f"memory.kinds.{name}: нужны поля index и prefix")
    unknown = set(cfg) - set(Kind.__dataclass_fields__)
    if unknown:
        raise SystemExit(f"memory.kinds.{name}: неизвестные поля {', '.join(sorted(unknown))}")
    values = dict(cfg)
    if "statuses" in values:
        values["statuses"] = tuple(values["statuses"])
    kind = replace(base, **values) if base else Kind(**{"folder": name, "title": name, "template": "\n", **values})
    if kind.open_status and kind.open_status not in kind.statuses:
        raise SystemExit(f"memory.kinds.{name}: open_status «{kind.open_status}» нет в statuses")
    return kind


def kinds_from(memory_cfg: Mapping[str, Any]) -> dict[str, Kind]:
    """Виды памяти проекта: [memory.kinds] или DEFAULT_KINDS."""
    declared = memory_cfg.get("kinds")
    if not declared:
        return dict(DEFAULT_KINDS)
    return {name: kind_from(name, cfg) for name, cfg in declared.items()}


@dataclass(frozen=True)
class Entry:
    path: Path
    heading: str  # первая строка без «## »
    ident: str | None
    number: int | None
    status: str


# --- Разбор записей -----------------------------------------------------------


def chunks(text: str) -> tuple[str, list[str]]:
    """Текст → (вступление до первого «## », записи с заголовком «## »). Строки в ``` не делят."""
    parts: list[list[str]] = [[]]
    fenced = False
    for line in text.splitlines(keepends=True):
        if line.startswith("```"):
            fenced = not fenced
        if line.startswith("## ") and not fenced:
            parts.append([])
        parts[-1].append(line)
    preamble, *entries = ("".join(p) for p in parts)
    return preamble, entries


def status_of(chunk: str, heading: str, kind: Kind) -> str:
    """Последняя отметка «Статус: …» в записи, иначе слово статуса в заголовке."""
    words = kind.status_words()
    marks = re.findall(rf"{re.escape(kind.status_field)}:\s*\**\s*({words})\b", chunk)
    if marks:
        return str(marks[-1])
    word = re.search(rf"\b({words})\b", heading)
    return word.group(1) if word else "не указан"


def parse_entry(path: Path, kind: Kind) -> Entry:
    text = path.read_text(encoding="utf-8")
    first = text.splitlines()[0] if text else ""
    match = kind.ident.match(first)
    ident, number = (match.group(1), int(match.group(2))) if match else (None, None)
    status = status_of(text, first, kind) if kind.with_status else ""
    return Entry(path, first.removeprefix("## ").strip(), ident, number, status)


def slug(ident: str | None) -> str:
    """Номер записи → часть имени файла; без номера — note."""
    return UNSAFE_NAME.sub("_", ident) if ident else "note"


# --- Индекс -----------------------------------------------------------------


def shorten(title: str) -> str:
    return title if len(title) <= TITLE_LIMIT else title[: TITLE_LIMIT - 1].rstrip() + "…"


def index_line(entry: Entry, kind: Kind) -> str:
    link = f"[{entry.ident or 'без номера'}]({kind.folder}/{entry.path.name})"
    status = f" — {entry.status}" if kind.with_status else ""
    return f"- {link}{status} — {shorten(entry.heading)}"


def render_index(kind_name: str, kind: Kind, preamble: str, entries: Sequence[Entry]) -> str:
    rules = [
        f"# {kind.title} — индекс",
        "",
        f"Записи лежат по одной в `{kind.folder}/`. Читай только записи, на которые ссылается",
        f'задача: `grep -n "{kind.prefix}12" {kind.index}` → файл записи.',
        f'Новая запись: `harness-kit memory add {kind_name} "заголовок"`',
        "(номер, файл и строка индекса — автоматически). После правки записи:",
        f"`harness-kit memory index {kind_name}`. Индекс руками не правь.",
    ]
    if kind.open_status:
        open_ids = [e.ident for e in entries if e.ident and e.status == kind.open_status]
        rules += ["", f"Открытые: {', '.join(open_ids) if open_ids else 'нет'}."]
    body = [index_line(e, kind) for e in entries]
    original = f"Вступление исходного файла:\n\n{preamble.strip()}\n" if preamble.strip() else ""
    return "\n".join([*rules, "", original, "## Записи", "", *body, ""])


def entry_files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if ENTRY_FILE.match(p.name) and p.name != PREAMBLE)


def write_index(root: Path, kind_name: str, kind: Kind) -> list[Entry]:
    folder = root / kind.folder
    if not folder.is_dir():
        raise SystemExit(f"{kind.index} ещё не разбит: сначала harness-kit memory split {kind_name}")
    preamble = (folder / PREAMBLE).read_text(encoding="utf-8") if (folder / PREAMBLE).exists() else ""
    entries = [parse_entry(p, kind) for p in entry_files(folder)]
    (root / kind.index).write_text(render_index(kind_name, kind, preamble, entries), encoding="utf-8")
    return entries


# --- Команды ----------------------------------------------------------------


def split(root: Path, kind_name: str, kind: Kind) -> None:
    source, folder = root / kind.index, root / kind.folder
    if folder.exists() and any(folder.iterdir()):
        raise SystemExit(f"{kind.index} уже разбит: записи в {folder}")
    text = source.read_text(encoding="utf-8")
    preamble, entries = chunks(text)
    if preamble + "".join(entries) != text:  # разбиение без потерь — иначе ничего не пишем
        raise SystemExit("разбиение теряет текст — файл не изменён")
    folder.mkdir(exist_ok=True)
    (folder / PREAMBLE).write_text(preamble, encoding="utf-8")
    for seq, chunk in enumerate(entries, start=1):
        match = kind.ident.match(chunk)
        (folder / f"{seq:04d}-{slug(match.group(1) if match else None)}.md").write_text(chunk, encoding="utf-8")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    source.with_name(f"{kind.index}.bak-{stamp}").write_text(text, encoding="utf-8")
    write_index(root, kind_name, kind)


def add(root: Path, kind_name: str, kind: Kind, title: str) -> Path:
    entries = write_index(root, kind_name, kind)
    number = max((e.number for e in entries if e.number is not None), default=0) + 1
    seq = max((int(ENTRY_FILE.match(e.path.name).group(1)) for e in entries), default=0) + 1  # type: ignore[union-attr]
    ident = f"{kind.prefix}{number}"
    path = root / kind.folder / f"{seq:04d}-{slug(ident)}.md"
    path.write_text(f"## {ident}. {title.strip()}\n{kind.template}", encoding="utf-8")
    write_index(root, kind_name, kind)
    return path


def run(root: Path, command: str, kind_name: str, title: str = "", kinds: Mapping[str, Kind] | None = None) -> str:
    """Команда памяти → текст для stdout (путь новой записи у add)."""
    kinds = DEFAULT_KINDS if kinds is None else kinds
    kind = kinds.get(kind_name)
    if kind is None:
        raise SystemExit(f"нет вида памяти «{kind_name}»; есть: {', '.join(kinds)}")
    if command == "split":
        split(root, kind_name, kind)
        return ""
    if command == "index":
        write_index(root, kind_name, kind)
        return ""
    return str(add(root, kind_name, kind, title))
