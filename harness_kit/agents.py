"""Адаптеры агентов: событие хука → общий вид, роль сессии, ответ агенту.

Общий вид события (его понимает guard.py):
  {"tool_name": "Bash"|"Read"|"Write"|"Edit"|…, "tool_input": {...},
   "cwd": "...", "session_id": "...", "agent_type": "<имя субагента или ''>"}

Агенты:
- zcode, claude, codex — хук PreToolUse получает JSON на stdin почти одного
  формата (Claude Code и ZCode совпадают; у Codex shell — tool_name "Bash",
  правки — apply_patch с текстом патча в tool_input.command). Запрет — JSON
  hookSpecificOutput.permissionDecision = "deny" на stdout, код 0.
- opencode — плагин (templates/opencode/harness-guard.ts) вызывает
  `harness-kit guard --agent opencode` с {tool, args, directory, sessionID}
  и бросает Error при запрете. Имена инструментов в нижнем регистре.

Роль сессии — worker, owner или unknown:
1. HARNESS_ROLE=worker|owner в окружении (его ставит `harness-kit worker run`).
2. ZCode: база планировщика — сессия автозадачи или её субагент
   (session.parent_id). Базу не прочитать — воркер (строже).
3. Предок процесса сторожа с управляющим терминалом — владелец. Плагин
   OpenCode работает в фоновом сервисе без терминала, но его родитель — TUI.
4. Предок из [worker].owner_hosts (приложение владельца без терминала) — владелец.
5. Иначе unknown: правила воркера не действуют, приёмка закрыта.
"""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness_kit import guard, policy

KINDS = ("zcode", "claude", "codex", "opencode")
HOME = Path.home()
ZCODE_SCHEDULER_DB = HOME / ".zcode/v2/tasks-index.sqlite"
ZCODE_SESSIONS_DB = HOME / ".zcode/cli/db/db.sqlite"  # parent_id у субагентов
OPENCODE_TOOLS = {
    "bash": "Bash",
    "shell": "Bash",  # OpenCode 2.3
    "read": "Read",
    "grep": "Grep",
    "glob": "Glob",
    "list": "LS",
    "edit": "Edit",
    "write": "Write",
    "patch": "ApplyPatch",
    "apply_patch": "ApplyPatch",
    "multiedit": "MultiEdit",
}
CODEX_SHELL = frozenset({"Bash", "shell", "local_shell", "exec_command", "unified_exec"})
PROJECT_ENV = ("CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR", "HARNESS_PROJECT_DIR")
PREFIX = "[harness-kit]"
DEFAULT_OWNER_HOSTS = ("claude-desktop",)
MAX_ANCESTORS = 64
COMM_LEN = 15  # Linux обрезает comm до 15 знаков


# --- Событие -----------------------------------------------------------------


def shell_command(tool_input: dict[str, Any]) -> str:
    command = tool_input.get("command", tool_input.get("cmd", ""))
    return shlex.join(map(str, command)) if isinstance(command, list) else str(command or "")


def first(event: dict[str, Any], *keys: str) -> str:
    """Первое непустое поле: у агентов одно и то же называется по-разному (cwd/directory, session_id/sessionID)."""
    return str(next((event[k] for k in keys if event.get(k)), ""))


def tool_input_of(event: dict[str, Any]) -> dict[str, Any]:
    raw = next((event[k] for k in ("tool_input", "args", "input") if k in event), None)
    return dict(raw) if isinstance(raw, dict) else {}


def tool_of(event: dict[str, Any], kind: str) -> str:
    tool = first(event, "tool_name", "tool")
    return OPENCODE_TOOLS.get(tool.lower(), tool) if kind == "opencode" else tool


def normalize(event: dict[str, Any], kind: str) -> dict[str, Any]:
    """Событие агента → общий вид для guard.py."""
    tool, tool_input = tool_of(event, kind), tool_input_of(event)
    if kind == "codex" and tool in CODEX_SHELL:
        tool, tool_input = "Bash", {**tool_input, "command": shell_command(tool_input)}
    return {
        "tool_name": tool,
        "tool_input": tool_input,
        "cwd": first(event, "cwd", "directory"),
        "session_id": first(event, "session_id", "sessionID"),
        "agent_type": first(event, "agent_type", "agent"),
    }


# --- Политика проекта ----------------------------------------------------------


def candidates(event: dict[str, Any], env: Mapping[str, str]) -> list[Path]:
    """Где искать harness.toml: cwd события, каталоги команд (cd) и пути файлов."""
    cwd = Path(event.get("cwd") or next((env[k] for k in PROJECT_ENV if env.get(k)), "/"))
    tool_input = event.get("tool_input") or {}
    places = [cwd, *guard.tool_paths(tool_input, cwd)]
    if event.get("tool_name") == "Bash":
        places += [s.cwd for s in guard.split_segments(str(tool_input.get("command") or ""), cwd)]
    return places


def policy_for(event: dict[str, Any], env: Mapping[str, str]) -> policy.Policy | None:
    forced = env.get("HARNESS_KIT_POLICY")
    if forced:
        return policy.load(Path(forced))
    for place in candidates(event, env):
        found = policy.find(place if place.is_dir() else place.parent)
        if found:
            return policy.load(found)
    return None


# --- Роль сессии -----------------------------------------------------------------


def scheduler_started(session_id: str, db_path: Path) -> bool:
    """Сессию запустил планировщик ZCode (запуск автозадачи или её чат)."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
    try:
        run = con.execute("select 1 from automation_runs where session_id=? limit 1", (session_id,)).fetchone()
        task = con.execute(
            "select 1 from tasks where task_id=? and cron_automation_id is not null limit 1", (session_id,)
        ).fetchone()
    finally:
        con.close()
    return bool(run or task)


def parent_of(session_id: str, sessions_db: Path) -> str | None:
    con = sqlite3.connect(f"file:{sessions_db}?mode=ro", uri=True, timeout=2)
    try:
        row = con.execute("select parent_id from session where id=?", (session_id,)).fetchone()
    finally:
        con.close()
    return row[0] if row and row[0] else None


def zcode_is_worker(session_id: str, db_path: Path, sessions_db: Path = ZCODE_SESSIONS_DB) -> bool:
    """Сессия автозадачи ZCode или её субагента? Неизвестно — считаем, что да (строже)."""
    if not session_id:
        return True
    try:
        if scheduler_started(session_id, db_path):
            return True
        parent = parent_of(session_id, sessions_db)
        return bool(parent) and scheduler_started(parent, db_path)
    except sqlite3.Error:
        return True


def ancestors(proc: Path, pid: int) -> list[tuple[str, int]]:
    """Процесс и его предки: (comm, tty_nr) из <proc>/<pid>/stat; не выше PID 1 и не больше MAX_ANCESTORS.

    comm может содержать скобки и пробелы, поэтому поля читаются после последней «)».
    Ошибка чтения обрывает цепочку: что прочитано — то и возвращается.
    """
    chain: list[tuple[str, int]] = []
    seen: set[int] = set()
    while pid > 1 and pid not in seen and len(chain) < MAX_ANCESTORS:
        seen.add(pid)
        try:
            text = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
            head, tail = text.rsplit(")", 1)
            fields = tail.split()
            chain.append((head.split("(", 1)[1], int(fields[4])))
            pid = int(fields[1])
        except (OSError, ValueError, IndexError):
            break
    return chain


def owner_hosts(pol: policy.Policy | None) -> tuple[str, ...]:
    """[worker].owner_hosts: приложения владельца без терминала. Нет ключа — умолчание."""
    section = pol.raw.get("worker") if pol else None
    hosts = section.get("owner_hosts", DEFAULT_OWNER_HOSTS) if isinstance(section, dict) else DEFAULT_OWNER_HOSTS
    return tuple(str(h) for h in hosts) if isinstance(hosts, list | tuple) else DEFAULT_OWNER_HOSTS


def role_evidence(
    event: dict[str, Any], kind: str, env: Mapping[str, str], pol: policy.Policy | None = None
) -> tuple[str, str]:
    """Роль сессии и признак, по которому она найдена: ("worker"|"owner"|"verifier"|"unknown", признак)."""
    declared = env.get("HARNESS_ROLE", "").strip().lower()
    if declared in ("worker", "owner", "verifier"):
        return declared, "HARNESS_ROLE"
    if declared:  # опечатка не должна уйти в проверку терминала и дать владельца
        return "unknown", f"HARNESS_ROLE={declared}"
    if kind == "zcode":
        session = event.get("session_id") or env.get("ZCODE_SESSION_ID") or ""
        scheduler = Path(env.get("HARNESS_KIT_ZCODE_SCHEDULER_DB") or ZCODE_SCHEDULER_DB)
        sessions = Path(env.get("HARNESS_KIT_ZCODE_SESSIONS_DB") or ZCODE_SESSIONS_DB)
        return ("worker" if zcode_is_worker(session, scheduler, sessions) else "owner"), "планировщик ZCode"
    try:
        start = int(env.get("HARNESS_KIT_PROC_PID") or os.getpid())
    except ValueError:
        return "unknown", ""
    chain = ancestors(Path(env.get("HARNESS_KIT_PROC") or "/proc"), start)
    if any(tty for _, tty in chain):
        return "owner", "терминал"
    hosts = {h[:COMM_LEN] for h in owner_hosts(pol)}
    host = next((name for name, _ in chain if name in hosts), None)
    return ("owner", f"приложение {host}") if host else ("unknown", "")


def role(event: dict[str, Any], kind: str, env: Mapping[str, str], pol: policy.Policy | None = None) -> str:
    """worker | owner | verifier | unknown: HARNESS_ROLE, база ZCode, предок с терминалом, [worker].owner_hosts."""
    return role_evidence(event, kind, env, pol)[0]


# --- Вход и выход хука --------------------------------------------------------


def hook_output(reason: str) -> str:
    """Ответ на запрет: JSON hookSpecificOutput (ZCode, Claude Code, Codex; плагин OpenCode читает его же)."""
    decision = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": f"{PREFIX} {reason}",
    }
    return json.dumps({"hookSpecificOutput": decision}, ensure_ascii=False)


def guarded_project(env: Mapping[str, str]) -> bool:
    """Сессия открыта в проекте под набором? Нужно, чтобы решить судьбу вызова при сбое разбора."""
    try:
        return policy_for({"cwd": next((env[k] for k in PROJECT_ENV if env.get(k)), "/")}, env) is not None
    except Exception:
        return True


def log_decision(env: Mapping[str, str], call: guard.Call, role: str, hits: list[tuple[str, str]]) -> None:
    """Одна строка JSONL на решение, если задан HARNESS_GUARD_LOG. Сбой записи решение не меняет."""
    path = env.get("HARNESS_GUARD_LOG")
    if not path:
        return
    entry = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "role": role,
        "tool": call.tool,
        "raw": call.raw,
        "paths": [str(p) for p in call.paths],
        "rules": [name for name, _ in hits],
        "decision": "deny" if hits else "allow",
        "reason": "; ".join(reason for _, reason in hits),
    }
    try:
        with open(path, "a", encoding="utf-8") as out:
            out.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def handle(stdin: str, env: Mapping[str, str], kind: str = "zcode") -> str | None:
    """Вход хука → причина запрета или None. Сбой в проекте под набором — запрет, вне его — пропуск."""
    try:
        event = normalize(json.loads(stdin), kind)
        project = policy_for(event, env)
        if project is None or guard.parse(event, project) is None:
            return None
        found = role(event, kind, env, project)
        judged = guard.judge(
            event, project, is_automation=found == "worker", owner=found == "owner", verifier=found == "verifier"
        )
        if judged is None:
            return None
        call, hits = judged
        log_decision(env, call, found, hits)
        return "; ".join(reason for _, reason in hits) or None
    except Exception as exc:
        return f"внутренняя ошибка сторожа ({type(exc).__name__}); вызов отклонён" if guarded_project(env) else None
