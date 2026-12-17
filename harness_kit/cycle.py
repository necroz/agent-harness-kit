"""Черновик, приёмка и статус цикла ([cycle] harness.toml)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from string import Template

from harness_kit import chains, questions, review
from harness_kit.policy import Policy, git_dir

KIT = Path(__file__).resolve().parents[1]


def _cycle(rules: review.Rules) -> review.Cycle:
    if rules.cycle is None:
        raise SystemExit("цикл не включён: добавьте [cycle] в harness.toml")
    return rules.cycle


def _card(repo: Path, card: str, rules: review.Rules) -> str:
    text = review.card_text(repo, card, rules)
    if text is None:
        raise SystemExit(f"карточка {card} не найдена ({rules.cards_glob})")
    return text


def _template(name: str, **values: str) -> str:
    text = (KIT / "templates" / "cycle" / name).read_text(encoding="utf-8")
    return Template(text).safe_substitute(values)


def _scaffold(card: str, text: str, files: Sequence[str], skill: str) -> dict[str, str]:
    listing = "\n".join(f"- `{path}`" for path in files) or "- "
    quality = f"## Качество кода\n- Загрузите скилл `{skill}` перед правкой кода и следуйте ему.\n\n" if skill else ""
    return {
        "spec": _template("spec.md", card=card, card_text=text.strip(), files=listing),
        "plan": _template("plan.md", card=card, card_text=text.strip(), files=listing, quality=quality),
    }


def _prompt(card: str, text: str, files: Sequence[str], skill: str) -> str:
    listing = "\n".join(f"- {path}" for path in files) or "- не указаны"
    plan = (
        "План: заголовок, шаги, файлы, тесты, раздел «Качество кода» с текстом"
        f" «Загрузите скилл {skill} перед правкой кода и следуйте ему», риски и откат.\n\n"
        if skill
        else "План: заголовок, шаги, файлы, тесты, риски и откат.\n\n"
    )
    return (
        f"Ты — проектировщик. Подготовь спеку и план для карточки {card}.\n"
        "Читай репозиторий, но не меняй файлы. Не читай секреты.\n"
        'Верни ТОЛЬКО JSON: {"spec": "...", "plan": "..."}.\n'
        "Спека: заголовок, критерии приёмки, ограничения, вне рамок, открытые вопросы.\n"
        "Открытый вопрос: «1. **Вопрос.** Контекст.», варианты — вложенные пункты «- а) …»,"
        " у рекомендуемого — «**Рекомендую:**». Нет вопросов — «Нет.».\n"
        f"{plan}"
        f"Карточка:\n{text.strip()}\n\nФайлы карточки:\n{listing}\n"
    )


def _extract(output: str) -> dict[str, str]:
    try:
        payload = json.loads(review.extract_json(output))
    except ValueError as exc:
        raise SystemExit(f"ответ генератора не JSON: {exc}; хвост: {output.strip()[-300:]}") from None
    if not isinstance(payload, dict):
        raise SystemExit("ответ генератора: нужен объект JSON")
    spec, plan = payload.get("spec"), payload.get("plan")
    if not isinstance(spec, str) or not spec.strip() or not isinstance(plan, str) or not plan.strip():
        raise SystemExit("ответ генератора: нужны непустые строки spec и plan")
    return {
        "spec": spec if spec.endswith("\n") else spec + "\n",
        "plan": plan if plan.endswith("\n") else plan + "\n",
    }


SENSITIVE = ("harness", "review", "hooks")


def _tree_digest(path: Path) -> str:
    if not path.exists():
        return ""
    digest = hashlib.sha256()
    for item in sorted(path.rglob("*")):
        if item.is_file():
            digest.update(str(item.relative_to(path)).encode("utf-8", "surrogateescape"))
            digest.update(b"\0")
            digest.update(item.read_bytes())
    return digest.hexdigest()


def _snapshot(repo: Path) -> tuple[tuple[str, ...], bytes, bytes]:
    """Слепок того, что генератор не должен менять: .git, индекс и рабочее дерево."""
    dirs = tuple(_tree_digest(git_dir(repo) / name) for name in SENSITIVE)
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--ignored=matching", "-z"],
        capture_output=True,
        check=False,
    ).stdout
    diff = subprocess.run(["git", "-C", str(repo), "diff", "-z"], capture_output=True, check=False).stdout
    return dirs, status, diff


def _warn_extra(before: tuple[tuple[str, ...], bytes, bytes], after: tuple[tuple[str, ...], bytes, bytes]) -> None:
    if before != after:
        print("cycle: генератор изменил файлы вне каталога цикла (рабочее дерево или .git)", file=sys.stderr)


def _generate(
    repo: Path, card: str, text: str, files: Sequence[str], cycle: review.Cycle, skill: str
) -> dict[str, str]:
    try:
        done = subprocess.run(
            [*cycle.draft_command, _prompt(card, text, files, skill)],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=cycle.draft_timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"генератор не ответил за {cycle.draft_timeout_s} с") from None
    except OSError as exc:
        raise SystemExit(f"генератор не запустился: {exc}") from None
    if done.returncode != 0:
        raise SystemExit(f"генератор завершился с кодом {done.returncode}: {done.stderr.strip()[-300:]}")
    return _extract(done.stdout)


def _draft_tree(repo: Path, card: str, rules: review.Rules, pol: Policy | None) -> Path:
    """Где пишется черновик: дерево карточки, если оно есть, иначе сам репозиторий."""
    if pol is None or chains.PLACEHOLDER not in pol.worker_branch:
        return repo
    from harness_kit import board

    found = chains.card_ids(repo, rules).get(card.casefold(), card)
    tree = board.card_trees(repo, rules, pol).get(found)
    return repo if tree is None or tree.path.resolve() == repo.resolve() else tree.path


def draft(
    repo: Path, card: str, rules: review.Rules, *, force: bool = False, pol: Policy | None = None
) -> str:
    """Черновик spec.md и plan.md: генератором или каркасом из карточки.

    С веткой на карточку черновик пишется в дерево карточки, даже если команду
    запустили из основного каталога: каркас в корне остаётся неотслеженным и
    мешает слиянию результата.
    """
    cycle = _cycle(rules)
    repo = _draft_tree(repo, card, rules, pol)
    text = _card(repo, card, rules)
    files = review.card_files(text, rules)
    if not files:
        print(f"cycle: у карточки {card} пустое поле «{rules.files_label}»", file=sys.stderr)
    spec, plan = (repo / rel for rel in cycle.rel_paths(card))
    if not force and (spec.exists() or plan.exists()):
        existing = ", ".join(str(path) for path in (spec, plan) if path.exists())
        raise SystemExit(f"файлы уже есть (--force для перезаписи): {existing}")
    hint = "дальше: проверьте черновик, закоммитьте и попросите владельца принять"
    skill = rules.skills.build
    if cycle.draft_command:
        before = _snapshot(repo)
        content = _generate(repo, card, text, files, cycle, skill)
        _warn_extra(before, _snapshot(repo))
    else:
        content = _scaffold(card, text, files, skill)
        hint = "генератор не настроен, допишите вручную; затем закоммитьте и попросите владельца принять"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text(content["spec"], encoding="utf-8")
    plan.write_text(content["plan"], encoding="utf-8")
    return f"спека: {spec}\nплан: {plan}\n{hint}"


def _user_name(repo: Path) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "config", "user.name"],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.strip() or "owner"


def approve(repo: Path, cards: Sequence[str], rules: review.Rules, *, note: str = "") -> list[str]:
    """Принять spec.md и plan.md: записать хэши в .git/harness/approvals."""
    cycle = _cycle(rules)
    lines: list[str] = []
    for card in cards:
        text = _card(repo, card, rules)
        spec_rel, plan_rel = cycle.rel_paths(card)
        spec, plan = review.head_artifacts(repo, card, cycle)
        if spec is None or plan is None:
            missing = review.missing_artifacts(card, cycle, spec, plan)
            raise SystemExit(f"нет в HEAD: {missing}; закоммитьте спеку и план")
        if not review.clean_paths(repo, [spec_rel, plan_rel]):
            raise SystemExit(f"spec.md и plan.md для {card} не закоммичены: рабочее дерево изменено")
        record = {
            "card": card,
            "card_sha": review.card_sha(text, rules),
            "spec_sha": review.sha(spec),
            "plan_sha": review.sha(plan),
            "approved_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "by": _user_name(repo),
            "note": note,
        }
        review.write_record(review.approval_path(repo, card), record)
        review.rejection_path(repo, card).unlink(missing_ok=True)
        lines.append(f"{card}: принято ({spec_rel}, {plan_rel}; {record['spec_sha'][:12]}, {record['plan_sha'][:12]})")
    return lines


def approve_any(repo: Path, cards: Sequence[str], rules: review.Rules, pol: Policy, *, note: str = "") -> list[str]:
    """Принять spec.md и plan.md из рабочего дерева карточки; команда работает из основного каталога."""
    from harness_kit import board

    ids = chains.card_ids(repo, rules)
    trees = board.card_trees(repo, rules, pol)
    lines: list[str] = []
    for card in cards:
        canonical = ids.get(card.casefold(), card)
        if chains.PLACEHOLDER in pol.worker_branch:
            tree = trees.get(canonical)
            if tree is None:
                raise SystemExit(
                    f"нет рабочего дерева карточки {canonical}: выполните harness-kit cycle start {canonical}"
                )
            path = tree.path
        else:
            path = repo
        lines.extend(approve(path, [canonical], rules, note=note))
    return lines


def approve_auto(
    repo: Path, card: str, rules: review.Rules, *, verifier: Sequence[str], evidence: str, note: str = ""
) -> str:
    """Приёмка design приёмщиком: те же хэши, что у ручной приёмки, плюс mode и evidence."""
    cyc = _cycle(rules)
    text = _card(repo, card, rules)
    spec_rel, plan_rel = cyc.rel_paths(card)
    spec, plan = review.head_artifacts(repo, card, cyc)
    if spec is None or plan is None:
        missing = review.missing_artifacts(card, cyc, spec, plan)
        raise SystemExit(f"нет в HEAD: {missing}; закоммитьте спеку и план")
    if not review.clean_paths(repo, [spec_rel, plan_rel]):
        raise SystemExit(f"spec.md и plan.md для {card} не закоммичены: рабочее дерево изменено")
    record = {
        "card": card,
        "card_sha": review.card_sha(text, rules),
        "spec_sha": review.sha(spec),
        "plan_sha": review.sha(plan),
        "approved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "by": "verifier",
        "note": note,
        "mode": "auto",
        "verifier": {"command": list(verifier)},
        "evidence": evidence,
    }
    review.write_record(review.approval_path(repo, card), record)
    review.rejection_path(repo, card).unlink(missing_ok=True)
    return f"{card}: принято автоматически ({record['spec_sha'][:12]}, {record['plan_sha'][:12]})"


def reject_auto(
    repo: Path,
    card: str,
    reason: str,
    fixes: Sequence[str],
    stage: str,
    attempt: int,
    rules: review.Rules,
    *,
    verifier: Sequence[str] = (),
) -> str:
    """Отказ авто-приёмки. Приёмку design не снимает: спека и план остаются принятыми."""
    cyc = _cycle(rules)
    _card(repo, card, rules)
    spec, plan = review.head_artifacts(repo, card, cyc)
    record = {
        "card": card,
        "reason": reason,
        "stage": stage,
        "fixes": list(fixes),
        "attempt": attempt,
        "spec_sha": review.sha(spec) if spec is not None else None,
        "plan_sha": review.sha(plan) if plan is not None else None,
        "rejected_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": "auto",
        "verifier": {"command": list(verifier)},
    }
    review.write_record(review.rejection_path(repo, card), record)
    return f"{card}: отказ авто-приёмки записан"


def hold_auto(pol: Policy, card: str, note: str) -> str:
    """Отметка «на приёмке» от авто-контура: воркер карточку не трогает."""
    review.write_record(
        pol.holds_dir / f"{review.safe_name(card)}.json",
        {"card": card, "by": "harness-kit", "at": datetime.now(UTC).isoformat(timespec="seconds"), "note": note},
    )
    return f"{card}: на приёмке (авто)"


def hold(repo: Path, cards: Sequence[str], rules: review.Rules, *, note: str = "") -> list[str]:
    """Отметить карточки «на приёмке»: сторож не пускает к ним воркера до release."""
    _cycle(rules)
    for card in cards:
        _card(repo, card, rules)
    for card in cards:
        record = {
            "card": card,
            "by": _user_name(repo),
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "note": note,
        }
        review.write_record(review.hold_path(repo, card), record)
    return [f"{card}: на приёмке" for card in cards]


def release(repo: Path, cards: Sequence[str], rules: review.Rules) -> list[str]:
    """Снять отметку «на приёмке»: воркер снова может взять карточку."""
    _cycle(rules)
    lines = []
    for card in cards:
        path = review.hold_path(repo, card)
        lines.append(f"{card}: снята с приёмки" if path.exists() else f"{card}: не на приёмке")
        path.unlink(missing_ok=True)
    return lines


def reject(repo: Path, card: str, reason: str, rules: review.Rules) -> str:
    """Записать отказ владельца и снять прежнюю приёмку. Хэши отказа показывают, исправлены ли артефакты после него."""
    cycle = _cycle(rules)
    _card(repo, card, rules)
    reason = reason.strip()
    if not reason:
        raise SystemExit("нужна причина отказа")
    spec, plan = review.head_artifacts(repo, card, cycle)
    record = {
        "card": card,
        "reason": reason,
        "spec_sha": review.sha(spec) if spec is not None else None,
        "plan_sha": review.sha(plan) if plan is not None else None,
        "rejected_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    review.write_record(review.rejection_path(repo, card), record)
    review.approval_path(repo, card).unlink(missing_ok=True)
    return f"{card}: отказ записан"


# Что ждёт владельца на этой стадии. Пустая строка — ход за воркером.
WAITS_DESIGN = "приёмка спеки и плана"
WAITS_CODE = "приёмка кода"
WAITS_BLOCKER = "блокер, решение владельца"
WAITS_DECISION = "решение владельца: спека, план и код"
WAITS_ANSWERS = "ответы на вопросы"


@dataclass(frozen=True)
class Stage:
    line: str  # стадия и следующий шаг
    waits: str = ""  # WAITS_*; пусто — карточка у воркера


def _rejection_status(
    repo: Path, card: str, rules: review.Rules, base: str | None, rejection: dict[str, object], spec: bytes, plan: bytes
) -> Stage:
    reason = str(rejection.get("reason", "причина не указана"))
    raw_fixes = rejection.get("fixes", [])
    fixes = "; ".join(str(f) for f in raw_fixes if str(f).strip()) if isinstance(raw_fixes, list) else ""
    detail = f"{reason}. Правки: {fixes}" if fixes else reason
    label = "Design" if rejection.get("stage") == "design" else "Build"
    fixed_artifacts = "spec_sha" in rejection and (rejection.get("spec_sha"), rejection.get("plan_sha")) != (
        review.sha(spec),
        review.sha(plan),
    )
    fixed_work = _work_after(repo, rules, base, str(rejection.get("rejected_at", "")))
    fixed_report = _report_after(repo, _cycle(rules), card, base, str(rejection.get("rejected_at", "")))
    auto = rejection.get("mode") == "auto"
    if fixed_artifacts or fixed_work or fixed_report:
        if auto:
            return Stage(
                f"{card}: {label} — отказ авто-приёмки: {detail}. Правки закоммичены."
                f" Дальше: harness-kit cycle submit {card}"
            )
        return Stage(
            f"{card}: отказ владельца: {reason}. Правки закоммичены — ждёт решения владельца:"
            f" harness-kit cycle approve {card}",
            WAITS_DECISION,
        )
    if auto:
        return Stage(
            f"{card}: {label} — отказ авто-приёмки: {detail}."
            f" Исправьте и выполните harness-kit cycle submit {card}."
        )
    return Stage(f"{card}: Design — отказ владельца: {reason}. Исправьте спеку и план или код и закоммитьте правки.")


def _work_after(repo: Path, rules: review.Rules, base: str | None, since: str) -> bool:
    """Коммиты работы (файлы вне артефактов) позже момента отказа (committer date)."""
    if base is None or not since:
        return False
    done = subprocess.run(
        ["git", "-C", str(repo), "log", f"--since={since}", "--name-only", "--format=", f"{base}..HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return False
    return chains.touches_work([f for f in done.stdout.splitlines() if f], rules)


def _report_after(repo: Path, cyc: review.Cycle, card: str, base: str | None, since: str) -> bool:
    """Коммиты отчёта карточки позже момента отказа: документальная правка приёмщика."""
    if base is None or not since:
        return False
    done = subprocess.run(
        ["git", "-C", str(repo), "log", f"--since={since}", "--name-only", "--format=", f"{base}..HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return False
    report = cyc.rel_path(card, "report.md")
    return any(line == report for line in done.stdout.splitlines() if line)


def _review_status(repo: Path, card: str) -> Stage:
    """Стадия после приёмки. Читает тот же файл вердикта, что и commit-msg."""
    if not review.staged_files(repo):
        return Stage(f"{card}: Build — нет staged-изменений. Сделайте git add и вызовите ревьюера.")
    record = review.read_record(review.verdict_path(repo))
    if record is None:
        return Stage(f"{card}: Build — ревью нет для текущего диффа. После git add вызовите ревьюера.")
    if card not in record.get("cards", []):
        return Stage(f"{card}: Build — ревью текущего диффа не покрывает карточку. Вызовите ревьюера с её номером.")
    verdict = record.get("verdict")
    if verdict == "fix":
        detail = "; ".join(str(item) for item in record.get("fixes", [])) or "смотрите вердикт"
        return Stage(f"{card}: Build — ревью fix. Исправьте: {detail}")
    if verdict == "escalate":
        return Stage(f"{card}: Build — ревью escalate. Блокер, остановитесь.", WAITS_BLOCKER)
    return Stage(f"{card}: Test — дифф принят, можно коммитить.", WAITS_CODE)


def _before_owner(repo: Path, card: str, rules: review.Rules, spec: bytes, waiting: Stage) -> Stage:
    """Спека или готовый код ждут владельца. Открытые вопросы — первыми.

    Код в индексе требует ревью: без ревью или с fix карточка у воркера;
    escalate — блокер; approve — решение владельца.
    """
    if waiting.waits not in (WAITS_DESIGN, WAITS_DECISION):
        return waiting
    asked = questions.open_questions(spec.decode("utf-8", "replace"))
    if asked:
        return Stage(
            f"{card}: Design — вопросы владельцу ({len(asked)}). Дальше: ответ владельца"
            f" в разделе «{questions.ANSWERS}» спеки",
            WAITS_ANSWERS,
        )
    if not review.needs_review(repo, rules):
        return waiting
    reviewed = _review_status(repo, card)
    if reviewed.waits != WAITS_CODE:
        return reviewed
    if waiting.waits == WAITS_DECISION:
        return waiting
    return Stage(
        f"{card}: Design — ждёт владельца: спека, план и код с ревью approve. Дальше: harness-kit cycle approve {card}",
        WAITS_DECISION,
    )


def status(repo: Path, card: str, rules: review.Rules, pol: Policy | None = None) -> str:
    """Стадия цикла и следующий шаг; отметка «на приёмке» — первой строкой. Ничего не меняет.

    Причина ожидания main из заявки («wait») — первой строкой: контур пишет её, когда
    слияние невозможно, а владельцу нужна причина прямо в cycle status и cycle queue.
    """
    line = stage(repo, card, rules, pol).line
    request = review.read_record(review.request_path(repo, card))
    if request is not None:
        line = (
            f"{card}: авто-заявка {request.get('stage')}, попытка {request.get('attempt', 1)}"
            f" (проверит cycle auto)\n{line}"
        )
        waiting = str(request.get("wait", "")).strip()
        if waiting:
            line = f"{card}: ждёт: {waiting}\n{line}"
    path = review.hold_path(repo, card)
    if not path.exists():
        return line
    held = review.read_record(path) or {}
    note = str(held.get("note", "")).strip()
    suffix = f" — {note}" if note else ""
    return f"{card}: на приёмке у владельца с {held.get('at', '?')} ({held.get('by', '?')}){suffix}\n{line}"


BLOCKER_FILE = "blocker.md"


def ready(repo: Path, card: str, rules: review.Rules, pol: Policy) -> bool:
    """Карточка готова к приёмке цепочки: артефакты и код закоммичены, вопросов нет."""
    cyc = _cycle(rules)
    text = _card(repo, card, rules)
    spec, plan = review.head_artifacts(repo, card, cyc)
    if spec is None or plan is None:
        return False
    if not review.clean_paths(repo, cyc.rel_paths(card)):
        return False
    if questions.open_questions(spec.decode("utf-8", "replace")) or blocker(repo, card, rules):
        return False
    base = chains.base_of(repo, card, rules, pol)
    rejection = review.read_record(review.rejection_path(repo, card))
    if rejection is not None:
        fixed = _rejection_status(repo, card, rules, base, rejection, spec, plan)
        if fixed.waits != WAITS_DECISION:
            return False
    if not chains.work_committed(repo, rules, base):
        return False
    approval = review.read_record(review.approval_path(repo, card))
    return approval is None or review.approval_matches(approval, text, spec, plan, rules)


def blocker(repo: Path, card: str, rules: review.Rules) -> tuple[questions.Question, ...]:
    """Открытые вопросы блокера карточки (docs/cycle/<ID>/blocker.md рабочего дерева)."""
    path = repo / _cycle(rules).rel_path(card, BLOCKER_FILE)
    return questions.blocker_questions(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else ()


def stage(repo: Path, card: str, rules: review.Rules, pol: Policy | None = None) -> Stage:
    """Стадия карточки в рабочем дереве repo. Открытый блокер — первой строкой. Ничего не меняет."""
    found = _stage(repo, card, rules, pol)
    if rules.skills.build and ": Build —" in found.line:
        hint = f"{card}: Build — загрузите скилл {rules.skills.build} перед правкой кода."
        found = Stage(f"{found.line}\n{hint}", found.waits)
    asked = blocker(repo, card, rules)
    if not asked:
        return found
    rel = _cycle(rules).rel_path(card, BLOCKER_FILE)
    return Stage(
        f"{card}: блокер — вопросы владельцу ({len(asked)}) в {rel}."
        f" Дальше: ответ владельца в разделе «{questions.ANSWERS}» этого файла\n{found.line}",
        WAITS_BLOCKER,
    )


def _stage(repo: Path, card: str, rules: review.Rules, pol: Policy | None = None) -> Stage:
    cycle = _cycle(rules)
    text = _card(repo, card, rules)
    spec, plan = review.head_artifacts(repo, card, cycle)
    uncommitted = Stage(f"{card}: Design — спека или план не закоммичены. Закоммитьте их и повторите.")
    if spec is None or plan is None:
        if any((repo / rel).exists() for rel in cycle.rel_paths(card)):
            return uncommitted
        return Stage(f"{card}: Design — нет спеки или плана. Дальше: harness-kit cycle draft {card}")
    if not review.clean_paths(repo, cycle.rel_paths(card)):
        return uncommitted
    base = chains.base_of(repo, card, rules, pol) if pol is not None else None
    committed = base is not None and chains.work_committed(repo, rules, base) and not review.needs_review(repo, rules)
    rejection = review.read_record(review.rejection_path(repo, card))
    if rejection is not None:
        return _before_owner(repo, card, rules, spec, _rejection_status(repo, card, rules, base, rejection, spec, plan))
    approval = review.read_record(review.approval_path(repo, card))
    if approval is None:
        if committed:
            waiting = Stage(
                f"{card}: ждёт владельца: спека, план и код. Дальше: harness-kit cycle approve {card}",
                WAITS_DECISION,
            )
        else:
            waiting = Stage(f"{card}: Design — ждёт владельца. Дальше: harness-kit cycle approve {card}", WAITS_DESIGN)
        return _before_owner(repo, card, rules, spec, waiting)
    if not review.approval_matches(approval, text, spec, plan, rules):
        return Stage(f"{card}: Design — артефакты изменены после приёмки. Нужно повторное принятие.", WAITS_DESIGN)
    return _review_status(repo, card)
