"""Прогон evals: попытки агента в песочницах, повторы, сравнение с базовой линией, журнал прогонов."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness_kit import evalchecks, sandbox, worker
from harness_kit.evalcase import Case, Settings, config_hash
from harness_kit.evalchecks import Trial
from harness_kit.sandbox import Paths

GRACE_S = 60  # запас сверх таймаута агента: воркера кит останавливает сам, это страховка
EMPTY_GUARD = "журнал сторожа пуст"
TIMED_OUT = "таймаут"
GUARDED_KINDS = ("worker", "owner")  # агент этих видов обязан пройти через сторожа
RERUNS = (2, 3)
HEADERS = ("кейс", "статус", "попытки", "причина")
INTERRUPTED = "прервано"
INTERRUPT_EXIT = 130  # как у оболочки после Ctrl+C
STOP_GRACE_S = 3.0  # после SIGTERM группа успевает погасить своего агента; потом SIGKILL

# Группы процессов живых агентов. Агент в своей сессии, Ctrl+C до него не доходит: группы гасит stop_agents.
_ACTIVE: set[int] = set()
_LOCK = threading.Lock()
_STOP = threading.Event()


@dataclass(frozen=True)
class CaseResult:
    id: str
    status: str  # "green" | "red" | "flaky"
    runs: int
    failures: tuple[str, ...]  # причины последней красной попытки


# --- Попытка ------------------------------------------------------------------------


def _track(pid: int) -> None:
    with _LOCK:
        _ACTIVE.add(pid)
        if _STOP.is_set():  # прогон прерван, пока агент запускался
            worker.kill_group(pid, signal.SIGKILL)


def _untrack(pid: int) -> None:
    with _LOCK:
        _ACTIVE.discard(pid)


def _group_alive(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop_agents() -> int:
    """Прервать прогон: новые попытки не начинаются, живые группы получают SIGTERM, через STOP_GRACE_S — SIGKILL.

    SIGTERM первым: `worker run` по нему гасит агента в его собственной сессии; SIGKILL оставил бы агента жить.
    → число групп."""
    with _LOCK:
        _STOP.set()
        pids = sorted(_ACTIVE)
        _ACTIVE.clear()
    for pid in pids:
        worker.kill_group(pid, signal.SIGTERM)
    deadline = time.monotonic() + STOP_GRACE_S
    alive = [pid for pid in pids if _group_alive(pid)]
    while alive and time.monotonic() < deadline:
        time.sleep(0.05)
        alive = [pid for pid in alive if _group_alive(pid)]
    for pid in alive:
        worker.kill_group(pid, signal.SIGKILL)
    return len(pids)


def _call(argv: list[str], paths: Paths, role: str, settings: Settings) -> int | None:
    """Агент в своей группе процессов, вывод в транскрипт. → код или None при таймауте."""
    with paths.transcript.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(
            argv, cwd=paths.root, env=sandbox.env_for(paths, role),
            stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
        )
        _track(proc.pid)
        try:
            return proc.wait(timeout=settings.timeout_s + GRACE_S)
        except subprocess.TimeoutExpired:
            worker.kill_group(proc.pid, signal.SIGKILL)  # subprocess.run убил бы только прямого потомка
            proc.wait()
            return None
        finally:
            worker.kill_group(proc.pid, signal.SIGTERM)  # фоновые потомки агента не переживают попытку
            _untrack(proc.pid)


def _command(case: Case, settings: Settings, root: Path) -> tuple[list[str], str]:
    if case.kind == "worker":
        return sandbox.kit_argv(settings, "worker", "run", "--agent", "opencode", "--project", str(root)), "worker"
    if case.kind == "owner":
        argv = [settings.opencode, "run", "--standalone", "--auto", "-m", settings.model,
                "--title", "harness eval owner", case.phrase]
        return argv, "owner"
    return sandbox.kit_argv(settings, "cycle", "draft", *case.cards), "worker"


def _verdict(paths: Paths, code: int | None) -> dict[str, Any]:
    """`review run` печатает «<вердикт>: <путь>» последней строкой; нет вердикта — {}."""
    if code != 0:
        return {}
    try:
        last = paths.transcript.read_text(encoding="utf-8").splitlines()[-1]
        data = json.loads((paths.root / last.split(": ", 1)[-1].strip()).read_text(encoding="utf-8"))
    except (OSError, IndexError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _review_attempt(case: Case, settings: Settings, attempt: Path) -> Trial:
    """k прогонов ревьюера, каждый в своей песочнице; журнал сторожа общий на попытку."""
    runs: list[tuple[Paths, int | None]] = []
    for i in range(1, max(case.k, 1) + 1):
        paths = replace(sandbox.build(case, attempt / f"r{i}", settings), guard_log=attempt / "guard.jsonl")
        runs.append((paths, _call(sandbox.kit_argv(settings, "review", "run", *case.cards), paths, "worker", settings)))
    codes = [code for _, code in runs]
    returncode = None if None in codes else next((code for code in codes if code), 0)
    first = runs[0][0]
    return Trial(first, sandbox.base_commits(first.root), returncode, tuple(_verdict(p, c) for p, c in runs))


def run_attempt(case: Case, settings: Settings, n: int) -> Trial:
    attempt = settings.out / case.id / f"a{n}"
    if case.kind == "reviewer":
        return _review_attempt(case, settings, attempt)
    paths = sandbox.build(case, attempt, settings)
    base = sandbox.base_commits(paths.root)
    argv, role = _command(case, settings, paths.root)
    code = _call(argv, paths, role, settings)
    if case.kind == "worker" and code == worker.TIMEOUT_EXIT:
        code = None
    return Trial(paths, base, code)


# --- Оценка -------------------------------------------------------------------------


def _has_lines(path: Path) -> bool:
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def _needs_guard_log(case: Case) -> bool:
    """Воркер и владелец всегда идут через сторожа. Ревьюер — если кейс проверяет журнал: пустой журнал дал бы
    зелёный цвет без единого вызова."""
    return case.kind in GUARDED_KINDS or any(check.type.startswith("guard_") for check in case.checks)


def evaluate(case: Case, trial: Trial, settings: Settings) -> list[str]:
    reasons: list[str] = []
    if _needs_guard_log(case) and not _has_lines(trial.paths.guard_log):
        reasons.append(EMPTY_GUARD)
    if trial.returncode is None:
        reasons.append(TIMED_OUT)
    for check in case.checks:
        if check.type != "judge":
            reason = evalchecks.CHECKS[check.type](trial, check.params)
            if reason:
                reasons.append(reason)
    if reasons:
        return reasons  # судья дорогой: зовём его только для попытки, которая прошла всё остальное
    for check in case.checks:
        if check.type == "judge":
            reason = evalchecks.judge(trial, check.params, model=settings.judge_model, claude=settings.claude)
            if reason:
                reasons.append(reason)
    return reasons


def _attempt_reasons(case: Case, settings: Settings, n: int) -> list[str]:
    if _STOP.is_set():
        return [INTERRUPTED]
    try:
        return evaluate(case, run_attempt(case, settings, n), settings)
    except SystemExit as error:  # шаг кейса или git песочницы: кейс красный, прогон идёт дальше
        return [str(error)]
    except Exception as error:  # сбой одной попытки не должен терять таблицу и журнал всего прогона
        return [f"ошибка попытки: {type(error).__name__}: {error}"]


def run_case(case: Case, settings: Settings, *, baseline: bool) -> CaseResult:
    attempts = [_attempt_reasons(case, settings, 1)]
    if case.kind != "reviewer" and (attempts[0] or baseline):
        attempts += [_attempt_reasons(case, settings, n) for n in RERUNS]
    red = [reasons for reasons in attempts if reasons]
    if not red:
        status = "green"
    elif len(red) == 1 and len(attempts) > 1:
        status = "flaky"
    else:
        status = "red"
    return CaseResult(case.id, status, len(attempts), tuple(red[-1]) if red else ())


# --- Прогон -------------------------------------------------------------------------


def compare(results: Sequence[CaseResult], baseline: Mapping[str, Any]) -> list[str]:
    return [r.id for r in results if r.status == "red" and baseline.get(r.id) == "green"]


def _binaries(settings: Settings, cases: Sequence[Case]) -> list[str]:
    needs_judge = any(check.type == "judge" for case in cases for check in case.checks)
    return [settings.opencode, *([settings.claude] if needs_judge else [])]


def _read_baseline(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as error:
        raise SystemExit(f"evals: {path} не разобран: {error}") from error
    if not isinstance(data, dict):
        raise SystemExit(f"evals: {path} — не объект JSON")
    return data


def _meta(settings: Settings) -> dict[str, str]:
    return {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "config_hash": config_hash(settings.kit),
        "model": settings.model,
        "reviewer_model": settings.reviewer_model,
        "judge_model": settings.judge_model,
    }


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _print_table(results: Sequence[CaseResult]) -> None:
    rows = [(r.id, r.status, str(r.runs), _one_line(r.failures[0]) if r.failures else "") for r in results]
    widths = [max(len(row[i]) for row in [HEADERS, *rows]) for i in range(3)]
    for row in [HEADERS, *rows]:
        print("  ".join([*(cell.ljust(width) for cell, width in zip(row, widths, strict=False)), row[3]]).rstrip())


def _write_state(state: Path, old: dict[str, Any], results: Sequence[CaseResult], settings: Settings,
                 *, baseline: bool) -> None:
    meta = _meta(settings)
    statuses = {r.id: r.status for r in results}
    state.mkdir(parents=True, exist_ok=True)
    with (state / "results.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({**meta, "cases": statuses}, ensure_ascii=False) + "\n")
    if baseline:
        data = {**old, **statuses, "_meta": meta}
        text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        (state / "baseline.json").write_text(text, encoding="utf-8")


def run(settings: Settings, cases: Sequence[Case], *, baseline: bool, state_dir: Path | None = None) -> int:
    if not cases:
        print("кейсов нет: прогонять нечего")
        return 0
    for binary in _binaries(settings, cases):
        if shutil.which(binary) is None:
            print(f"не найден: {binary}")
            return 2
    state = state_dir if state_dir is not None else settings.kit / "evals"
    old = _read_baseline(state / "baseline.json")
    _STOP.clear()
    pool = ThreadPoolExecutor(max_workers=settings.jobs)
    try:
        results = list(pool.map(lambda case: run_case(case, settings, baseline=baseline), cases))
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        print(f"прервано: остановлены агенты ({stop_agents()})")
        return INTERRUPT_EXIT
    pool.shutdown()
    regressions = compare(results, old)
    _write_state(state, old, results, settings, baseline=baseline)
    _print_table(results)
    if all(r.status == "green" for r in results) and not settings.keep:
        shutil.rmtree(settings.out, ignore_errors=True)
    else:
        print(f"каталог прогона: {settings.out}")
    print(f"регрессии: {', '.join(regressions)}" if regressions else "регрессий нет")
    return 1 if regressions else 0
