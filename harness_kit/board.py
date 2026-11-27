"""Доска владельца: cycle show <ID> и cycle queue. Только читают, ничего не меняют.

Код и артефакты карточки лежат в её рабочем дереве (ветка из [branches] worker,
например card/<ID>). Обе команды запускаются из основного каталога и сами находят
это дерево, поэтому вывод одинаков в любом проекте.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from harness_kit import chains, cycle, questions, review
from harness_kit.policy import Policy, git_dir

card_ids = chains.card_ids
_natural = chains._natural

PLACEHOLDER = "<ID>"
WAITS_HOLD = "на приёмке, приёмку надо закончить"
EMPTY_QUEUE = "Карточек, которые ждут владельца, нет."
ASKED = "Ответьте на вопросы"
DECIDING = "Ждут решения"
AUTO_WAIT = "Авто: ждут проверки"
AUTO_OWNER = "Авто: ждут владельца"


@dataclass(frozen=True)
class Tree:
    """Рабочее дерево карточки."""

    path: Path
    branch: str  # имя ветки без refs/heads/; пусто — основной каталог


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else ""


def _worktrees(repo: Path) -> list[Tree]:
    """Рабочие деревья с веткой из git worktree list --porcelain."""
    trees: list[Tree] = []
    for block in _git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        branch = fields.get("branch", "")
        if "worktree" in fields and branch.startswith("refs/heads/"):
            trees.append(Tree(Path(fields["worktree"]), branch.removeprefix("refs/heads/")))
    return trees


def _branch_pattern(worker: str) -> re.Pattern[str]:
    before, _, after = worker.partition(PLACEHOLDER)
    return re.compile(rf"{re.escape(before)}(.+){re.escape(after)}", re.IGNORECASE)


def card_trees(repo: Path, rules: review.Rules, pol: Policy) -> dict[str, Tree]:
    """Карточки, у которых есть рабочее дерево: номер → дерево.

    Без <ID> в имени ветки воркера все карточки живут в основном каталоге: в работе
    те, у кого там есть спека или план.
    """
    ids = card_ids(repo, rules)
    if PLACEHOLDER not in pol.worker_branch:
        cyc = cycle._cycle(rules)
        started = (card for card in ids.values() if any((repo / rel).exists() for rel in cyc.rel_paths(card)))
        return {card: Tree(repo, "") for card in started}
    pattern = _branch_pattern(pol.worker_branch)
    trees: dict[str, Tree] = {}
    for tree in _worktrees(repo):
        found = pattern.fullmatch(tree.branch)
        card = ids.get(found.group(1).casefold()) if found else None
        if card is not None:
            trees[card] = tree
    return trees


def _title(text: str, rules: review.Rules) -> str:
    return text.splitlines()[0][len(rules.card_start) :].strip()


def _where(repo: Path, card: str, tree: Tree | None, pol: Policy) -> str:
    if PLACEHOLDER not in pol.worker_branch:
        return "Рабочее дерево: основной каталог"
    if tree is None:
        branch = pol.worker_branch.replace(PLACEHOLDER, card.lower())
        return f"Рабочее дерево: нет (ветка {branch} не найдена)"
    return f"Рабочее дерево: {os.path.relpath(tree.path.resolve(), repo.resolve())} (ветка {tree.branch})"


def _criteria(path: Path, rel: str) -> str:
    if not path.is_file():
        return "Критерии приёмки: спеки нет"
    body = questions.section(path.read_text(encoding="utf-8"), "Критерии приёмки")
    if body is None:
        return f"Критерии приёмки: раздела нет в {rel}"
    return f"Критерии приёмки ({rel}):\n{body}"


def _asked(tree: Path, card: str, rules: review.Rules) -> tuple[questions.Question, ...]:
    """Открытые вопросы закоммиченной спеки: та же спека, по которой считается стадия."""
    spec = review.head_bytes(tree, cycle._cycle(rules).rel_path(card, "spec.md"))
    return questions.open_questions(spec.decode("utf-8", "replace")) if spec is not None else ()


def _questions(tree: Path, card: str, rules: review.Rules, rel: str) -> str:
    found = _asked(tree, card, rules)
    return f"Вопросы владельцу ({rel}):\n{questions.render(card, found)}" if found else "Вопросы владельцу: нет"


def _blocker(tree: Path, card: str, rules: review.Rules) -> str:
    found = cycle.blocker(tree, card, rules)
    rel = cycle._cycle(rules).rel_path(card, cycle.BLOCKER_FILE)
    return f"Блокер ({rel}):\n{questions.render(card, found)}" if found else "Блокер: нет"


def _summary(path: Path, rel: str) -> str:
    if not path.is_file():
        return "Сводка: report.md нет"
    return f"Сводка ({rel}):\n{path.read_text(encoding='utf-8').strip()}"


def _listing(title: str, output: str) -> str:
    output = output.rstrip()
    return f"{title}:\n{output}" if output else f"{title}: нет"


def _last_verdict(tree: Path, card: str) -> str:
    """Последний вердикт по карточке из истории ревью дерева; дифф с тех пор мог измениться."""
    folder = git_dir(tree) / "review"
    past = [h for h in review.history(folder) if card in h.get("cards", [])] if folder.is_dir() else []
    if not past:
        return "Ревью: нет"
    return f"Ревью: нет для текущего диффа; последнее — {past[-1].get('verdict')} ({past[-1].get('ts', '?')})"


def _review(tree: Path, card: str) -> str:
    record = review.read_record(review.verdict_path(tree)) if review.staged_files(tree) else None
    if record is None or card not in record.get("cards", []):
        return _last_verdict(tree, card)
    line = f"Ревью: {record.get('verdict')} ({record.get('ts', '?')})"
    fixes = "; ".join(str(item) for item in record.get("fixes", []))
    return f"{line}: {fixes}" if fixes else line


def show(repo: Path, card: str, rules: review.Rules, pol: Policy) -> str:
    """Что сделано по карточке и чего она ждёт: стадия, критерии спеки, сводка, файлы, ревью."""
    text = cycle._card(repo, card, rules)
    cyc = cycle._cycle(rules)
    tree = card_trees(repo, rules, pol).get(card)
    path = tree.path if tree is not None else repo
    spec_rel, report_rel = cyc.rel_path(card, "spec.md"), cyc.rel_path(card, "report.md")
    chain = chains.acceptance_chain(repo, card, rules, pol)
    depend = chains.dependents(repo, card, rules, pol)
    base = chains.base_of(path, card, rules, pol)
    head = f"{_title(text, rules)}\n{_where(repo, card, tree, pol)}"
    if len(chain) > 1:
        head += f"\nЦепочка приёмки: {' → '.join(chain)}"
    if depend:
        head += f"\nПостроены на ней: {', '.join(depend)}"
    head += f"\nБаза ветки: {base}\n{cycle.status(path, card, rules, pol)}"
    request = pol.requested_cards().get(card)
    acceptance = review.read_record(review.acceptance_path(repo, card))
    auto = "Авто: " + ("включён" if rules.cycle is not None and rules.cycle.auto else "выключен")
    if request is not None:
        auto += f"; заявка {request.get('stage')}, попытка {request.get('attempt', 1)}"
    if acceptance is not None:
        auto += (
            f"; принята {acceptance.get('accepted_at')}"
            f" (merge {str(acceptance.get('merge_sha'))[:12]})"
        )
    head += f"\n{auto}"
    parts = [
        head,
        _criteria(path / spec_rel, spec_rel),
        _questions(path, card, rules, spec_rel),
        _blocker(path, card, rules),
        _summary(path / report_rel, report_rel),
        _listing(f"Коммиты ветки сверх {pol.main_branch}", _git(path, "log", "--oneline", f"{pol.main_branch}..HEAD")),
        _listing("Изменения в индексе", _git(path, "diff", "--cached", "--stat")),
        _review(path, card),
    ]
    return "\n\n".join(parts)


def _owner_questions(tree: Path, card: str, rules: review.Rules, waits: str) -> tuple[questions.Question, ...]:
    """Вопросы, которые карточка задаёт владельцу на этой стадии: спеки или блокера."""
    if waits == cycle.WAITS_ANSWERS:
        return _asked(tree, card, rules)
    return cycle.blocker(tree, card, rules) if waits == cycle.WAITS_BLOCKER else ()


def _block(repo: Path, tree: Path, card: str, rules: review.Rules, waits: str, pol: Policy) -> tuple[str, bool]:
    """Карточка в очереди и признак «есть вопросы».

    Вопросы спеки и блокера выводятся сразу с вариантами и строкой ответа; остальное — строкой стадии.
    """
    head = f"{_title(cycle._card(repo, card, rules), rules)}\n  ждёт: {waits}\n  "
    found = _owner_questions(tree, card, rules, waits)
    if found:
        return head + questions.render(card, found).replace("\n", "\n  "), True
    body = cycle.status(tree, card, rules, pol)
    if waits == cycle.WAITS_BLOCKER:
        body += "\n" + _blocker_note(tree, card, rules)
    return head + body.replace("\n", "\n  "), False


def _blocker_note(tree: Path, card: str, rules: review.Rules) -> str:
    rel = cycle._cycle(rules).rel_path(card, cycle.BLOCKER_FILE)
    if (tree / rel).is_file():
        return f"Блокер: открытых вопросов в {rel} нет."
    return f"Блокер не описан: нет {rel}."


def _layout(
    auto_wait: list[str], auto_owner: list[str], asked: list[str], deciding: list[str], working: list[str]
) -> str:
    groups = [
        (AUTO_WAIT, auto_wait),
        (AUTO_OWNER, auto_owner),
        (ASKED, asked),
        (DECIDING, deciding),
    ]
    blocks = [f"{name}:\n\n" + "\n\n".join(items) for name, items in groups if items]
    tail = [f"В работе у воркера: {', '.join(working)}"] if working else []
    return "\n\n".join((blocks or [EMPTY_QUEUE]) + tail)


def chain_view(repo: Path, card: str, rules: review.Rules, pol: Policy) -> str:
    """Цепочка приёмки карточки: готовность, свежесть баз, команда слияния. Только читает."""
    chain = chains.acceptance_chain(repo, card, rules, pol)
    trees = card_trees(repo, rules, pol)
    held = {c.casefold() for c in pol.held_cards()}
    requests = pol.requested_cards()
    lines = [f"Цепочка приёмки {card}: {' → '.join(chain)}"]
    all_ready = True
    for c in chain:
        tree = trees.get(c)
        path = tree.path if tree is not None else repo
        # Отметку ставит сам владелец до приёмки: она помечает строку, но готовность решает стадия.
        mark = ", на приёмке у владельца" if c.casefold() in held else ""
        st = cycle.stage(path, c, rules, pol)
        acceptable = cycle.ready(path, c, rules, pol)
        base = chains.base_of(path, c, rules, pol)
        if base == pol.main_branch:
            base_note = "база main"
        elif chains.fresh(repo, base, chains.branch_of(c, pol)):
            base_note = f"база {base} актуальна"
        else:
            base_note = f"база {base} устарела: нужно слияние базы"
        request = requests.get(c)
        if request is not None:
            lines.append(f"{c}: ждёт авто-приёмки ({request.get('stage')}){mark}, {base_note}")
            continue
        if acceptable:
            lines.append(f"{c}: готова{mark}, {base_note}")
        else:
            lines.append(f"{c}: не готова{mark}: {st.line}")
            all_ready = False
    depend = chains.dependents(repo, chain[-1], rules, pol)
    if depend:
        lines.append(f"Построены на ней: {', '.join(depend)}")
    auto = rules.cycle is not None and rules.cycle.auto
    if auto and requests:
        lines.append("Слияние: авто после проверки")
    elif all_ready:
        branch = chains.branch_of(chain[-1], pol)
        lines.append(f"Слияние: harness-kit cycle accept-chain {chain[-1]} (git merge --no-ff {branch})")
    else:
        lines.append("принимать нельзя: цепочка не готова")
    return "\n".join(lines)


def _chain_groups(deciding: list[tuple[str, str, bool]], repo: Path, rules: review.Rules, pol: Policy) -> list[str]:
    """Блоки «Ждут решения»: цепочки — группой с подсказкой, одиночные и на приёмке — по одной."""
    groups: list[list[tuple[str, str, list[str]]]] = []
    solo: list[str] = []
    for card, block, held in deciding:
        if held:
            solo.append(block)
            continue
        chain = chains.acceptance_chain(repo, card, rules, pol)
        # Пересечение симметрично: номера могут расти не вдоль цепочки (L-20 → L-3).
        for group in groups:
            if any(c in chain or card in member_chain for c, _, member_chain in group):
                group.append((card, block, chain))
                break
        else:
            groups.append([(card, block, chain)])
    out: list[str] = []
    for group in groups:
        if len(group) == 1:
            out.append(group[0][1])
            continue
        # Tip — член с самой длинной цепочкой; её порядок и есть порядок зависимостей.
        tip = max(group, key=lambda item: len(item[2]))
        cards = {c for c, _, _ in group}
        names = [c for c in tip[2] if c in cards]
        # Siblings не входят в цепочку tip-члена: их блоки терять нельзя.
        names += [c for c in sorted(cards, key=_natural) if c not in names]
        blocks = {c: block for c, block, _ in group}
        header = f"Цепочка: {' → '.join(names)} — принять всю: прими {names[-1]}"
        out.append(header + "\n\n" + "\n\n".join(blocks[c] for c in names))
    return out + solo


def queue(repo: Path, rules: review.Rules, pol: Policy) -> str:
    """Вопросы владельцу, затем карточки на решение (цепочками), затем строка карточек у воркера."""
    ids = card_ids(repo, rules)
    held = {ids[c.casefold()] for c in pol.held_cards() if c.casefold() in ids}
    held_records = pol.held_cards()
    requests = pol.requested_cards()
    trees = card_trees(repo, rules, pol)
    auto_wait: list[str] = []
    auto_owner: list[str] = []
    asked: list[str] = []
    deciding: list[tuple[str, str, bool]] = []
    working: list[str] = []
    for card in sorted(set(trees) | held | set(requests), key=_natural):
        path = trees[card].path if card in trees else repo
        if card in requests:
            request = requests[card]
            block = (
                f"{_title(cycle._card(repo, card, rules), rules)}\n"
                f"  авто: заявка {request.get('stage')}, попытка {request.get('attempt', 1)}\n  "
                + cycle.status(path, card, rules, pol).replace("\n", "\n  ")
            )
            auto_wait.append(block)
            continue
        is_held = card in held
        if is_held and str(held_records.get(card, {}).get("note", "")).startswith("авто"):
            block, _ = _block(repo, path, card, rules, WAITS_HOLD, pol)
            auto_owner.append(block)
            continue
        waits = WAITS_HOLD if is_held else cycle.stage(path, card, rules, pol).waits
        if not waits:
            working.append(card)
            continue
        block, asks = _block(repo, path, card, rules, waits, pol)
        if asks:
            asked.append(block)
        else:
            deciding.append((card, block, is_held))
    return _layout(auto_wait, auto_owner, asked, _chain_groups(deciding, repo, rules, pol), working)
