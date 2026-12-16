"""Контекст одной карточки из её дерева и памяти основного проекта."""

from __future__ import annotations

import re
from pathlib import Path

from harness_kit import board, chains, cycle, memory, policy, questions, review, worker_queue

ENTRY = re.compile(r"^(?:#{1,6}\s+|[-*]\s+)?\d{4}-\d{2}-\d{2}\b", re.M)
LINK = re.compile(r"^- \[([^\]]+)\]\(")


def _latest(root: Path, name: str, card: str, rules: review.Rules) -> str:
    """Первая карточка в заголовке записи, без случайных упоминаний в теле."""
    for filename in (f"{name}.md", f"{name}.archive.md"):
        path = root / filename
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        end = len(text)
        for start in reversed(list(ENTRY.finditer(text))):
            line = text[start.start() : end].partition("\n")[0]
            match = rules.card_id.search(line)
            if match and match.group().casefold() == card.casefold():
                entry = text[start.start() : end].strip()
                number = text.count("\n", 0, start.start()) + 1
                excerpt = entry if len(entry) <= 1200 else entry[:800] + "\n[…]\n" + entry[-350:]
                return f"## {filename}:{number}\n{excerpt}"
            end = start.start()
    return ""


def render(repo: Path, card: str, rules: review.Rules, pol: policy.Policy) -> str:
    if repo.resolve() != pol.root.resolve() or not rules.cycle:
        raise SystemExit("cycle context: запускайте в основном каталоге проекта с [cycle]")
    card = chains.canonical(repo, card, rules)
    tree = board.card_trees(repo, rules, pol).get(card)
    root = tree.path if tree else repo
    source = review.card_source(root, card, rules)
    if not source:
        raise SystemExit(f"карточка {card} не найдена")
    path, _, text = source
    cyc = rules.cycle
    stage = worker_queue.stages(repo / cyc.queue_file, rules).get(card) if cyc.queue_file else None
    status = cycle.status(root, card, rules, pol) if tree else "Рабочего дерева карточки нет."
    parts = [f"# {card} · {stage or 'вне очереди'} · {root}\n{status}", review.block_rules(root, [card], rules)]
    parts.append(f"## {path}\n{text.strip()}")
    for name in ("spec.md", cycle.BLOCKER_FILE):
        rel = cyc.rel_path(card, name)
        if (root / rel).is_file():
            answers = questions.section((root / rel).read_text(encoding="utf-8"), questions.ANSWERS)
            if answers:
                parts.append(f"## {questions.ANSWERS} ({rel})\n{answers}")
    cfg = pol.raw.get("memory", {})
    notes = policy.resolve_path(pol.root, str(cfg.get("root", ".harness/memory")))
    for name in ("RUN_JOURNAL", "PROGRESS"):
        parts.append(_latest(notes, name, card, rules))
    context = "\n\n".join(part.strip() for part in parts if part)
    links = []
    for kind in memory.kinds_from(cfg).values():
        index = notes / kind.index
        if not index.is_file():
            continue
        for line in index.read_text(encoding="utf-8").splitlines():
            match = LINK.match(line)
            if match and re.search(rf"(?<![\w-]){re.escape(match[1])}(?!\w)", context):
                links.append(line)
    if links:
        context += f"\n\n## Ссылки из {notes}\n" + "\n".join(links)
    return context
