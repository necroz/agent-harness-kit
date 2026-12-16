"""Ревью-гейт коммита по карточке: границы карточки и вердикт ревьюера с чистым контекстом.

Два слоя, оба проверяет хук git commit-msg (`harness-kit review check`):

1. Детерминированно: файлы коммита — только из поля файлов карточек
   (review.files_field), чьи номера есть в заголовке коммита.
   review.always_allowed разрешены всегда. Отступление — строка
   «<review.outside_marker>: <путь> — <причина>» в сообщении.
   У карточки без поля файлов границы не проверяются.
2. Ревьюер: получает пакет (карточки, вопросы, staged-дифф), отвечает
   «да/нет» с доказательством; вердикт выводит этот модуль: approve — только
   при всех ожидаемых ответах, вторая неудача по тем же карточкам — escalate.
   Вердикт привязан к sha256 staged-диффа. Коммиту с кодом (review.code_paths)
   нужен approve на этот дифф.

Как запускается ревьюер (review.runner):
- subagent — субагент агента (ZCode, Claude Code) сам вызывает
  `harness-kit review packet` и `review verdict`; сторож пускает к verdict
  только агента review.reviewer;
- command — `harness-kit review run` сам вызывает review.command
  (например codex exec или opencode run) с путём к пакету и пишет вердикт
  из его ответа. Агент-исполнитель в ревью не участвует.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import re
import subprocess
from collections.abc import Iterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from harness_kit.policy import DEFAULT_LEVEL, Policy, git_common_dir, git_dir, level_parts, resolve_path

YES, NO, NA = "да", "нет", "неприменимо"
DEFAULT_CARD_ID = r"[A-Z]+-\d+"
DEFAULT_CARDS_GLOB = "docs/tasks/**/*.md"
DEFAULT_CARD_HEADING = "## {id}"
DEFAULT_FILES_FIELD = ("Файлы", "Files")
DEFAULT_DEPS_FIELD = "Зависимости"
DEFAULT_OUTSIDE_MARKER = "Вне карточки"
BARE_PATH = re.compile(
    r"(?<![\w/.-])((?:[\w*.-]+/)*[\w*-]+\.(?:py|md|ya?ml|sql|js|ts|tsx|html|css|toml|json|txt|sh|cfg|ini|go|rs|java)"
    r"|\.importlinter|\.gitignore|Makefile|Dockerfile)\b"
)


@dataclass(frozen=True)
class Question:
    number: int
    text: str
    expected: str  # ответ, при котором пункт пройден
    not_applicable: bool  # можно ли ответить «неприменимо»


@dataclass(frozen=True)
class Skills:
    """Скиллы ролей ([skills] harness.toml): пустая строка — указания нет."""

    build: str = ""
    review: str = ""


DEFAULT_QUESTIONS = (
    Question(1, "Каждый пункт карточки выполнен в диффе? Evidence: пункт → файл:строка.", YES, False),
    Question(2, "Есть ли в диффе код или файлы, которых карточка не требует?", NO, False),
    Question(3, "Сигнатуры, имена и форматы, заданные карточкой, совпадают дословно?", YES, True),
    Question(4, "Новое поведение из карточки покрыто тестами?", YES, True),
    Question(5, "Попадают ли в логи секреты или персональные данные?", NO, False),
)

CYCLE_QUESTIONS = (
    "Каждый критерий приёмки из спеки выполнен в диффе? Evidence: критерий → файл:строка.",
    "Есть ли в диффе изменения, которых нет в плане?",
)


def safe_name(value: str) -> str:
    """Имя для файла записи: без путей и спецсимволов; «..» не выводит наружу."""
    name = re.sub(r"[^\w.-]", "_", value)
    return "_" if name in {"", ".", ".."} else name


@dataclass(frozen=True)
class Cycle:
    """Настройки цикла ([cycle] harness.toml)."""

    root: Path  # абсолютный путь
    rel: str  # путь от корня проекта, posix
    draft_command: tuple[str, ...]
    draft_timeout_s: int
    card_ignore: re.Pattern[str] | None = None  # поля карточки вне хэша приёмки
    auto: bool = False  # авто-приёмка приёмщиком
    queue_file: str = ""  # файл очереди: контур коммитит его, если он единственный грязный; "" — выключено
    queue_message: str = "docs: queue (auto)"  # сообщение коммита файла очереди

    def path(self, card: str, name: str) -> Path:
        return self.root / safe_name(card) / name

    def rel_path(self, card: str, name: str) -> str:
        return f"{self.rel}/{safe_name(card)}/{name}"

    def rel_paths(self, card: str) -> tuple[str, str]:
        """Спека и план карточки: пути от корня репозитория."""
        return self.rel_path(card, "spec.md"), self.rel_path(card, "plan.md")


@dataclass(frozen=True)
class Verify:
    """Настройки приёмщика ([verify] harness.toml)."""

    command: tuple[str, ...]
    timeout_s: int = 900
    max_attempts: int = 3
    max_cards: int = 1
    push: bool = False


@dataclass(frozen=True)
class Rules:
    """Настройки ревью проекта (секция [review] harness.toml)."""

    reviewer: str
    runner: str  # subagent | command
    command: tuple[str, ...]
    timeout_s: int
    card_id: re.Pattern[str]
    card_start: str  # заголовок карточки до номера, например «## » или «#### Карточка »
    card_level: int  # уровень заголовка: следующий такой же или выше — конец карточки
    cards_glob: str
    files_field: re.Pattern[str]
    files_label: str  # как поле файлов называется в сообщениях
    outside_marker: str
    declared: re.Pattern[str]  # строка «<outside_marker>: <путь> — <причина>»
    path_prefixes: tuple[str, ...]
    always_allowed: tuple[str, ...]
    code_paths: re.Pattern[str] | None  # None — ревью нужно любому коммиту карточки
    questions: tuple[Question, ...]
    deps_field: re.Pattern[str]
    cycle: Cycle | None = None
    skills: Skills = Skills()
    level: str = DEFAULT_LEVEL  # действующий уровень строгости
    verify: Verify | None = None


@dataclass(frozen=True)
class Review:
    verdict: str  # approve | fix (escalate назначает write_verdict)
    answers: tuple[dict[str, object], ...]
    fixes: tuple[str, ...]


def questions_from(items: list[dict[str, Any]] | None) -> tuple[Question, ...]:
    if not items:
        return DEFAULT_QUESTIONS
    return tuple(
        Question(i, str(q["text"]), str(q.get("expected", YES)), bool(q.get("not_applicable", False)))
        for i, q in enumerate(items, start=1)
    )


def names(value: object, default: tuple[str, ...], *, allow_empty: bool = False) -> tuple[str, ...]:
    """Строка или список строк из harness.toml → кортеж."""
    if value is None:
        return default
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and (value or allow_empty):
        return tuple(str(v) for v in value)
    raise ValueError(f"ожидается строка или непустой список строк, получено {value!r}")


def string_list(cfg: dict[str, Any], key: str, section: str = "cycle") -> tuple[str, ...]:
    value = cfg.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SystemExit(f"{section}.{key}: ожидается список строк")
    return tuple(value)


def verify_from(pol: Policy) -> Verify | None:
    """Секция [verify] → настройки приёмщика; None, если секции нет."""
    cfg = pol.raw.get("verify")
    if not isinstance(cfg, dict):
        return None
    command = string_list(cfg, "command", "verify")

    def positive(key: str, default: int) -> int:
        value = cfg.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise SystemExit(f"verify.{key}: ожидается целое число больше нуля")
        return value

    push = cfg.get("push", False)
    if not isinstance(push, bool):
        raise SystemExit("verify.push: ожидается true или false")
    return Verify(
        tuple(command),
        positive("timeout_s", 900),
        positive("max_attempts", 3),
        positive("max_cards", 1),
        push,
    )


def cycle_from(pol: Policy) -> Cycle | None:
    """Секция [cycle] → настройки цикла; None, если цикл выключен."""
    cfg = pol.raw.get("cycle")
    if not isinstance(cfg, dict) or not pol.allows("cycle"):
        return None
    root = resolve_path(pol.root, str(cfg.get("root", "docs/cycle"))).resolve()
    try:
        rel = root.relative_to(pol.root.resolve()).as_posix()
    except ValueError:
        raise SystemExit(f"cycle.root вне проекта: {root}") from None
    if rel in ("", "."):
        raise SystemExit("cycle.root должен быть подкаталогом проекта")
    command = string_list(cfg, "draft_command")
    ignore = "|".join(map(re.escape, string_list(cfg, "card_ignore_fields")))
    # Поле карточки: пункт списка «- <имя>…: …» с продолжением до следующего пункта или заголовка.
    field = re.compile(rf"^[ \t]*- (?:{ignore})[^:\n]{{0,30}}:.*?(?=^[ \t]*- |^#|\Z)", re.M | re.S) if ignore else None
    auto = cfg.get("auto", False)
    if not isinstance(auto, bool):
        raise SystemExit("cycle.auto: ожидается true или false")
    queue_file = str(cfg.get("queue_file", ""))
    if queue_file and (queue_file.startswith("/") or ".." in queue_file.split("/")):
        raise SystemExit("cycle.queue_file: путь от корня проекта, без «..»")
    queue_message = str(cfg.get("queue_message", "docs: queue (auto)"))
    if not queue_message.strip():
        raise SystemExit("cycle.queue_message: ожидается непустая строка")
    return Cycle(root, rel, command, int(cfg.get("draft_timeout_s", 900)), field, auto, queue_file, queue_message)


def skills_from(pol: Policy) -> Skills:
    """Секция [skills]: имена скиллов ролей. Пустая строка — указания нет."""
    cfg = pol.raw.get("skills", {})
    if not isinstance(cfg, dict):
        raise SystemExit("skills: ожидается таблица [skills]")
    values: dict[str, str] = {}
    for key in ("build", "review"):
        value = cfg.get(key, "")
        if not isinstance(value, str):
            raise SystemExit(f"skills.{key}: ожидается строка")
        values[key] = value
    return Skills(**values)


def rules_from(policy: Policy) -> Rules:
    cfg = policy.review
    heading = str(cfg.get("card_heading", DEFAULT_CARD_HEADING))
    fields = names(cfg.get("files_field"), DEFAULT_FILES_FIELD)
    field = "|".join(map(re.escape, fields))
    deps = str(cfg.get("deps_field", DEFAULT_DEPS_FIELD))
    marker = str(cfg.get("outside_marker", DEFAULT_OUTSIDE_MARKER))
    code = cfg.get("code_paths")
    cycle = cycle_from(policy)
    questions = questions_from(cfg.get("questions"))
    if cycle is not None:
        questions += (
            Question(len(questions) + 1, CYCLE_QUESTIONS[0], YES, False),
            Question(len(questions) + 2, CYCLE_QUESTIONS[1], NO, False),
        )
    allowed = names(cfg.get("always_allowed"), ("tests/",), allow_empty=True)
    if cycle is not None:
        allowed += (cycle.rel + "/",)
    return Rules(
        reviewer=policy.reviewer,
        runner=str(cfg.get("runner", "subagent")),
        command=tuple(cfg.get("command", ())),
        timeout_s=int(cfg.get("timeout_s", 900)),
        card_id=re.compile(rf"\b{cfg.get('card_id', DEFAULT_CARD_ID)}\b"),
        card_start=heading.split("{id}")[0],
        card_level=len(heading) - len(heading.lstrip("#")),
        cards_glob=str(cfg.get("cards_glob", DEFAULT_CARDS_GLOB)),
        files_field=re.compile(rf"(?:{field})[^:\n]{{0,30}}:(.*?)(?=^\s*- |\Z)", re.MULTILINE | re.DOTALL),
        files_label=fields[0],
        deps_field=re.compile(rf"(?:{re.escape(deps)})[^:\n]{{0,30}}:(.*?)(?=^\s*- |\Z)", re.MULTILINE | re.DOTALL),
        outside_marker=marker,
        declared=re.compile(rf"^{re.escape(marker)}:\s*(\S+)\s+—\s+(\S.{{4,}})$", re.MULTILINE),
        path_prefixes=tuple(cfg.get("path_prefixes", [""])),
        always_allowed=allowed,
        code_paths=re.compile(code) if code else None,
        questions=questions,
        cycle=cycle,
        skills=skills_from(policy),
        level=policy.effective_level,
        verify=verify_from(policy),
    )


# --- git -------------------------------------------------------------------------


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def staged_diff(repo: Path) -> bytes:
    return git(repo, "diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "--no-renames")


def diff_hash(repo: Path) -> str:
    return hashlib.sha256(staged_diff(repo)).hexdigest()


def staged_files(repo: Path) -> list[str]:
    raw = git(repo, "diff", "--cached", "--name-only", "--no-renames", "-z")
    return [part.decode("utf-8", "surrogateescape") for part in raw.split(b"\0") if part]


def review_dir(repo: Path) -> Path:
    path = Path(git(repo, "rev-parse", "--absolute-git-dir").decode().strip()) / "review"
    path.mkdir(exist_ok=True)
    return path


def head_bytes(repo: Path, rel: str) -> bytes | None:
    """Содержимое файла в HEAD; None, если файла там нет."""
    done = subprocess.run(
        ["git", "-C", str(repo), "show", f"HEAD:{rel}"],
        capture_output=True,
        check=False,
    )
    return done.stdout if done.returncode == 0 else None


def head_artifacts(repo: Path, card: str, cycle: Cycle) -> tuple[bytes | None, bytes | None]:
    """Спека и план карточки в HEAD; None — файла там нет."""
    spec_rel, plan_rel = cycle.rel_paths(card)
    return head_bytes(repo, spec_rel), head_bytes(repo, plan_rel)


def missing_artifacts(card: str, cycle: Cycle, spec: bytes | None, plan: bytes | None) -> str:
    """Пути спеки и плана, которых нет в HEAD, через запятую."""
    return ", ".join(rel for rel, data in zip(cycle.rel_paths(card), (spec, plan), strict=True) if data is None)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verdict_path(repo: Path) -> Path:
    """Файл вердикта на текущий staged-дифф. Каталог не создаёт."""
    return git_dir(repo) / "review" / f"{diff_hash(repo)}.json"


def approval_path(repo: Path, card: str) -> Path:
    return git_dir(repo) / "harness" / "approvals" / f"{safe_name(card)}.json"


def rejection_path(repo: Path, card: str) -> Path:
    return git_dir(repo) / "harness" / "rejections" / f"{safe_name(card)}.json"


def hold_path(repo: Path, card: str) -> Path:
    return git_common_dir(repo) / "harness" / "holds" / f"{safe_name(card)}.json"


def request_path(repo: Path, card: str) -> Path:
    return git_common_dir(repo) / "harness" / "requests" / f"{safe_name(card)}.json"


def acceptance_path(repo: Path, card: str) -> Path:
    return git_common_dir(repo) / "harness" / "acceptances" / f"{safe_name(card)}.json"


def attempts_path(repo: Path, card: str) -> Path:
    return git_common_dir(repo) / "harness" / "auto" / safe_name(card) / "attempts.json"


def merging(repo: Path) -> bool:
    return (git_dir(repo) / "MERGE_HEAD").exists()


def read_record(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def write_record(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def clean_paths(repo: Path, rels: Sequence[str]) -> bool:
    done = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--", *rels],
        capture_output=True,
        text=True,
        check=False,
    )
    return not done.stdout.strip()


# --- Карточки и границы -----------------------------------------------------------


_INDEX: ContextVar[dict[Path, tuple[tuple[int, ...], str]] | None] = ContextVar("card_cache", default=None)


@contextlib.contextmanager
def card_cache() -> Iterator[None]:
    """Повторно использовать тексты только на время одного выбора из очереди."""
    token = _INDEX.set({})
    try:
        yield
    finally:
        _INDEX.reset(token)


def card_documents(repo: Path, rules: Rules) -> Iterator[tuple[Path, str]]:
    cache = _INDEX.get()
    for path in sorted(repo.glob(rules.cards_glob)):
        if not path.is_file():
            continue
        if cache is None:
            yield path, path.read_text(encoding="utf-8")
            continue
        stat = path.stat()
        key = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        saved = cache.get(path)
        if saved is None or saved[0] != key:
            saved = cache[path] = (key, path.read_text(encoding="utf-8"))
        yield path, saved[1]


def card_source(repo: Path, card: str, rules: Rules) -> tuple[Path, str, str] | None:
    """Раздел карточки: от её заголовка до следующего заголовка того же или старшего уровня в том же файле."""
    start = re.escape(rules.card_start) + re.escape(card) + r"\b"
    section = re.compile(rf"^{start}.*?(?=^#{{1,{rules.card_level}}} |\Z)", re.M | re.S)
    for path, text in card_documents(repo, rules):
        if rules.card_start + card not in text:
            continue
        found = section.search(text)
        if found:
            return path.relative_to(repo), text, found.group(0)
    return None


def card_text(repo: Path, card: str, rules: Rules) -> str | None:
    source = card_source(repo, card, rules)
    return source[2] if source else None


def block_rules(repo: Path, cards: Sequence[str], rules: Rules) -> str:
    """Общее вступление блока только для представления, вне хэша и границ карточки."""
    if not rules.cycle or not rules.cycle.queue_file:
        return ""
    first = re.compile(rf"^{re.escape(rules.card_start)}(?:{rules.card_id.pattern})", re.M)
    blocks = {}
    for card in cards:
        source = card_source(repo, card, rules)
        if source:
            path, raw, _ = source
            match = first.search(raw)
            intro = raw[: match.start()].strip() if match else ""
            if intro:
                blocks[path] = f"## Общие правила блока ({path})\n\n{intro}\n\n"
    return "".join(blocks.values())


def card_sha(text: str, rules: Rules) -> str:
    """Хэш карточки для приёмки: её раздел без полей cycle.card_ignore_fields."""
    ignore = rules.cycle.card_ignore if rules.cycle is not None else None
    return sha((ignore.sub("", text) if ignore else text).encode("utf-8"))


_GLOB_TOKEN = re.compile(r"\*|\?|\[!?[^\]]+\]|.", re.DOTALL)


def _glob_token(token: re.Match[str]) -> str:
    text = token.group(0)
    if text == "*":
        return "[^/]*"
    if text == "?":
        return "[^/]"
    if len(text) == 1:
        return re.escape(text)
    negate = text[1] == "!"  # класс символов: [abc] или [!abc]
    return "[" + ("^" if negate else "") + re.escape(text[1 + negate : -1]).replace(r"\-", "-") + "]"


@lru_cache(maxsize=32)
def glob_regex(glob: str) -> re.Pattern[str]:
    """Шаблон pathlib.glob → регулярное выражение: «**» — любое число каталогов, «*» и «?» не пересекают «/»."""
    segments = glob.split("/")
    parts = []
    for segment in segments[:-1]:
        parts.append("(?:[^/]+/)*" if segment == "**" else _GLOB_TOKEN.sub(_glob_token, segment) + "/")
    parts.append(".*" if segments[-1] == "**" else _GLOB_TOKEN.sub(_glob_token, segments[-1]))
    return re.compile("".join(parts))


def matches_glob(path: str, glob: str) -> bool:
    """Путь от корня репозитория подходит под шаблон так же, как у pathlib.glob (в отличие от fnmatch)."""
    return glob_regex(glob).fullmatch(path) is not None


def card_files(text: str, rules: Rules) -> list[str]:
    """Пути из поля файлов: в обратных кавычках (перенос строки внутри склеивается) и голые."""
    paths: list[str] = []
    for field in rules.files_field.finditer(text):
        chunk = field.group(1)
        paths += [re.sub(r"\s+", "", p) for p in re.findall(r"`([^`]+)`", chunk)]
        paths += BARE_PATH.findall(re.sub(r"`[^`]*`", " ", chunk))
    return paths


_PARENS = re.compile(r"\([^)]*\)", re.DOTALL)


def card_deps(text: str, rules: Rules) -> list[str]:
    """Номера зависимостей из поля «Зависимости»: в порядке объявления, без повторов.

    Пояснения в скобках не считаются зависимостями: «нет (общих файлов с L-1/L-2)»
    даёт пустой список, «L-3 (порядок; общий файл — L-4)» — только L-3.
    """
    deps: list[str] = []
    for field in rules.deps_field.finditer(text):
        for card in rules.card_id.findall(_PARENS.sub(" ", field.group(1))):
            if card not in deps:
                deps.append(card)
    return deps


def matches(path: str, pattern: str) -> bool:
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatch(path, pattern)
    return path.startswith(pattern) if pattern.endswith("/") else path == pattern


def in_scope(path: str, patterns: Sequence[str], rules: Rules) -> bool:
    if path.startswith(rules.always_allowed):
        return True
    return any(matches(path, f"{prefix}{p}") for p in patterns for prefix in rules.path_prefixes)


def scope_problems(repo: Path, patterns: Sequence[str], message: str, rules: Rules) -> list[str]:
    declared = {m.group(1) for m in rules.declared.finditer(message)}
    outside = [f for f in staged_files(repo) if not in_scope(f, patterns, rules) and f not in declared]
    if not outside:
        return []
    return [
        f"файлы вне поля «{rules.files_label}» карточки: "
        + ", ".join(outside)
        + ". Уберите их из коммита или добавьте в сообщение строку"
        f" «{rules.outside_marker}: <путь> — <причина>» на каждый файл"
    ]


# --- Ответы ревьюера и вердикт ----------------------------------------------------


def parse_answer(raw: dict[str, object], question: Question) -> dict[str, object]:
    answer, evidence = str(raw.get("answer", "")).strip().lower(), str(raw.get("evidence", "")).strip()
    if answer == NA and not question.not_applicable:
        raise ValueError(f"на вопрос {question.number} нельзя ответить «неприменимо»")
    if answer not in (YES, NO, NA):
        raise ValueError(f"вопрос {question.number}: ответ «да/нет», получено «{answer}»")
    if not isinstance(raw.get("evidence"), str) or not evidence:
        raise ValueError(f"вопрос {question.number}: пустой evidence — нужна цитата или файл:строка")
    return {"q": question.number, "answer": answer, "evidence": evidence}


def parse_review(text: str, rules: Rules, *, evidence_fixes: bool = False) -> Review:
    """Ответы ревьюера → вердикт. Вердикт выводится из ответов, а не берётся у модели."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"ответы — не JSON: {exc.msg}") from exc
    items = data.get("answers") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(a, dict) and type(a.get("q")) is int for a in items):
        raise ValueError("нужны ответы на вопросы с номерами")
    by_number = {a["q"]: a for a in items}
    numbers = [q.number for q in rules.questions]
    if len(items) != len(numbers) or sorted(by_number) != numbers:
        raise ValueError(f"нужны ответы на вопросы 1–{len(numbers)}, по одному")
    answers = tuple(parse_answer(by_number[q.number], q) for q in rules.questions)
    raw_fixes = data.get("fixes", [])
    if not isinstance(raw_fixes, list) or not all(isinstance(f, str) for f in raw_fixes):
        raise ValueError("fixes должен быть списком строк")
    fixes = tuple(f.strip() for f in raw_fixes if f.strip())
    failed = [(q, a) for q, a in zip(rules.questions, answers, strict=True) if a["answer"] not in (q.expected, NA)]
    if failed and not fixes:
        if not evidence_fixes:
            raise ValueError("есть непройденные пункты — перечислите правки в fixes")
        fixes = tuple(f"Пункт {q.number}. {q.text} — {a['evidence']}" for q, a in failed)
    return Review("fix" if failed else "approve", answers, fixes)


def extract_json(text: str) -> str:
    """Ответ ревьюера-команды: первый объект JSON в выводе (модель может обернуть его текстом)."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("в ответе ревьюера нет JSON")
    return text[start : end + 1]


def history(folder: Path) -> list[dict[str, object]]:
    path = folder / "history.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def write_verdict(repo: Path, cards: Sequence[str], review: Review) -> Path:
    """Вердикт на текущий staged-дифф; вторая неудача по тем же карточкам — escalate."""
    folder, digest, key = review_dir(repo), diff_hash(repo), sorted(set(cards))
    failed_before = any(h["cards"] == key and h["verdict"] != "approve" for h in history(folder))
    verdict = "escalate" if review.verdict == "fix" and failed_before else review.verdict
    record = {
        "diff_sha256": digest,
        "cards": key,
        "verdict": verdict,
        "fixes": list(review.fixes),
        "answers": list(review.answers),
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    path = folder / f"{digest}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    with (folder / "history.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({k: record[k] for k in ("diff_sha256", "cards", "verdict", "ts")}) + "\n")
    return path


# --- Пакет и запуск ревьюера --------------------------------------------------------


def submit_hint(cards: Sequence[str], rules: Rules) -> str:
    if rules.runner == "command":
        return "Верни ТОЛЬКО JSON ответов по образцу — без пояснений до и после."
    return f"Ответы отправь JSON на stdin: `harness-kit review verdict {' '.join(cards)}`."


def artifacts_section(repo: Path, cards: Sequence[str], rules: Rules) -> str:
    cycle = rules.cycle
    if cycle is None:
        return ""
    lines = ["## Спеки и планы", ""]
    for card in cards:
        for name, title in (("spec.md", "спека"), ("plan.md", "план")):
            rel = cycle.rel_path(card, name)
            data = head_bytes(repo, rel)
            body = data.decode("utf-8").rstrip() if data is not None else f"НЕ НАЙДЕНА: {rel}"
            lines += [f"### {card} — {title}", "", body, ""]
    return "\n".join(lines)


def questions_md(items: Sequence[Question]) -> str:
    """Ключ ответов остаётся у валидатора."""
    return "\n".join(
        f"{q.number}. {q.text}" + (" (допустимо «неприменимо»)" if q.not_applicable else "") for q in items
    )


def write_packet(repo: Path, cards: Sequence[str], rules: Rules) -> Path:
    digest = diff_hash(repo)
    texts = [card_text(repo, c, rules) or f"{rules.card_start}{c} — НЕ НАЙДЕНА\n" for c in cards]
    questions = questions_md(rules.questions)
    schema = json.dumps(
        {"answers": [{"q": 1, "answer": "", "evidence": "src/app.py:42 — цитата"}], "fixes": []}, ensure_ascii=False
    )
    section = artifacts_section(repo, cards, rules)
    skill = (
        f"Перед ответами загрузите скилл {rules.skills.review} и применяйте его критерии к диффу.\n"
        if rules.skills.review
        else ""
    )
    body = (
        f"# Пакет ревью: {', '.join(cards)}\n\nДифф sha256: {digest}\n\n"
        f"## Как отвечать\n\n{skill}На каждый вопрос — «да», «нет» или «неприменимо» (где разрешено)\n"
        "и evidence: файл:строка из диффа или цитата карточки. Не угадывай: нет\n"
        "доказательства — ответ не в пользу диффа. Если пункт не пройден, опиши правку\n"
        f"в fixes. {submit_hint(cards, rules)}\n"
        f"Образец: {schema}\n\n## Вопросы\n\n{questions}\n\n## Карточки\n\n"
        + block_rules(repo, cards, rules)
        + "\n".join(texts)
        + (f"\n\n{section}" if section else "")
        + "\n## Staged-дифф\n\n```diff\n"
    )
    path = review_dir(repo) / f"packet-{digest[:12]}.md"
    path.write_bytes(body.encode("utf-8") + staged_diff(repo) + b"```\n")
    return path


def run_reviewer(repo: Path, cards: Sequence[str], rules: Rules) -> Path:
    """Режим command: вызвать ревьюера-команду на пакете и записать вердикт из её ответа."""
    if rules.runner != "command" or not rules.command:
        raise ValueError("review.runner = command и review.command не заданы в harness.toml")
    packet = write_packet(repo, cards, rules)
    skill = (
        f"Перед ответами загрузите скилл {rules.skills.review} и применяйте его критерии к диффу. "
        if rules.skills.review
        else ""
    )
    prompt = (
        f"Ты — независимый ревьюер. {skill}Прочитай файл {packet} целиком, ответь на вопросы по правилам"
        " из файла и верни только JSON ответов. Файлы не меняй."
    )
    done = subprocess.run(
        [*rules.command, prompt], cwd=repo, capture_output=True, text=True, timeout=rules.timeout_s, check=False
    )
    if done.returncode != 0:
        raise ValueError(f"ревьюер завершился с кодом {done.returncode}: {done.stderr.strip()[-300:]}")
    return write_verdict(repo, cards, parse_review(extract_json(done.stdout), rules))


# --- Проверка коммита (хук commit-msg) ------------------------------------------


def is_artifact(path: str, rules: Rules) -> bool:
    """Артефакт цикла: файл каталога цикла или файл карточек. Без цикла артефактов нет."""
    cycle = rules.cycle
    if cycle is None:
        return False
    return path == cycle.rel or path.startswith(cycle.rel + "/") or matches_glob(path, rules.cards_glob)


def needs_review(repo: Path, rules: Rules) -> bool:
    """Коммит с кодом: есть staged-файлы под review.code_paths и среди файлов есть не артефакт цикла."""
    files = staged_files(repo)
    if rules.code_paths is not None and not any(rules.code_paths.search(f) for f in files):
        return False
    return any(not is_artifact(f, rules) for f in files)


def approval_matches(approval: dict[str, Any], text: str, spec: bytes, plan: bytes, rules: Rules) -> bool:
    """Запись приёмки относится к этим карточке, спеке и плану."""
    current = (card_sha(text, rules), sha(spec), sha(plan))
    return current == (approval.get("card_sha"), approval.get("spec_sha"), approval.get("plan_sha"))


STAGE_TRAILER = re.compile(r"^Harness-Stage:[ \t]*code[ \t]*$", re.MULTILINE | re.IGNORECASE)


def cycle_problem(
    repo: Path, card: str, cycle: Cycle, rules: Rules, staged: frozenset[str], message: str = ""
) -> str | None:
    """Первая причина, по которой цикл не пускает код карточки; None — код разрешён.

    Трейлер Harness-Stage: code — коммит кода до приёмки спеки (цепочки карточек):
    отказ владельца и отсутствие приёмки не блокируют, ревью и гейты действуют.
    """
    staged_commit = bool(STAGE_TRAILER.search(message))
    rejection = read_record(rejection_path(repo, card))
    if rejection is not None and not staged_commit:
        return f"владелец отклонил артефакты: {rejection.get('reason', 'причина не указана')}"
    spec, plan = head_artifacts(repo, card, cycle)
    if spec is None or plan is None:
        missing = missing_artifacts(card, cycle, spec, plan)
        return f"нет в HEAD: {missing} — закоммитьте спеку и план отдельным коммитом до кода"
    if not staged_commit:
        approval = read_record(approval_path(repo, card))
        if approval is None:
            return f"spec и plan не приняты — harness-kit cycle approve {card}"
        if not approval_matches(approval, card_text(repo, card, rules) or "", spec, plan, rules):
            return "артефакты изменены после приёмки — нужно повторное принятие"
    changed = ", ".join(rel for rel in cycle.rel_paths(card) if rel in staged)
    return f"spec и plan меняются только до кода: {changed}" if changed else None


def cycle_problems(repo: Path, cards: Sequence[str], rules: Rules, message: str = "") -> list[str]:
    """Причина отказа цикла на каждую карточку; пусто, если цикл выключен или в коммите нет кода."""
    cycle = rules.cycle
    if cycle is None or not needs_review(repo, rules):
        return []
    staged = frozenset(staged_files(repo))
    found = ((card, cycle_problem(repo, card, cycle, rules, staged, message)) for card in cards)
    return [f"{card}: {problem}" for card, problem in found if problem]


def review_problem(repo: Path, cards: Sequence[str], rules: Rules) -> str | None:
    path = verdict_path(repo)
    if rules.runner == "command":
        hint = f"запусти harness-kit review run {' '.join(cards)} после git add"
    else:
        hint = f"вызови субагента {rules.reviewer} с карточками {', '.join(cards)} после git add"
    if not path.exists():
        return f"нет ревью этого диффа: {hint}"
    record = json.loads(path.read_text(encoding="utf-8"))
    missing = sorted(set(cards) - set(record["cards"]))
    if missing:
        return f"ревью не покрывает карточки {', '.join(missing)}: {hint}"
    if record["verdict"] == "escalate":
        return "ревью: escalate — вторая неудача по карточке; запиши блокер и остановись"
    if record["verdict"] != "approve":
        return f"ревью: fix — исправь и повтори ревью: {'; '.join(record['fixes'])}"
    return None


NO_CARD = "цикл включён: коммит с кодом должен назвать карточку в заголовке — код идёт только по принятым spec и plan"


def gate_problems(repo: Path, cards: Sequence[str], texts: Sequence[str], message: str, rules: Rules) -> list[str]:
    """Границы карточек и вердикт ревью. Идут после цикла: без принятых спеки и плана совет идти в ревью ложный."""
    patterns = [p for text in texts for p in card_files(text, rules)]
    problems = scope_problems(repo, patterns, message, rules) if patterns else []
    if needs_review(repo, rules):
        problems += [p for p in [review_problem(repo, cards, rules)] if p]
    return problems


def uncarded_problems(repo: Path, rules: Rules) -> list[str]:
    """Коммит без номера карточки: при включённом цикле код так не коммитят; слияние переносит проверенные коммиты."""
    blocked = rules.cycle is not None and needs_review(repo, rules) and not merging(repo)
    return [NO_CARD] if blocked else []


def check(repo: Path, message: str, rules: Rules) -> list[str]:
    if "review" not in level_parts(rules.level):
        return []
    cards = sorted(set(rules.card_id.findall(message.splitlines()[0] if message else "")))
    if not cards:
        return uncarded_problems(repo, rules)
    texts = {c: card_text(repo, c, rules) for c in cards}
    missing = [f"карточка {c} не найдена ({rules.cards_glob})" for c, t in texts.items() if t is None]
    if missing:
        return missing
    found = [t for t in texts.values() if t is not None]
    return cycle_problems(repo, cards, rules, message) or gate_problems(repo, cards, found, message, rules)
