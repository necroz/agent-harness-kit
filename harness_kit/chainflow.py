"""Разработка и приёмка цепочки карточек: cycle start и cycle accept-chain.

Команды работают с ветками карточек и рабочими деревьями. Читают политику
проекта и правила ревью; пишут только приёмку и отметки через cycle.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from harness_kit import board, chains, claims, cycle, gates, review
from harness_kit.policy import Policy


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


def _dirty(repo: Path, *, untracked: bool = True) -> str:
    """Незакоммиченные изменения; untracked=False — только отслеживаемые файлы."""
    args = ["status", "--porcelain"]
    if not untracked:
        args.append("--untracked-files=no")
    return _git(repo, *args).stdout.strip()


def _main_checkout(repo: Path, pol: Policy, command: str, *, clean: bool = False) -> None:
    if repo.resolve() != pol.root.resolve():
        raise SystemExit(f"{command}: запускайте из основного каталога")
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != pol.main_branch:
        raise SystemExit(
            f"{command}: основной каталог должен стоять на {pol.main_branch}, сейчас {branch or 'отсоединён'}"
        )
    dirty = _dirty(repo, untracked=False) if clean else ""
    if dirty:
        raise SystemExit(f"{command}: основной каталог грязный:\n{dirty}")


def _worktree_branch(pol: Policy, command: str) -> None:
    if chains.PLACEHOLDER not in pol.worker_branch:
        raise SystemExit(f"{command}: в [branches] worker нет {chains.PLACEHOLDER}: нужны отдельные ветки карточек")


def _overlap(repo: Path, card: str, chain: list[str], rules: review.Rules, pol: Policy) -> list[str]:
    """Пересечения файлов карточки с карточками в работе вне её цепочки."""
    if not pol.overlap_check:
        return []
    own = set(review.card_files(cycle._card(repo, card, rules), rules))
    found: list[str] = []
    for other, tree in board.card_trees(repo, rules, pol).items():
        if other == card or other in chain:
            continue
        text = review.card_text(tree.path, other, rules) or review.card_text(repo, other, rules) or ""
        shared = own & set(review.card_files(text, rules))
        if shared:
            found.append(f"{other}: {', '.join(sorted(shared))}")
    return found


def start(repo: Path, card: str, rules: review.Rules, pol: Policy) -> str:
    """Создать ветку и рабочее дерево карточки от базы цепочки."""
    _worktree_branch(pol, "cycle start")
    _main_checkout(repo, pol, "cycle start")
    card = chains.canonical(repo, card, rules)
    cycle._card(repo, card, rules)
    branch = chains.branch_of(card, pol)
    if chains.branch_exists(repo, branch):
        raise SystemExit(f"{card}: ветка {branch} уже есть")
    path = chains.worktree_of(card, pol)
    if path.exists():
        raise SystemExit(f"{card}: рабочее дерево {path} уже есть")
    base = chains.base_of(repo, card, rules, pol)
    chain = chains.acceptance_chain(repo, card, rules, pol)
    missing = [dep for dep in chain[:-1] if not chains.fresh(repo, chains.branch_of(dep, pol), base)]
    if missing:
        raise SystemExit(
            f"{card}: база {base} не содержит: {', '.join(missing)}; влейте их ветки в базу или возьмите другую базу"
        )
    overlap = _overlap(repo, card, chain, rules, pol)
    if overlap:
        raise SystemExit(f"{card}: файлы пересекаются с карточками в работе: {'; '.join(overlap)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    done = _git(repo, "worktree", "add", str(path), "-b", branch, base)
    if done.returncode != 0:
        raise SystemExit(f"{card}: worktree не создан: {done.stderr.strip()[-300:]}")
    shown = path.relative_to(repo) if path.is_relative_to(repo) else path
    return f"{card}: рабочее дерево {shown} (ветка {branch}, база {base})\nДальше: harness-kit cycle draft {card}"


@dataclass(frozen=True)
class _Card:
    """Карточка цепочки: номер, рабочее дерево, ветка."""

    card: str
    tree: Path
    branch: str


def _plan(repo: Path, card: str, rules: review.Rules, pol: Policy) -> list[_Card]:
    trees = board.card_trees(repo, rules, pol)
    plan: list[_Card] = []
    for c in chains.acceptance_chain(repo, card, rules, pol):
        tree = trees.get(c)
        if tree is None:
            raise SystemExit(f"{c}: нет рабочего дерева карточки")
        if not cycle.ready(tree.path, c, rules, pol):
            st = cycle.stage(tree.path, c, rules, pol)
            raise SystemExit(f"принимать нельзя: {c}: {st.line}")
        dirty = _dirty(tree.path)
        if dirty:
            raise SystemExit(f"{c}: незакоммиченные изменения:\n{dirty}")
        plan.append(_Card(c, tree.path, chains.branch_of(c, pol)))
    return plan


def _refresh(repo: Path, plan: list[_Card], rules: review.Rules, pol: Policy) -> list[str]:
    """Влить ветки зависимостей в карточки с устаревшей базой."""
    lines: list[str] = []
    for item in plan:
        base = chains.base_of(item.tree, item.card, rules, pol)
        if base == pol.main_branch or chains.fresh(repo, base, item.branch):
            continue
        done = _git(item.tree, "merge", base, "--no-edit")
        if done.returncode != 0:
            _git(item.tree, "merge", "--abort")
            raise SystemExit(f"{item.card}: база {base} не влилась: {done.stderr.strip()[-300:]}")
        lines.append(f"{item.card}: база {base} обновлена")
    return lines


def _cleanup(repo: Path, plan: list[_Card]) -> set[str]:
    """Удалить рабочие деревья и ветки; вернуть номера карточек с ошибкой."""
    failed: set[str] = set()
    for item in plan:
        removed = _git(repo, "worktree", "remove", str(item.tree))
        if removed.returncode != 0:
            failed.add(item.card)
            continue
        if _git(repo, "branch", "-d", item.branch).returncode != 0:
            failed.add(item.card)
    return failed


def _refuse_claimed(repo: Path, card: str, rules: review.Rules, pol: Policy) -> None:
    """Приёмка не начинается, пока карточку цепочки держит живая аренда воркера."""
    busy = claims.live_claims(repo)
    for item in chains.acceptance_chain(repo, card, rules, pol):
        held = busy.get(item)
        if held is not None:
            raise SystemExit(
                f"{item}: карточка занята воркером {held.session} с {held.heartbeat}; приёмка остановлена"
            )


def accept(repo: Path, card: str, rules: review.Rules, pol: Policy) -> str:
    """Принять цепочку: отметки, базы, спеки, слияние tip, гейты, удаление деревьев."""
    _worktree_branch(pol, "cycle accept-chain")
    _main_checkout(repo, pol, "cycle accept-chain", clean=True)
    card = chains.canonical(repo, card, rules)
    _refuse_claimed(repo, card, rules, pol)
    plan = _plan(repo, card, rules, pol)
    requests = pol.requested_cards()
    for item in plan:
        if item.card in requests:
            raise SystemExit(f"{item.card}: ждёт авто-приёмки")
    chain = [item.card for item in plan]
    tip = plan[-1]
    lines = [f"Цепочка приёмки: {' → '.join(chain)}"]
    cycle.hold(repo, chain, rules)
    try:
        lines += _refresh(repo, plan, rules, pol)
        missing = [item.card for item in plan[:-1] if not chains.fresh(repo, item.branch, tip.branch)]
        if missing:
            raise SystemExit(f"{tip.card}: ветка не содержит: {', '.join(missing)}; цепочка ветвится")
        for item in plan:
            lines += cycle.approve(item.tree, [item.card], rules)
        merged = _git(repo, "merge", "--no-ff", tip.branch)
        if merged.returncode != 0:
            _git(repo, "merge", "--abort")
            raise SystemExit(f"{card}: слияние не прошло: {merged.stderr.strip()[-300:]}")
    except BaseException:
        cycle.release(repo, chain, rules)
        raise
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    lines.append(f"Слияние: {tip.branch} → {pol.main_branch} ({sha[:12]})")
    if pol.allows("gates"):
        logs = pol.harness_dir / "accept" / review.safe_name(card) / "gates"
        failed = gates.run_all(repo, pol, logs)
        if failed:
            raise SystemExit(f"{card}: гейты красные: {', '.join(failed)}; отметки и рабочие деревья оставлены")
    failed = _cleanup(repo, plan)
    released = [item.card for item in plan if item.card not in failed]
    cycle.release(repo, released, rules)
    for item in plan:
        if item.card in failed:
            lines.append(f"{item.card}: отметка оставлена, дерево или ветка не удалены")
    lines.append(f"Удалено деревьев и веток: {len(released)} из {len(plan)}")
    return "\n".join(lines)
