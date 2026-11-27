"""Вопросы владельцу: раздел «Открытые вопросы» спеки карточки.

Формат, который пишет воркер:

    ## Открытые вопросы

    1. **Вопрос.** Контекст.
       - а) Вариант. **Рекомендую:** почему.
       - б) Другой вариант.

Вопрос — пункт списка без отступа (номер или «-»), вариант — вложенный пункт.
Раздел пустой, «-» или начинается со слова «Нет» — вопросов нет. Непустой раздел
«Ответы владельца» закрывает вопросы.

Блокер карточки — файл docs/cycle/<ID>/blocker.md в том же формате. Спеку для
блокера не меняют: правка спеки после приёмки сбрасывает приёмку.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

QUESTIONS = "Открытые вопросы"
ANSWERS = "Ответы владельца"
LETTERS = "абвгдежзиклмнопрст"

_NONE = re.compile(r"[-*]?\s*(?:нет\b.*)?", re.IGNORECASE | re.DOTALL)
_TOP = re.compile(r"(?:(\d+)[.)]|[-*])\s+(.*)")
_RECOMMENDED = re.compile(r"(?<!не )\bрекомендую\b", re.IGNORECASE)
_SUB = re.compile(r"\s+[-*]\s+(?:\(?([а-яёa-z])\)\s*)?(.*)")


@dataclass(frozen=True)
class Option:
    label: str
    text: str
    recommended: bool


@dataclass(frozen=True)
class Question:
    number: str
    text: str
    options: tuple[Option, ...]

    @property
    def recommended(self) -> str:
        """Буква варианта, который рекомендует воркер; пусто — рекомендации нет."""
        return next((o.label for o in self.options if o.recommended), "")


def section(text: str, title: str) -> str | None:
    """Тело раздела Markdown с заголовком title до следующего заголовка того же или старшего уровня."""
    head = re.search(rf"^(#+)[ \t]+{re.escape(title)}.*$", text, re.MULTILINE)
    if head is None:
        return None
    rest = text[head.end() :]
    end = re.search(rf"^#{{1,{len(head.group(1))}}}[ \t]", rest, re.MULTILINE)
    return rest[: end.start() if end else len(rest)].strip()


@dataclass
class _Draft:
    """Вопрос во время разбора: строки текста и варианты [буква, строки]."""

    number: str
    text: list[str]
    options: list[tuple[str | None, list[str]]]

    def add(self, line: str) -> None:
        (self.options[-1][1] if self.options else self.text).append(line.strip())

    def build(self) -> Question:
        options = tuple(
            Option(label or LETTERS[i], " ".join(lines), bool(_RECOMMENDED.search(" ".join(lines))))
            for i, (label, lines) in enumerate(self.options)
        )
        return Question(self.number, " ".join(self.text), options)


def parse(spec: str) -> tuple[Question, ...]:
    """Вопросы раздела «Открытые вопросы». Текст вопросов и вариантов собран в одну строку."""
    body = section(spec, QUESTIONS)
    if body is None or _NONE.fullmatch(body):
        return ()
    drafts: list[_Draft] = []
    for line in filter(str.strip, body.splitlines()):
        top, sub = _TOP.fullmatch(line), _SUB.fullmatch(line)
        if top:
            drafts.append(_Draft(top.group(1) or str(len(drafts) + 1), [top.group(2)], []))
        elif sub and drafts:
            drafts[-1].options.append((sub.group(1), [sub.group(2)]))
        elif drafts:
            drafts[-1].add(line)
        else:
            drafts.append(_Draft("1", [line.strip()], []))
    return tuple(d.build() for d in drafts)


def open_questions(spec: str) -> tuple[Question, ...]:
    """Вопросы без ответа: непустой раздел «Ответы владельца» закрывает их все."""
    return () if section(spec, ANSWERS) else parse(spec)


def blocker_questions(text: str) -> tuple[Question, ...]:
    """Вопросы файла блокера карточки. Без раздела «Открытые вопросы» весь текст после заголовка — один вопрос."""
    if section(text, ANSWERS):
        return ()
    if section(text, QUESTIONS) is not None:
        return parse(text)
    body = re.sub(r"\A#[^\n]*\n", "", text.strip())
    return parse(f"## {QUESTIONS}\n{body}")


def render(card: str, found: tuple[Question, ...]) -> str:
    """Вопросы с вариантами и строка ответа, которую владелец пишет в чат."""
    lines: list[str] = []
    for question in found:
        lines.append(f"{question.number}. {question.text}")
        lines += [f"   {o.label}) {o.text}" for o in question.options] or [
            "   варианты не предложены: ответ свободным текстом"
        ]
    if all(q.recommended for q in found):
        picks = ", ".join(f"{q.number}{q.recommended}" for q in found)
        lines.append(f"Ответ: «ответ по {card}: {picks}» — так рекомендует воркер.")
    else:
        lines.append(f"Ответ: «ответ по {card}: <номер вопроса и вариант или текст>».")
    return "\n".join(lines)
