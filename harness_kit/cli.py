"""Командная строка набора: harness-kit <команда> …

guard --agent A                      хук PreToolUse: событие на stdin, запрет — JSON на stdout
review packet|verdict|run T-1 …      ревью коммита по карточке (verdict читает ответы JSON со stdin)
review check <файл сообщения>        хук commit-msg
cycle draft|status T-1               черновик spec.md и plan.md, стадия и следующий шаг ([cycle] в harness.toml)
cycle start T-1                      ветка и рабочее дерево карточки от базы цепочки
cycle context T-1                    карточка, правила блока, статус и память воркера
cycle reconcile                      расхождения этапов очереди с заявками и git (JSON, без записи)
cycle claim T-1 [--check]            аренда карточки: атомарный выбор воркера, для новой — ветка и дерево
cycle heartbeat|unclaim T-1          продлить или снять аренду; unclaim --force — владелец снимает чужую
cycle pause|wake                     пауза и пробуждение автозадач ZCode: событийный запуск воркера
cycle approve T-1 … | reject T-1 "причина"   приёмка и отказ: только владелец, агенту запрещает сторож
cycle hold|release T-1 …             отметка «на приёмке»: воркеру сторож не даёт трогать карточку
cycle show T-1 | queue               что сделано по карточке; какие карточки ждут владельца (только чтение)
cycle chain T-1                      цепочка приёмки карточки: готовность, базы, слияние (только чтение)
cycle accept-chain T-1               приёмка цепочки: отметки, базы, приёмки, слияние, гейты, удаление
cycle submit T-1 [--cancel]          заявка воркера на авто-приёмку
cycle auto [T-1] [--stage design|result] [--dry-run] [--drop] контур авто-приёмки: проверка, приёмка, слияние
gates                                хук pre-commit: команды [gates]
memory split|index|add <вид> [текст] память воркера ([memory] в harness.toml)
init --agent A [--level L] [--force] [--no-check]   подключить проект: harness.toml по фактам проекта, install, doctor
install --agent A [--model M]        поставить хуки git и агента, ревьюера, ссылку ~/.local/bin/harness-kit
doctor --agent A                     проверить установку
worker run --agent A                 прогон воркера: агент без интерфейса с HARNESS_ROLE=worker под замком ([worker])
worker install --agent A [--every 60m] | remove   таймер systemd, который запускает worker run
evals run --model M --reviewer-model M [--changed BASE] [--case ID …] [--baseline]   кейсы evals на живой модели
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from harness_kit import (
    agents,
    auto,
    board,
    bootstrap,
    chainflow,
    claims,
    cycle,
    gates,
    install,
    memory,
    policy,
    review,
    schedule,
    worker,
    worker_context,
)


def project_root() -> Path:
    """Корень репозитория текущего каталога (или сам каталог вне git)."""
    done = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    return Path(done.stdout.strip()) if done.returncode == 0 else Path.cwd()


def project_policy() -> policy.Policy:
    found = policy.find(project_root())
    if found is None:
        raise SystemExit(f"harness-kit: нет {policy.POLICY_FILE} в репозитории")
    return policy.load(found)


def project_rules() -> tuple[review.Rules, Path]:
    """Правила ревью и корень репозитория. Цикл считает пути от корня git, поэтому политика должна лежать там же."""
    pol, repo = project_policy(), project_root()
    rules = review.rules_from(pol)
    if rules.cycle is not None and pol.root.resolve() != repo.resolve():
        raise SystemExit(
            f"harness-kit: [cycle] требует {policy.POLICY_FILE} в корне репозитория git"
            f" (политика: {pol.root}, репозиторий: {repo})"
        )
    return rules, repo


def level_refused(rules: review.Rules, part: str, what: str) -> bool:
    """Часть выключена уровнем: сообщить и отказать."""
    if part in policy.level_parts(rules.level):
        return False
    print(f"уровень {rules.level}: {what}; поднимите project.level в {policy.POLICY_FILE}", file=sys.stderr)
    return True


def guard_command(args: argparse.Namespace) -> int:
    reason = agents.handle(sys.stdin.read(), os.environ, args.agent)
    if reason:
        print(agents.hook_output(reason))
    return 0


def review_command(args: argparse.Namespace) -> int:
    if args.action == "check" and not project_policy().allows("review"):
        return 0  # уровень выключил ревью: секцию [review] хук не читает
    rules, repo = project_rules()
    if args.action != "check" and level_refused(rules, "review", "ревью выключено"):
        return 2
    if args.action == "packet":
        print(review.write_packet(repo, args.items, rules))
        return 0
    if args.action == "check":
        problems = review.check(repo, Path(args.items[0]).read_text(encoding="utf-8"), rules)
        for problem in problems:
            print(f"review-gate: коммит отклонён — {problem}", file=sys.stderr)
        return 1 if problems else 0
    try:
        if args.action == "run":
            path = review.run_reviewer(repo, args.items, rules)
        else:
            path = review.write_verdict(repo, args.items, review.parse_review(sys.stdin.read(), rules))
    except ValueError as exc:
        print(f"ответы не приняты: {exc}", file=sys.stderr)
        return 2
    print(f"{json.loads(path.read_text(encoding='utf-8'))['verdict']}: {path}")
    return 0


def gates_command(args: argparse.Namespace) -> int:
    return gates.run(project_root(), project_policy(), fast_only=args.fast)


def memory_command(args: argparse.Namespace) -> int:
    found = policy.find(project_root())
    pol = policy.load(found) if found else None
    cfg = pol.raw.get("memory", {}) if pol else {}
    if args.root is not None:
        root = args.root
    elif pol is not None:
        root = policy.resolve_path(pol.root, str(cfg.get("root", ".harness/memory")))
    else:
        raise SystemExit(f"harness-kit: нет {policy.POLICY_FILE} в репозитории; укажите --root")
    out = memory.run(root, args.action, args.kind, args.title, memory.kinds_from(cfg))
    if out:
        print(out)
    return 0


def install_command(args: argparse.Namespace) -> int:
    for line in install.install(Path(args.project).resolve(), args.agent, model=args.model):
        print(line)
    return 0


def init_command(args: argparse.Namespace) -> int:
    lines, ok = bootstrap.init(
        Path(args.project).resolve(), args.agent, level=args.level, model=args.model, force=args.force, check=args.check
    )
    for line in lines:
        print(line)
    return 0 if ok else 1


def doctor_command(args: argparse.Namespace) -> int:
    checks = install.doctor(Path(args.project).resolve(), args.agent)
    for line in install.format_checks(checks):
        print(line)
    return 0 if all(ok is not False for ok, _ in checks) else 1


@dataclass(frozen=True)
class CycleAction:
    """Команда cycle: сколько слов после неё и что она печатает."""

    counts: Callable[[int], bool]
    need: str  # сообщение, если слов не столько
    run: Callable[[Path, argparse.Namespace, review.Rules], str]


ONE = (lambda n: n == 1, "нужна одна карточка")
SOME = (lambda n: n > 0, "нужен номер карточки")

CYCLE_ACTIONS = {
    "draft": CycleAction(
        *ONE, lambda repo, a, r: cycle.draft(repo, a.cards[0], r, force=a.force, pol=project_policy())
    ),
    "start": CycleAction(*ONE, lambda repo, a, r: chainflow.start(repo, a.cards[0], r, project_policy())),
    "status": CycleAction(*ONE, lambda repo, a, r: cycle.status(repo, a.cards[0], r, project_policy())),
    "show": CycleAction(*ONE, lambda repo, a, r: board.show(repo, a.cards[0], r, project_policy())),
    "chain": CycleAction(*ONE, lambda repo, a, r: board.chain_view(repo, a.cards[0], r, project_policy())),
    "accept-chain": CycleAction(*ONE, lambda repo, a, r: chainflow.accept(repo, a.cards[0], r, project_policy())),
    "context": CycleAction(*ONE, lambda repo, a, r: worker_context.render(repo, a.cards[0], r, project_policy())),
    "reconcile": CycleAction(
        lambda n: n == 0,
        "номер карточки не нужен",
        lambda repo, a, r: json.dumps(claims.reconcile(repo, r, project_policy()), ensure_ascii=False),
    ),
    "queue": CycleAction(
        lambda n: n == 0, "номер карточки не нужен", lambda repo, a, r: board.queue(repo, r, project_policy())
    ),
    "approve": CycleAction(
        *SOME,
        lambda repo, a, r: "\n".join(cycle.approve_any(repo, a.cards, r, project_policy(), note=a.note)),
    ),
    "reject": CycleAction(
        lambda n: n > 1,
        "нужна причина отказа",
        lambda repo, a, r: cycle.reject(repo, a.cards[0], " ".join(a.cards[1:]), r),
    ),
    "hold": CycleAction(*SOME, lambda repo, a, r: "\n".join(cycle.hold(repo, a.cards, r, note=a.note))),
    "release": CycleAction(*SOME, lambda repo, a, r: "\n".join(cycle.release(repo, a.cards, r))),
    "submit": CycleAction(
        *ONE,
        lambda repo, a, r: auto.submit(
            repo, a.cards[0], r, project_policy(), cancel=a.cancel, session=session_of(a)
        ),
    ),
    "auto": CycleAction(
        lambda n: n <= 1,
        "нужна одна карточка или ни одной",
        lambda repo, a, r: auto.command(
            repo, r, project_policy(), cards=a.cards, dry_run=a.dry_run, drop=a.drop, stage=a.stage
        ),
    ),
}


CLAIM_ACTIONS = ("next", "claim", "heartbeat", "unclaim")
SCHEDULE_ACTIONS = ("pause", "wake")
SESSION_ENV = ("ZCODE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "HARNESS_SESSION_ID")


def session_of(args: argparse.Namespace) -> str:
    """Сессия из --session или переменной окружения агента."""
    if args.session:
        return str(args.session)
    return next((os.environ[name] for name in SESSION_ENV if os.environ.get(name)), "")


def claim_command(args: argparse.Namespace, rules: review.Rules, repo: Path) -> int:
    """claim, heartbeat и unclaim: код 0 — взял, 2 — не подходит, переходи к следующей."""
    if args.action == "next":
        if args.cards or args.dry_run or args.force:
            raise SystemExit("cycle next: укажите сессию без номера карточки, для просмотра используйте --check")
        result = claims.claim_next(
            repo, rules, project_policy(), session=session_of(args), automation=args.automation, check=args.check
        )
        print(result.text)
        return result.code
    if len(args.cards) != 1:
        print(f"cycle {args.action}: нужна одна карточка", file=sys.stderr)
        return 2
    pol = project_policy()
    session = session_of(args)
    if args.action == "claim":
        result = claims.claim(
            repo,
            args.cards[0],
            rules,
            pol,
            session=session,
            automation=args.automation,
            check=args.check,
        )
    elif args.action == "heartbeat":
        result = claims.heartbeat(repo, args.cards[0], rules, pol, session=session)
    else:
        result = claims.unclaim(repo, args.cards[0], rules, pol, session=session, force=args.force)
    print(result.text)
    return result.code


def schedule_command(args: argparse.Namespace) -> int:
    """pause и wake: пауза и пробуждение автозадач ZCode."""
    pol = project_policy()
    if args.action == "pause":
        session = args.session or ("" if args.automation else session_of(args))
        result = schedule.pause(pol, session=session, automation=args.automation)
    else:
        result = schedule.wake(pol, count=args.count, session=args.session, dry_run=args.dry_run)
    print(result.text)
    return result.code


def cycle_command(args: argparse.Namespace) -> int:
    rules, repo = project_rules()
    if level_refused(rules, "cycle", "цикл выключен"):
        return 1 if args.action == "next" else 2
    if args.stage and args.action != "auto":
        raise SystemExit("--stage доступен только для cycle auto")
    if args.action in CLAIM_ACTIONS:
        return claim_command(args, rules, repo)
    if args.action in SCHEDULE_ACTIONS:
        return schedule_command(args)
    action = CYCLE_ACTIONS[args.action]
    if not action.counts(len(args.cards)):
        print(f"cycle {args.action}: {action.need}", file=sys.stderr)
        return 2
    print(action.run(repo, args, rules))
    return 0


def worker_command(args: argparse.Namespace) -> int:
    root = Path(args.project).resolve()
    if args.action != "remove" and args.agent is None:
        raise SystemExit(f"harness-kit: worker {args.action}: нужен --agent")
    if args.action == "run":
        code, message = worker.run(root, args.agent)
        print(message)
        return code
    if args.action == "install":
        lines = worker.install_timer(
            root, args.agent, args.every, unit_dir=worker.UNIT_DIR, systemctl=worker.systemctl_user
        )
    else:
        lines = worker.remove_timer(root, unit_dir=worker.UNIT_DIR, systemctl=worker.systemctl_user)
    print("\n".join(lines))
    return 0


def evals_command(args: argparse.Namespace) -> int:
    # модули evals грузим здесь: cli импортирует хук сторожа на каждый вызов инструмента
    from harness_kit import evalcase, evalchecks, evals

    kit = Path(__file__).resolve().parents[1]
    cases = evalcase.load_cases(kit / "evals" / "cases", evalchecks.PARAMS)
    changed = evalcase.changed_paths(kit, args.changed) if args.changed else None
    chosen = evalcase.select(cases, changed=changed, ids=args.case)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    settings = evalcase.Settings(
        kit=kit,
        out=policy.git_common_dir(kit).resolve() / "harness" / "evals" / stamp,
        model=args.model,
        reviewer_model=args.reviewer_model,
        jobs=args.jobs,
        keep=args.keep,
        timeout_s=args.timeout,
    )
    return evals.run(settings, chosen, baseline=args.baseline)


def positive_int(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("нужно целое число больше нуля")
    return value


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="harness-kit", description="Харнес агентной разработки")
    sub = root.add_subparsers(dest="command", required=True)
    guard = sub.add_parser("guard")
    guard.add_argument("--agent", choices=agents.KINDS, default="zcode")
    guard.set_defaults(run=guard_command)
    rev = sub.add_parser("review")
    rev.add_argument("action", choices=("packet", "verdict", "run", "check"))
    rev.add_argument("items", nargs="+")
    rev.set_defaults(run=review_command)
    cyc = sub.add_parser("cycle")
    cyc.add_argument("action", choices=tuple(CYCLE_ACTIONS) + CLAIM_ACTIONS + SCHEDULE_ACTIONS)
    cyc.add_argument("cards", nargs="*")
    cyc.add_argument("--stage", choices=("design", "result"), help="auto: только указанный этап")
    cyc.add_argument("--force", action="store_true")
    cyc.add_argument("--check", action="store_true", help="claim и next: только проверить, ничего не менять")
    cyc.add_argument("--session", default="", help="сессия воркера; по умолчанию ZCODE_SESSION_ID")
    cyc.add_argument("--automation", default="", help="id автозадачи воркера: аренда, пауза, пробуждение")
    cyc.add_argument("--count", type=positive_int, default=None, help="wake: сколько задач разбудить")
    cyc.add_argument("--note", default="")
    cyc.add_argument("--cancel", action="store_true")
    cyc.add_argument("--dry-run", action="store_true")
    cyc.add_argument("--drop", action="store_true")
    cyc.set_defaults(run=cycle_command)
    gate = sub.add_parser("gates")
    gate.add_argument("--fast", action="store_true", help="перед ревью: секреты и быстрые проверки")
    gate.set_defaults(run=gates_command)
    mem = sub.add_parser("memory")
    mem.add_argument("--root", type=Path)
    mem.add_argument("action", choices=("split", "index", "add"))
    mem.add_argument("kind", help="вид памяти: [memory.kinds] в harness.toml или decisions|questions")
    mem.add_argument("title", nargs="?", default="")
    mem.set_defaults(run=memory_command)
    for name, run in (("install", install_command), ("doctor", doctor_command)):
        cmd = sub.add_parser(name)
        cmd.add_argument("--agent", choices=agents.KINDS, required=True)
        cmd.add_argument("--project", default=".")
        if name == "install":
            cmd.add_argument("--model", help="модель ревьюера в формате агента")
        cmd.set_defaults(run=run)
    ini = sub.add_parser("init", help="подключить кит к проекту")
    ini.add_argument("--agent", choices=agents.KINDS, required=True)
    ini.add_argument("--level", choices=tuple(policy.LEVELS), default="standard")
    ini.add_argument("--project", default=".")
    ini.add_argument("--model", help="модель ревьюера в формате агента")
    ini.add_argument("--force", action="store_true", help="заменить harness.toml; старый файл — в .bak")
    ini.add_argument("--no-check", dest="check", action="store_false", help="не запускать найденные гейты")
    ini.set_defaults(run=init_command)
    wrk = sub.add_parser("worker", help="воркер кита: прогон агента с ролью worker")
    wrk.add_argument("action", choices=("run", "install", "remove"))
    wrk.add_argument("--agent", choices=agents.KINDS)
    wrk.add_argument("--project", default=".")
    wrk.add_argument("--every", default="60m", help="период таймера: 30m, 2h, 90min")
    wrk.set_defaults(run=worker_command)
    ev = sub.add_parser("evals", help="проверки поведения агента на живой модели")
    ev.add_argument("action", choices=("run",))
    ev.add_argument("--model", required=True, help="модель воркера и владельца в формате opencode")
    ev.add_argument("--reviewer-model", required=True, help="модель ревьюера в формате opencode")
    ev.add_argument("--changed", metavar="BASE", help="только кейсы, чьи пути изменены от BASE")
    ev.add_argument("--case", action="extend", nargs="+", default=[], metavar="ID", help="номера кейсов")
    ev.add_argument(
        "--baseline", action="store_true",
        help="три попытки на кейс (у кейса ревьюера одна, с k прогонами) и запись в evals/baseline.json",
    )
    ev.add_argument("--jobs", type=positive_int, default=4)
    ev.add_argument("--keep", action="store_true", help="не удалять каталог прогона")
    ev.add_argument("--timeout", type=positive_int, default=1800, help="таймаут агента, с")
    ev.set_defaults(run=evals_command)
    return root


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(sys.argv[1:] if argv is None else argv)
    return int(args.run(args))
