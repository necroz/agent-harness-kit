"""Воркер кита: агент без интерфейса с ролью worker, под замком, по таймеру systemd.

У ZCode свой планировщик, и сторож узнаёт его автозадачи по базе. У OpenCode,
Codex и Claude Code планировщика нет, поэтому воркера запускает кит:
`harness-kit worker run` ставит HARNESS_ROLE=worker, а `worker install`
ставит таймер systemd, который вызывает `worker run`.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness_kit import auto, policy, review

DEFAULT_TIMEOUT_S = 3600
TIMEOUT_EXIT = 124  # как у timeout(1)
COMMANDS: dict[str, tuple[str, ...]] = {
    # --standalone: частный сервер наследует окружение; общий фоновый сервис его не видит
    "opencode": ("opencode", "run", "--standalone", "--auto", "--title", "harness worker", "{prompt}"),
    # --full-auto снят в Codex; exec по умолчанию только читает
    "codex": ("codex", "exec", "--sandbox", "workspace-write", "{prompt}"),
    "claude": ("claude", "-p", "{prompt}", "--permission-mode", "bypassPermissions"),
}
LAUNCHER = Path(__file__).resolve().parents[1] / "bin" / "harness-kit"
UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
EVERY = re.compile(r"0*[1-9]\d*(s|min|m|h)")  # единица обязательна: голое 60 в systemd — секунды
ZCODE_REFUSAL = "у ZCode автозадачу ставит его планировщик: worker для zcode не нужен"


@dataclass(frozen=True)
class Settings:
    prompt_file: Path
    command: tuple[str, ...] | None
    timeout: int


def settings(pol: policy.Policy) -> Settings:
    """[worker] из harness.toml. Нет секции или файла промпта — ошибка с подсказкой."""
    section = pol.raw.get("worker")
    if not isinstance(section, dict) or not section.get("prompt_file"):
        raise SystemExit(
            f"harness-kit: нет [worker].prompt_file в {policy.POLICY_FILE}:"
            ' добавьте prompt_file = ".harness/worker-prompt.md"'
        )
    prompt_file = policy.resolve_path(pol.root, str(section["prompt_file"]))
    if not prompt_file.is_file():
        raise SystemExit(f"harness-kit: нет файла промпта воркера: {section['prompt_file']}")
    command = section.get("command")
    if command is not None and not (isinstance(command, list) and command and all(isinstance(w, str) for w in command)):
        raise SystemExit("harness-kit: [worker].command — непустой список строк")
    timeout = section.get("timeout", DEFAULT_TIMEOUT_S)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
        raise SystemExit("harness-kit: [worker].timeout — целое число секунд больше нуля")
    return Settings(prompt_file, tuple(command) if command else None, timeout)


def command_for(kind: str, prompt: str, s: Settings) -> list[str]:
    """Команда агента: своя из [worker].command или умолчание; слово {prompt} заменяется текстом промпта."""
    if kind == "zcode":
        raise SystemExit(ZCODE_REFUSAL)
    if kind == "opencode" and s.command and "--standalone" not in s.command:
        raise SystemExit(
            "harness-kit: [worker].command для OpenCode без --standalone: общий сервис OpenCode"
            " не видит HARNESS_ROLE, и воркер получил бы роль владельца. Добавьте --standalone"
        )
    template = s.command or COMMANDS[kind]
    return [prompt if word == "{prompt}" else word for word in template]


def kill_group(pid: int, sig: int) -> None:
    """Сигнал группе агента; группы уже нет — ничего не делать."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


def _exit_on_signal(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def _sigterm_exits():
    """SIGTERM прерывает ожидание агента как SystemExit: ветка except гасит группу агента. Потом — прежний обработчик.

    Обработчик сигнала ставится только в главном потоке; в другом потоке ожидание идёт без него."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, _exit_on_signal)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL)


def lock_path(root: Path) -> Path:
    return policy.worker_lock_path(root)


def run(root: Path, kind: str, *, popen: Any = subprocess.Popen) -> tuple[int, str]:
    """Один прогон воркера: замок, агент с HARNESS_ROLE=worker, таймаут. → (код, строка отчёта)."""
    if kind == "zcode":
        raise SystemExit(ZCODE_REFUSAL)
    found = policy.find(root)
    if found is None:
        raise SystemExit(f"harness-kit: нет {policy.POLICY_FILE} в {root}")
    pol = policy.load(found)
    s = settings(pol)
    argv = command_for(kind, s.prompt_file.read_text(encoding="utf-8"), s)
    lock = lock_path(pol.root)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0, "воркер уже работает: прогон пропущен"
        env = {**os.environ, "HARNESS_ROLE": "worker"}
        # pass_fds: агент держит замок, даже если кит убит; второй агент не стартует рядом
        proc = popen(
            argv,
            cwd=str(pol.root),
            env=env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            pass_fds=(handle.fileno(),),
        )
        with _sigterm_exits():
            try:
                code = proc.wait(timeout=s.timeout)
            except subprocess.TimeoutExpired:
                kill_group(proc.pid, signal.SIGKILL)
                proc.wait()
                return TIMEOUT_EXIT, f"воркер: таймаут {s.timeout} с, агент остановлен"
            except BaseException:  # Ctrl+C, SIGTERM: агент в своей сессии сигнал не получил
                kill_group(proc.pid, signal.SIGKILL)
                proc.wait()
                raise
        kill_group(proc.pid, signal.SIGTERM)  # фоновые потомки агента не переживают прогон
        lines = [f"воркер: агент {kind} завершился с кодом {code}"]
        rules = review.rules_from(pol)
        if rules.cycle is not None and rules.cycle.auto:
            lines += auto.run_locked(pol.root, rules, pol)
        return code, "\n".join(lines)


# --- Таймер systemd ---------------------------------------------------------------

Systemctl = Callable[..., object]


def systemctl_user(*args: str) -> None:
    subprocess.run(["systemctl", "--user", *args], check=True)


def unit_name(root: Path) -> str:
    """harness-worker-<каталог>-<6 знаков sha1 пути>: читаемо и уникально для пути."""
    path = str(root.resolve())
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", root.name).strip("-") or "project"
    return f"harness-worker-{slug}-{hashlib.sha1(path.encode()).hexdigest()[:6]}"


def unit_value(text: str) -> str:
    """Значение для unit-файла: % удваивается (спецификаторы systemd)."""
    return text.replace("%", "%%")


def unit_quoted(word: str) -> str:
    """Слово systemd в двойных кавычках: обратная косая и кавычка экранируются."""
    return '"' + unit_value(word).replace("\\", "\\\\").replace('"', '\\"') + '"'


def unit_word(word: str) -> str:
    """Слово командной строки systemd: в кавычках, если в нём пробел, кавычка или обратная косая."""
    return unit_quoted(word) if re.search(r'[\s"\\\']', word) else unit_value(word)


def unit_texts(root: Path, kind: str, every: str, launcher: Path, path_env: str) -> tuple[str, str]:
    """Тексты .service и .timer для воркера проекта."""
    argv = [str(launcher), "worker", "run", "--agent", kind, "--project", str(root)]
    service = (
        "[Unit]\n"
        f"Description=harness-kit: воркер {kind} для {unit_value(str(root))}\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={unit_value(str(root))}\n"
        f"Environment={unit_quoted('PATH=' + path_env)}\n"
        f"ExecStart={' '.join(map(unit_word, argv))}\n"
    )
    timer = (
        "[Unit]\n"
        f"Description=harness-kit: расписание воркера {kind} для {unit_value(str(root))}\n\n"
        "[Timer]\n"
        "OnBootSec=5min\n"
        f"OnUnitActiveSec={every}\n"
        "Persistent=true\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer


def install_timer(
    root: Path,
    kind: str,
    every: str,
    *,
    unit_dir: Path = UNIT_DIR,
    systemctl: Systemctl = systemctl_user,
    launcher: Path = LAUNCHER,
    path_env: str | None = None,
) -> list[str]:
    """Записать unit-файлы, перечитать systemd и включить таймер."""
    if not sys.platform.startswith("linux"):
        raise SystemExit("harness-kit: таймер воркера ставится через systemd, а он есть только в Linux")
    if kind == "zcode":
        raise SystemExit(ZCODE_REFUSAL)
    if not EVERY.fullmatch(every):
        raise SystemExit(f"harness-kit: --every {every!r}: нужно число и единица s, m, min или h (например, 60m)")
    found = policy.find(root)
    if found is None:
        raise SystemExit(f"harness-kit: нет {policy.POLICY_FILE} в {root}")
    pol = policy.load(found)
    settings(pol)  # нет [worker] или промпта — ошибка сейчас, а не в прогоне таймера
    name = unit_name(pol.root)
    service, timer = unit_texts(pol.root, kind, every, launcher, path_env or os.environ.get("PATH", "/usr/bin:/bin"))
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / f"{name}.service").write_text(service, encoding="utf-8")
    (unit_dir / f"{name}.timer").write_text(timer, encoding="utf-8")
    systemctl("daemon-reload")
    systemctl("enable", "--now", f"{name}.timer")
    return [f"таймер {name}.timer включён: воркер {kind} каждые {every}", "снять: harness-kit worker remove"]


def remove_timer(root: Path, *, unit_dir: Path = UNIT_DIR, systemctl: Systemctl = systemctl_user) -> list[str]:
    """Выключить таймер и удалить unit-файлы. Таймера нет — сообщить и выйти."""
    found = policy.find(root)
    name = unit_name(policy.load(found).root if found else root)  # то же имя, что дал install_timer
    files = [unit_dir / f"{name}.timer", unit_dir / f"{name}.service"]
    if not any(f.exists() for f in files):
        return [f"таймера {name} нет: снимать нечего"]
    systemctl("disable", "--now", f"{name}.timer")
    for f in files:
        f.unlink(missing_ok=True)
    systemctl("daemon-reload")
    return [f"таймер {name} снят"]


def timer_installed(root: Path, *, unit_dir: Path = UNIT_DIR) -> bool:
    return (unit_dir / f"{unit_name(root)}.timer").is_file()
