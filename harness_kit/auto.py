"""Авто-приёмка карточек: заявки, контур проверки, слияние.

[cycle] auto = true включает контур. Воркер пишет заявку `cycle submit`,
отдельный процесс `cycle auto` проверяет её приёмщиком и принимает.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness_kit import board, chains, claims, cycle, gates, policy, questions, review, secrets, verify

DESIGN = "design"
RESULT = "result"


class Wait(str):
    """Мягкое ожидание: заявка остаётся, работы не было, слот max_cards не занимает."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 else ""


def _clean(repo: Path) -> bool:
    return not _git(repo, "status", "--porcelain")


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _canonical(repo: Path, card: str, rules: review.Rules) -> str:
    return chains.card_ids(repo, rules).get(card.casefold(), card)


def submit(
    repo: Path, card: str, rules: review.Rules, pol: policy.Policy, *, cancel: bool = False, session: str = ""
) -> str:
    """Заявка воркера: «мой ход закончен, проверяйте». Ничего не принимает.

    Своя аренда снимается сразу: заявка сама блокирует карточку, а приёмка
    результата не ждёт выхода воркера.
    """
    cyc = cycle._cycle(rules)
    card = _canonical(repo, card, rules)
    path = review.request_path(repo, card)
    if cancel:
        if not path.exists():
            return f"{card}: заявки нет"
        path.unlink()
        return f"{card}: заявка снята"
    if not cyc.auto:
        raise SystemExit(f"{card}: авто-режим выключен: работает обычный цикл — жди владельца")
    if chains.PLACEHOLDER not in pol.worker_branch:
        raise SystemExit("авто-режим: в [branches] worker нужен <ID> — отдельная ветка карточки")
    text = cycle._card(repo, card, rules)
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    expected = chains.branch_of(card, pol)
    if branch.casefold() != expected.casefold():
        raise SystemExit(f"{card}: заявка только с ветки {expected}, сейчас {branch or 'detached HEAD'}")
    if path.exists():
        raise SystemExit(f"{card}: заявка уже есть — cycle submit {card} --cancel")
    spec, plan = review.head_artifacts(repo, card, cyc)
    if spec is None or plan is None:
        missing = review.missing_artifacts(card, cyc, spec, plan)
        raise SystemExit(f"{card}: нет в HEAD: {missing}; закоммитьте спеку и план")
    if not _clean(repo):
        raise SystemExit(f"{card}: рабочее дерево не чистое: закоммитьте изменения")
    if questions.open_questions(spec.decode("utf-8", "replace")) or cycle.blocker(repo, card, rules):
        raise SystemExit(f"{card}: открытые вопросы: авто-режим не отвечает на вопросы — нужен владелец")
    approval = review.read_record(review.approval_path(repo, card))
    design_ok = approval is not None and review.approval_matches(approval, text, spec, plan, rules)
    base = chains.base_of(repo, card, rules, pol)
    work = chains.work_committed(repo, rules, base)
    if not design_ok and work:
        raise SystemExit(f"{card}: изменения до приёмки спеки: авто-режим требует сначала принять спеку и план")
    if design_ok and not work:
        raise SystemExit(f"{card}: работы по карточке нет: сначала закоммитьте изменения по принятой спеке")
    stage = RESULT if design_ok else DESIGN
    rejection = review.read_record(review.rejection_path(repo, card))
    attempt = 1
    if rejection is not None and rejection.get("stage") == stage:
        stale = str(rejection.get("reason", "")).startswith("заявка устарела")
        if not stale:
            changed = (rejection.get("spec_sha"), rejection.get("plan_sha")) != (
                review.sha(spec),
                review.sha(plan),
            )
            changed = changed or cycle._work_after(repo, rules, base, str(rejection.get("rejected_at", "")))
            changed = changed or cycle._report_after(repo, cyc, card, base, str(rejection.get("rejected_at", "")))
            if not changed:
                raw_fixes = rejection.get("fixes", [])
                fixes = "; ".join(str(f) for f in raw_fixes if str(f).strip()) if isinstance(raw_fixes, list) else ""
                raise SystemExit(
                    f"{card}: артефакты не изменились после отказа — сначала исправьте: {fixes or 'смотрите отказ'}"
                )
            attempt = int(rejection.get("attempt", 0)) + 1
    saved = review.read_record(review.attempts_path(repo, card))
    if saved is not None and saved.get("stage") == stage:
        attempt = max(attempt, int(saved.get("attempt", 1)))
    record = {
        "card": card,
        "stage": stage,
        "branch": branch,
        "worktree": str(repo.resolve()),
        "tip": _head(repo),
        "main_sha": None,
        "card_sha": review.card_sha(text, rules),
        "spec_sha": review.sha(spec),
        "plan_sha": review.sha(plan),
        "attempt": attempt,
        "submitted_at": now(),
    }
    review.write_record(path, record)
    lease = _release_lease(card, rules, pol, session)
    return f"{card}: заявка {stage}, попытка {attempt}{lease}"


def _release_lease(card: str, rules: review.Rules, pol: policy.Policy, session: str) -> str:
    """Снять аренду своей сессии; чужую живую не трогать.

    submit запускают и из дерева карточки: unclaim требует основной каталог,
    поэтому корень берём из общего git-каталога, а не из pol.root.
    """
    if not session:
        return ""
    common = policy.git_common_dir(pol.root)
    root = common.parent if common.name == ".git" else pol.root
    path = claims.claim_path(root, card)
    if not path.exists():
        return ""
    claims.unclaim(root, card, rules, pol, session=session)
    return "" if path.exists() else "; аренда снята"


def settings(rules: review.Rules, pol: policy.Policy) -> review.Verify:
    cyc = rules.cycle
    if cyc is None or not cyc.auto:
        raise SystemExit("авто-режим выключен: [cycle] auto = true")
    if rules.verify is None or not rules.verify.command:
        raise SystemExit("авто-режим: нет [verify].command в harness.toml")
    if chains.PLACEHOLDER not in pol.worker_branch:
        raise SystemExit("авто-режим: в [branches] worker нужен <ID> — отдельная ветка карточки")
    return rules.verify


def _requests(pol: policy.Policy) -> dict[str, dict[str, Any]]:
    return pol.requested_cards()


def _drop(pol: policy.Policy, card: str) -> None:
    review.request_path(pol.root, card).unlink(missing_ok=True)


def _hold(pol: policy.Policy, card: str, note: str) -> None:
    cycle.hold_auto(pol, card, note)


def _set_attempt(pol: policy.Policy, card: str, stage: str, attempt: int) -> None:
    review.write_record(review.attempts_path(pol.root, card), {"stage": stage, "attempt": attempt})


def _clear_attempt(pol: policy.Policy, card: str) -> None:
    review.attempts_path(pol.root, card).unlink(missing_ok=True)


def _fix(
    pol: policy.Policy,
    repo: Path,
    card: str,
    rules: review.Rules,
    request: dict[str, Any],
    stage: str,
    reason: str,
    fixes: Sequence[str],
    settings_: review.Verify,
    verifier: Sequence[str] = (),
) -> str:
    attempt = int(request.get("attempt", 1))
    cycle.reject_auto(repo, card, reason, fixes, stage, attempt, rules, verifier=verifier)
    _set_attempt(pol, card, stage, attempt)
    _drop(pol, card)
    if attempt >= settings_.max_attempts:
        _hold(pol, card, f"авто: {settings_.max_attempts} попыток, нужен владелец")
        return f"{card}: отказ авто-приёмки, лимит попыток — ждёт владельца"
    return f"{card}: отказ авто-приёмки: {reason}"


def _error(
    pol: policy.Policy,
    repo: Path,
    card: str,
    request: dict[str, Any],
    message: str,
    settings_: review.Verify,
) -> str:
    attempt = int(request.get("attempt", 1)) + 1
    if attempt > settings_.max_attempts:
        _hold(pol, card, f"авто: {settings_.max_attempts} попыток, нужен владелец")
        _drop(pol, card)
        return f"{card}: ошибка приёмщика, лимит попыток — ждёт владельца"
    request["attempt"] = attempt
    review.write_record(review.request_path(repo, card), request)
    _set_attempt(pol, card, str(request.get("stage") or DESIGN), attempt)
    return f"{card}: ошибка приёмщика: {message}; попытка {attempt}"


def _order(
    repo: Path, rules: review.Rules, pol: policy.Policy, found: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    def key(item: tuple[str, dict[str, Any]]) -> tuple[int, str, list[object]]:
        card, request = item
        chain = chains.acceptance_chain(repo, card, rules, pol)
        return (len(chain), str(request.get("submitted_at", "")), chains._natural(request.get("card", card)))

    return [request for _, request in sorted(found.items(), key=key)]


def command(
    repo: Path,
    rules: review.Rules,
    pol: policy.Policy,
    *,
    cards: Sequence[str] = (),
    dry_run: bool = False,
    drop: bool = False,
    stage: str | None = None,
) -> str:
    return "\n".join(run(repo, rules, pol, cards=cards, dry_run=dry_run, drop=drop, stage=stage))


def run(
    repo: Path,
    rules: review.Rules,
    pol: policy.Policy,
    *,
    cards: Sequence[str] = (),
    dry_run: bool = False,
    drop: bool = False,
    stage: str | None = None,
) -> list[str]:
    if os.environ.get("HARNESS_ROLE", "").strip().lower() in ("worker", "verifier"):
        raise SystemExit("авто-приёмку запускает владелец или кит")
    if stage not in (None, DESIGN, RESULT) or (stage and drop):
        raise SystemExit("cycle auto: --stage design|result только для проверок без --drop")
    if drop:
        if len(cards) != 1:
            raise SystemExit("cycle auto --drop: нужен номер карточки")
        card = _canonical(repo, cards[0], rules)
        if not review.request_path(pol.root, card).exists():
            return [f"{card}: заявки нет"]
        _drop(pol, card)
        return [f"{card}: заявка закрыта владельцем"]
    if rules.cycle is None or not rules.cycle.auto:
        return ["авто-режим выключен"]
    settings_ = settings(rules, pol)
    # Снимок после захвата замка: предыдущий процесс уже мог закрыть заявку.
    with contextlib.nullcontext(True) if dry_run else _locked(pol.root, stage) as locked:
        if not locked:
            return ["воркер работает: прогон пропущен"]
        found = _requests(pol)
        if stage:
            found = {c: req for c, req in found.items() if req.get("stage") == stage}
        if cards:
            cards = tuple(_canonical(repo, card, rules) for card in cards)
            found = {card: found[card] for card in cards if card in found}
            if not found:
                return [f"{card}: заявки нет" for card in cards]
        if not found:
            return ["заявок нет"]
        ordered = _order(repo, rules, pol, found)
        if dry_run:
            checks = {
                DESIGN: "tip, чистое дерево, spec/plan, вопросы, файлы, приёмщик",
                RESULT: "приёмка design, цепочка, main, гейты, секреты, приёмщик",
            }
            return [
                f"{request['card']}: {request.get('stage')}, попытка {request.get('attempt', 1)};"
                f" проверки: {checks.get(str(request.get('stage')), 'неизвестная стадия')}"
                for request in ordered
            ]
        return _run_locked(repo, rules, pol, ordered, settings_, commit_queue=stage != DESIGN)


def run_locked(repo: Path, rules: review.Rules, pol: policy.Policy) -> list[str]:
    """Контур после прогона воркера: замок уже держит вызывающий."""
    if rules.cycle is None or not rules.cycle.auto:
        return []
    settings_ = settings(rules, pol)
    found = _requests(pol)
    if not found:
        return []
    return _run_locked(repo, rules, pol, _order(repo, rules, pol, found), settings_)


def _run_locked(
    repo: Path,
    rules: review.Rules,
    pol: policy.Policy,
    ordered: list[dict[str, Any]],
    settings_: review.Verify,
    *,
    commit_queue: bool = True,
) -> list[str]:
    lines: list[str] = []
    if commit_queue and rules.cycle is not None:
        note = _commit_queue(pol, rules.cycle)
        if note:
            lines.append(note)
    processed = 0
    for request in ordered:
        if processed >= settings_.max_cards:
            break
        # Пока воркер завершает запуск, его cwd может находиться в удаляемом
        # дереве. Открытая заявка исключает новую аренду после unclaim.
        card = request.get("card")
        if request.get("stage") == RESULT and isinstance(card, str) and claims.has_live_claim(repo, card):
            lines.append(f"{card}: ждёт снятия аренды воркера, заявка остаётся")
            continue
        line = _process(repo, rules, pol, request, settings_)
        lines.append(line)
        # Ожидание (грязный main, неготовая цепочка, hold) не тратит слот:
        # иначе первая ожидающая карточка держит весь контур, пока ждёт.
        if not isinstance(line, Wait):
            processed += 1
    return lines


@contextlib.contextmanager
def _locked(root: Path, stage: str | None = None) -> Iterator[bool]:
    """Общий прогон и worker run эксклюзивны. Два разных этапа могут работать вместе."""
    path = policy.worker_lock_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        shared = stack.enter_context(path.open("a"))
        try:
            mode = fcntl.LOCK_SH if stage else fcntl.LOCK_EX
            fcntl.flock(shared, mode | fcntl.LOCK_NB)
            if stage:
                lane = stack.enter_context(path.with_name(f"auto-{stage}.lock").open("a"))
                fcntl.flock(lane, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _error_note(pol: policy.Policy, card: str, stage: str, message: str) -> None:
    folder = _evidence_dir(pol, card, stage)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "error.txt").write_text(f"{message}\n{now()}\n", encoding="utf-8")


def _process(
    repo: Path,
    rules: review.Rules,
    pol: policy.Policy,
    request: dict[str, Any],
    settings_: review.Verify,
) -> str:
    card = request.get("card")
    if not isinstance(card, str) or not card:
        _error_note(pol, "unknown", str(request.get("stage") or DESIGN), "заявка без карточки")
        return "заявка без карточки: пропуск"
    card = _canonical(repo, card, rules)
    tree = board.card_trees(repo, rules, pol).get(card)
    if tree is None:
        _error_note(pol, card, str(request.get("stage") or DESIGN), "нет рабочего дерева — заявка ждёт")
        return Wait(f"{card}: нет рабочего дерева — заявка ждёт")
    if _head(tree.path) != request.get("tip"):
        old_stage = str(request.get("stage") or DESIGN)
        cycle.reject_auto(
            tree.path,
            card,
            "заявка устарела: tip ветки изменился",
            ["сделайте cycle submit заново"],
            old_stage,
            int(request.get("attempt", 1)),
            rules,
        )
        _drop(pol, card)
        return f"{card}: заявка устарела, отправьте заново"
    if card.casefold() in {c.casefold() for c in pol.held_cards()}:
        return Wait(f"{card}: на приёмке у владельца — пропуск")
    stage = request.get("stage")
    if stage == DESIGN:
        return _design(tree.path, card, rules, pol, request, settings_)
    if stage == RESULT:
        return _result(tree.path, card, rules, pol, request, settings_)
    return f"{card}: неизвестная стадия {stage!r} — пропуск"


def _design(
    repo: Path,
    card: str,
    rules: review.Rules,
    pol: policy.Policy,
    request: dict[str, Any],
    settings_: review.Verify,
) -> str:
    cyc = cycle._cycle(rules)
    text = cycle._card(repo, card, rules)
    spec, plan = review.head_artifacts(repo, card, cyc)
    if spec is None or plan is None:
        return _fix(
            pol,
            repo,
            card,
            rules,
            request,
            DESIGN,
            "спека или план не в HEAD",
            [f"закоммитьте {', '.join(cyc.rel_paths(card))}"],
            settings_,
        )
    if not _clean(repo):
        return _fix(
            pol,
            repo,
            card,
            rules,
            request,
            DESIGN,
            "рабочее дерево не чистое",
            ["закоммитьте изменения"],
            settings_,
        )
    if not review.card_files(text, rules):
        return _fix(
            pol,
            repo,
            card,
            rules,
            request,
            DESIGN,
            "поле файлов карточки пустое",
            [f"заполните поле «{rules.files_label}» карточки"],
            settings_,
        )
    if questions.open_questions(spec.decode("utf-8", "replace")) or cycle.blocker(repo, card, rules):
        _hold(pol, card, "авто: нужен ответ владельца")
        _drop(pol, card)
        return f"{card}: открытый вопрос — ждёт владельца"
    folder = _evidence_dir(pol, card, DESIGN)
    body = _design_body(repo, card, rules, text, spec, plan)
    packet = verify.write_packet(folder, verify.packet_text(title=card, stage=DESIGN, body=body))
    attempt = verify.run(repo, packet, settings_, rules, DESIGN)
    _save_attempt(folder, attempt)
    if attempt.review is None:
        return _error(pol, repo, card, request, attempt.error, settings_)
    if attempt.review.verdict == "approve":
        cycle.approve_auto(repo, card, rules, verifier=settings_.command, evidence=_rel_harness(pol, folder))
        _clear_attempt(pol, card)
        _drop(pol, card)
        return f"{card}: design принят автоматически"
    fixes = list(attempt.review.fixes) or ["смотрите ответы приёмщика"]
    return _fix(
        pol,
        repo,
        card,
        rules,
        request,
        DESIGN,
        "приёмщик не принял спеку и план",
        fixes,
        settings_,
        settings_.command,
    )


def _main_block(pol: policy.Policy) -> str:
    """Почему main не готов к слиянию: пусто, если готов."""
    branch = _git(pol.root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != pol.main_branch:
        where = branch if branch and branch != "HEAD" else "detached HEAD"
        return f"HEAD на {where}"
    dirty = subprocess.run(
        ["git", "-C", str(pol.root), "status", "--porcelain", "-z", "--untracked-files=no"],
        capture_output=True,
        text=True,
        check=False,
    )
    entries = (dirty.stdout if dirty.returncode == 0 else "").split("\0")
    files: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        files.append(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            index += 1
    if not files:
        return ""
    shown = ", ".join(files[:5])
    if len(files) > 5:
        shown += f" и ещё {len(files) - 5}"
    return f"грязные файлы: {shown}"


def _main_ready(pol: policy.Policy) -> bool:
    return not _main_block(pol)


def _commit_queue(pol: policy.Policy, cyc: review.Cycle) -> str:
    """Коммит файла очереди перед приёмкой: только если он единственный грязный отслеживаемый файл на main."""
    if not cyc.queue_file:
        return ""
    if _git(pol.root, "rev-parse", "--abbrev-ref", "HEAD") != pol.main_branch:
        return ""
    status = subprocess.run(
        ["git", "-C", str(pol.root), "status", "--porcelain", "-z", "--untracked-files=no"],
        capture_output=True,
        text=True,
        check=False,
    )
    if status.returncode != 0 or not status.stdout:
        return ""
    entries = status.stdout.split("\0")
    foreign = False
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        if "R" in entry[:2] or "C" in entry[:2]:
            foreign = True
            index += 1
            continue
        if entry[3:] != cyc.queue_file:
            foreign = True
    if foreign:
        return ""
    added = _run_git(pol.root, "add", "--", cyc.queue_file)
    if added.returncode != 0:
        return f"очередь: git add не удался — {added.stderr.strip()[-200:]}"
    committed = _run_git(pol.root, "commit", "-m", cyc.queue_message, "--", cyc.queue_file)
    if committed.returncode != 0:
        return f"очередь: коммит не удался — {committed.stderr.strip()[-200:]}"
    return f"очередь: закоммичена {_head(pol.root)[:12]}"


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


def _untracked_in_main(pol: policy.Policy, repo: Path) -> list[str]:
    """Неотслеженные файлы основного каталога, которые fast-forward перезапишет.

    Git отказывается перезаписывать неотслеженные файлы, даже одинаковые по содержанию.
    """
    base = _git(repo, "merge-base", pol.main_branch, "HEAD")
    if not base:
        return []
    changed = _run_git(repo, "diff", "--name-only", "-z", base, "HEAD")
    others = _run_git(pol.root, "ls-files", "--others", "--exclude-standard", "-z")
    if changed.returncode != 0 or others.returncode != 0:
        return []
    written = set(changed.stdout.split("\0")) - {""}
    return sorted(path for path in others.stdout.split("\0") if path in written)


def _wait_main(pol: policy.Policy, repo: Path, card: str, request: dict[str, Any], reason: str) -> Wait:
    """Main не готов к слиянию: заявка остаётся, работы нет. Причина — в заявке, её показывает cycle status."""
    request["wait"] = reason
    review.write_record(review.request_path(repo, card), request)
    return Wait(f"{card}: авто: ждёт {pol.main_branch} ({reason}) — заявка остаётся")


def _merge_refused(
    pol: policy.Policy, repo: Path, card: str, request: dict[str, Any], reason: str, settings_: review.Verify
) -> str:
    """Fast-forward в main не удался: причина — в сообщении, попытка посчитана. После лимита карточка ждёт владельца."""
    attempt = int(request.get("attempt", 1)) + 1
    if attempt > settings_.max_attempts:
        _hold(pol, card, f"авто: {pol.main_branch} не принимает слияние: {reason[:200]}")
        _drop(pol, card)
        return f"{card}: {pol.main_branch} не продвинулся, лимит попыток — ждёт владельца: {reason}"
    request["attempt"] = attempt
    review.write_record(review.request_path(repo, card), request)
    _set_attempt(pol, card, str(request.get("stage") or RESULT), attempt)
    return f"{card}: {pol.main_branch} не продвинулся: {reason}; проверка повторится, попытка {attempt}"


def _cleanup(pol: policy.Policy, request: dict[str, Any], tree: Path, tip: str) -> str:
    branch = str(request.get("branch"))
    if tree.resolve() == pol.root.resolve():
        _run_git(pol.root, "switch", pol.main_branch)
        deleted = _run_git(pol.root, "branch", "-D", branch)
        if deleted.returncode != 0:
            return f"ветка {branch} не удалена: {deleted.stderr.strip()[-200:]}"
        return ""
    if not _git(tree, "status", "--porcelain"):
        removed = _run_git(pol.root, "worktree", "remove", str(tree))
        if removed.returncode != 0:
            return f"рабочее дерево не удалено: {removed.stderr.strip()[-200:]}"
        note = ""
    else:
        _run_git(tree, "switch", "--detach", tip)
        note = f"рабочее дерево оставлено: {tree}"
    deleted = _run_git(pol.root, "branch", "-D", branch)
    if deleted.returncode != 0:
        return f"{note}; ветка {branch} не удалена: {deleted.stderr.strip()[-200:]}".strip("; ")
    return note


def _result(
    repo: Path,
    card: str,
    rules: review.Rules,
    pol: policy.Policy,
    request: dict[str, Any],
    settings_: review.Verify,
) -> str:
    cyc = cycle._cycle(rules)
    text = cycle._card(repo, card, rules)
    spec, plan = review.head_artifacts(repo, card, cyc)
    if spec is None or plan is None:
        return _fix(
            pol,
            repo,
            card,
            rules,
            request,
            RESULT,
            "спека или план не в HEAD",
            ["закоммитьте артефакты"],
            settings_,
        )
    approval = review.read_record(review.approval_path(repo, card))
    if approval is None or not review.approval_matches(approval, text, spec, plan, rules):
        return _fix(
            pol,
            repo,
            card,
            rules,
            request,
            RESULT,
            "приёмка design не совпадает",
            ["примите спеку и план заново"],
            settings_,
        )
    if not _clean(repo):
        return _fix(
            pol,
            repo,
            card,
            rules,
            request,
            RESULT,
            "рабочее дерево не чистое",
            ["закоммитьте изменения"],
            settings_,
        )
    if questions.open_questions(spec.decode("utf-8", "replace")) or cycle.blocker(repo, card, rules):
        _hold(pol, card, "авто: нужен ответ владельца")
        _drop(pol, card)
        return f"{card}: открытый вопрос — ждёт владельца"
    if not _main_ready(pol):
        return _wait_main(pol, repo, card, request, _main_block(pol))
    blocking = _untracked_in_main(pol, repo)
    if blocking:
        shown = ", ".join(blocking[:5]) + (f" и ещё {len(blocking) - 5}" if len(blocking) > 5 else "")
        return _wait_main(pol, repo, card, request, f"неотслеженные файлы мешают слиянию: {shown}")
    if request.pop("wait", None):  # main готов: прежняя причина ожидания больше не действует
        review.write_record(review.request_path(pol.root, card), request)
    pending = _requests(pol)
    for dep in chains.acceptance_chain(repo, card, rules, pol)[:-1]:
        if chains.branch_exists(repo, chains.branch_of(dep, pol)):
            if dep in pending:
                return Wait(f"{card}: сначала заявка {dep}")
            return Wait(f"{card}: цепочка не готова: {dep}")
    merged = subprocess.run(
        ["git", "-C", str(repo), "merge", pol.main_branch, "--no-edit"],
        capture_output=True,
        text=True,
        check=False,
    )
    if merged.returncode != 0:
        return _fix(
            pol,
            repo,
            card,
            rules,
            request,
            RESULT,
            f"конфликт с {pol.main_branch}",
            [f"влейте {pol.main_branch} и разрешите конфликты"],
            settings_,
        )
    text = cycle._card(repo, card, rules)
    spec, plan = review.head_artifacts(repo, card, cyc)
    if spec is None or plan is None or not review.approval_matches(approval, text, spec, plan, rules):
        _hold(pol, card, "авто: карточка изменилась после приёмки — нужен владелец")
        _drop(pol, card)
        return f"{card}: карточка изменилась после приёмки — ждёт владельца"
    request["tip"] = _head(repo)
    request["main_sha"] = _git(pol.root, "rev-parse", pol.main_branch)
    review.write_record(review.request_path(pol.root, card), request)
    folder = _evidence_dir(pol, card, RESULT)
    gates_dir = folder / "gates"
    gates_dir.mkdir(parents=True, exist_ok=True)
    failed = gates.run_all(repo, pol, gates_dir) if pol.allows("gates") else []
    leaks = secrets.scan_range(repo, pol, pol.main_branch, "HEAD")
    if failed or leaks:
        fixes = [f"гейт: {name} — {_gate_log(gates_dir, name)}" for name in failed]
        fixes += [secrets.format_finding(finding) for finding in leaks]
        return _fix(
            pol,
            repo,
            card,
            rules,
            request,
            RESULT,
            "детерминированные проверки красные",
            fixes,
            settings_,
        )
    diff = review.git(
        repo, "diff", pol.main_branch, "HEAD", "--binary", "--no-color", "--no-ext-diff", "--no-renames"
    )
    body = _result_body(repo, card, rules, text, spec, plan, _gate_summary(gates_dir))
    artifacts = dict(zip(cyc.rel_paths(card), (spec, plan), strict=True))
    shown = _packet_diff(diff, artifacts)
    packet = verify.write_packet(folder, verify.packet_text(title=card, stage=RESULT, body=body, diff=shown))
    attempt = verify.run(repo, packet, settings_, rules, RESULT)
    _save_attempt(folder, attempt)
    if attempt.review is None:
        return _error(pol, repo, card, request, attempt.error, settings_)
    if attempt.review.verdict != "approve":
        fixes = list(attempt.review.fixes) or ["смотрите ответы приёмщика"]
        return _fix(
            pol,
            repo,
            card,
            rules,
            request,
            RESULT,
            "приёмщик не принял результат",
            fixes,
            settings_,
            settings_.command,
        )
    if _head(repo) != request.get("tip"):
        return f"{card}: ветка изменилась после проверки — проверка повторится, заявка остаётся"
    if _git(pol.root, "rev-parse", pol.main_branch) != request.get("main_sha"):
        return f"{card}: {pol.main_branch} ушёл вперёд — проверка повторится, заявка остаётся"
    tip = _head(repo)
    ff = _run_git(pol.root, "merge", "--ff-only", tip)
    if ff.returncode != 0:
        return _merge_refused(pol, repo, card, request, " ".join(ff.stderr.split())[:300], settings_)
    note = _cleanup(pol, request, repo, tip)
    _accept(pol, card, request, folder, diff, settings_.command, merge_sha=tip, note=note)
    _clear_attempt(pol, card)
    _drop(pol, card)
    lines = [f"{card}: результат принят автоматически, {pol.main_branch} = {tip[:12]}"]
    if settings_.push:
        pushed = _run_git(pol.root, "push")
        status = "ok" if pushed.returncode == 0 else f"не удался: {pushed.stderr.strip()[-200:]}"
        lines.append(f"{card}: push {status}")
    return "\n".join(lines)


def _packet_diff(diff: bytes, artifacts: dict[str, bytes]) -> bytes:
    """Свернуть только точные копии новых спеки и плана в представлении для модели."""
    by_header = {f"diff --git a/{path} b/{path}".encode(): path for path in artifacts}
    blocks = re.split(rb"(?m)(?=^diff --git )", diff)
    for i, block in enumerate(blocks):
        path = by_header.get(block.partition(b"\n")[0])
        if path is None:
            continue
        data = artifacts[path]
        if not data or data.decode("utf-8", "replace").encode() != data:
            continue
        fields = block.split(b"\n", 6)
        if len(fields) != 7:
            continue
        header, mode, index, old, new, hunk, added = fields
        lines = data.removesuffix(b"\n").split(b"\n")
        count = len(lines)
        expected = b"+" + b"\n+".join(lines) + b"\n"
        if not data.endswith(b"\n"):
            expected += b"\\ No newline at end of file\n"
        span = "1" if count == 1 else f"1,{count}"
        if (
            mode == b"new file mode 100644"
            and re.fullmatch(rb"index 0+\.\.[0-9a-f]+", index)
            and old == b"--- /dev/null"
            and new == f"+++ b/{path}".encode()
            and hunk == f"@@ -0,0 +{span} @@".encode()
            and added == expected
        ):
            note = f"[Текст приведён выше, sha256 {review.sha(data)}]\n".encode()
            blocks[i] = b"\n".join((header, mode, index, note))
    return b"".join(blocks)


def _result_body(
    repo: Path,
    card: str,
    rules: review.Rules,
    text: str,
    spec: bytes,
    plan: bytes,
    summary: str,
) -> str:
    files = "\n".join(f"- {path}" for path in review.card_files(text, rules)) or "- не указаны"
    rejection = review.read_record(review.rejection_path(repo, card))
    raw_fixes = (rejection or {}).get("fixes", [])
    previous = "; ".join(str(f) for f in raw_fixes if str(f).strip()) if isinstance(raw_fixes, list) else ""
    return (
        f"{review.block_rules(repo, [card], rules)}"
        f"## Карточка\n\n{text.strip()}\n\n## Файлы карточки\n\n{files}\n\n"
        f"## Спека\n\n{spec.decode('utf-8', 'replace')}\n\n"
        f"## План\n\n{plan.decode('utf-8', 'replace')}\n\n"
        f"## Гейты\n\n{summary}\n\n## Прошлые правки\n\n{previous or 'нет'}\n"
    )


def _gate_log(folder: Path, name: str) -> Path:
    safe = re.sub(r"[^\w.-]+", "_", name)
    return folder / f"{safe}.log"


def _gate_summary(folder: Path) -> str:
    logs = sorted(folder.glob("*.log"))
    if not logs:
        return "- гейтов нет"
    lines = []
    for path in logs:
        tail = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        lines.append(f"- {path.stem}: {tail[-1] if tail else 'нет вывода'}")
    return "\n".join(lines)


def _accept(
    pol: policy.Policy,
    card: str,
    request: dict[str, Any],
    folder: Path,
    diff: bytes,
    verifier: Sequence[str],
    *,
    merge_sha: str | None = None,
    note: str = "",
) -> None:
    record = {
        "card": card,
        "mode": "auto",
        "branch": request.get("branch"),
        "tip": request.get("tip"),
        "merge_sha": merge_sha,
        "main_sha": request.get("main_sha"),
        "card_sha": request.get("card_sha"),
        "spec_sha": request.get("spec_sha"),
        "plan_sha": request.get("plan_sha"),
        "diff_sha256": hashlib.sha256(diff).hexdigest(),
        "verdict": "approve",
        "packet": _rel_harness(pol, folder / "packet.md"),
        "verifier": {"command": list(verifier)},
        "note": note,
        "accepted_at": now(),
    }
    review.write_record(review.acceptance_path(pol.root, card), record)


def _design_body(repo: Path, card: str, rules: review.Rules, text: str, spec: bytes, plan: bytes) -> str:
    files = "\n".join(f"- {path}" for path in review.card_files(text, rules)) or "- не указаны"
    deps = ", ".join(chains.deps(repo, card, rules)) or "нет"
    return (
        f"{review.block_rules(repo, [card], rules)}"
        f"## Карточка\n\n{text.strip()}\n\n## Файлы карточки\n\n{files}\n\n"
        f"## Зависимости\n\n{deps}\n\n## Спека\n\n{spec.decode('utf-8', 'replace').strip()}\n\n"
        f"## План\n\n{plan.decode('utf-8', 'replace').strip()}\n"
    )


def _evidence_dir(pol: policy.Policy, card: str, stage: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base = pol.auto_dir / review.safe_name(card)
    folder = base / f"{stamp}-{stage}"
    n = 1
    while folder.exists():
        folder = base / f"{stamp}-{stage}-{n}"
        n += 1
    return folder


def _rel_harness(pol: policy.Policy, path: Path) -> str:
    return path.relative_to(policy.git_common_dir(pol.root) / "harness").as_posix()


def _save_attempt(folder: Path, attempt: verify.Attempt) -> None:
    if attempt.review is not None:
        payload = {
            "verdict": attempt.review.verdict,
            "answers": attempt.review.answers,
            "fixes": attempt.review.fixes,
        }
        (folder / "answers.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
    else:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "error.txt").write_text(attempt.error + "\n", encoding="utf-8")
