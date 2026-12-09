"""Политика проекта: harness.toml в корне репозитория.

Всё, что раньше было зашито в стороже под один проект (пути, ветки, имя
ревьюера, признаки прод-БД), задаётся здесь. Пути в файле — относительно
корня проекта; «~/…» — относительно домашнего каталога; абсолютные — как есть.
Нет harness.toml выше каталога события — проект не под защитой набора.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

POLICY_FILE = "harness.toml"
KIT_ROOT = Path(__file__).resolve().parents[1]  # сам набор агент тоже не правит

# Общие для любого проекта места, которые агент не правит: хуки и сам набор.
DEFAULT_HOOK_FILES = (
    ".git/hooks",
    "harness.toml",
    ".claude/settings.json",
    ".claude/agents",
    ".codex/hooks.json",
    ".codex/config.toml",
    ".opencode/plugins",
    ".opencode/agents",
    ".zcode/config.json",
    ".zcode/hooks",
    "~/.claude/settings.json",
    "~/.codex/hooks.json",
    "~/.codex/config.toml",
    "~/.config/opencode/plugins",
    "~/.zcode/hooks",
    "~/.zcode/cli/config.json",
    "~/.zcode/agents",
    "~/.config/harness-kit",
)
DEFAULT_SCRATCH = ("/tmp", "tmp")
DEFAULT_SECRETS = (".env",)
DEFAULT_SCHEDULE_TOOLS = ("CronCreate", "CronUpdate", "CronDelete")

# Уровни строгости: части набора сверх сторожа. Сторож работает на любом уровне.
LEVELS: dict[str, frozenset[str]] = {
    "light": frozenset(),
    "standard": frozenset({"gates"}),
    "strict": frozenset({"gates", "review", "cycle"}),
}
DEFAULT_LEVEL = "strict"


def level_parts(level: str) -> frozenset[str]:
    """Части уровня. Неизвестное значение — части strict: опечатка не выключает проверки."""
    return LEVELS.get(level, LEVELS[DEFAULT_LEVEL])


def git_dir(root: Path) -> Path:
    """Настоящий git-каталог: в linked worktree это не <root>/.git."""
    done = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--absolute-git-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    found = done.stdout.strip()
    return Path(found) if done.returncode == 0 and found else root / ".git"


def git_common_dir(root: Path) -> Path:
    """Общий git-каталог: один на основной каталог и все linked worktree."""
    done = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    found = done.stdout.strip()
    return Path(os.path.normpath(root / found)) if done.returncode == 0 and found else git_dir(root)


def git_dirs(root: Path) -> tuple[Path, ...]:
    """git-каталог дерева, общий git-каталог и git-каталоги всех linked worktree.

    Записи ревью и приёмки лежат в git-каталоге того дерева, где сделаны. Сессия,
    открытая в основном каталоге, достаёт и до записей worktree, поэтому сторож
    защищает их все.
    """
    own, common = git_dir(root), git_common_dir(root)
    worktrees = common / "worktrees"
    linked = sorted(p for p in worktrees.iterdir() if p.is_dir()) if worktrees.is_dir() else []
    return tuple(dict.fromkeys((own, common, *linked)))


@dataclass(frozen=True)
class Policy:
    """Правила одного проекта. Пути уже абсолютные."""

    root: Path
    name: str
    hook_files: tuple[Path, ...]
    protected_files: tuple[Path, ...]  # воркер не меняет
    scratch_roots: tuple[Path, ...]  # где воркеру можно rm -r
    keep_dirs: tuple[Path, ...]  # внутри временных, но не удалять
    secret_names: frozenset[str]
    secret_env: re.Pattern[str] | None  # echo $<префикс>… печатает секрет
    prod_db_mark: re.Pattern[str] | None  # признак прод-БД в команде
    main_branch: str
    worker_branch: str
    reviewer: str
    schedule_tools: frozenset[str]
    zcode_worker_id: str | None  # автозадача ZCode: включение и пауза разрешены
    zcode_worker_ids: tuple[str, ...] = ()  # все автозадачи воркера; первая — zcode_worker_id
    zcode_scheduler_db: Path | None = None  # база планировщика ZCode: пауза и пробуждение
    worker_worktree: str = ".worktrees/<ID>"  # каталог рабочего дерева карточки
    overlap_check: bool = True  # cycle start проверяет пересечение файлов
    level: str = DEFAULT_LEVEL  # project.level как в файле
    review: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def level_known(self) -> bool:
        return self.level in LEVELS

    @property
    def effective_level(self) -> str:
        return self.level if self.level_known else DEFAULT_LEVEL

    def allows(self, part: str) -> bool:
        """Уровень разрешает часть набора: gates, review или cycle."""
        return part in level_parts(self.level)

    @property
    def review_dir(self) -> Path:
        return git_dir(self.root) / "review"

    @property
    def harness_dir(self) -> Path:
        return git_dir(self.root) / "harness"

    @property
    def approvals_dir(self) -> Path:
        return self.harness_dir / "approvals"

    @property
    def rejections_dir(self) -> Path:
        return self.harness_dir / "rejections"

    @property
    def review_dirs(self) -> tuple[Path, ...]:
        """Каталоги вердиктов ревью этого дерева и всех linked worktree."""
        return tuple(d / "review" for d in git_dirs(self.root))

    @property
    def cycle_record_dirs(self) -> tuple[Path, ...]:
        """Каталоги приёмки, отказа и отметок «на приёмке» этого дерева и всех linked worktree."""
        names = ("approvals", "rejections", "holds", "requests", "acceptances")
        return tuple(d / "harness" / name for d in git_dirs(self.root) for name in names)

    @property
    def holds_dir(self) -> Path:
        """Отметки «на приёмке» лежат в общем git-каталоге: их видят все worktree."""
        return git_common_dir(self.root) / "harness" / "holds"

    def held_cards(self) -> dict[str, dict[str, Any]]:
        """Карточки на приёмке: номер → запись. Сломанная запись тоже держит карточку (по имени файла)."""
        if not self.holds_dir.is_dir():
            return {}
        held: dict[str, dict[str, Any]] = {}
        for path in sorted(self.holds_dir.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                record = None
            if not isinstance(record, dict) or not isinstance(record.get("card"), str):
                record = {"card": path.stem}
            held[record["card"]] = record
        return held

    @property
    def requests_dir(self) -> Path:
        return git_common_dir(self.root) / "harness" / "requests"

    @property
    def acceptances_dir(self) -> Path:
        return git_common_dir(self.root) / "harness" / "acceptances"

    @property
    def auto_dir(self) -> Path:
        return git_common_dir(self.root) / "harness" / "auto"

    def requested_cards(self) -> dict[str, dict[str, Any]]:
        """Открытые заявки: номер → запись. Сломанная запись держит карточку (по имени файла)."""
        if not self.requests_dir.is_dir():
            return {}
        found: dict[str, dict[str, Any]] = {}
        for path in sorted(self.requests_dir.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                record = None
            if not isinstance(record, dict) or not isinstance(record.get("card"), str):
                record = {"card": path.stem}
            found[record["card"]] = record
        return found


def resolve_path(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def paths(root: Path, values: list[str] | tuple[str, ...]) -> tuple[Path, ...]:
    return tuple(resolve_path(root, v) for v in values)


def pattern(value: str | None) -> re.Pattern[str] | None:
    if not value:
        return None
    return re.compile(value, re.IGNORECASE)


def automation_ids(worker: dict[str, Any]) -> tuple[str, ...]:
    """id автозадач ZCode: список zcode_automation_ids плюс одиночный zcode_automation_id."""
    raw = worker.get("zcode_automation_ids", [])
    single = worker.get("zcode_automation_id")
    values = [value for value in raw if isinstance(value, str) and value.strip()] if isinstance(raw, list) else []
    if isinstance(single, str) and single.strip():
        values.append(single)
    return tuple(dict.fromkeys(values))


def from_dict(data: dict[str, Any], root: Path) -> Policy:
    guard, branches = data.get("guard", {}), data.get("branches", {})
    worker, review = data.get("worker", {}), data.get("review", {})
    prefixes = guard.get("secret_env_prefixes", [])
    ids = automation_ids(worker)
    scheduler = worker.get("zcode_scheduler_db", "~/.zcode/v2/tasks-index.sqlite")
    return Policy(
        root=root,
        name=data.get("project", {}).get("name", root.name),
        hook_files=(*paths(root, [*DEFAULT_HOOK_FILES, *guard.get("hook_files", [])]), KIT_ROOT),
        protected_files=paths(root, guard.get("protected_files", [])),
        scratch_roots=paths(root, guard.get("scratch_roots", list(DEFAULT_SCRATCH))),
        keep_dirs=paths(root, guard.get("keep_dirs", [])),
        secret_names=frozenset(guard.get("secret_files", list(DEFAULT_SECRETS))),
        secret_env=re.compile(r"\$\{?(?:" + "|".join(map(re.escape, prefixes)) + ")") if prefixes else None,
        prod_db_mark=pattern(guard.get("prod_db_mark")),
        main_branch=branches.get("main", "main"),
        worker_branch=branches.get("worker", "worker"),
        reviewer=review.get("reviewer", "harness-reviewer"),
        schedule_tools=frozenset(worker.get("schedule_tools", list(DEFAULT_SCHEDULE_TOOLS))),
        zcode_worker_id=ids[0] if ids else None,
        zcode_worker_ids=ids,
        zcode_scheduler_db=resolve_path(root, str(scheduler)) if scheduler else None,
        worker_worktree=str(worker.get("worktree", ".worktrees/<ID>")),
        overlap_check=bool(worker.get("overlap", True)),
        level=str(data.get("project", {}).get("level", DEFAULT_LEVEL)),
        review=review,
        raw=data,
    )


def load(path: Path, *, root: Path | None = None) -> Policy:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    declared = data.get("project", {}).get("root")  # корень не рядом с файлом (тесты, монорепозиторий)
    base = root or (resolve_path(path.parent, declared) if declared else path.parent)
    return from_dict(data, base.resolve())


def find(start: Path) -> Path | None:
    """Ближайший harness.toml от каталога вверх."""
    start = start.expanduser()
    for folder in (start, *start.parents):
        candidate = folder / POLICY_FILE
        if candidate.is_file():
            return candidate
    return None


def worker_lock_path(root: Path) -> Path:
    """Замок прогона воркера: общий для основного каталога и linked worktree."""
    return git_common_dir(root) / "harness" / "worker.lock"
