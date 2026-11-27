"""Вопросы владельцу: разбор раздела «Открытые вопросы» спеки и вывод."""

from __future__ import annotations

import pytest

from harness_kit import questions as qs

SPEC = """# MINOR-02 — спека

## Критерии приёмки
- [ ] e-mail не даёт прав

## Открытые вопросы

1. **Проверка realm перед кодом.** Карточка требует проверить realm. У воркера
   нет прав администратора.
   - а) Владелец проверяет в админке и присылает ответ.
     **Рекомендую:** единственный способ выполнить пункт 1.
   - б) Не проверять realm.

2. **Как определять админа.** Сейчас список содержит e-mail.
   - а) Сравнивать только по `sub`.
   - б) `sub` всегда, `email` при `email_verified`. **Рекомендую:** минимальное изменение.

## После ответов
- Ответ 1а: записать результат.
"""


def test_parse_numbered_questions_with_options() -> None:
    found = qs.parse(SPEC)
    assert [q.number for q in found] == ["1", "2"]
    first = found[0]
    assert first.text == (
        "**Проверка realm перед кодом.** Карточка требует проверить realm. У воркера нет прав администратора."
    )
    assert [(o.label, o.recommended) for o in first.options] == [("а", True), ("б", False)]
    assert first.options[0].text == (
        "Владелец проверяет в админке и присылает ответ. **Рекомендую:** единственный способ выполнить пункт 1."
    )
    assert found[1].recommended == "б"


@pytest.mark.parametrize(
    "body",
    ["", "-", "- ", "Нет.", "нет", "Нет. Решения приняты в разделе «Решения».", "- нет", "Нет. Карточка\nнормативна."],
)
def test_no_questions(body: str) -> None:
    assert qs.parse(f"## Открытые вопросы\n{body}\n\n## Ограничения\n- x\n") == ()


def test_no_section_means_no_questions() -> None:
    assert qs.parse("# спека\n\n## Критерии приёмки\n- [ ] x\n") == ()


def test_free_text_is_one_question_without_options() -> None:
    (only,) = qs.parse("## Открытые вопросы\nНужен ли кэш\nдля списка?\n")
    assert only.number == "1" and only.text == "Нужен ли кэш для списка?" and only.options == ()


def test_bulleted_questions_and_unlabeled_options() -> None:
    found = qs.parse("## Открытые вопросы\n- Формат даты?\n  - ISO\n  - русский\n- Нужен ли лог?\n")
    assert [q.number for q in found] == ["1", "2"]
    assert [(o.label, o.text) for o in found[0].options] == [("а", "ISO"), ("б", "русский")]


def test_parenthesized_labels() -> None:
    (only,) = qs.parse("## Открытые вопросы\n1) Как?\n   - (а) так\n   - (б) иначе\n")
    assert [o.label for o in only.options] == ["а", "б"]


def test_answered_questions_are_closed() -> None:
    answered = SPEC + "\n## Ответы владельца\n\n2026-11-16: «1а, 2б»\n"
    assert qs.open_questions(answered) == ()
    assert len(qs.open_questions(SPEC)) == 2


def test_empty_answers_section_keeps_questions_open() -> None:
    assert len(qs.open_questions(SPEC + "\n## Ответы владельца\n\n")) == 2


def test_render_shows_question_options_and_answer_line() -> None:
    text = qs.render("MINOR-02", qs.parse(SPEC))
    assert text.splitlines() == [
        "1. **Проверка realm перед кодом.** Карточка требует проверить realm. У воркера нет прав администратора.",
        "   а) Владелец проверяет в админке и присылает ответ. **Рекомендую:** единственный способ выполнить пункт 1.",
        "   б) Не проверять realm.",
        "2. **Как определять админа.** Сейчас список содержит e-mail.",
        "   а) Сравнивать только по `sub`.",
        "   б) `sub` всегда, `email` при `email_verified`. **Рекомендую:** минимальное изменение.",
        "Ответ: «ответ по MINOR-02: 1а, 2б» — так рекомендует воркер.",
    ]


def test_render_without_full_recommendation() -> None:
    found = qs.parse("## Открытые вопросы\n1. Как?\n   - а) так\n   - б) иначе\n2. Нужен ли кэш?\n")
    lines = qs.render("TASK-1", found).splitlines()
    assert "   варианты не предложены: ответ свободным текстом" in lines
    assert lines[-1] == "Ответ: «ответ по TASK-1: <номер вопроса и вариант или текст>»."


def test_not_recommended_option_is_not_a_recommendation() -> None:
    (only,) = qs.parse("## Открытые вопросы\n1. Как?\n   - а) так. Не рекомендую: долго.\n   - б) иначе\n")
    assert [o.recommended for o in only.options] == [False, False] and only.recommended == ""


BLOCKER = """# TASK-1 — блокер

## Открытые вопросы

1. **Критерий dryer против тела функций.** Ревью: fix, критерий 16 не выполнен.
   - а) Принять критерий по существу. **Рекомендую:** логика не дублируется.
   - б) Сжать докстринги.
"""


def test_blocker_questions_use_question_section() -> None:
    (only,) = qs.blocker_questions(BLOCKER)
    assert only.recommended == "а" and only.text.startswith("**Критерий dryer")


def test_blocker_without_section_is_one_free_question() -> None:
    (only,) = qs.blocker_questions("# TASK-1 — блокер\n\nСтенд недоступен,\nсмок не выполнить.\n")
    assert only.text == "Стенд недоступен, смок не выполнить." and only.options == ()


def test_answered_blocker_is_closed() -> None:
    assert qs.blocker_questions(BLOCKER + "\n## Ответы владельца\n\n2026-11-17: «1а»\n") == ()
    assert qs.blocker_questions("# TASK-1 — блокер\n\n## Ответы владельца\n\nснят\n") == ()
