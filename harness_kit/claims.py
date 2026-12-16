"""Аренды карточек: атомарный выбор карточки воркером.

Один воркер — одна карточка. Аренда лежит в общем git-каталоге и видна всем
рабочим деревьям. Проверки и запись идут под flock: два одновременных запуска
не возьмут одну карточку и не возьмут карточки с общими файлами.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from harness_kit import board, chains, review, worker_queue
from harness_kit.policy import Policy, git_common_dir

TTL_MINUTES = 150  # аренда без heartbeat столько не живёт
TAKEN = 0  # карточка взята (или её можно взять при --check)
SKIP = 2  # карточка не подходит: переходи к следующей
DIR = "claims"
LOCK = "claims.lock"


@dataclass(frozen=True)
class Claim:
    """Аренда карточки: кто держит, до какого времени и в каком дереве."""

    card: str
    session: str
    heartbeat: str
    tree: str = ""
    branch: str = ""
    automation: str = ""
    since: str = ""


@dataclass(frozen=True)
class Result:
    """Итог команды: код выхода и строка для промпта воркера."""

    code: int
    text: str


def _harness(repo: Path) -> Path:
    return git_common_dir(repo) / "harness"


def claim_path(repo: Path, card: str) -> Path:
    """Файл аренды карточки в общем git-каталоге."""
    return _harness(repo) / DIR / f"{review.safe_name(card)}.json"


def _lock_path(repo: Path) -> Path:
    return _harness(repo) / LOCK


@contextlib.contextmanager
def _locked(repo: Path) -> Iterator[None]:
    """Один замок на выбор карточки: проверки и запись аренды неделимы."""
    path = _lock_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _parse(moment: str) -> datetime | None:
    try:
        found = datetime.fromisoformat(moment)
    except (TypeError, ValueError):
        return None
    return found if found.tzinfo is not None else found.replace(tzinfo=UTC)


def _fresh(claim: Claim, now: datetime) -> bool:
    beat = _parse(claim.heartbeat)
    return beat is not None and now - beat <= timedelta(minutes=TTL_MINUTES)


def _read(path: Path) -> Claim | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or not record.get("card") or not record.get("session"):
        return None
    return Claim(
        card=str(record["card"]),
        session=str(record["session"]),
        heartbeat=str(record.get("heartbeat", "")),
        tree=str(record.get("tree", "")),
        branch=str(record.get("branch", "")),
        automation=str(record.get("automation", "")),
        since=str(record.get("since", "")),
    )


def _write(path: Path, claim: Claim) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "card": claim.card,
        "session": claim.session,
        "heartbeat": claim.heartbeat,
        "tree": claim.tree,
        "branch": claim.branch,
        "automation": claim.automation,
        "since": claim.since,
    }
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def live_claims(repo: Path, *, now: datetime | None = None) -> dict[str, Claim]:
    """Живые аренды: карточка → аренда. Протухшие не возвращаются."""
    moment = now or _now()
    found: dict[str, Claim] = {}
    folder = _harness(repo) / DIR
    if not folder.is_dir():
        return found
    for path in sorted(folder.glob("*.json")):
        claim = _read(path)
        if claim is not None and _fresh(claim, moment):
            found[claim.card] = claim
    return found


def has_live_claim(repo: Path, card: str) -> bool:
    """Снимок под замком, чтобы не принять запись heartbeat за пустую аренду."""
    with _locked(repo):
        record = _read(claim_path(repo, card))
        return record is not None and _fresh(record, _now())


def _overlap(
    repo: Path, card: str, rules: review.Rules, pol: Policy, live: dict[str, Claim], trees: dict[str, board.Tree]
) -> list[str]:
    """Файлы карточки против карточек в работе и живых аренд вне её цепочки."""
    if not pol.overlap_check:
        return []

    def files_of(name: str) -> set[str]:
        root = trees[name].path if name in trees else repo
        return set(review.card_files(review.card_text(root, name, rules) or "", rules))

    own = files_of(card)
    chain = set(chains.acceptance_chain(repo, card, rules, pol))
    busy = dict.fromkeys([*trees, *live])
    found: list[str] = []
    for other in busy:
        if other in chain:
            continue
        shared = own & files_of(other)
        if shared:
            found.append(f"{other}: {', '.join(sorted(shared))}")
    return found


def _code_commit(repo: Path, card: str, branch: str, main: str) -> bool:
    """В ветке есть коммит кода этой карточки: тема начинается с её номера, в теле трейлер."""
    done = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%B%x01", f"{main}..{branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return False
    prefix = f"{card}:".casefold()
    for message in done.stdout.split("\x01"):
        lines = [line for line in message.strip().splitlines() if line.strip()]
        if lines and lines[0].casefold().startswith(prefix) and "Harness-Stage: code" in message:
            return True
    return False


def _ahead(repo: Path, main: str, branch: str) -> int:
    """Коммитов в ветке сверх основной: пустая ветка (ноль) ещё не карточка."""
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--count", f"{main}..{branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return int(done.stdout.strip() or 0) if done.returncode == 0 else 0


def _finished(repo: Path, card: str, rules: review.Rules, pol: Policy) -> bool:
    """Зависимость готова: влита или её код закоммичен с трейлером Harness-Stage: code."""
    branch = chains.branch_of(card, pol)
    if chains.branch_exists(repo, branch):
        if _ahead(repo, pol.main_branch, branch) == 0:
            return False
        if chains.fresh(repo, branch, pol.main_branch):
            return True
        return _code_commit(repo, card, branch, pol.main_branch)
    cyc = rules.cycle
    return cyc is not None and (repo / cyc.rel_path(card, "spec.md")).is_file()


def _deps_problem(repo: Path, card: str, rules: review.Rules, pol: Policy) -> str | None:
    for dep in chains.deps(repo, card, rules):
        if not _finished(repo, dep, rules, pol):
            return f"зависимость {dep} не готова"
    return None


def _base_problem(repo: Path, card: str, rules: review.Rules, pol: Policy) -> str | None:
    base = chains.base_of(repo, card, rules, pol)
    if base == pol.main_branch:
        return None
    missing: list[str] = []
    for dep in chains.deps(repo, card, rules):
        branch = chains.branch_of(dep, pol)
        if not chains.branch_exists(repo, branch) or chains.fresh(repo, branch, pol.main_branch):
            continue
        if not chains.fresh(repo, branch, base):
            missing.append(dep)
    return f"база {base} не содержит: {', '.join(missing)}" if missing else None


def _merged(repo: Path, card: str, rules: review.Rules, pol: Policy) -> bool:
    """Карточка влита: ветки нет, а спека лежит в основной ветке; или ветка — предок main."""
    branch = chains.branch_of(card, pol)
    if chains.branch_exists(repo, branch):
        if _ahead(repo, pol.main_branch, branch) == 0:
            return False  # ветка создана, но работы в ней ещё нет
        return chains.fresh(repo, branch, pol.main_branch)
    cyc = rules.cycle
    return cyc is not None and (repo / cyc.rel_path(card, "spec.md")).is_file()


def _main_checkout(repo: Path, pol: Policy, command: str) -> None:
    if repo.resolve() != pol.root.resolve():
        raise SystemExit(f"{command}: запускайте из основного каталога")
    done = subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "-q", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    branch = done.stdout.strip()
    if branch != pol.main_branch:
        raise SystemExit(
            f"{command}: основной каталог должен стоять на {pol.main_branch},"
            f" сейчас {branch or 'отсоединён'}"
        )


def _add_worktree(repo: Path, card: str, pol: Policy, branch: str, base: str) -> Path:
    path = chains.worktree_of(card, pol)
    path.parent.mkdir(parents=True, exist_ok=True)
    args = ["worktree", "add", str(path), branch] if chains.branch_exists(repo, branch) else [
        "worktree",
        "add",
        str(path),
        "-b",
        branch,
        base,
    ]
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise SystemExit(f"{card}: worktree не создан: {done.stderr.strip()[-300:]}")
    return path


def _until(now: datetime) -> str:
    return _iso(now + timedelta(minutes=TTL_MINUTES))


def _queue_snapshot(
    repo: Path, rules: review.Rules, pol: Policy
) -> tuple[list[str], list[tuple[str, str]]]:
    _main_checkout(repo, pol, "cycle next/reconcile")
    cyc = rules.cycle
    if not cyc or not cyc.queue_file:
        raise SystemExit("cycle next/reconcile: задайте cycle.queue_file")
    rows = worker_queue.candidates(repo / cyc.queue_file, rules)
    files = set(review.git(repo, "ls-tree", "-r", "--name-only", "-z", pol.main_branch, "--", cyc.rel).split(b"\0"))
    merged = []
    pending = []
    for card, stage in rows:
        branch = chains.branch_of(card, pol)
        if cyc.rel_path(card, "report.md").encode() in files and (
            not chains.branch_exists(repo, branch) or chains.fresh(repo, branch, pol.main_branch)
        ):
            merged.append(card)
        else:
            pending.append((card, stage))
    return merged, pending


def reconcile(repo: Path, rules: review.Rules, pol: Policy) -> dict[str, str]:
    """Предложить изменения этапов. Запись под замком остаётся у проекта."""
    merged, pending = _queue_snapshot(repo, rules, pol)
    trees = board.card_trees(repo, rules, pol)
    held = pol.held_cards()
    requests = pol.requested_cards()
    with _locked(repo):
        live = live_claims(repo)
    changes = {c: "влита" for c in merged if c not in live and c not in held and c not in requests}
    for card, stage in pending:
        if card in live:
            continue
        if card in held:
            if held[card].get("by") == "harness-kit":
                note = str(held[card].get("note", ""))
                if "попыток" in note:
                    changes[card] = "заблокирована"
                elif "нужен ответ владельца" in note:
                    changes[card] = "вопросы владельцу"
                else:
                    changes[card] = "ждёт решения"
            continue
        if card in requests:
            if stage != "на автоприёмке":
                changes[card] = "на автоприёмке"
            continue
        if card not in trees:
            continue
        tree = trees[card].path
        if review.merging(tree):
            if stage != "конфликт":
                changes[card] = "конфликт"
            continue
        if stage == "конфликт":
            continue
        rejection = review.rejection_path(tree, card)
        if rejection.exists():
            record = review.read_record(rejection)
            if record and record.get("mode") == "auto" and record.get("card") == card:
                conflict = str(record.get("reason", "")).startswith("конфликт с ")
                target = "конфликт" if conflict else "на доработке"
                if stage != target:
                    changes[card] = target
            continue
        if stage == "открыта":
            changes[card] = "в работе"
        elif stage == "на автоприёмке" and rules.cycle:
            approval = review.read_record(review.approval_path(tree, card))
            if approval and approval.get("card") == card:
                spec, plan = review.head_artifacts(tree, card, rules.cycle)
                text = review.card_text(tree, card, rules)
                if text and spec and plan and review.approval_matches(approval, text, spec, plan, rules):
                    changes[card] = "в работе"
    return changes


@review.card_cache()
def claim_next(
    repo: Path, rules: review.Rules, pol: Policy, *, session: str, automation: str = "", check: bool = False
) -> Result:
    """Выбор из одного снимка очереди. Каждая попытка проходит штатную атомарную аренду."""
    if not session:
        raise SystemExit("cycle next: нужна сессия воркера")
    merged, pending = _queue_snapshot(repo, rules, pol)
    note = f"\nВлиты по данным git: {', '.join(merged)}" if merged else ""
    for card, stage in pending:
        result = claim(repo, card, rules, pol, session=session, automation=automation, check=check, from_queue=True)
        if result.code != SKIP:
            return Result(result.code, f"{result.text} (этап: {stage}){note}")
    return Result(SKIP, f"Нет доступных карточек, проверено: {len(pending)}{note}")


def claim(
    repo: Path,
    card: str,
    rules: review.Rules,
    pol: Policy,
    *,
    session: str,
    automation: str = "",
    check: bool = False,
    from_queue: bool = False,
    now: datetime | None = None,
) -> Result:
    """Взять карточку под аренду; для новой карточки создать ветку и рабочее дерево.

    check=True только проверяет, что карточку можно взять, и ничего не меняет.
    """
    if not session:
        raise SystemExit("cycle claim: нужен --session или переменная ZCODE_SESSION_ID")
    _main_checkout(repo, pol, "cycle claim")
    card = chains.canonical(repo, card, rules)
    if review.card_text(repo, card, rules) is None:
        raise SystemExit(f"карточка {card} не найдена ({rules.cards_glob})")
    moment = now or _now()
    with _locked(repo):
        if review.request_path(repo, card).exists():
            return Result(SKIP, f"{card}: ждёт авто-проверки")
        live = live_claims(repo, now=moment)
        if from_queue:
            for lease in live.values():
                if lease.session == session:
                    return Result(1, f"cycle next: у сессии уже есть аренда {lease.card}")
        mine = live.get(card)
        if mine is not None and mine.session != session:
            return Result(SKIP, f"{card}: занята сессией {mine.session} с {mine.heartbeat}")
        if mine is not None:
            return Result(TAKEN, f"{card}: аренда уже ваша ({mine.heartbeat})")
        if review.hold_path(repo, card).exists():
            return Result(SKIP, f"{card}: на приёмке у владельца")
        if _merged(repo, card, rules, pol):
            return Result(SKIP, f"{card}: уже влита в {pol.main_branch}")
        trees = board.card_trees(repo, rules, pol)
        overlap = _overlap(repo, card, rules, pol, live, trees)
        if overlap:
            return Result(SKIP, f"{card}: файлы пересекаются с карточками в работе: {'; '.join(overlap)}")
        tree = trees.get(card)
        tree_path = tree.path if tree is not None else None
        branch = chains.branch_of(card, pol)
        base = ""
        if tree_path is None:
            if not chains.branch_exists(repo, branch):
                problem = _deps_problem(repo, card, rules, pol) or _base_problem(repo, card, rules, pol)
                if problem:
                    return Result(SKIP, f"{card}: {problem}")
                base = chains.base_of(repo, card, rules, pol)
            if check:
                shown = base or branch
                return Result(TAKEN, f"{card}: можно взять (база {shown})")
            tree_path = _add_worktree(repo, card, pol, branch, base)
        elif check:
            return Result(TAKEN, f"{card}: можно взять (дерево {tree_path.relative_to(repo)})")
        record = Claim(
            card=card,
            session=session,
            heartbeat=_iso(moment),
            tree=str(tree_path),
            branch=branch,
            automation=automation,
            since=_iso(moment),
        )
        _write(claim_path(repo, card), record)
        shown = tree_path.relative_to(repo) if tree_path.is_relative_to(repo) else tree_path
        return Result(TAKEN, f"{card}: аренда до {_until(moment)}, сессия {session}, дерево {shown} (ветка {branch})")


def heartbeat(
    repo: Path, card: str, rules: review.Rules, pol: Policy, *, session: str, now: datetime | None = None
) -> Result:
    """Продлить аренду: воркер обновляет её на длинных шагах."""
    if not session:
        raise SystemExit("cycle heartbeat: нужен --session или переменная ZCODE_SESSION_ID")
    card = chains.canonical(repo, card, rules)
    moment = now or _now()
    with _locked(repo):
        record = _read(claim_path(repo, card))
        if record is None:
            return Result(SKIP, f"{card}: аренды нет")
        if not _fresh(record, moment):
            return Result(SKIP, f"{card}: аренда протухла")
        if record.session != session:
            return Result(SKIP, f"{card}: чужая аренда ({record.session})")
        updated = Claim(
            card=record.card,
            session=record.session,
            heartbeat=_iso(moment),
            tree=record.tree,
            branch=record.branch,
            automation=record.automation,
            since=record.since,
        )
        _write(claim_path(repo, card), updated)
        return Result(TAKEN, f"{card}: аренда обновлена до {_until(moment)}")


def unclaim(
    repo: Path,
    card: str,
    rules: review.Rules,
    pol: Policy,
    *,
    session: str = "",
    force: bool = False,
    now: datetime | None = None,
) -> Result:
    """Снять аренду. force — владелец снимает чужую или протухшую аренду."""
    if force and os.environ.get("HARNESS_ROLE", "").strip().lower() in {"worker", "verifier"}:
        return Result(SKIP, "cycle unclaim --force: только владелец")
    card = chains.canonical(repo, card, rules)
    moment = now or _now()
    with _locked(repo):
        path = claim_path(repo, card)
        record = _read(path)
        if record is None:
            return Result(TAKEN, f"{card}: аренды нет")
        if not force:
            if not session:
                raise SystemExit("cycle unclaim: нужен --session, --force или переменная ZCODE_SESSION_ID")
            if record.session != session and _fresh(record, moment):
                return Result(SKIP, f"{card}: чужая аренда ({record.session})")
        if record.tree and Path(record.tree).resolve() == repo.resolve() and review.request_path(repo, card).exists():
            return Result(SKIP, f"{card}: выйдите из дерева карточки и снимите аренду из основного каталога")
        path.unlink(missing_ok=True)
        return Result(TAKEN, f"{card}: аренда снята")
