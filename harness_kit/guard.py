#!/usr/bin/env python3
"""Сторож PreToolUse: запреты харнеса в коде, а не в промпте.

Зачем. Промпт воркера и AGENTS.md перечисляют запреты (не пушить, прод-БД
только SELECT, секреты не выводить, pre-commit не обходить). Модель может их
забыть; сторож отклоняет такой вызов инструмента до исполнения.

Движок не знает ни проекта, ни агента. Проект задаёт harness.toml (policy.py),
агент — адаптер (agents.py): он переводит событие хука в общий вид
{tool_name, tool_input, cwd, agent_type} и ответ — в формат агента.

Граница. Это защита от ошибок агента, а не от злоумышленника: запись,
спрятанная в python -c или в eval, может пройти.

Правила двух уровней:
- для любой сессии в проекте — обход pre-commit, правка хуков и набора,
  вывод секретов, запись в прод-БД, запись в базу планировщика ZCode,
  подделка вердикта ревью (пишет только агент review.reviewer),
  приёмка и отказ цикла (cycle approve, cycle reject и запись в
  .git/harness — только владелец; при cycle.owner_session_approves команды
  разрешены его интерактивной сессии, воркеру — никогда);
- только для воркера — push и переписывание истории, stash, rm -r вне
  временных каталогов и кэшей, правка защищённых файлов, смена расписания,
  любое продвижение основной ветки (воркер коммитит в branches.worker).
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from harness_kit.policy import Policy

HOME = Path.home()
SCHEDULER_DB = HOME / ".zcode/v2/tasks-index.sqlite"
SCHEDULER_FILES = tuple(SCHEDULER_DB.with_name(SCHEDULER_DB.name + s) for s in ("", "-wal", "-shm", "-journal"))
CACHE_NAMES = frozenset(
    {".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", ".import_linter_cache", ".grimp_cache", "htmlcov"}
)
UNKNOWN_BRANCH = "\0unknown"  # git не ответил — считаем основной веткой (строже)

READ_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "NotebookRead"})
WRITE_VERBS = frozenset(
    {"rm", "mv", "cp", "ln", "chmod", "chown", "tee", "truncate", "install", "unlink", "dd", "touch"}
)
REMOVE_VERBS = frozenset({"rm", "mv", "unlink"})
IN_PLACE_VERBS = frozenset({"sed", "perl"})
PRINT_VERBS = frozenset(
    {
        "cat",
        "less",
        "more",
        "head",
        "tail",
        "grep",
        "egrep",
        "rg",
        "awk",
        "sed",
        "strings",
        "xxd",
        "od",
        "bat",
        "nl",
        "cut",
        "sort",
        "uniq",
        "diff",
        "cp",
        "mv",
        "scp",
        "base64",
        "curl",
        "tee",
    }
)
WRAPPERS = frozenset({"sudo", "command", "exec", "nohup", "time", "xargs"})
SEPARATORS = frozenset({";", "&&", "||", "|", "&", "|&", "(", ")"})
REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", ">&", "<", "<<", "<&", "<<<"})
WRITE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>"})

DB_CLIENT_MARK = re.compile(
    r"\b(?:psql|sqlplus|psycopg2?|oracledb|sqlalchemy|asyncpg)\b|\.execute\(|cursor\(", re.IGNORECASE
)
SQL_WRITE = re.compile(
    r"\b(?:insert\s+(?:or\s+\w+\s+)?into|replace\s+into|update\s+[\w.\"]+\s+set|delete\s+from|merge\s+into"
    r"|(?:drop|alter|create(?:\s+or\s+replace)?|create\s+unique)\s+(?:table|index|schema|view|database|role|user"
    r"|function|trigger|extension|sequence|type|materialized)|truncate\s+(?:table\s+)?\w|grant\s|revoke\s"
    r"|comment\s+on|vacuum|reindex|attach\s+database|executescript)\b",
    re.IGNORECASE,
)
SCHEDULER_MARK = re.compile(r"tasks-index\.sqlite|\.zcode/v2/")
SQLITE_CLIENT_MARK = re.compile(r"sqlite3\.connect|\bsqlite3\s+\S|\.execute\(|executescript")
AUTOMATION_ID = re.compile(r"automation-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SCHEDULER_UPDATE = re.compile(
    r"update\s+automations\s+set\s+(?P<set>[^\"]*?)(?:\s+where\s+(?P<where>[^\"]*))?(?=\"|$)", re.IGNORECASE
)
TOGGLE_COLUMNS = frozenset({"enabled", "lifecycle_status", "updated_at", "next_run_at"})
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1[^\n]*\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.DOTALL)
PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.MULTILINE)


@dataclass(frozen=True)
class Segment:
    """Простая команда Bash: токены без кавычек и каталог, в котором она выполнится."""

    cwd: Path
    tokens: tuple[str, ...]

    @property
    def words(self) -> tuple[str, ...]:
        """Команда и аргументы — без присваиваний окружения, обёрток и перенаправлений."""
        return drop_redirects(drop_prefix(self.tokens))

    @property
    def name(self) -> str:
        """Имя команды без пути: /usr/bin/git → git; «.» (source) остаётся «.»."""
        return os.path.basename(self.words[0]) if self.words else ""

    @property
    def args(self) -> tuple[str, ...]:
        return self.words[1:]

    def path(self, value: str) -> Path:
        return resolve(self.cwd, value)


@dataclass(frozen=True)
class Call:
    """Вызов инструмента в форме, удобной правилам."""

    tool: str
    raw: str  # исходная команда Bash ('' у файловых инструментов)
    segments: tuple[Segment, ...]
    paths: tuple[Path, ...]  # пути файловых инструментов
    policy: Policy
    agent: str = ""  # agent_type из события: имя субагента
    worker: bool = False  # сессия воркера (автозадача или её субагент)
    owner: bool = True  # есть признак владельца (терминал, приложение, HARNESS_ROLE=owner)

    @property
    def writes_files(self) -> bool:
        return self.tool != "Bash" and self.tool not in READ_TOOLS


Rule = Callable[[Call], "str | None"]


# --- Разбор входа -----------------------------------------------------------


def drop_prefix(tokens: tuple[str, ...]) -> tuple[str, ...]:
    """Без присваиваний окружения и обёрток в начале: X=1 sudo git … → git …"""
    i = 0
    while i < len(tokens) and (tokens[i] in WRAPPERS or re.fullmatch(r"\w+=.*", tokens[i])):
        i += 1
    return tokens[i:]


def drop_redirects(tokens: tuple[str, ...]) -> tuple[str, ...]:
    """Без перенаправлений и их целей: cmd 2> /dev/null x → cmd x."""
    if not tokens:
        return ()
    out: list[str] = []
    skip = False
    for token, nxt in zip(tokens, (*tokens[1:], ""), strict=True):
        if skip:
            skip = False
        elif token in REDIRECTS:
            skip = True
        elif not (token.isdigit() and nxt in REDIRECTS):
            out.append(token)
    return tuple(out)


def resolve(cwd: Path, value: str) -> Path:
    return Path(os.path.normpath(cwd / Path(value).expanduser()))


def under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def is_flag(token: str) -> bool:
    return token.startswith("-") and token != "-"


def tokenize(command: str) -> list[str]:
    """Команда без тел heredoc → токены; кавычки сняты, их содержимое — один токен."""
    text = HEREDOC.sub(lambda m: f"<<{m.group(2)}", command).replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:  # незакрытая кавычка: режем грубо, без учёта кавычек
        return re.split(r"\s+|(?=[;&|])|(?<=[;&|])", text)


def split_segments(command: str, cwd: Path) -> tuple[Segment, ...]:
    """Простые команды по разделителям; cd/pushd меняют каталог следующих команд."""
    segments, current = [], []
    for token in [*tokenize(command), ";"]:
        if token in SEPARATORS:
            if current:
                segment = Segment(cwd, tuple(current))
                segments.append(segment)
                if segment.name in {"cd", "pushd"}:
                    target = next((a for a in segment.args if not is_flag(a)), "~")
                    cwd = segment.path(target)
            current = []
        elif token:
            current.append(token)
    return tuple(segments)


def tool_paths(tool_input: dict, cwd: Path) -> tuple[Path, ...]:
    keys = ("file_path", "filePath", "path", "notebook_path")
    found = [tool_input[k] for k in keys if isinstance(tool_input.get(k), str)]
    for value in tool_input.values():
        if isinstance(value, str):
            found += [a or b for a, b in PATCH_FILE.findall(value)]
    return tuple(resolve(cwd, p.strip()) for p in found if p.strip())


def event_cwd(event: dict) -> Path:
    env = os.environ
    return Path(event.get("cwd") or env.get("CLAUDE_PROJECT_DIR") or env.get("ZCODE_PROJECT_DIR") or "/")


def parse(event: dict, policy: Policy) -> Call | None:
    """Событие в общем виде → Call; None, если вызов не касается проекта."""
    cwd = event_cwd(event)
    tool = str(event.get("tool_name") or "")
    agent = str(event.get("agent_type") or "")
    tool_input = event.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Bash":
        raw = str(tool_input.get("command") or "")
        call = Call(tool, raw, split_segments(raw, cwd), (), policy, agent)
    else:
        call = Call(tool, "", (), tool_paths(tool_input, cwd), policy, agent)
    in_scope = under(cwd, policy.root) or any(under(p, policy.root) for p in call.paths)
    return call if in_scope else None


# --- Общие помощники правил ----------------------------------------------------


def write_targets(segment: Segment) -> list[tuple[Path, bool]]:
    """Что пишет простая команда: (путь, удаляет ли его целиком) — по глаголу и перенаправлениям."""
    tokens = segment.tokens
    targets = [(segment.path(tokens[i + 1]), False) for i, t in enumerate(tokens[:-1]) if t in WRITE_REDIRECTS]
    in_place = segment.name in IN_PLACE_VERBS and any(re.fullmatch(r"-\w*i\w*|--in-place\S*", a) for a in segment.args)
    if segment.name in WRITE_VERBS or in_place:
        whole = segment.name in REMOVE_VERBS
        targets += [(segment.path(a), whole) for a in segment.args if not is_flag(a)]
    return targets + git_write_targets(segment)


GIT_PATH_WRITERS = frozenset({"checkout", "restore", "mv", "rm"})
GIT_VALUE_FLAGS = frozenset({"-s", "--source", "-b", "-B", "--orphan"})


def git_write_targets(segment: Segment) -> list[tuple[Path, bool]]:
    """Пути, которые пишет git checkout|restore|mv|rm: так возвращают файл из истории мимо Write.

    checkout без «--» сначала называет ревизию или ветку: её слово — не путь. Переключение
    ветки и checkout -- . целиком не считаются записью: запрет сломал бы обычную работу.
    """
    git = git_command(segment)
    if git is None or git.sub not in GIT_PATH_WRITERS:
        return []
    args = git.args
    split = args.index("--") if "--" in args else len(args)
    words, skip = [], False
    for token in args[:split]:
        if skip or token in GIT_VALUE_FLAGS:
            skip = not skip and token in GIT_VALUE_FLAGS
            continue
        if not is_flag(token):
            words.append(token)
    if git.sub == "checkout":
        words = words[1:] if split == len(args) else []
    paths = [*words, *args[split + 1 :]]
    return [(resolve(git.cwd, p), git.sub == "rm") for p in paths]


def writes_into(call: Call, roots: Iterable[Path]) -> bool:
    """Пишет ли вызов в один из корней (или удаляет каталог, который их содержит)."""
    roots = tuple(roots)
    if call.writes_files and any(under(p, r) for p in call.paths for r in roots):
        return True
    return any(
        under(path, r) or (whole and under(r, path))
        for segment in call.segments
        for path, whole in write_targets(segment)
        for r in roots
    )


@dataclass(frozen=True)
class GitCall:
    """git-команда: подкоманда, её аргументы и каталог, где она выполнится (с учётом -C)."""

    sub: str
    args: tuple[str, ...]
    cwd: Path


def git_command(segment: Segment) -> GitCall | None:
    """Простая команда → GitCall с пропуском глобальных опций; не git — None."""
    if segment.name != "git":
        return None
    w, i, cwd = segment.args, 0, segment.cwd
    while i < len(w) and is_flag(w[i]):
        if w[i] == "-C" and i + 1 < len(w):
            cwd = resolve(cwd, w[i + 1])
        i += 2 if w[i] in {"-c", "-C"} else 1
    return GitCall(w[i], w[i + 1 :], cwd) if i < len(w) else None


def git_commands(call: Call) -> list[GitCall]:
    return [g for g in map(git_command, call.segments) if g]


def short_flag_has(token: str, letter: str) -> bool:
    return bool(re.fullmatch(rf"-[a-zA-Z]*{letter}[a-zA-Z]*", token))


# --- Правила для любой сессии в репозитории ------------------------------------


def sets_hooks_path(args: tuple[str, ...]) -> bool:
    for i, token in enumerate(args):
        if token.lower().startswith("core.hookspath"):
            return "=" in token or (i + 1 < len(args) and not is_flag(args[i + 1]))
    return False


def bypass_pre_commit(call: Call) -> str | None:
    for segment in call.segments:
        git = git_command(segment)
        if git is None:
            continue
        no_verify = git.sub == "commit" and any(a == "--no-verify" or short_flag_has(a, "n") for a in git.args)
        if no_verify or sets_hooks_path(segment.args):
            return "обход pre-commit запрещён: гейты [gates] обязательны перед коммитом"
    return None


def write_ban(select: Callable[[Policy], tuple[Path, ...]], reason: str, name: str) -> Rule:
    """Правило «в эти файлы и каталоги не писать»; список берётся из политики, имя попадает в журнал."""

    def rule(call: Call) -> str | None:
        return reason if writes_into(call, select(call.policy)) else None

    rule.__name__ = name
    return rule


edit_hooks = write_ban(
    lambda p: p.hook_files, "правка хуков и сторожа из агента запрещена: их меняет владелец вручную", name="edit_hooks"
)


def grep_keys_only(args: tuple[str, ...], secrets: frozenset[str]) -> bool:
    """grep без значений: только счёт/имена файлов или -o по шаблону, который не захватывает «=значение»."""
    if any(a in {"-c", "-l", "-L", "-q", "--count"} for a in args):
        return True
    patterns = [a for a in args if not is_flag(a) and Path(a).name not in secrets]
    only_match = any(short_flag_has(a, "o") for a in args)
    return only_match and bool(patterns) and not re.search(r"=.|\.\*|\\S|\\w|\.\+", patterns[0])


KEYS_ONLY: dict[str, Callable[[tuple[str, ...], frozenset[str]], bool]] = {
    "grep": grep_keys_only,
    "egrep": grep_keys_only,
    "rg": grep_keys_only,
    "cut": lambda args, _: any(a in {"-d=", "-d", "="} for a in args) and "-f1" in args,
    "sed": lambda args, _: any(re.fullmatch(r"s(.)=\.\*\$?\1[^\1]*\1g?", a) for a in args),
}


def keys_only(segment: Segment, secrets: frozenset[str]) -> bool:
    """Команда выводит только имена ключей env-файла, без значений."""
    check = KEYS_ONLY.get(segment.name)
    return bool(check and check(segment.args, secrets))


def reads_secret(segment: Segment, secrets: frozenset[str]) -> bool:
    return any(Path(a).name in secrets for a in segment.args)


def dumps_environment(segment: Segment) -> bool:
    """printenv, env, set, export -p: печать всего окружения."""
    bare = all(a in {"-p", "-x"} for a in segment.args)
    return segment.name == "printenv" or (segment.name in {"env", "set", "export", "declare"} and bare)


def echoes_db_variable(segment: Segment, secret_env: re.Pattern[str] | None) -> bool:
    if secret_env is None:
        return False
    return segment.name in {"echo", "printf"} and any(secret_env.search(a) for a in segment.args)


SECRET_REASON = (
    "вывод секретов запрещён: файлы секретов только подгружаются (. файл);"
    " имена ключей — grep -oE '^[A-Z_]+=' файл; значение — set -a; . файл; set +a; затем $ИМЯ в команде"
)


def prints_secret(segment: Segment, masked: bool, secrets: frozenset[str]) -> bool:
    return (
        segment.name in PRINT_VERBS and reads_secret(segment, secrets) and not (masked or keys_only(segment, secrets))
    )


def sources_secret(segment: Segment, secrets: frozenset[str]) -> bool:
    return segment.name in {".", "source"} and reads_secret(segment, secrets)


def leak_secrets(call: Call) -> str | None:
    secrets, secret_env = call.policy.secret_names, call.policy.secret_env
    if any(p.name in secrets for p in call.paths):
        return SECRET_REASON
    segments = call.segments
    masked = any(keys_only(s, secrets) and not reads_secret(s, secrets) for s in segments)  # … | sed 's/=.*//'
    for i, segment in enumerate(segments):
        sourced = any(sources_secret(s, secrets) for s in segments[: i + 1])
        prints = prints_secret(segment, masked, secrets) or echoes_db_variable(segment, secret_env)
        if prints or (sourced and dumps_environment(segment)):
            return SECRET_REASON
    return None


def write_prod_db(call: Call) -> str | None:
    raw, mark = call.raw, call.policy.prod_db_mark
    if mark is None or SCHEDULER_MARK.search(raw):  # SQL к базе планировщика разбирает write_scheduler
        return None
    if mark.search(raw) and DB_CLIENT_MARK.search(raw) and SQL_WRITE.search(raw):
        return "запись в прод-БД запрещена: только SELECT и LIMIT-выборки"
    return None


def worker_ids(policy: Policy) -> tuple[str, ...]:
    """Все автозадачи воркера: список, иначе одиночный id."""
    if policy.zcode_worker_ids:
        return policy.zcode_worker_ids
    return (policy.zcode_worker_id,) if policy.zcode_worker_id else ()


def is_worker_toggle(statement: re.Match[str], raw: str, workers: tuple[str, ...]) -> bool:
    """UPDATE automations, который только включает или ставит на паузу одну из задач воркера."""
    if not workers:
        return False
    columns = {c.lower() for c in re.findall(r"(?:^|,)\s*(\w+)\s*=", statement["set"])}
    where = statement["where"] or ""
    prefixes = {worker[: len("automation-") + 8] for worker in workers}
    names_worker = any(prefix in where for prefix in prefixes) or (
        "?" in where and any(worker in raw for worker in workers)
    )
    return "enabled" in columns and columns <= TOGGLE_COLUMNS and names_worker


def write_scheduler(call: Call) -> str | None:
    workers = worker_ids(call.policy)
    reason = (
        "запись в базу планировщика ZCode разрешена только как включение или пауза"
        f" {', '.join(workers) or 'воркера'}"
    )
    if writes_into(call, SCHEDULER_FILES):
        return reason
    raw = re.sub(r'"\s+"', " ", call.raw)  # склейка соседних строк Python: "..." "WHERE ..."
    if not (SCHEDULER_MARK.search(raw) and SQLITE_CLIENT_MARK.search(raw)):
        return None
    others = set(AUTOMATION_ID.findall(raw)) - set(workers)
    rest = SCHEDULER_UPDATE.sub(lambda m: "" if is_worker_toggle(m, raw, workers) else m[0], raw)
    if SQL_WRITE.search(rest) or (others and rest != raw):
        return reason
    return None


def verdict_reason(reviewer: str) -> str:
    return (
        f"вердикт ревью пишет только агент {reviewer} (review verdict):"
        f" после git add вызови субагента {reviewer} с номерами карточек"
    )


REVIEW_TOOLS = frozenset({"harness-kit", "harness_kit"})


def runs_verdict(segment: Segment) -> bool:
    return any(Path(w).name in REVIEW_TOOLS for w in segment.words) and "verdict" in segment.args


def forge_verdict(call: Call) -> str | None:
    """Вердикт ревьюера не подделать: запись в .git/review и команда verdict — только у ревьюера."""
    if call.agent == call.policy.reviewer:
        return None
    if writes_into(call, call.policy.review_dirs) or any(map(runs_verdict, call.segments)):
        return verdict_reason(call.policy.reviewer)
    return None


TEXT_VERBS = frozenset({"echo", "printf", "grep", "egrep", "fgrep", "rg", "ag", "ack"})
CYCLE_ADMIN = frozenset({"approve", "reject", "hold", "release", "auto", "accept-chain"})


def runs_cycle_admin(segment: Segment) -> bool:
    """Команда вызывает harness-kit cycle approve, reject, hold, release, auto или accept-chain.

    Запуск не отличить от упоминания по первому слову: обёрток много (env, timeout,
    uv run, python3.11 …). Поэтому запрет действует на любую команду, где после слова
    harness-kit есть cycle и слово из CYCLE_ADMIN, кроме печати и поиска текста.
    """
    rest = kit_args(segment)
    return (
        rest is not None
        and "cycle" in rest
        and (any(word in CYCLE_ADMIN for word in rest) or ("unclaim" in rest and "--force" in rest))
    )


def kit_args(segment: Segment) -> tuple[str, ...] | None:
    """Слова после harness-kit (файл, модуль harness_kit или harness_kit.cli); None — набор не вызывается.

    Печать и поиск текста — не вызов.
    """
    if segment.name in TEXT_VERBS:
        return None
    words = segment.words
    is_kit = (Path(w).name in REVIEW_TOOLS or w.startswith("harness_kit.") for w in words)
    tool = next((i for i, hit in enumerate(is_kit) if hit), None)
    return None if tool is None else tuple(words[tool + 1 :])


def cycle_enabled(call: Call) -> bool:
    return isinstance(call.policy.raw.get("cycle"), dict) and call.policy.allows("cycle")


def owner_session_approves(call: Call) -> bool:
    """cycle.owner_session_approves = true: приёмку по слову владельца выполняет его интерактивная сессия."""
    cycle = call.policy.raw.get("cycle")
    return isinstance(cycle, dict) and cycle.get("owner_session_approves") is True


def cycle_admin(call: Call) -> str | None:
    """Приёмку и отказ пишет владелец; воркер к ним не допускается никогда.

    Сессия владельца допускается, только если политика это разрешает: воркер
    не принимает свою же работу, а интерактивная сессия действует по слову владельца.
    """
    if not cycle_enabled(call) or not any(map(runs_cycle_admin, call.segments)):
        return None
    if owner_session_approves(call) and call.owner and not call.worker:
        return None
    if owner_session_approves(call) and not call.worker:
        return "приёмка закрыта: не вижу признака владельца — запустите чат в терминале или задайте HARNESS_ROLE=owner"
    return "приёмку артефактов делает владелец: harness-kit cycle approve <ID>"


def run_init(call: Call) -> str | None:
    """harness-kit init заменяет политику и уровень: подключение проекта делает владелец."""
    if any((kit_args(s) or ())[:1] == ("init",) for s in call.segments):
        return "harness-kit init меняет политику и уровень строгости: его запускает владелец в своём терминале"
    return None


def worker_schedule(call: Call) -> str | None:
    """Воркер не включает и не выключает своё расписание: таймер ставит владелец."""
    if any((kit_args(s) or ())[:2] in {("worker", "install"), ("worker", "remove")} for s in call.segments):
        return "расписание воркера ставит владелец: harness-kit worker install|remove"
    return None


def cycle_records(call: Call) -> str | None:
    """Записи приёмки и отказа — только у владельца, не у агента."""
    if not cycle_enabled(call):
        return None
    if writes_into(call, call.policy.cycle_record_dirs):
        return "запись приёмки и отказа делает только владелец (cycle approve)"
    return None


# --- Правила только для воркера -------------------------------------------------


READ_ONLY_CYCLE = frozenset({("cycle", "status"), ("cycle", "show")})


def _scan_parts(call: Call, permitted: list[Segment]) -> list[str]:
    """Сегменты для поиска номера карточки: разрешённые не сканируются.

    cd в дерево карточки не трогает карточку: если все остальные сегменты
    разрешены (чтение, отмена заявки, снятие аренды), cd пропускается.
    """
    others = [s for s in call.segments if s not in permitted or REDIRECTS.intersection(s.tokens)]
    # Политика может быть загружена из linked worktree. Разрешить выход
    # в основной каталог отдельной командой и при чтении статуса.
    only_cd = all(len(s.tokens) == 2 and s.tokens[0] == "cd" and s.tokens[1] not in REDIRECTS for s in others)
    if only_cd and (permitted or len(others) == 1):
        return []
    return [" ".join((str(s.cwd), *s.tokens)) for s in others]


def held_card(call: Call) -> str | None:
    """Карточку на приёмке (cycle hold) воркер не трогает: номер в команде, её каталоге или пути записи — отказ.

    Номер ищется без учёта регистра и по границам: ветка card/task-12 совпадает, TASK-120 — нет.
    """
    if not cycle_enabled(call):
        return None
    held = call.policy.held_cards()
    # Чтение не мешает приёмке: cycle status, cycle show и файловые инструменты чтения пропускаются.
    permitted = [s for s in call.segments if (kit_args(s) or ())[:2] in READ_ONLY_CYCLE]
    text = " ".join([*_scan_parts(call, permitted), *(map(str, call.paths) if call.writes_files else ())])
    for card in sorted(held):
        if re.search(rf"(?<![\w-]){re.escape(card)}(?!\w)", text, re.IGNORECASE):
            return f"карточка {card} на приёмке у владельца: возьми другую карточку"
    return None


def _submit_cancel(segment: Segment) -> bool:
    rest = kit_args(segment)
    return rest is not None and "submit" in rest and "--cancel" in rest


def _unclaim(segment: Segment) -> bool:
    rest = kit_args(segment)
    return rest is not None and rest[:2] == ("cycle", "unclaim") and "--force" not in rest


def requested_card(call: Call) -> str | None:
    """Карточку с открытой заявкой воркер не трогает: сторож видит заявку как отметку hold.

    Завершение запуска разрешено: cycle unclaim освобождает аренду и не трогает
    заявку; чтение status/show и отмена заявки — как раньше.
    """
    if not cycle_enabled(call):
        return None
    requests = call.policy.requested_cards()
    permitted = [
        s for s in call.segments if (kit_args(s) or ())[:2] in READ_ONLY_CYCLE or _submit_cancel(s) or _unclaim(s)
    ]
    text = " ".join([*_scan_parts(call, permitted), *(map(str, call.paths) if call.writes_files else ())])
    for card in sorted(requests):
        if re.search(rf"(?<![\w-]){re.escape(card)}(?!\w)", text, re.IGNORECASE):
            return (
                f"карточка {card} ждёт авто-проверки: не трогайте её;"
                f" отменить заявку — harness-kit cycle submit {card} --cancel"
            )
    return None


def always(_args: tuple[str, ...]) -> bool:
    return True


FORBIDDEN_GIT: dict[str, Callable[[tuple[str, ...]], bool]] = {
    **dict.fromkeys(("push", "rebase", "switch", "filter-branch", "filter-repo", "update-ref"), always),
    "reset": lambda args: "--hard" in args,
    "commit": lambda args: "--amend" in args,
    "stash": lambda args: not args or args[0] not in {"list", "show"},
    "clean": lambda args: any(a == "--force" or short_flag_has(a, "f") for a in args),
    "branch": lambda args: any(a in {"-D", "-d", "--delete", "-M", "-m", "--move"} for a in args),
}


def forbidden_git(sub: str, args: tuple[str, ...]) -> bool:
    check = FORBIDDEN_GIT.get(sub)
    return bool(check and check(args))


def rewrite_history(call: Call) -> str | None:
    for git in git_commands(call):
        if forbidden_git(git.sub, git.args):
            return (
                f"воркеру запрещено git {git.sub}: без push, переписывания истории и stash чужих изменений;"
                " чистая база для сравнения — git worktree add /tmp/<имя> HEAD"
            )
    return None


def glob_base(path: Path) -> Path:
    """Каталог, внутри которого раскрывается глоб: /tmp/a/* → /tmp/a."""
    parts = path.parts
    first = next((i for i, part in enumerate(parts) if any(c in part for c in "*?[")), len(parts))
    return Path(*parts[:first])


def is_scratch(token: str, path: Path, policy: Policy) -> bool:
    """Можно ли воркеру удалить это рекурсивно: кэш или место строго внутри временного каталога."""
    if path.name in CACHE_NAMES:
        return True
    if any(c in token for c in "$`"):
        return False
    target = glob_base(path)
    inside = any(root in target.parents for root in policy.scratch_roots)
    return inside and not any(under(target, k) or under(k, target) for k in policy.keep_dirs)


def recursive_rm(call: Call) -> str | None:
    for segment in call.segments:
        if segment.name != "rm":
            continue
        if not any(a == "--recursive" or short_flag_has(a, "[rR]") for a in segment.args):
            continue
        if not all(is_scratch(a, segment.path(a), call.policy) for a in segment.args if not is_flag(a)):
            return "воркеру запрещён rm -r вне временных каталогов (guard.scratch_roots) и кэшей инструментов"
    return None


def pause_hint(policy: Policy) -> str:
    workers = worker_ids(policy)
    if not workers:
        return "остановку расписания делает владелец"
    return (
        "автостоп — только пауза строки своей задачи из списка"
        f" ({', '.join(workers)}): UPDATE automations SET enabled=0, lifecycle_status='paused', updated_at=?"
        " WHERE automation_id='<свой id>'; удалённую задачу оркестратор не сможет включить"
    )


def change_schedule(call: Call) -> str | None:
    """Воркер не создаёт, не правит и не удаляет задачи: остановка — только пауза в базе планировщика."""
    if call.tool in call.policy.schedule_tools:
        return f"воркеру запрещено менять расписание ({call.tool}); {pause_hint(call.policy)}"
    return None


ADVANCES_BRANCH = frozenset({"commit", "merge", "cherry-pick", "revert", "am", "pull", "reset"})
MOVE_FLAGS = frozenset({"-f", "--force", "-c", "-C", "--copy", "-m", "-M", "--move"})


def targets_main(sub: str, args: tuple[str, ...], main: str) -> bool:
    """Команда направляет основную ветку на другой коммит, где бы ни стоял HEAD."""
    if sub == "branch":
        return main in args and any(a in MOVE_FLAGS for a in args)
    if sub == "fetch":
        return any(re.fullmatch(rf"\+?[^:]*:(?:refs/heads/)?{re.escape(main)}", a) for a in args)
    if sub == "checkout":  # checkout main -- файл — только чтение
        return main in args and "--" not in args
    return False


def main_reason(policy: Policy) -> str:
    main, worker = policy.main_branch, policy.worker_branch
    return (
        f"воркеру запрещено менять {main}: коммиты — только в ветку {worker},"
        f" в {main} их переносит владелец. Если HEAD на {main} — остановись и запиши блокер"
    )


def current_branch(cwd: Path) -> str:
    """Ветка HEAD в каталоге; отсоединённый HEAD или не репозиторий — ''. git не запустился — UNKNOWN_BRANCH."""
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), "symbolic-ref", "-q", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN_BRANCH
    return out.stdout.strip()


def moves_main(git: GitCall, main: str) -> bool:
    if targets_main(git.sub, git.args, main):
        return True
    return git.sub in ADVANCES_BRANCH and current_branch(git.cwd) in (main, UNKNOWN_BRANCH)


def protect_main(call: Call) -> str | None:
    main = call.policy.main_branch
    return main_reason(call.policy) if any(moves_main(g, main) for g in git_commands(call)) else None


edit_protected = write_ban(
    lambda p: p.protected_files, "файл защищён: воркер его не меняет (guard.protected_files)", name="edit_protected"
)

COMMON_RULES: tuple[Rule, ...] = (
    bypass_pre_commit,
    edit_hooks,
    leak_secrets,
    write_prod_db,
    write_scheduler,
    forge_verdict,
    cycle_admin,
    cycle_records,
    run_init,
)
WORKER_RULES: tuple[Rule, ...] = (
    rewrite_history,
    recursive_rm,
    edit_protected,
    change_schedule,
    protect_main,
    held_card,
    requested_card,
    worker_schedule,
)


def verifier_read_only(call: Call) -> str | None:
    if call.tool == "Bash" or call.writes_files:
        return "приёмщик только читает: запись файлов и команды запрещены"
    return None


VERIFIER_RULES: tuple[Rule, ...] = (verifier_read_only,)


def judge(
    event: dict, policy: Policy, *, is_automation: bool, owner: bool | None = None, verifier: bool = False
) -> tuple[Call, list[tuple[str, str]]] | None:
    """Вызов и сработавшие правила как (имя правила, причина); None, если вызов не касается проекта.

    owner — есть признак владельца; None — считать владельцем всякого, кто не воркер.
    verifier — процесс приёмщика: только чтение, правила воркера не действуют.
    """
    call = parse(event, policy)
    if call is None:
        return None
    call = replace(call, worker=is_automation, owner=not is_automation if owner is None else owner)
    rules = COMMON_RULES + (VERIFIER_RULES if verifier else WORKER_RULES if is_automation else ())
    hits = [(rule.__name__, reason) for rule in rules if (reason := rule(call))]
    return call, hits


def decide(
    event: dict, policy: Policy, *, is_automation: bool, owner: bool | None = None, verifier: bool = False
) -> str | None:
    """Причина запрета или None. Все сработавшие правила — в одной строке."""
    judged = judge(event, policy, is_automation=is_automation, owner=owner, verifier=verifier)
    if judged is None:
        return None
    return "; ".join(reason for _, reason in judged[1]) or None
