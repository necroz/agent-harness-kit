"""Ревью-гейт коммита: границы карточки (детерминированно) и вердикт ревьюера на этот дифф."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from harness_kit import cli, cycle, policy
from harness_kit import review as rg

HARNESS = """[project]
name = "demo"
[review]
reviewer = "demo-reviewer"
card_id = 'TASK-\\d+'
card_heading = "#### Карточка {id}"
cards_glob = "docs/tasks/blocks/block-*.md"
path_prefixes = ["", "src/app/"]
always_allowed = ["tests/", "docs/tasks/"]
code_paths = '^(src|tests|scripts|config|migrations)/|^pyproject\\.toml$'
"""

BLOCK = """### Блок 200. Владелец 2026-11-09 (TASK-900, TASK-901)

#### Карточка TASK-900 — справочник статусов: новая секция
- Суть: добавить секцию.
  Правильно: «в работе» → IN_PROGRESS. Неправильно: «в работе» → OPEN.
- Тесты: `tests/unit/test_dict.py`.
- Маршрут: применение — воркером. Файлы:
  `api/dictionaries.py`, `config/profiles/*.yaml`,
  `docs/ops-runbook.md` (раздел), ARCHITECTURE.md, тесты,
  `tmp/notes/PROGRESS.md` (вне git).

#### Карточка TASK-901 — старая карточка без поля файлов
- Суть: что-то сделать.

### Блок 201. Другое
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "worker")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    blocks = tmp_path / "docs" / "tasks" / "blocks"
    blocks.mkdir(parents=True)
    (blocks / "block-200.md").write_text(BLOCK, encoding="utf-8")
    (tmp_path / "harness.toml").write_text(HARNESS, encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def stage(repo: Path, *paths: str, text: str = "x = 1\n") -> None:
    for rel in paths:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", *paths)


@pytest.fixture(autouse=True)
def rules(repo: Path):
    global RULES
    RULES = rg.rules_from(policy.load(repo / "harness.toml"))
    return RULES


RULES = rg.rules_from(policy.from_dict(tomllib.loads(HARNESS), Path("/")))

GOOD = {
    "answers": [{"q": q.number, "answer": q.expected, "evidence": "api/dictionaries.py:1"} for q in RULES.questions],
    "fixes": [],
}


def answers(**changes: str) -> str:
    data = json.loads(json.dumps(GOOD))
    for key, value in changes.items():
        data["answers"][int(key.removeprefix("q")) - 1]["answer"] = value
    return json.dumps(data, ensure_ascii=False)


def with_fixes(text: str, fixes: list[str]) -> str:
    data = json.loads(text)
    data["fixes"] = fixes
    return json.dumps(data, ensure_ascii=False)


def check(repo: Path, message: str) -> list[str]:
    return rg.check(repo, message, RULES)


# --- Карточка и поле «Файлы» --------------------------------------------------------


def test_card_files_are_read_from_files_field(repo: Path) -> None:
    text = rg.card_text(repo, "TASK-900", RULES)
    assert text is not None and text.startswith("#### Карточка TASK-900")
    assert "TASK-901" not in text
    assert rg.card_files(text, RULES) == [
        "api/dictionaries.py",
        "config/profiles/*.yaml",
        "docs/ops-runbook.md",
        "tmp/notes/PROGRESS.md",
        "ARCHITECTURE.md",
    ]


def test_card_without_files_field_has_no_patterns(repo: Path) -> None:
    assert rg.card_files(rg.card_text(repo, "TASK-901", RULES) or "", RULES) == []


def test_unknown_card_is_none(repo: Path) -> None:
    assert rg.card_text(repo, "TASK-999", RULES) is None


@pytest.mark.parametrize(
    ("path", "inside"),
    [
        ("src/app/api/dictionaries.py", True),
        ("config/profiles/prod.yaml", True),
        ("src/app/config/profiles/dev.yaml", True),
        ("docs/ops-runbook.md", True),
        ("ARCHITECTURE.md", True),
        ("tests/unit/test_anything.py", True),
        ("docs/tasks/QUEUE.md", True),
        ("src/app/observability.py", False),
        ("src/app/api/dictionaries_extra.py", False),
        ("pyproject.toml", False),
    ],
)
def test_scope_matches_card_paths(path: str, inside: bool) -> None:
    patterns = [
        "api/dictionaries.py",
        "config/profiles/*.yaml",
        "docs/ops-runbook.md",
        "ARCHITECTURE.md",
    ]
    assert rg.in_scope(path, patterns, RULES) is inside


# --- Проверка коммита: границы карточки ---------------------------------------------


def test_commit_without_card_is_not_checked(repo: Path) -> None:
    stage(repo, "src/app/anything.py")
    assert check(repo, "Харнес: правка владельца\n\nL-900 упомянута только в теле") == []


def test_file_outside_card_is_rejected(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py", "src/app/observability.py")
    rg.write_verdict(repo, ["TASK-900"], rg.parse_review(json.dumps(GOOD), RULES))
    problems = check(repo, "TASK-900: справочник статусов")
    assert len(problems) == 1
    assert "src/app/observability.py" in problems[0] and "Вне карточки:" in problems[0]


def test_declared_outside_file_with_reason_passes(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py", "src/app/observability.py")
    rg.write_verdict(repo, ["TASK-900"], rg.parse_review(json.dumps(GOOD), RULES))
    message = "TASK-900: справочник статусов\n\nВне карточки: src/app/observability.py — фильтр затирал автора аудита\n"
    assert check(repo, message) == []


def test_declaration_without_reason_does_not_count(repo: Path) -> None:
    stage(repo, "src/app/observability.py")
    rg.write_verdict(repo, ["TASK-900"], rg.parse_review(json.dumps(GOOD), RULES))
    problems = check(repo, "TASK-900: x\n\nВне карточки: src/app/observability.py —\n")
    assert any("observability.py" in p for p in problems)


def test_card_without_files_field_skips_scope(repo: Path) -> None:
    stage(repo, "src/app/anything.py")
    rg.write_verdict(repo, ["TASK-901"], rg.parse_review(json.dumps(GOOD), RULES))
    assert check(repo, "TASK-901: старая карточка") == []


def test_missing_card_is_a_problem(repo: Path) -> None:
    stage(repo, "docs/note.md")
    assert check(repo, "TASK-999: нет такой") == ["карточка TASK-999 не найдена (docs/tasks/blocks/block-*.md)"]


# --- Проверка коммита: вердикт ревьюера ------------------------------------------


def test_code_commit_without_review_is_rejected(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    (problem,) = check(repo, "TASK-900: словари")
    assert "нет ревью" in problem and "demo-reviewer" in problem


def test_docs_only_commit_needs_no_review(repo: Path) -> None:
    stage(repo, "ARCHITECTURE.md", text="# архитектура\n")
    assert check(repo, "TASK-900: раздел архитектуры") == []


def test_review_of_other_diff_does_not_count(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    rg.write_verdict(repo, ["TASK-900"], rg.parse_review(json.dumps(GOOD), RULES))
    stage(repo, "src/app/api/dictionaries.py", text="x = 2\n")
    (problem,) = check(repo, "TASK-900: словари")
    assert "нет ревью" in problem


def test_review_must_cover_every_card_of_commit(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    rg.write_verdict(repo, ["TASK-900"], rg.parse_review(json.dumps(GOOD), RULES))
    (problem,) = check(repo, "TASK-900+TASK-901: обе")
    assert "TASK-901" in problem


def test_fix_verdict_blocks_commit_with_reviewer_remarks(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    review = rg.parse_review(with_fixes(answers(q5="да"), ["убрать значение из лога, строка 12"]), RULES)
    rg.write_verdict(repo, ["TASK-900"], review)
    (problem,) = check(repo, "TASK-900: словари")
    assert "fix" in problem and "убрать значение из лога, строка 12" in problem


def test_approved_diff_passes(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    rg.write_verdict(repo, ["TASK-900"], rg.parse_review(json.dumps(GOOD), RULES))
    assert check(repo, "TASK-900: справочник статусов") == []


# --- Ответы ревьюера -------------------------------------------------------------


def test_all_expected_answers_give_approve() -> None:
    assert rg.parse_review(json.dumps(GOOD), RULES).verdict == "approve"


def test_any_bad_answer_gives_fix() -> None:
    review = rg.parse_review(with_fixes(answers(q2="да"), ["удалить лишнюю функцию"]), RULES)
    assert review.verdict == "fix" and review.fixes == ("удалить лишнюю функцию",)


def test_not_applicable_is_allowed_only_where_listed() -> None:
    allowed = [q.number for q in RULES.questions if q.not_applicable]
    assert rg.parse_review(answers(**{f"q{allowed[0]}": "неприменимо"}), RULES).verdict == "approve"
    strict = next(q.number for q in RULES.questions if not q.not_applicable)
    with pytest.raises(ValueError, match="неприменимо"):
        rg.parse_review(answers(**{f"q{strict}": "неприменимо"}), RULES)


@pytest.mark.parametrize(
    ("broken", "message"),
    [
        ("не json", "JSON"),
        (json.dumps({"answers": GOOD["answers"][:-1], "fixes": []}), "ответы на вопросы"),
        (answers(q1="может быть"), "да/нет"),
        (
            json.dumps({"answers": [{**a, "evidence": " "} for a in GOOD["answers"]], "fixes": []}),
            "evidence",
        ),
        (answers(q2="да"), "fixes"),
    ],
)
def test_malformed_answers_are_refused(broken: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        rg.parse_review(broken, RULES)


def test_second_fix_for_same_cards_escalates(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    bad = with_fixes(answers(q2="да"), ["лишний код"])
    first = rg.write_verdict(repo, ["TASK-900"], rg.parse_review(bad, RULES))
    stage(repo, "src/app/api/dictionaries.py", text="x = 3\n")
    second = rg.write_verdict(repo, ["TASK-900"], rg.parse_review(bad, RULES))
    assert json.loads(first.read_text(encoding="utf-8"))["verdict"] == "fix"
    assert json.loads(second.read_text(encoding="utf-8"))["verdict"] == "escalate"
    (problem,) = check(repo, "TASK-900: словари")
    assert "escalate" in problem and "блокер" in problem


# --- Пакет для ревьюера и командная строка ---------------------------------------


def test_packet_holds_cards_questions_and_diff(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py", text="def secret_marker():\n    return 1\n")
    path = rg.write_packet(repo, ["TASK-900"], RULES)
    text = path.read_text(encoding="utf-8")
    assert path.parent == repo / ".git" / "review"
    assert "#### Карточка TASK-900" in text
    assert all(q.text in text for q in RULES.questions)
    assert "ожидается:" not in text and '"answer": "да"' not in text
    assert "def secret_marker" in text
    assert rg.diff_hash(repo) in text


def test_packet_hints_review_skill(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nreview = "ub-mode"\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    stage(repo, "src/app/api/dictionaries.py")
    text = rg.write_packet(repo, ["TASK-900"], rules).read_text(encoding="utf-8")
    assert "Перед ответами загрузите скилл ub-mode" in text


def test_packet_has_no_skill_hint_without_skill(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    text = rg.write_packet(repo, ["TASK-900"], RULES).read_text(encoding="utf-8")
    assert "загрузите скилл" not in text


def test_packet_has_no_skill_hint_with_only_build(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nbuild = "ub-mode"\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    stage(repo, "src/app/api/dictionaries.py")
    text = rg.write_packet(repo, ["TASK-900"], rules).read_text(encoding="utf-8")
    assert "загрузите скилл" not in text


def test_packet_has_no_skill_hint_with_empty_skill(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nreview = ""\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    stage(repo, "src/app/api/dictionaries.py")
    text = rg.write_packet(repo, ["TASK-900"], rules).read_text(encoding="utf-8")
    assert "загрузите скилл" not in text


def test_command_prompt_hints_review_skill(repo: Path) -> None:
    script, arg = repo / "reviewer.py", repo / "prompt.txt"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(arg)!r}).write_text(sys.argv[1], encoding='utf-8')\n"
        f"print({json.dumps(GOOD, ensure_ascii=False)!r})\n",
        encoding="utf-8",
    )
    (repo / "harness.toml").write_text(
        HARNESS
        + f'runner = "command"\ncommand = ["{sys.executable}", "{script}"]\n'
        + '[skills]\nreview = "ub-mode"\n',
        encoding="utf-8",
    )
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    stage(repo, "src/app/api/dictionaries.py")
    rg.run_reviewer(repo, ["TASK-900"], rules)
    assert "Перед ответами загрузите скилл ub-mode" in arg.read_text(encoding="utf-8")


def test_cli_packet_verdict_and_check(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    monkeypatch.chdir(repo)
    assert cli.main(["review", "packet", "TASK-900"]) == 0
    assert "packet-" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(GOOD)))
    assert cli.main(["review", "verdict", "TASK-900"]) == 0
    assert "approve" in capsys.readouterr().out
    msg = repo / "MSG"
    msg.write_text("TASK-900: словари\n", encoding="utf-8")
    assert cli.main(["review", "check", str(msg)]) == 0


def test_cli_check_reports_problems(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    monkeypatch.chdir(repo)
    msg = repo / "MSG"
    msg.write_text("TASK-900: словари\n", encoding="utf-8")
    assert cli.main(["review", "check", str(msg)]) == 1
    assert "коммит отклонён" in capsys.readouterr().err


def test_cli_verdict_refuses_malformed_answers(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    monkeypatch.chdir(repo)
    monkeypatch.setattr("sys.stdin", io.StringIO("не json"))
    assert cli.main(["review", "verdict", "TASK-900"]) == 2
    assert "JSON" in capsys.readouterr().err
    assert not list((repo / ".git" / "review").glob("*.json"))


# --- Цикл: артефакты стадий ------------------------------------------------------

CYCLE_HARNESS = HARNESS + '\n[cycle]\nroot = "docs/cycle"\n'


@pytest.fixture
def cycle_rules(repo: Path) -> rg.Rules:
    (repo / "harness.toml").write_text(CYCLE_HARNESS, encoding="utf-8")
    return rg.rules_from(policy.load(repo / "harness.toml"))


SPACED_HARNESS = """[project]
name = "demo"
[review]
reviewer = "demo-reviewer"
card_id = '[А-Я]+-\\d+'
cards_glob = "docs/tasks/*.md"
always_allowed = ["tests/", "docs/tasks/"]
code_paths = '^(src|tests)/'
[cycle]
root = "docs/agent cycle"
"""


@pytest.fixture
def spaced_rules(repo: Path) -> rg.Rules:
    (repo / "harness.toml").write_text(SPACED_HARNESS, encoding="utf-8")
    (repo / "docs" / "tasks" / "TASKS.md").write_text("## ЗАДАЧА-1 — пробел\n- Файлы: `src/a.py`\n", encoding="utf-8")
    git(repo, "add", "harness.toml", "docs/tasks/TASKS.md")
    git(repo, "commit", "-q", "-m", "spaced")
    return rg.rules_from(policy.load(repo / "harness.toml"))


def commit_artifacts(
    repo: Path,
    card: str = "TASK-900",
    spec: str = "# спека\n",
    plan: str = "# план\n",
    root: str = "docs/cycle",
) -> None:
    folder = repo / root / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(spec, encoding="utf-8")
    (folder / "plan.md").write_text(plan, encoding="utf-8")
    git(repo, "add", f"{root}/{card}")
    git(repo, "commit", "-q", "-m", f"{card}: spec и план")


def cycle_answers(rules: rg.Rules) -> str:
    return json.dumps(
        {
            "answers": [
                {"q": q.number, "answer": q.expected, "evidence": "api/dictionaries.py:1"} for q in rules.questions
            ],
            "fixes": [],
        },
        ensure_ascii=False,
    )


def test_cycle_questions_are_appended(repo: Path, cycle_rules: rg.Rules) -> None:
    assert [q.text for q in cycle_rules.questions[-2:]] == list(rg.CYCLE_QUESTIONS)
    assert len(cycle_rules.questions) == 7


def test_cycle_code_commit_without_artifacts_is_rejected(repo: Path, cycle_rules: rg.Rules) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    problems = rg.check(repo, "TASK-900: x", cycle_rules)
    assert any("нет в HEAD" in problem for problem in problems)


def test_cycle_code_commit_without_approval_is_rejected(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage(repo, "src/app/api/dictionaries.py")
    problems = rg.check(repo, "TASK-900: x", cycle_rules)
    assert any("не приняты" in problem for problem in problems)


def test_cycle_code_commit_with_changed_artifact_is_rejected(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-900"], cycle_rules)
    (repo / "docs/cycle/TASK-900/spec.md").write_text("# новая спека\n", encoding="utf-8")
    git(repo, "add", "docs/cycle/TASK-900/spec.md")
    git(repo, "commit", "-q", "-m", "TASK-900: правка спеки")
    stage(repo, "src/app/api/dictionaries.py")
    problems = rg.check(repo, "TASK-900: x", cycle_rules)
    assert any("изменены после приёмки" in problem for problem in problems)


def test_cycle_artifact_changes_in_code_commit_are_rejected(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-900"], cycle_rules)
    stage(repo, "src/app/api/dictionaries.py")
    (repo / "docs/cycle/TASK-900/spec.md").write_text("# новая спека\n", encoding="utf-8")
    git(repo, "add", "docs/cycle/TASK-900/spec.md")
    problems = rg.check(repo, "TASK-900: x", cycle_rules)
    assert any("меняются только до кода" in problem for problem in problems)


def test_cycle_approved_code_commit_passes(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-900"], cycle_rules)
    stage(repo, "src/app/api/dictionaries.py")
    rg.write_verdict(repo, ["TASK-900"], rg.parse_review(cycle_answers(cycle_rules), cycle_rules))
    assert rg.check(repo, "TASK-900: x", cycle_rules) == []


def test_cycle_docs_only_commit_is_ignored(repo: Path, cycle_rules: rg.Rules) -> None:
    stage(repo, "ARCHITECTURE.md", text="# архитектура\n")
    assert rg.check(repo, "TASK-900: раздел", cycle_rules) == []


def test_cycle_checks_every_card(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo, "TASK-900")
    stage(repo, "src/app/api/dictionaries.py")
    problems = rg.check(repo, "TASK-900+TASK-901: обе", cycle_rules)
    assert any("TASK-901" in problem and "нет в HEAD" in problem for problem in problems)


def test_packet_holds_spec_and_plan(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage(repo, "src/app/api/dictionaries.py")
    text = rg.write_packet(repo, ["TASK-900"], cycle_rules).read_text(encoding="utf-8")
    assert "## Спеки и планы" in text
    assert "### TASK-900 — спека" in text and "# спека" in text
    assert "### TASK-900 — план" in text and "# план" in text


def test_packet_without_cycle_has_no_artifacts_section(repo: Path) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    text = rg.write_packet(repo, ["TASK-900"], RULES).read_text(encoding="utf-8")
    assert "## Спеки и планы" not in text


def test_staged_files_keeps_spaces_and_cyrillic(repo: Path) -> None:
    stage(repo, "docs/agent cycle/ЗАДАЧА-1/spec.md", text="# x\n")
    assert rg.staged_files(repo) == ["docs/agent cycle/ЗАДАЧА-1/spec.md"]


def test_cycle_detects_staged_artifact_with_spaced_cyrillic_path(repo: Path, spaced_rules: rg.Rules) -> None:
    commit_artifacts(repo, "ЗАДАЧА-1", root="docs/agent cycle")
    cycle.approve(repo, ["ЗАДАЧА-1"], spaced_rules)
    stage(repo, "src/a.py")
    (repo / "docs/agent cycle/ЗАДАЧА-1/spec.md").write_text("# новая\n", encoding="utf-8")
    git(repo, "add", "docs/agent cycle/ЗАДАЧА-1/spec.md")
    problems = rg.check(repo, "ЗАДАЧА-1: x", spaced_rules)
    assert any("меняются только до кода" in problem for problem in problems)


# --- Конвенции карточек из harness.toml ---------------------------------------------


def rules_for(text: str) -> rg.Rules:
    return rg.rules_from(policy.from_dict(tomllib.loads(text), Path("/")))


def test_default_card_heading_is_plain_id(tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / "docs" / "tasks").mkdir(parents=True)
    cards = "## T-5 — первая\n- Files: `src/a.py`.\n\n## T-6 — вторая\n"
    (other / "docs" / "tasks" / "plan.md").write_text(cards, encoding="utf-8")
    rules = rules_for("[review]\n")
    text = rg.card_text(other, "T-5", rules)
    assert text is not None and "T-6" not in text
    assert rg.card_files(text, rules) == ["src/a.py"]


def test_files_field_may_list_several_names() -> None:
    rules = rules_for('[review]\nfiles_field = ["Scope", "Охват"]\n')
    assert rg.card_files("## T-1\n- Scope: `a.py`.\n- Охват: `b.py`.\n", rules) == ["a.py", "b.py"]


def test_card_deps_parses_numbers_in_order() -> None:
    rules = rules_for("[review]\n")
    text = "## TASK-12 — x\n- Зависимости: TASK-13, TASK-14\n- Файлы: `src/a.py`\n"
    assert rg.card_deps(text, rules) == ["TASK-13", "TASK-14"]


def test_card_deps_deduplicates() -> None:
    rules = rules_for("[review]\n")
    text = "## TASK-12 — x\n- Зависимости: TASK-13, TASK-13\n"
    assert rg.card_deps(text, rules) == ["TASK-13"]


def test_card_deps_empty_field() -> None:
    rules = rules_for("[review]\n")
    assert rg.card_deps("## TASK-12 — x\n- Зависимости:\n- Файлы: `src/a.py`\n", rules) == []


def test_card_deps_absent_field() -> None:
    rules = rules_for("[review]\n")
    assert rg.card_deps("## TASK-12 — x\n- Файлы: `src/a.py`\n", rules) == []


def test_card_deps_multiline_field() -> None:
    rules = rules_for("[review]\n")
    text = "## TASK-12 — x\n- Зависимости: TASK-13,\n  TASK-14\n- Файлы: `src/a.py`\n"
    assert rg.card_deps(text, rules) == ["TASK-13", "TASK-14"]


def test_card_deps_custom_field_name() -> None:
    rules = rules_for('[review]\ndeps_field = "После"\n')
    text = "## TASK-12 — x\n- После: TASK-13\n"
    assert rg.card_deps(text, rules) == ["TASK-13"]


def test_card_deps_ignores_prose_around_numbers() -> None:
    rules = rules_for("[review]\n")
    text = "## TASK-12 — x\n- Зависимости: TASK-13 и TASK-14 (общий файл)\n"
    assert rg.card_deps(text, rules) == ["TASK-13", "TASK-14"]


def test_card_deps_ignores_cards_in_parentheses() -> None:
    rules = rules_for("[review]\n")
    text = "## TASK-12 — x\n- Зависимости: нет (общих файлов с TASK-17/TASK-18 нет).\n"
    assert rg.card_deps(text, rules) == []


def test_card_deps_takes_only_leading_numbers() -> None:
    rules = rules_for("[review]\n")
    text = "## TASK-12 — x\n- Зависимости: TASK-21 (порядок шагов; общий файл — TASK-17).\n"
    assert rg.card_deps(text, rules) == ["TASK-21"]


def test_card_deps_keeps_numbers_after_parentheses() -> None:
    rules = rules_for("[review]\n")
    text = "## TASK-12 — x\n- Зависимости: TASK-20 (общий файл a.py), TASK-19 (общий файл b.py).\n"
    assert rg.card_deps(text, rules) == ["TASK-20", "TASK-19"]


def test_card_deps_ignores_multiline_parentheses() -> None:
    rules = rules_for("[review]\n")
    text = "## TASK-12 — x\n- Зависимости: TASK-21 (порядок;\n  общий файл — TASK-17).\n- Файлы: `src/a.py`\n"
    assert rg.card_deps(text, rules) == ["TASK-21"]


def test_outside_marker_comes_from_policy(repo: Path) -> None:
    rules = rules_for(HARNESS + 'outside_marker = "Out of scope"\n')
    stage(repo, "docs/tasks/QUEUE.md", "src/app/observability.py")
    patterns = ["api/dictionaries.py"]
    ok = "TASK-900: x\n\nOut of scope: src/app/observability.py — нужен для теста\n"
    assert rg.scope_problems(repo, patterns, ok, rules) == []
    (problem,) = rg.scope_problems(
        repo, patterns, "TASK-900: x\n\nВне карточки: src/app/observability.py — причина\n", rules
    )
    assert "Out of scope:" in problem


# --- Цикл: находки ревью -----------------------------------------------------------

PLAIN_HARNESS = """[project]
name = "demo"
[review]
always_allowed = ["tests/", "docs/tasks/"]
[cycle]
"""
PLAIN_CARD = "## TASK-12 — статусы\n- Суть: добавить статус.\n- Файлы: `src/a.py`\n"


def plain_rules(repo: Path, harness: str = PLAIN_HARNESS) -> rg.Rules:
    """Цикл с умолчаниями ревью: cards_glob с «**», code_paths не задан."""
    (repo / "harness.toml").write_text(harness, encoding="utf-8")
    (repo / "docs" / "tasks" / "TASKS.md").write_text(PLAIN_CARD, encoding="utf-8")
    git(repo, "add", "harness.toml", "docs/tasks/TASKS.md")
    git(repo, "commit", "-q", "-m", "plain")
    return rg.rules_from(policy.load(repo / "harness.toml"))


def approve_verdict(repo: Path, card: str, rules: rg.Rules) -> None:
    rg.write_verdict(repo, [card], rg.parse_review(cycle_answers(rules), rules))


@pytest.mark.parametrize(
    ("path", "glob", "expected"),
    [
        ("docs/tasks/TASKS.md", "docs/tasks/**/*.md", True),
        ("docs/tasks/a/b/block-1.md", "docs/tasks/**/*.md", True),
        ("docs/tasks/TASKS.txt", "docs/tasks/**/*.md", False),
        ("docs/tasksX/TASKS.md", "docs/tasks/**/*.md", False),
        ("docs/tasks/TASKS.md", "docs/tasks/*.md", True),
        ("docs/tasks/a/TASKS.md", "docs/tasks/*.md", False),
        ("docs/tasks/blocks/block-200.md", "docs/tasks/blocks/block-*.md", True),
        ("docs/tasks/block-2.md", "docs/tasks/block-[0-9].md", True),
        ("docs/tasks/block-x.md", "docs/tasks/block-[!0-9].md", True),
        ("docs/tasks/block-2.md", "docs/tasks/block-[!0-9].md", False),
        ("docs/tasks/a.md", "docs/tasks/?.md", True),
        ("docs/a+b/c.md", "docs/a+b/*.md", True),
        ("docs/tasks/block-[.md", "docs/tasks/block-[0-9].md", False),
        ("docs/tasks/block-!.md", "docs/tasks/block-[!0-9].md", True),
        ("docs/tasks/a/b.md", "docs/tasks/**", True),
        ("docs/other/a.md", "docs/tasks/**", False),
    ],
)
def test_glob_matches_like_pathlib(path: str, glob: str, expected: bool) -> None:
    assert rg.matches_glob(path, glob) is expected


def test_cycle_code_commit_without_card_is_rejected(repo: Path, cycle_rules: rg.Rules) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    (problem,) = rg.check(repo, "правка без номера", cycle_rules)
    assert "карточк" in problem


def test_cycle_docs_commit_without_card_passes(repo: Path, cycle_rules: rg.Rules) -> None:
    stage(repo, "ARCHITECTURE.md", text="# архитектура\n")
    assert rg.check(repo, "правка без номера", cycle_rules) == []


def test_cycle_merge_commit_without_card_passes(repo: Path, cycle_rules: rg.Rules) -> None:
    git(repo, "checkout", "-q", "-b", "side")
    stage(repo, "src/app/side.py")
    git(repo, "commit", "-q", "-m", "side")
    git(repo, "checkout", "-q", "worker")
    stage(repo, "src/app/main.py")
    git(repo, "commit", "-q", "-m", "main")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    assert rg.check(repo, "Merge branch 'side'", cycle_rules) == []


def test_cycle_artifact_commit_needs_no_review_by_default(repo: Path) -> None:
    rules = plain_rules(repo)
    stage(repo, "docs/cycle/TASK-12/spec.md", "docs/cycle/TASK-12/plan.md", text="# x\n")
    assert rg.check(repo, "TASK-12: spec и plan", rules) == []


def test_cycle_card_commit_is_not_code_with_default_glob(repo: Path) -> None:
    rules = plain_rules(repo)
    card = PLAIN_CARD + "\n## TASK-13 — новая\n- Суть: x.\n- Файлы: `src/b.py`\n"
    stage(repo, "docs/tasks/TASKS.md", text=card)
    assert rg.check(repo, "TASK-13: карточка", rules) == []


def test_code_commit_still_needs_review_by_default(repo: Path) -> None:
    rules = plain_rules(repo)
    commit_artifacts(repo, "TASK-12")
    cycle.approve(repo, ["TASK-12"], rules)
    stage(repo, "src/a.py")
    (problem,) = rg.check(repo, "TASK-12: код", rules)
    assert "нет ревью" in problem


def test_cycle_problem_hides_review_advice(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo, "TASK-900")
    stage(repo, "src/app/api/dictionaries.py")
    (problem,) = rg.check(repo, "TASK-900: x", cycle_rules)
    assert "не приняты" in problem


def test_card_edit_after_approval_needs_new_approval(repo: Path) -> None:
    rules = plain_rules(repo)
    commit_artifacts(repo, "TASK-12")
    cycle.approve(repo, ["TASK-12"], rules)
    stage(repo, "docs/tasks/TASKS.md", text=PLAIN_CARD + "- Статус: готово\n")
    stage(repo, "src/a.py")
    (problem,) = rg.check(repo, "TASK-12: код", rules)
    assert "изменены после приёмки" in problem


def test_ignored_card_field_keeps_approval(repo: Path) -> None:
    rules = plain_rules(repo, PLAIN_HARNESS + 'card_ignore_fields = ["Статус"]\n')
    stage(repo, "docs/tasks/TASKS.md", text=PLAIN_CARD + "- Статус: новая\n")
    git(repo, "commit", "-q", "-m", "статус")
    commit_artifacts(repo, "TASK-12")
    cycle.approve(repo, ["TASK-12"], rules)
    stage(repo, "docs/tasks/TASKS.md", text=PLAIN_CARD + "- Статус: готово,\n  проверено\n")
    stage(repo, "src/a.py")
    approve_verdict(repo, "TASK-12", rules)
    assert rg.check(repo, "TASK-12: код", rules) == []


def test_ignored_card_field_does_not_hide_other_edits(repo: Path) -> None:
    rules = plain_rules(repo, PLAIN_HARNESS + 'card_ignore_fields = ["Статус"]\n')
    commit_artifacts(repo, "TASK-12")
    cycle.approve(repo, ["TASK-12"], rules)
    changed = PLAIN_CARD.replace("добавить статус", "удалить статус") + "- Статус: готово\n"
    stage(repo, "docs/tasks/TASKS.md", text=changed)
    stage(repo, "src/a.py")
    (problem,) = rg.check(repo, "TASK-12: код", rules)
    assert "изменены после приёмки" in problem


def test_cycle_card_ignore_fields_must_be_list() -> None:
    with pytest.raises(SystemExit, match="card_ignore_fields"):
        rules_for('[cycle]\ncard_ignore_fields = "Статус"\n')


def test_approval_path_matches_guarded_directory(repo: Path, cycle_rules: rg.Rules) -> None:
    pol = policy.load(repo / "harness.toml")
    assert rg.approval_path(repo, "TASK-900") == pol.approvals_dir / "TASK-900.json"
    assert rg.rejection_path(repo, "TASK-900") == pol.rejections_dir / "TASK-900.json"


def test_card_text_stops_at_end_of_its_file(repo: Path) -> None:
    rules = plain_rules(repo)
    text = rg.card_text(repo, "TASK-12", rules)
    assert text == PLAIN_CARD  # docs/tasks/blocks/block-200.md начинается с «###» и в карточку не попадает


def test_owner_rejection_blocks_code_commit(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo, "TASK-900")
    cycle.approve(repo, ["TASK-900"], cycle_rules)
    cycle.reject(repo, "TASK-900", "критерий не проверяем", cycle_rules)
    stage(repo, "src/app/api/dictionaries.py")
    (problem,) = rg.check(repo, "TASK-900: x", cycle_rules)
    assert problem == "TASK-900: владелец отклонил артефакты: критерий не проверяем"


def test_cycle_names_the_one_missing_artifact(repo: Path, cycle_rules: rg.Rules) -> None:
    stage(repo, "docs/cycle/TASK-900/spec.md", text="# спека\n")
    git(repo, "commit", "-q", "-m", "TASK-900: только спека")
    stage(repo, "src/app/api/dictionaries.py")
    (problem,) = rg.check(repo, "TASK-900: x", cycle_rules)
    assert "нет в HEAD: docs/cycle/TASK-900/plan.md —" in problem


TRAILER_MESSAGE = "TASK-900: код\n\nЗачем: цепочки.\n\nHarness-Stage: code\n"


def test_trailer_commit_passes_without_approval(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage(repo, "src/app/api/dictionaries.py")
    approve_verdict(repo, "TASK-900", cycle_rules)
    assert rg.check(repo, TRAILER_MESSAGE, cycle_rules) == []


def test_trailer_commit_still_needs_review(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage(repo, "src/app/api/dictionaries.py")
    (problem,) = rg.check(repo, TRAILER_MESSAGE, cycle_rules)
    assert "нет ревью" in problem


def test_trailer_commit_rejected_by_fix_verdict(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage(repo, "src/app/api/dictionaries.py")
    rg.write_verdict(repo, ["TASK-900"], rg.Review("fix", (), ("критерий 1",)))
    (problem,) = rg.check(repo, TRAILER_MESSAGE, cycle_rules)
    assert "ревью: fix" in problem


def test_trailer_commit_needs_artifacts_in_head(repo: Path, cycle_rules: rg.Rules) -> None:
    stage(repo, "src/app/api/dictionaries.py")
    approve_verdict(repo, "TASK-900", cycle_rules)
    problems = rg.check(repo, TRAILER_MESSAGE, cycle_rules)
    assert any("нет в HEAD" in problem for problem in problems)


def test_trailer_commit_ignores_rejection(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.reject(repo, "TASK-900", "критерий не проверяем", cycle_rules)
    stage(repo, "src/app/api/dictionaries.py")
    approve_verdict(repo, "TASK-900", cycle_rules)
    assert rg.check(repo, TRAILER_MESSAGE, cycle_rules) == []


def test_trailer_commit_scope_still_checked(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage(repo, "src/app/other.py")
    approve_verdict(repo, "TASK-900", cycle_rules)
    problems = rg.check(repo, TRAILER_MESSAGE, cycle_rules)
    assert any("вне поля" in problem for problem in problems)


def test_trailer_must_be_own_line(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage(repo, "src/app/api/dictionaries.py")
    approve_verdict(repo, "TASK-900", cycle_rules)
    message = "TASK-900: код\n\nстрока Harness-Stage: code внутри абзаца\n"
    (problem,) = rg.check(repo, message, cycle_rules)
    assert "не приняты" in problem


def test_trailer_case_insensitive(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage(repo, "src/app/api/dictionaries.py")
    approve_verdict(repo, "TASK-900", cycle_rules)
    assert rg.check(repo, "TASK-900: код\n\nharness-stage: CODE\n", cycle_rules) == []


def test_without_trailer_approval_still_required(repo: Path, cycle_rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage(repo, "src/app/api/dictionaries.py")
    approve_verdict(repo, "TASK-900", cycle_rules)
    (problem,) = rg.check(repo, "TASK-900: код", cycle_rules)
    assert "не приняты" in problem
