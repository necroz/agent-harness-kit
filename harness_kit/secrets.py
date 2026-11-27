"""Секреты в индексе перед коммитом (хук git pre-commit).

Проверяются только добавленные строки индекса: в коммит идёт индекс, а не
рабочее дерево. Встроенные правила работают без внешних программ:
файл секретов в коммите, значение из файла секретов, известный формат ключа.
Значение секрета не печатается нигде: находка — путь, строка и вид.
"""

from __future__ import annotations

import codecs
import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from harness_kit.policy import Policy
from harness_kit.review import git

ALLOW_MARK = "gitleaks:allow"
MIN_VALUE_LEN = 8

# вид находки, формат; новый формат — новая запись
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("приватный ключ", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    ("ключ AWS", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("токен GitHub", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}|\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("токен Slack", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    # хотя бы одна цифра или заглавная: kebab-case имена вроде sk-circle-bounce-delay — не ключи
    ("ключ API LLM", re.compile(r"\bsk-(?:ant-|proj-)?(?=[A-Za-z0-9_-]*[0-9A-Z])[A-Za-z0-9_-]{20,}")),
    ("ключ Google API", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    # схема начинается только с начала слова схемы: иначе строка a.b.c… проверяется за квадрат
    (
        "DSN с паролем",
        re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://[^\s:/@]{1,256}:[^\s@/$<{][^\s@/]{0,256}@"),
    ),
)

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
# ключи, значения которых — секреты; NODE_ENV=development и DB_HOST=localhost — нет
SECRET_KEY = re.compile(r"KEY|TOKEN|SECRET|PASS|PWD|DSN|CREDENTIAL|AUTH|PRIVATE", re.IGNORECASE)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int  # 0 — файл целиком
    kind: str


def format_finding(finding: Finding) -> str:
    where = f"{finding.path}:{finding.line}" if finding.line else finding.path
    return f"{where} — {finding.kind}"


def unquote(target: str) -> str:
    """Путь в кавычках C-стиля (git так пишет имена с ", \\ и управляющими символами) — без кавычек."""
    if len(target) < 2 or target[0] != '"' or target[-1] != '"':
        return target
    raw = codecs.escape_decode(target[1:-1].encode("utf-8", "surrogateescape"))[0]
    return raw.decode("utf-8", "surrogateescape")


# префиксы и textconv — явно: diff.noprefix, diff.mnemonicPrefix пользователя не ломают разбор
DIFF_ARGS = (
    "-c",
    "core.quotePath=false",
    "diff",
    "--cached",
    "-U0",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-renames",
    "--src-prefix=a/",
    "--dst-prefix=b/",
)
BINARY_SNIFF = 8000  # столько байт смотрит git, когда ищет NUL


def parse_diff(raw: bytes) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    path: str | None = None
    number = 0
    in_hunk = False
    for line in raw.decode("utf-8", "surrogateescape").split("\n"):  # не splitlines: \x0c — часть строки
        if line.startswith("diff --git "):
            path, in_hunk = None, False
        elif not in_hunk and line.startswith("+++ "):
            target = unquote(line[4:].removesuffix("\t"))  # git ставит таб после пути с пробелом
            path = target[2:] if target.startswith("b/") else None
        elif match := HUNK.match(line):
            number, in_hunk = int(match.group(1)), True
        elif in_hunk and path is not None and line.startswith("+"):
            found.append((path, number, line[1:]))
            number += 1
    return found


def hidden_text_files(repo: Path) -> list[str]:
    """Файлы, которые git показал бинарными, но без NUL: текст, спрятанный атрибутом -diff или binary."""
    raw = git(repo, "diff", "--cached", "--numstat", "--no-renames", "--diff-filter=ACMRT", "-z")
    paths = []
    for entry in raw.split(b"\0"):
        added, _, rest = entry.partition(b"\t")
        if added != b"-":
            continue
        path = rest.partition(b"\t")[2].decode("utf-8", "surrogateescape")
        if b"\0" not in git(repo, "cat-file", "blob", f":{path}")[:BINARY_SNIFF]:
            paths.append(path)
    return paths


def added_lines(repo: Path) -> list[tuple[str, int, str]]:
    """Добавленные строки индекса: (путь, номер в новой версии, текст). Бинарные файлы с NUL пропускаются."""
    found = parse_diff(git(repo, *DIFF_ARGS))
    hidden = hidden_text_files(repo)
    if hidden:
        found += parse_diff(git(repo, *DIFF_ARGS, "--text", "--", *hidden))
    return found


def env_values(root: Path, names: frozenset[str]) -> frozenset[str]:
    """Значения секретных ключей (SECRET_KEY) файлов секретов в корне; короче MIN_VALUE_LEN — пропускаются."""
    values: set[str] = set()
    for name in names:
        try:
            text = (root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            match = ENV_LINE.match(line)
            if not match or line.lstrip().startswith("#"):
                continue
            key, value = match.groups()
            if not SECRET_KEY.search(key):
                continue
            if value[:1] in ("'", '"'):  # в кавычках — до закрывающей, комментарий после неё
                close = value.find(value[0], 1)
                value = value[1:close] if close > 0 else value[1:]
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0]
            if len(value) >= MIN_VALUE_LEN:
                values.add(value)
    return frozenset(values)


def env_sources(root: Path, names: frozenset[str]) -> list[tuple[str, frozenset[str]]]:
    return [(name, env_values(root, frozenset({name}))) for name in sorted(names)]


def added_files(repo: Path) -> list[str]:
    raw = git(repo, "diff", "--cached", "--name-only", "--no-renames", "--diff-filter=ACMRT", "-z")
    return [part.decode("utf-8", "surrogateescape") for part in raw.split(b"\0") if part]


def line_kind(text: str, sources: list[tuple[str, frozenset[str]]]) -> str | None:
    if ALLOW_MARK in text:
        return None
    for name, values in sources:
        if any(value in text for value in values):
            return f"значение из {name}"
    return next((kind for kind, pattern in PATTERNS if pattern.search(text)), None)


def builtin_findings(repo: Path, names: frozenset[str]) -> list[Finding]:
    found = [Finding(path, 0, "файл секретов в коммите") for path in added_files(repo) if Path(path).name in names]
    sources = env_sources(repo, names)
    for path, number, text in added_lines(repo):
        kind = line_kind(text, sources)
        if kind:
            found.append(Finding(path, number, kind))
    return found


RANGE_ARGS = (
    "-c",
    "core.quotePath=false",
    "diff",
    "-U0",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-renames",
    "--src-prefix=a/",
    "--dst-prefix=b/",
)


def range_files(repo: Path, base: str, tip: str) -> list[str]:
    raw = git(repo, "diff", "--name-only", "--no-renames", "--diff-filter=ACMRT", "-z", f"{base}..{tip}")
    return [part.decode("utf-8", "surrogateescape") for part in raw.split(b"\0") if part]


def range_lines(repo: Path, base: str, tip: str) -> list[tuple[str, int, str]]:
    return parse_diff(git(repo, *RANGE_ARGS, f"{base}..{tip}"))


def scan_range(repo: Path, pol: Policy, base: str, tip: str) -> list[Finding]:
    """Встроенные находки в диффе base..tip; gitleaks работает на каждом коммите в pre-commit."""
    found = [
        Finding(path, 0, "файл секретов в коммите")
        for path in range_files(repo, base, tip)
        if Path(path).name in pol.secret_names
    ]
    sources = env_sources(repo, pol.secret_names)
    for path, number, text in range_lines(repo, base, tip):
        kind = line_kind(text, sources)
        if kind:
            found.append(Finding(path, number, kind))
    return found


GITLEAKS_FLAGS = ("--staged", "--redact", "--no-banner", "--report-format", "json", "--report-path")
GITLEAKS_FAILED = "gitleaks: ошибка запуска"
GITLEAKS_TIMEOUT_S = 120
GITLEAKS_VERSION = re.compile(r"(\d+)\.(\d+)")


class GitleaksError(Exception):
    """Сбой запуска gitleaks; текст — без секретов (--redact)."""


def gitleaks_failed(detail: str) -> Finding:
    return Finding("gitleaks", 0, f"{GITLEAKS_FAILED}: {detail}")


def is_failure(finding: Finding) -> bool:
    return finding.kind.startswith(GITLEAKS_FAILED)


def call_gitleaks(
    binary: str, args: list[str], repo: Path, env: Mapping[str, str] | None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [binary, *args],
            cwd=repo,
            env=None if env is None else dict(env),
            capture_output=True,
            text=True,
            check=False,
            timeout=GITLEAKS_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as error:
        raise GitleaksError(f"нет ответа за {GITLEAKS_TIMEOUT_S} с") from error


def gitleaks_command(binary: str, repo: Path, env: Mapping[str, str] | None) -> str:
    """Подкоманда для индекса: git с v8.19, раньше — protect. Версия не разобрана — git."""
    match = GITLEAKS_VERSION.search(call_gitleaks(binary, ["version"], repo, env).stdout)
    return "protect" if match and (int(match[1]), int(match[2])) < (8, 19) else "git"


def gitleaks_binary(env: Mapping[str, str] | None = None) -> str | None:
    """Путь gitleaks по PATH окружения хука; хук и doctor ищут его одинаково."""
    return shutil.which("gitleaks", path=None if env is None else env.get("PATH"))


def gitleaks_findings(repo: Path, env: Mapping[str, str] | None = None) -> list[Finding]:
    """Находки gitleaks по индексу; [] — gitleaks не установлен. Сбой — находка, а не тихий пропуск."""
    binary = gitleaks_binary(env)
    if binary is None:
        return []
    with tempfile.TemporaryDirectory(prefix="harness-gitleaks-") as tmp:
        report = Path(tmp) / "report.json"
        try:
            command = gitleaks_command(binary, repo, env)
            done = call_gitleaks(binary, [command, *GITLEAKS_FLAGS, str(report)], repo, env)
            if done.returncode == 0:
                return []
            if done.returncode != 1 or not report.is_file():
                lines = done.stderr.strip().splitlines()
                raise GitleaksError(lines[0][:200] if lines else f"код {done.returncode}")
            items = json.loads(report.read_text(encoding="utf-8"))
            return [Finding(str(i["File"]), int(i["StartLine"]), f"gitleaks: {i['RuleID']}") for i in items]
        except GitleaksError as error:
            return [gitleaks_failed(str(error))]
        except (OSError, ValueError, TypeError, KeyError):
            return [gitleaks_failed("отчёт не читается")]


def scan(repo: Path, pol: Policy, env: Mapping[str, str] | None = None) -> list[Finding]:
    """Встроенные находки и находки gitleaks; одна строка — одна находка, встроенная главнее."""
    found = builtin_findings(repo, pol.secret_names)
    seen = {(f.path, f.line) for f in found}
    return found + [f for f in gitleaks_findings(repo, env) if (f.path, f.line) not in seen]
