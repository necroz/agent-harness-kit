"""Гейты перед коммитом (хук git pre-commit): команды из [gates] harness.toml.

Сначала быстрые гейты (fast), затем медленные (slow) — только если быстрые
зелёные. Коммит без кода (ни один staged-файл не подходит под
gates.code_paths) гейты не запускает. Гейты проверяют рабочее дерево, а не
только индекс: stash в живом дереве с работающим агентом опаснее ложного «красного».
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from harness_kit import secrets
from harness_kit.policy import Policy, git_common_dir
from harness_kit.review import diff_hash, git, staged_files

TAIL = 25
# Переменные, которые git ставит hook-у и которые привязывают git к этому репозиторию
# (`git rev-parse --local-env-vars`). В worktree они абсолютные: вложенный git в тестах
# проекта писал бы в репозиторий карточки. Гейты получают окружение без них.
GIT_LOCAL_ENV = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_OBJECT_DIRECTORY",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_GRAFT_FILE",
        "GIT_INDEX_FILE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_REPLACE_REF_BASE",
        "GIT_PREFIX",
        "GIT_INTERNAL_SUPER_PREFIX",
        "GIT_SHALLOW_FILE",
        "GIT_COMMON_DIR",
    }
)


def gate_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in GIT_LOCAL_ENV and not k.startswith("GIT_CONFIG_")}


def gate_name(argv: Sequence[str]) -> str:
    """Имя гейта для вывода и лога: программа и первый аргумент. Обёртка env VAR=… пропускается."""
    if argv and Path(argv[0]).name == "env":
        argv = list(itertools.dropwhile(lambda a: "=" in a, argv[1:])) or list(argv)
    words = [Path(argv[0]).name, *(a for a in argv[1:2] if not a.startswith("-"))]
    return " ".join(words)


def run_gate(
    argv: Sequence[str], repo: Path, logs: Path, checks: list[dict[str, object]] | None = None
) -> bool:
    name, start = gate_name(argv), time.monotonic()
    safe = re.sub(r"[^\w.-]+", "_", name)
    prefix = f"{len(checks) + 1:02d}-" if checks is not None else ""
    log = logs / f"{prefix}{safe}.log"
    with log.open("w", encoding="utf-8") as out:
        try:
            code = subprocess.run(
                list(argv), cwd=repo, env=gate_env(), stdout=out, stderr=subprocess.STDOUT, check=False
            ).returncode
        except OSError as exc:
            out.write(f"не запустился: {exc}\n")
            code = 127
    elapsed = time.monotonic() - start
    if checks is not None:
        checks.append({"name": name, "log": log.name, "seconds": round(elapsed, 3), "rc": code})
    took = round(elapsed)
    if code == 0:
        print(f"pre-commit: {name:<14} ok ({took}s)")
        return True
    print(f"pre-commit: {name:<14} УПАЛ rc={code} ({took}s)")
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-TAIL:]:
        print(f"    {line}")
    return False


def secrets_env() -> dict[str, str]:
    """Окружение gitleaks: как у гейтов, но с индексом коммита (git commit -a и commit <путь> дают временный)."""
    env = gate_env()
    if "GIT_INDEX_FILE" in os.environ:
        env["GIT_INDEX_FILE"] = os.environ["GIT_INDEX_FILE"]
    return env


def has_code(repo: Path, code_paths: str | None) -> bool:
    if not code_paths:
        return True
    pattern = re.compile(code_paths)
    return any(pattern.search(f) for f in staged_files(repo))


def _complete_index(repo: Path, code_paths: str | None) -> bool:
    """Изменённые и новые файлы кода должны попасть в проверяемый индекс."""
    raw = git(repo, "ls-files", "--modified", "--others", "--exclude-standard", "-z")
    pattern = re.compile(code_paths or ".*")
    missing = [os.fsdecode(p) for p in raw.split(b"\0") if p and pattern.search(os.fsdecode(p))]
    if missing:
        print(f"gates: код вне индекса ({len(missing)}), проверьте git status: {missing[:8]!r}")
    return not missing


def run_all(repo: Path, policy: Policy, logs: Path) -> list[str]:
    """Все гейты на ветке: быстрые, затем медленные. Возвращает имена упавших."""
    cfg = policy.raw.get("gates", {})
    logs.mkdir(parents=True, exist_ok=True)
    failed: list[str] = []
    for group in ("fast", "slow"):
        for argv in cfg.get(group, []):
            if not run_gate(argv, repo, logs):
                failed.append(gate_name(argv))
        if failed:
            break
    return failed


def run(repo: Path, policy: Policy, *, fast_only: bool = False) -> int:
    if not policy.allows("gates"):
        print(f"pre-commit: уровень {policy.effective_level}: гейты выключены")
        return 0
    found = secrets.scan(repo, policy, secrets_env())
    failures = [f for f in found if secrets.is_failure(f)]
    leaks = [f for f in found if not secrets.is_failure(f)]
    for finding in leaks:
        print(f"pre-commit: секрет — {secrets.format_finding(finding)}")
    if leaks:
        print(
            f"pre-commit: коммит отклонён — найдены секреты. Ложное срабатывание: маркер {secrets.ALLOW_MARK} в строке"
        )
    for finding in failures:
        detail = finding.kind.removeprefix(f"{secrets.GITLEAKS_FAILED}: ")
        print(
            f"pre-commit: gitleaks не отработал: {detail}. Коммит отклонён: почините gitleaks или уберите его из PATH"
        )
    if found:
        return 1
    cfg = policy.raw.get("gates", {})
    if fast_only and not staged_files(repo):
        print("gates --fast: индекс пуст, сначала добавьте изменения через git add")
        return 1
    code = has_code(repo, cfg.get("code_paths"))
    strict = fast_only or (code and policy.raw.get("cycle", {}).get("auto", False))
    if strict and not _complete_index(repo, cfg.get("code_paths")):
        return 1
    if not code:
        print("pre-commit: в коммите нет кода — гейты пропущены")
        return 0
    digest = diff_hash(repo) if strict else None
    logs = Path(tempfile.mkdtemp(prefix="harness-gates-"))
    checks: list[dict[str, object]] | None = [] if policy.raw.get("cycle", {}).get("auto") else None
    failed = [gate_name(g) for g in cfg.get("fast", []) if not run_gate(g, repo, logs, checks)]
    if not failed and not fast_only:
        failed = [gate_name(g) for g in cfg.get("slow", []) if not run_gate(g, repo, logs, checks)]
    if failed:
        print(f"pre-commit: коммит отклонён — упали гейты: {', '.join(failed)}. Логи: {logs}")
        return 1
    if strict and (digest != diff_hash(repo) or not _complete_index(repo, cfg.get("code_paths"))):
        print(f"gates: индекс или код изменился во время проверок, повторите их. Логи: {logs}")
        return 1
    if checks:
        try:
            finished = datetime.now(UTC)
            summary = {
                "finished_at": finished.isoformat(),
                "branch": git(repo, "branch", "--show-current").decode(errors="replace").strip(),
                "diff_sha256": digest,
                "fast_only": fast_only,
                "checks": checks,
            }
            (logs / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            archive = git_common_dir(repo) / "harness" / "gates"
            archive.mkdir(parents=True, exist_ok=True)
            saved = shutil.move(str(logs), archive / f"{finished:%Y%m%dT%H%M%SZ}-{logs.name}")
            print(f"gates: логи {saved}")
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"gates: ошибка архивирования {exc}, логи {logs}")
    else:
        shutil.rmtree(logs)
    print("gates: быстрые проверки прошли, медленные не запускались" if fast_only else "pre-commit: все гейты зелёные")
    return 0
