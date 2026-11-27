"""Установка набора в проект и агента; проверка установки (doctor).

Повторный запуск безопасен: свои записи в конфигах агента заменяются, чужие
не трогаются; чужой git-хук сохраняется рядом как .bak-<время>.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from harness_kit import agents, detect, gates, policy, review, secrets, worker

KIT = Path(__file__).resolve().parents[1]
LAUNCHER = KIT / "bin" / "harness-kit"
MARK = "harness-kit"
GUARD_MATCHER = "Bash|Read|Write|Edit|MultiEdit|NotebookEdit|ApplyPatch|Grep|Glob|CronCreate|CronUpdate|CronDelete"


def template(name: str, **values: str) -> str:
    """Шаблон с подстановкой {ключ} за один проход: значение с «{…}» не подставляется повторно."""
    text = (KIT / "templates" / name).read_text(encoding="utf-8")
    known = {"kit": str(KIT), **values}
    return re.sub(r"\{(\w+)\}", lambda m: known.get(m[1], m[0]), text)


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def write(path: Path, text: str, *, mode: int | None = None) -> str:
    """Записать файл; чужой прежний файл — в резервную копию. Возвращает, что сделано."""
    if path.exists() and path.read_text(encoding="utf-8", errors="replace") == text:
        return f"без изменений: {path}"
    if path.exists() and MARK not in path.read_text(encoding="utf-8", errors="replace"):
        path.rename(path.with_name(f"{path.name}.bak-{stamp()}"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode is not None:
        path.chmod(mode)
    return f"записан: {path}"


def edit_json(path: Path, change: Callable[[dict[str, Any]], None]) -> str:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    before = json.dumps(data, sort_keys=True)
    change(data)
    if json.dumps(data, sort_keys=True) == before:
        return f"без изменений: {path}"
    if path.exists():
        path.with_name(f"{path.name}.bak-{stamp()}").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"обновлён: {path}"


def ours(group: dict[str, Any]) -> bool:
    return MARK in json.dumps(group.get("hooks", []), ensure_ascii=False)


def put_group(groups: list[dict[str, Any]], group: dict[str, Any]) -> list[dict[str, Any]]:
    return [g for g in groups if not ours(g)] + [group]


def guard_command(kind: str) -> str:
    return f'python3 -I "{LAUNCHER}" guard --agent {kind}'


# --- Агенты ---------------------------------------------------------------------


def install_claude(project: Path, reviewer: str, model: str | None) -> list[str]:
    def change(data: dict[str, Any]) -> None:
        hooks = data.setdefault("hooks", {})
        group = {
            "matcher": GUARD_MATCHER,
            "hooks": [{"type": "command", "command": guard_command("claude"), "timeout": 10}],
        }
        hooks["PreToolUse"] = put_group(hooks.get("PreToolUse", []), group)

    agent = template("claude/reviewer-frontmatter.md", reviewer=reviewer)
    if model:
        agent = agent.replace("tools:", f"model: {model}\ntools:", 1)
    return [
        edit_json(project / ".claude" / "settings.json", change),
        write(project / ".claude" / "agents" / f"{reviewer}.md", agent + template("reviewer.md")),
    ]


def install_codex(project: Path, reviewer: str, model: str | None) -> list[str]:
    def change(data: dict[str, Any]) -> None:
        hooks = data.setdefault("hooks", {})
        group = {
            "matcher": ".*",
            "hooks": [{"type": "command", "command": guard_command("codex"), "timeout": 10, "statusMessage": MARK}],
        }
        hooks["PreToolUse"] = put_group(hooks.get("PreToolUse", []), group)

    return [
        edit_json(project / ".codex" / "hooks.json", change),
        "Codex: проверь хук командой /hooks и подтверди доверие — без него хук не запускается",
        'ревьюер Codex: review.runner = "command", review.command = ["codex", "exec", "--sandbox", "read-only"]',
        'черновик Codex: cycle.draft_command = ["codex", "exec", "--sandbox", "read-only"]',
    ]


def install_opencode(project: Path, reviewer: str, model: str | None) -> list[str]:
    agent = template("opencode/reviewer-frontmatter.md")
    if model:
        agent = agent.replace("mode: subagent", f"mode: subagent\nmodel: {model}", 1)
    drafter = template("opencode/drafter-frontmatter.md")
    if model:
        drafter = drafter.replace("mode: subagent", f"mode: subagent\nmodel: {model}", 1)
    return [
        write(project / ".opencode" / "plugins" / "harness-guard.ts", template("opencode/harness-guard.ts")),
        write(project / ".opencode" / "agents" / f"{reviewer}.md", agent + template("reviewer.md")),
        write(project / ".opencode" / "agents" / "drafter.md", drafter + template("drafter.md")),
        f'ревьюер OpenCode: review.runner = "command", review.command = ["opencode", "run", "--agent", "{reviewer}"]',
        'черновик OpenCode: cycle.draft_command = ["opencode", "run", "--agent", "drafter"]',
    ]


def install_zcode(project: Path, reviewer: str, model: str | None) -> list[str]:
    def change(data: dict[str, Any]) -> None:
        events = data.setdefault("hooks", {}).setdefault("events", {})
        hook = {
            "type": "process",
            "command": "/usr/bin/python3",
            "args": ["-I", str(LAUNCHER), "guard", "--agent", "zcode"],
            "timeoutMs": 5000,
            "statusMessage": MARK,
            "onError": "allow",
        }
        events["PreToolUse"] = put_group(events.get("PreToolUse", []), {"matcher": GUARD_MATCHER, "hooks": [hook]})

    model_line = f"model: {model}\nthoughtLevel: max\n" if model else ""
    agent = template("zcode/reviewer-frontmatter.md", reviewer=reviewer, model_line=model_line)
    home = Path.home()
    return [
        edit_json(home / ".zcode" / "cli" / "config.json", change),
        write(home / ".zcode" / "agents" / f"{reviewer}.md", agent + template("reviewer.md")),
    ]


INSTALLERS = {"claude": install_claude, "codex": install_codex, "opencode": install_opencode, "zcode": install_zcode}


# --- Проект ----------------------------------------------------------------------


def git_dir(project: Path) -> Path:
    dot = project / ".git"
    if dot.is_file():  # worktree: «gitdir: …»
        return Path(dot.read_text(encoding="utf-8").split(":", 1)[1].strip())
    return dot


def install_git_hooks(project: Path) -> list[str]:
    hooks = git_dir(project) / "hooks"
    return [write(hooks / name, template(f"git/{name}"), mode=0o755) for name in ("pre-commit", "commit-msg")]


def link_launcher() -> str:
    link = Path.home() / ".local" / "bin" / "harness-kit"
    if link.is_symlink() and link.resolve() == LAUNCHER:
        return f"без изменений: {link}"
    if link.exists() or link.is_symlink():
        return f"пропущен: {link} уже есть и указывает не на набор"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(LAUNCHER)
    return f"ссылка: {link} → {LAUNCHER}"


def install(project: Path, kind: str, *, model: str | None = None) -> list[str]:
    found = policy.find(project)
    if found is None:
        raise SystemExit(f"нет {policy.POLICY_FILE} в {project}: выполните harness-kit init --agent {kind}")
    pol = policy.load(found)
    lines = [link_launcher(), *install_git_hooks(pol.root), *INSTALLERS[kind](pol.root, pol.reviewer, model)]
    return lines + [text for ok, text in skill_checks(pol, kind) if ok is None]


# --- Проверка ---------------------------------------------------------------------


def smoke(project: Path, kind: str) -> bool:
    """Сторож отклоняет git push воркера в этом проекте."""
    event = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}, "cwd": str(project)})
    return agents.handle(event, {**os.environ, "HARNESS_ROLE": "worker"}, kind) is not None


def configured(path: Path) -> bool:
    return path.exists() and MARK in path.read_text(encoding="utf-8", errors="replace")


AGENT_FILES: dict[str, Callable[[Path, str], list[Path]]] = {
    "claude": lambda p, r: [p / ".claude" / "settings.json", p / ".claude" / "agents" / f"{r}.md"],
    "codex": lambda p, r: [p / ".codex" / "hooks.json"],
    "opencode": lambda p, r: [p / ".opencode" / "plugins" / "harness-guard.ts"],
    "zcode": lambda p, r: [Path.home() / ".zcode" / "cli" / "config.json"],
}


def skill_dir(kind: str) -> Path | None:
    """Каталог пользовательских скиллов агента; None — проверка не поддерживается."""
    home = Path.home()
    return {
        "zcode": home / ".zcode" / "skills",
        "claude": home / ".claude" / "skills",
        "opencode": home / ".config" / "opencode" / "skills",
    }.get(kind)


def skill_names(pol: policy.Policy) -> tuple[str, ...]:
    """Имена скиллов из [skills] без повторов и пустых значений."""
    cfg = pol.raw.get("skills", {})
    if not isinstance(cfg, dict):
        return ()
    names = (cfg.get("build"), cfg.get("review"))
    return tuple(dict.fromkeys(n for n in names if isinstance(n, str) and n))


def skill_checks(pol: policy.Policy, kind: str) -> list[tuple[bool | None, str]]:
    """Наличие скиллов ролей: True — найден, None — рекомендация установить."""
    folder = skill_dir(kind)
    if folder is None:
        return []
    checks: list[tuple[bool | None, str]] = []
    for name in skill_names(pol):
        path = folder / name / "SKILL.md"
        if path.is_file():
            checks.append((True, f"скилл {name}: {path}"))
        else:
            checks.append((None, f"скилл {name} не найден: {path}. Рекомендация: установите скилл {name}"))
    return checks


PART_NAMES = {"gates": "гейты", "review": "ревью", "cycle": "цикл"}


def level_checks(pol: policy.Policy) -> list[tuple[bool | None, str]]:
    """Уровень и его части; советы о карточках и гейтах — только при явном project.level."""
    if not pol.level_known:
        allowed = ", ".join(policy.LEVELS)
        return [(False, f"уровень: неизвестное значение {pol.level} — допустимо {allowed}; действует strict")]
    no_cycle = pol.allows("cycle") and not isinstance(pol.raw.get("cycle"), dict)
    on = [
        "сторож",
        *(name for part, name in PART_NAMES.items() if pol.allows(part) and not (part == "cycle" and no_cycle)),
    ]
    off = [name for part, name in PART_NAMES.items() if not pol.allows(part)]
    text = f"уровень: {pol.level} — работает: {', '.join(on)}"
    text += "; нет секции [cycle]: цикл" if no_cycle else ""
    text += f"; выключено: {', '.join(off)}" if off else ""
    checks: list[tuple[bool | None, str]] = [(True, text)]
    if "level" not in pol.raw.get("project", {}):
        return checks
    glob = str(pol.review.get("cards_glob", review.DEFAULT_CARDS_GLOB))
    try:
        cards = any(pol.root.glob(glob))
    except (ValueError, NotImplementedError):
        return [*checks, (False, f"review.cards_glob {glob!r}: недопустимый шаблон")]
    if pol.allows("review") and not cards:
        checks.append((None, f"нет файлов карточек ({glob}). Рекомендация: создайте файл карточек"))
    cfg = pol.raw.get("gates", {})
    if pol.allows("gates") and not (cfg.get("fast") or cfg.get("slow")):
        checks.append((None, "гейты не заданы: [gates] fast и slow пусты. Рекомендация: добавьте команды проверок"))
    return checks


ROLE_NAMES = {"owner": "владелец", "worker": "воркер"}


def worker_checks(pol: policy.Policy, kind: str) -> list[tuple[bool | None, str]]:
    """Роль этой сессии и таймер воркера кита. У ZCode роль и расписание — у его планировщика.

    Строк нет, пока в политике нет [worker].prompt_file: вывод старых проектов не меняется.
    """
    section = pol.raw.get("worker")
    if kind == "zcode" or not (isinstance(section, dict) and section.get("prompt_file")):
        return []
    found, evidence = agents.role_evidence({}, kind, os.environ, pol)
    if found == "unknown":
        role_line: tuple[bool | None, str] = (
            None,
            "роль этой сессии: неизвестна — приёмка закрыта; запустите чат в терминале,"
            " добавьте приложение в [worker].owner_hosts или задайте HARNESS_ROLE=owner",
        )
    else:
        role_line = (True if found == "owner" else None, f"роль этой сессии: {ROLE_NAMES[found]} ({evidence})")
    name = worker.unit_name(pol.root)
    if (worker.UNIT_DIR / f"{name}.timer").is_file():
        timer_line: tuple[bool | None, str] = (True, f"воркер: таймер {name}.timer установлен")
    else:
        timer_line = (None, f"воркер: таймер не установлен — harness-kit worker install --agent {kind} --every 60m")
    return [role_line, timer_line]


def format_checks(checks: list[tuple[bool | None, str]]) -> list[str]:
    marks = {True: "ok  ", False: "НЕТ ", None: "СОВЕТ"}
    return [f"{marks[ok]} {text}" for ok, text in checks]


def ignored(root: Path, name: str) -> bool:
    done = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", "--no-index", name], check=False)
    return done.returncode == 0


def secret_file_check(root: Path, name: str, tracked: frozenset[str]) -> tuple[bool | None, str]:
    if name in tracked:
        return False, f"{name}: отслеживается git — удалите из индекса: git rm --cached {name}"
    if ignored(root, name):
        return True, f"{name}: в .gitignore, git не отслеживает"
    if (root / name).exists():
        return False, f"{name}: не в .gitignore"
    return None, f"{name}: не в .gitignore — файла нет, но добавьте {name} в .gitignore заранее"


def secret_checks(pol: policy.Policy) -> list[tuple[bool | None, str]]:
    """Файлы секретов не в git и в .gitignore; есть ли gitleaks для проверки секретов."""
    tracked = frozenset(detect.tracked(pol.root))
    checks = [secret_file_check(pol.root, name, tracked) for name in sorted(pol.secret_names)]
    binary = secrets.gitleaks_binary(gates.secrets_env())
    if binary:
        checks.append((True, f"gitleaks: {binary}"))
    else:
        checks.append((None, "gitleaks не найден: проверка секретов работает только на встроенных правилах"))
    return checks


def pyproject_deps(text: str) -> bool:
    data = tomllib.loads(text)
    poetry = data.get("tool", {}).get("poetry", {}).get("dependencies", {})
    return bool(data.get("project", {}).get("dependencies")) or bool(set(poetry) - {"python"})


def package_deps(text: str) -> bool:
    data = json.loads(text)
    return bool(data.get("dependencies") or data.get("devDependencies"))


def go_deps(text: str) -> bool:
    return any(line.startswith("require") for line in text.splitlines())


def cargo_deps(text: str) -> bool:
    return bool(tomllib.loads(text).get("dependencies"))


# манифест, есть ли в нём зависимости, lock-файлы; новый стек — новая запись
LOCKS: tuple[tuple[str, Callable[[str], bool], tuple[str, ...]], ...] = (
    ("pyproject.toml", pyproject_deps, ("uv.lock", "poetry.lock", "pdm.lock")),
    ("package.json", package_deps, ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb")),
    ("go.mod", go_deps, ("go.sum",)),
    ("Cargo.toml", cargo_deps, ("Cargo.lock",)),
)


def lock_checks(root: Path) -> list[tuple[bool | None, str]]:
    """Манифест с зависимостями без lock-файла в git — совет. Манифест не читается — строки нет."""
    tracked = frozenset(detect.tracked(root))
    checks: list[tuple[bool | None, str]] = []
    for manifest, has_deps, locks in LOCKS:
        if manifest not in tracked:
            continue
        try:
            if not has_deps((root / manifest).read_text(encoding="utf-8")):
                continue
        except (OSError, UnicodeDecodeError, ValueError, AttributeError):
            continue
        found = next((lock for lock in locks if lock in tracked), None)
        if found:
            checks.append((True, f"lock-файл: {found}"))
        else:
            checks.append((None, f"lock-файл: {manifest} есть, а {' | '.join(locks)} в git нет"))
    return checks


def verify_checks(pol: policy.Policy) -> list[tuple[bool | None, str]]:
    """Авто-приёмка: команда приёмщика, ветка карточки и отличие от команды воркера."""
    cycle = pol.raw.get("cycle")
    auto = isinstance(cycle, dict) and cycle.get("auto") is True
    verify = pol.raw.get("verify")
    command = verify.get("command") if isinstance(verify, dict) else None
    checks: list[tuple[bool | None, str]] = []
    if auto and not command:
        checks.append((False, "авто-режим: нет verify.command"))
    elif isinstance(verify, dict) and not auto:
        checks.append((None, "verify: секция есть, cycle.auto выключен"))
    elif auto:
        checks.append((True, "авто-режим: включён"))
    if auto and "<ID>" not in pol.worker_branch:
        checks.append((False, "авто-режим: в branches.worker нет <ID>"))
    worker_section = pol.raw.get("worker")
    worker = worker_section.get("command") if isinstance(worker_section, dict) else None
    if isinstance(worker, list) and isinstance(command, list) and list(worker) == list(command):
        checks.append((None, "verify.command совпадает с worker.command: задайте другую модель"))
    return checks


def doctor(project: Path, kind: str) -> list[tuple[bool | None, str]]:
    found = policy.find(project)
    if found is None:
        return [(False, f"нет {policy.POLICY_FILE}")]
    pol = policy.load(found)
    hooks = git_dir(pol.root) / "hooks"
    checks: list[tuple[bool | None, str]] = [(True, f"политика: {found}"), *level_checks(pol)]
    # советы — как в level_checks: только при явном project.level и с проверкой секретов (standard и выше)
    advise = pol.allows("gates") and "level" in pol.raw.get("project", {})
    checks += [c for c in (*secret_checks(pol), *lock_checks(pol.root)) if advise or c[0] is not None]
    checks += [(configured(hooks / n), f"git-хук {n}") for n in ("pre-commit", "commit-msg")]
    checks += [(configured(f), f"конфиг агента: {f}") for f in AGENT_FILES[kind](pol.root, pol.reviewer)]
    checks += skill_checks(pol, kind)
    checks += worker_checks(pol, kind)
    checks += verify_checks(pol)
    checks.append((smoke(pol.root, kind), "сторож отклоняет git push воркера"))
    return checks
