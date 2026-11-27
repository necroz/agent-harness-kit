"""Подключение кита к проекту (harness-kit init): harness.toml по фактам проекта и уровню.

Найденные гейты запускаются один раз: красный гейт пишется закомментированной
строкой, чтобы старый код не остановил первый коммит.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from harness_kit import detect, gates, install, policy

REVIEWER = "harness-reviewer"
CODEX = ("codex", "exec", "--sandbox", "read-only")
# агент → (runner, review.command, cycle.draft_command); None — ключ не пишется
AGENT_LINES: dict[str, tuple[str, tuple[str, ...] | None, tuple[str, ...] | None]] = {
    "claude": ("subagent", None, None),
    "zcode": ("subagent", None, None),
    "codex": ("command", CODEX, CODEX),
    "opencode": ("command", ("opencode", "run", "--agent", REVIEWER), ("opencode", "run", "--agent", "drafter")),
}
GATE_TIMEOUT_S = 600
CARDS_GLOB = "docs/tasks/*.md"
SAMPLE_CARD = "docs/tasks/backlog.md"
WORKER_PROMPT = ".harness/worker-prompt.md"  # [worker].prompt_file в шаблоне harness.toml


@dataclass(frozen=True)
class Checked:
    gate: detect.Gate
    green: bool


def run_once(root: Path, argv: Sequence[str], timeout_s: int) -> bool:
    """Код 0 в срок — True. Гейт идёт своей группой процессов: по сроку гибнут и его потомки (npm → node)."""
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=root,
            env=gates.gate_env(),
            stdin=subprocess.DEVNULL,  # гейт, который ждёт ввода, не повесит init
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    try:
        return proc.wait(timeout=timeout_s) == 0
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        return False


def check_gates(root: Path, found: Sequence[detect.Gate], *, timeout_s: int = GATE_TIMEOUT_S) -> tuple[Checked, ...]:
    """Каждый гейт один раз, как в хуке pre-commit. Не запустился или не уложился в срок — красный."""
    result = []
    for gate in found:
        print(f"init: проверяю гейт {gates.gate_name(gate.argv)}", flush=True)
        result.append(Checked(gate, run_once(root, gate.argv, timeout_s)))
    return tuple(result)


def value(data: object) -> str:
    """Строка или список в синтаксисе TOML: JSON-строки совместимы с базовыми строками TOML."""
    return json.dumps(data, ensure_ascii=False).replace("\x7f", "\\u007f")  # TOML запрещает DEL в строке


def key_line(key: str, data: object | None) -> str:
    return "" if data is None else f"{key} = {value(data)}\n"


def gate_lines(checked: Sequence[Checked], *, slow: bool, today: str) -> str:
    lines = []
    for item in (c for c in checked if c.gate.slow == slow):
        line = f"{value(list(item.gate.argv))},"
        lines.append(f"  {line}\n" if item.green else f"  # красный при init {today}: {line}\n")
    return "".join(lines)


def render(facts: detect.Facts, checked: Sequence[Checked], *, level: str, agent: str, today: str) -> str:
    runner, command, draft = AGENT_LINES[agent]
    return install.template(
        "harness.toml",
        today=today,
        project=value(facts.name),
        level=value(level),
        main=value(facts.main_branch),
        reviewer=value(REVIEWER),
        runner=value(runner),
        cards_glob=value(CARDS_GLOB),
        review_command=key_line("command", list(command) if command else None),
        review_code_paths=key_line("code_paths", facts.code_paths),
        draft_command=key_line("draft_command", list(draft) if draft else None),
        gates_code_paths=key_line("code_paths", facts.code_paths),
        fast=gate_lines(checked, slow=False, today=today),
        slow=gate_lines(checked, slow=True, today=today),
    )


GUIDE_BEGIN = (
    "<!-- harness-kit:begin — раздел пишет harness-kit init; повторный init заменит текст до маркера конца -->"
)
GUIDE_END = "<!-- harness-kit:end -->"
# Файл инструкций проекта, который агент читает сам
GUIDE_FILES = {"claude": "CLAUDE.md", "zcode": "AGENTS.md", "codex": "AGENTS.md", "opencode": "AGENTS.md"}


def write_agent_guide(root: Path, agent: str) -> str:
    """Раздел о цикле в файле инструкций агента. Текст владельца вне маркеров не меняется."""
    runner = AGENT_LINES[agent][0]
    review_step = (
        f"Вызови субагента `{REVIEWER}` с номером карточки."
        if runner == "subagent"
        else "Выполни `harness-kit review run <ID>`."
    )
    body = install.template("agent-guide.md", cards_glob=CARDS_GLOB, review_step=review_step)
    section = f"{GUIDE_BEGIN}\n{body}{GUIDE_END}\n"
    path = root / GUIDE_FILES[agent]
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    start, end = text.find(GUIDE_BEGIN), text.find(GUIDE_END)
    if start != -1 and end > start:
        text = text[:start] + section + text[end + len(GUIDE_END) :].removeprefix("\n")
    else:
        text = text + ("\n" if text and not text.endswith("\n") else "") + ("\n" if text else "") + section
    path.write_text(text, encoding="utf-8")
    return f"записан раздел цикла: {path}"


def backup_path(path: Path) -> Path:
    """Свободное имя <файл>.bak-<время>[-N]: вторая замена в ту же секунду не затирает первую копию."""
    base = path.with_name(f"{path.name}.bak-{install.stamp()}")
    candidates = (base, *(base.with_name(f"{base.name}-{n}") for n in range(1, 1000)))
    return next(p for p in candidates if not p.exists())


def git_root(project: Path) -> Path:
    done = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    if done.returncode != 0 or not done.stdout.strip():
        raise SystemExit(f"init: нужен репозиторий git: {project}")
    return Path(done.stdout.strip())


def init(
    project: Path,
    agent: str,
    *,
    level: str = "standard",
    model: str | None = None,
    force: bool = False,
    check: bool = True,
) -> tuple[list[str], bool]:
    """Записать harness.toml в корень git, поставить хуки, проверить установку.

    Возвращает строки отчёта и признак: doctor без «НЕТ».
    """
    root = git_root(project)
    target = root / policy.POLICY_FILE
    if target.exists() and not force:
        raise SystemExit(f"{target} уже есть: уровень меняет ключ project.level; заменить файл — --force")
    facts = detect.detect(root)
    found = check_gates(root, facts.gates) if check else tuple(Checked(g, True) for g in facts.gates)
    if target.exists():
        target.rename(backup_path(target))
    target.write_text(render(facts, found, level=level, agent=agent, today=date.today().isoformat()), encoding="utf-8")
    lines = [*facts.advice, f"записан: {target}", write_agent_guide(root, agent)]
    prompt = root / WORKER_PROMPT
    if not prompt.exists():
        lines.append(install.write(prompt, install.template("worker-prompt.md", cards_glob=CARDS_GLOB)))
    if "review" in policy.level_parts(level) and not any(root.glob(CARDS_GLOB)):
        lines.append(install.write(root / SAMPLE_CARD, install.template("cards/backlog.md")))
    lines += install.install(root, agent, model=model)
    checks = install.doctor(root, agent)
    lines += install.format_checks(checks)
    lines.append(f"уровень: {level}")
    hint = "исправьте код и снимите комментарий в [gates]"
    lines += [f"красный гейт: {' '.join(c.gate.argv)} — {hint}" for c in found if not c.green]
    lines.append(f"закоммитьте {policy.POLICY_FILE}")
    return lines, all(ok is not False for ok, _ in checks)
