"""Цепочки карточек: зависимости, база ветки, цепочка приёмки. Только читает git."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

from harness_kit import review
from harness_kit.policy import POLICY_FILE, Policy

PLACEHOLDER = "<ID>"


def card_ids(repo: Path, rules: review.Rules) -> dict[str, str]:
    """Номера карточек из заголовков: номер без учёта регистра → номер как в карточке."""
    heading = re.compile(rf"^{re.escape(rules.card_start)}({rules.card_id.pattern})", re.MULTILINE)
    found: dict[str, str] = {}
    for _, text in review.card_documents(repo, rules):
        for card in heading.findall(text):
            found.setdefault(card.casefold(), card)
    return found


def _natural(card: str) -> list[object]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", card)]


def deps(repo: Path, card: str, rules: review.Rules) -> list[str]:
    """Зависимости карточки из поля «Зависимости»."""
    return review.card_deps(review.card_text(repo, card, rules) or "", rules)


def branch_of(card: str, pol: Policy) -> str:
    return pol.worker_branch.replace(PLACEHOLDER, card.lower())


def branch_exists(repo: Path, branch: str) -> bool:
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        check=False,
    )
    return done.returncode == 0


def base_of(repo: Path, card: str, rules: review.Rules, pol: Policy) -> str:
    """База карточки: ветка ближайшей зависимости с существующей веткой (по цепочке), иначе main.

    Пропущенная зависимость (ветки нет) не останавливает поиск: базой становится
    ветка её зависимости и так далее до main.
    """
    seen: set[str] = {card}
    queue = list(reversed(deps(repo, card, rules)))
    while queue:
        dep = queue.pop(0)
        if dep in seen:
            continue
        seen.add(dep)
        branch = branch_of(dep, pol)
        if branch_exists(repo, branch):
            return branch
        queue.extend(reversed(deps(repo, dep, rules)))
    return pol.main_branch


def fresh(repo: Path, base: str, branch: str) -> bool:
    """База — предок ветки: зависимая карточка содержит все коммиты базы."""
    done = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", base, branch],
        capture_output=True,
        check=False,
    )
    return done.returncode == 0


def _diff_names(repo: Path, base: str) -> list[str] | None:
    """Файлы диффа ветки от точки ветвления; None — git не отработал."""
    done = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", f"{base}...HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return None
    return [f for f in done.stdout.splitlines() if f]


def touches_code(files: Sequence[str], rules: review.Rules) -> bool:
    if rules.code_paths is not None:
        return any(rules.code_paths.search(f) for f in files)
    return any(not review.is_artifact(f, rules) for f in files)


def touches_work(files: Sequence[str], rules: review.Rules) -> bool:
    """Работа по карточке: файлы вне артефактов цикла, файла очереди и политики проекта."""
    cycle = rules.cycle
    managed = {POLICY_FILE, cycle.queue_file if cycle is not None else ""} - {""}
    return any(not review.is_artifact(f, rules) and f not in managed for f in files)


def code_committed(repo: Path, rules: review.Rules, base: str) -> bool:
    """Ветка содержит коммиты кода сверх базы (код зависимостей в базу не входит).

    Дифф считается от точки ветвления: код, добавленный в базу после ветвления,
    не считается кодом карточки.
    """
    files = _diff_names(repo, base)
    return files is not None and touches_code(files, rules)


def work_committed(repo: Path, rules: review.Rules, base: str) -> bool:
    """Ветка содержит коммиты работы сверх базы: файлы вне артефактов цикла.

    Документная карточка (ARCHITECTURE.md, docs/domain/…) проходит цикл наравне
    с карточкой кода. Дифф, как и у code_committed, — от точки ветвления.
    """
    files = _diff_names(repo, base)
    return files is not None and touches_work(files, rules)


def acceptance_chain(repo: Path, card: str, rules: review.Rules, pol: Policy) -> list[str]:
    """Цепочка приёмки: невлитые транзитивные зависимости плюс сама карточка, в порядке зависимостей.

    Влитая зависимость определяется по отсутствию её ветки (приёмка удаляет ветку).
    """
    chain: list[str] = []
    visiting: set[str] = set()

    def visit(c: str) -> None:
        if c in chain:
            return
        if c in visiting:
            raise SystemExit(f"циклическая зависимость карточек: {c}")
        visiting.add(c)
        for d in deps(repo, c, rules):
            if branch_exists(repo, branch_of(d, pol)):
                visit(d)
        visiting.discard(c)
        chain.append(c)

    visit(card)
    return chain


def dependents(repo: Path, card: str, rules: review.Rules, pol: Policy) -> list[str]:
    """Карточки с веткой, транзитивно зависящие от данной (суффикс цепочки при возврате)."""
    found: list[str] = []
    for other in card_ids(repo, rules).values():
        if other == card:
            continue
        closure: set[str] = set()
        stack = deps(repo, other, rules)
        while stack:
            d = stack.pop()
            if d in closure:
                continue
            closure.add(d)
            stack.extend(deps(repo, d, rules))
        if card in closure and branch_exists(repo, branch_of(other, pol)):
            found.append(other)
    return sorted(found, key=_natural)


def canonical(repo: Path, card: str, rules: review.Rules) -> str:
    """Номер карточки в написании заголовка; неизвестный номер возвращается как есть."""
    return card_ids(repo, rules).get(card.casefold(), card)


def worktree_of(card: str, pol: Policy) -> Path:
    """Каталог рабочего дерева карточки: [worker] worktree, <ID> — номер строчными."""
    return pol.root / pol.worker_worktree.replace(PLACEHOLDER, card.lower())
