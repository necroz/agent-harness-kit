"""Аренды карточек: один воркер — одна карточка, пересечения файлов исключены."""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from harness_kit import chainflow, claims, cycle, policy
from harness_kit import review as rg

HARNESS = """[project]
name = "demo"
[branches]
main = "main"
worker = "card/<ID>"
[review]
reviewer = "demo-reviewer"
card_id = 'TASK-\\d+'
cards_glob = "docs/tasks/*.md"
always_allowed = ["docs/"]
code_paths = '^(src|tests)/'
[cycle]
root = "docs/cycle"
"""

CARDS = """# Карточки

## TASK-12 — база
- Файлы: `src/a.py`

## TASK-13 — зависимая
- Зависимости: TASK-12
- Файлы: `src/b.py`

## TASK-20 — чужая
- Файлы: `src/b.py`

## TASK-21 — вторая зависимая
- Зависимости: TASK-12
- Файлы: `src/c.py`

## TASK-22 — пересекается с базой
- Файлы: `src/a.py`
"""

SPEC = """# спека

## Критерии приёмки
- Готово.

## Открытые вопросы
- Нет.
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "docs" / "tasks").mkdir(parents=True)
    (tmp_path / "docs" / "tasks" / "TASKS.md").write_text(CARDS, encoding="utf-8")
    (tmp_path / "harness.toml").write_text(HARNESS, encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def load(repo: Path) -> tuple[rg.Rules, policy.Policy]:
    pol = policy.load(repo / "harness.toml")
    return rg.rules_from(pol), pol


def add_card(repo: Path, card: str, file: str, base: str = "main") -> Path:
    """Рабочее дерево карточки с закоммиченными спекой, планом и кодом."""
    tree = repo / ".worktrees" / card.lower()
    git(repo, "worktree", "add", "-q", "-b", f"card/{card.lower()}", str(tree), base)
    git(tree, "config", "user.email", "t@t")
    git(tree, "config", "user.name", "t")
    folder = tree / "docs" / "cycle" / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(SPEC, encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    target = tree / file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"VALUE = {card!r}\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", f"{card}: артефакты и код\n\nHarness-Stage: code")
    return tree


def test_claim_takes_open_card_and_creates_worktree(repo: Path) -> None:
    rules, pol = load(repo)
    result = claims.claim(repo, "TASK-12", rules, pol, session="s1")
    tree = repo / ".worktrees" / "task-12"
    assert result.code == 0
    assert tree.is_dir()
    assert (tree / "docs" / "tasks" / "TASKS.md").is_file()  # ветка от main
    assert claims.claim_path(repo, "TASK-12").is_file()
    assert "TASK-12" in result.text and "task-12" in result.text


def test_claim_is_exclusive(repo: Path) -> None:
    rules, pol = load(repo)
    assert claims.claim(repo, "TASK-12", rules, pol, session="s1").code == 0
    second = claims.claim(repo, "TASK-12", rules, pol, session="s2")
    assert second.code == 2 and "занята" in second.text


def test_same_session_may_repeat_claim(repo: Path) -> None:
    rules, pol = load(repo)
    assert claims.claim(repo, "TASK-12", rules, pol, session="s1").code == 0
    again = claims.claim(repo, "TASK-12", rules, pol, session="s1")
    assert again.code == 0 and "ваша" in again.text


def test_claim_refuses_file_overlap(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    result = claims.claim(repo, "TASK-22", rules, pol, session="s2")
    assert result.code == 2 and "пересекаются" in result.text


def test_claim_refuses_overlap_with_claim_without_worktree(repo: Path) -> None:
    rules, pol = load(repo)
    assert claims.claim(repo, "TASK-12", rules, pol, session="s1").code == 0
    git(repo, "worktree", "remove", "--force", str(repo / ".worktrees" / "task-12"))
    result = claims.claim(repo, "TASK-22", rules, pol, session="s2")
    assert result.code == 2 and "пересекаются" in result.text


def test_claim_refuses_unfinished_dependency(repo: Path) -> None:
    rules, pol = load(repo)
    result = claims.claim(repo, "TASK-13", rules, pol, session="s1")
    assert result.code == 2 and "зависимость TASK-12" in result.text


def test_claim_takes_card_after_dependency_finished(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    result = claims.claim(repo, "TASK-13", rules, pol, session="s1")
    assert result.code == 0
    tree = repo / ".worktrees" / "task-13"
    assert (tree / "src" / "a.py").is_file()  # база — ветка зависимости


def test_claim_refuses_base_without_other_dependency(repo: Path) -> None:
    rules, pol = load(repo)
    cards = (repo / "docs/tasks/TASKS.md").read_text(encoding="utf-8")
    cards = cards.replace(
        "- Зависимости: TASK-12\n- Файлы: `src/b.py`",
        "- Зависимости: TASK-12, TASK-20\n- Файлы: `src/b.py`",
    )
    (repo / "docs/tasks/TASKS.md").write_text(cards, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "зависимость 13 — 12 и 20")
    add_card(repo, "TASK-12", "src/a.py")
    add_card(repo, "TASK-20", "src/d.py")
    result = claims.claim(repo, "TASK-13", rules, pol, session="s1")
    assert result.code == 2 and "база card/task-20 не содержит" in result.text


def test_claim_refuses_merged_card(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    chainflow.accept(repo, "TASK-12", rules, pol)
    result = claims.claim(repo, "TASK-12", rules, pol, session="s1")
    assert result.code == 2 and "влита" in result.text


def test_claim_refuses_held_card(repo: Path) -> None:
    rules, pol = load(repo)
    cycle.hold(repo, ["TASK-12"], rules)
    result = claims.claim(repo, "TASK-12", rules, pol, session="s1")
    assert result.code == 2 and "приёмк" in result.text


def test_claim_check_creates_nothing(repo: Path) -> None:
    rules, pol = load(repo)
    checked = claims.claim(repo, "TASK-12", rules, pol, session="s1", check=True)
    assert checked.code == 0 and not (repo / ".worktrees" / "task-12").exists()
    assert not claims.claim_path(repo, "TASK-12").exists()


def test_heartbeat_and_unclaim(repo: Path) -> None:
    rules, pol = load(repo)
    assert claims.claim(repo, "TASK-12", rules, pol, session="s1").code == 0
    assert claims.heartbeat(repo, "TASK-12", rules, pol, session="s1").code == 0
    foreign = claims.unclaim(repo, "TASK-12", rules, pol, session="s2")
    assert foreign.code == 2 and "чужая" in foreign.text
    assert claims.unclaim(repo, "TASK-12", rules, pol, session="s1").code == 0
    assert not claims.claim_path(repo, "TASK-12").exists()
    assert claims.claim(repo, "TASK-12", rules, pol, session="s2").code == 0


def test_stale_claim_expires(repo: Path) -> None:
    rules, pol = load(repo)
    assert claims.claim(repo, "TASK-12", rules, pol, session="s1").code == 0
    path = claims.claim_path(repo, "TASK-12")
    record = json.loads(path.read_text(encoding="utf-8"))
    old = datetime.now(UTC) - timedelta(minutes=claims.TTL_MINUTES + 1)
    record["heartbeat"] = old.isoformat(timespec="seconds")
    path.write_text(json.dumps(record), encoding="utf-8")
    result = claims.claim(repo, "TASK-12", rules, pol, session="s2")
    assert result.code == 0


def test_claim_race_gives_one_card(repo: Path) -> None:
    rules, pol = load(repo)

    def take(pair: tuple[str, str]) -> int:
        card, session = pair
        return claims.claim(repo, card, rules, pol, session=session).code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(take, [("TASK-12", "s1"), ("TASK-22", "s2")]))
    assert sorted(codes) == [0, 2]  # одна карточка взята, вторая пересекается


def test_accept_refuses_claimed_card(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    assert claims.claim(repo, "TASK-12", rules, pol, session="s1").code == 0
    with pytest.raises(SystemExit, match="занята"):
        chainflow.accept(repo, "TASK-12", rules, pol)


def test_accept_ignores_stale_claim(repo: Path) -> None:
    rules, pol = load(repo)
    add_card(repo, "TASK-12", "src/a.py")
    assert claims.claim(repo, "TASK-12", rules, pol, session="s1").code == 0
    path = claims.claim_path(repo, "TASK-12")
    record = json.loads(path.read_text(encoding="utf-8"))
    old = datetime.now(UTC) - timedelta(minutes=claims.TTL_MINUTES + 1)
    record["heartbeat"] = old.isoformat(timespec="seconds")
    path.write_text(json.dumps(record), encoding="utf-8")
    chainflow.accept(repo, "TASK-12", rules, pol)
    assert (repo / "src" / "a.py").is_file()


def test_cli_claim_returns_code_for_prompt(repo: Path, monkeypatch) -> None:
    from harness_kit import cli

    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "claim", "TASK-12", "--session", "s1"]) == 0
    assert cli.main(["cycle", "claim", "TASK-22", "--session", "s2"]) == 2
    assert cli.main(["cycle", "heartbeat", "TASK-12", "--session", "s1"]) == 0
    assert cli.main(["cycle", "unclaim", "TASK-12", "--session", "s1"]) == 0


@pytest.mark.parametrize("stage", ["design", "result", "broken"])
def test_open_request_blocks_claim_but_allows_owner_release(repo: Path, stage: str) -> None:
    rules, pol = load(repo)
    card = "TASK-12"
    assert claims.claim(repo, card, rules, pol, session="s1").code == 0
    path = rg.request_path(repo, card)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "{" if stage == "broken" else json.dumps({"card": card, "stage": stage})
    path.write_text(data, encoding="utf-8")
    assert claims.claim(repo, card, rules, pol, session="s1").code == claims.SKIP
    assert claims.unclaim(repo, card, rules, pol, session="s2").code == claims.SKIP
    assert claims.unclaim(repo, card, rules, pol, session="s1").code == 0
    for check in (True, False):
        assert claims.claim(repo, card, rules, pol, session="s2", check=check).code == claims.SKIP
    assert not claims.live_claims(repo)
    assert path.read_text(encoding="utf-8") == data


@pytest.mark.parametrize("role", ["worker", "verifier"])
def test_worker_cannot_force_release(repo: Path, role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    rules, pol = load(repo)
    assert claims.claim(repo, "TASK-12", rules, pol, session="s1").code == 0
    monkeypatch.setenv("HARNESS_ROLE", role)
    assert claims.unclaim(repo, "TASK-12", rules, pol, force=True).code == claims.SKIP
    assert claims.has_live_claim(repo, "TASK-12")


def queue(repo, rows):
    (repo / "harness.toml").write_text(HARNESS + 'queue_file = "QUEUE.md"\n')
    (repo / "QUEUE.md").write_text("| Карточка | Этап |\n|---|---|\n" + rows)


def test_next_preview_priority_and_claim(repo, monkeypatch, capsys):
    from harness_kit import cli

    queue(repo, """| TASK-12 | открыта |
| TASK-21 | в работе |

| TASK-20 — правка | конфликт |
| TASK-22 | на доработке |
""")
    monkeypatch.chdir(repo)
    cmd = ["cycle", "next", "--session", "worker"]
    assert cli.main([*cmd, "--check"]) == 0
    assert "TASK-20" in capsys.readouterr().out
    assert not claims.live_claims(repo) and not (repo / ".worktrees").exists()
    assert cli.main(cmd) == 0
    assert set(claims.live_claims(repo)) == {"TASK-20"}
    assert (repo / ".worktrees/task-20").is_dir()
    assert cli.main(cmd) != 0
    assert cli.main(["cycle", "next", "--session", "other"]) == 0
    assert set(claims.live_claims(repo)) == {"TASK-20", "TASK-22"}


def test_next_skips_unavailable_and_reports_merged(repo):
    queue(repo, """| TASK-12 | открыта |
| TASK-13 | в работе |
| TASK-20 | на автоприёмке |
| TASK-21 | вопросы владельцу |
| TASK-22 | на автоприёмке |
""")
    rules, pol = load(repo)
    for path in (rg.request_path(repo, "TASK-20"), rg.hold_path(repo, "TASK-12")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    report = repo / "docs/cycle/TASK-22/report.md"
    report.parent.mkdir(parents=True)
    report.touch()
    git(repo, "add", "docs")
    git(repo, "commit", "-qm", "report")
    result = claims.claim_next(repo, rules, pol, session="worker")
    assert result.code == 2 and "TASK-22" in result.text
    assert not claims.live_claims(repo)
    rg.request_path(repo, "TASK-20").unlink()
    result = claims.claim_next(repo, rules, pol, session="worker")
    assert result.code == 0 and "TASK-20" in result.text


@pytest.mark.parametrize("bad", ["| TASK-20 | ошибка |", "| TASK-20 | открыта |", "| x | открыта |", "| TASK-12 |"])
def test_next_validates_whole_queue_before_claim(repo, bad):
    queue(repo, "| TASK-20 | открыта |\n" + bad)
    with pytest.raises(SystemExit, match=r"QUEUE\.md"):
        claims.claim_next(repo, *load(repo), session="worker")
    assert not claims.live_claims(repo)


def test_next_concurrent_workers_skip_overlapping_files(repo):
    queue(repo, "| TASK-12 | в работе |\n| TASK-22 | открыта |\n| TASK-20 | открыта |")
    rules, pol = load(repo)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda s: claims.claim_next(repo, rules, pol, session=s), ["a", "b"]))
    assert all(r.code == 0 for r in results)
    assert set(claims.live_claims(repo)) == {"TASK-12", "TASK-20"}


def test_next_does_not_infer_merge_from_branch_alone(repo):
    queue(repo, "| TASK-12 | в работе |")
    git(repo, "branch", "card/task-12")
    result = claims.claim_next(repo, *load(repo), session="worker", check=True)
    assert result.code == 0 and "Влиты" not in result.text


def test_reconcile_reads_worktree_outcome_and_protects_owner_stages(repo):
    queue(repo, "| TASK-12 | на автоприёмке |\n| TASK-20 | вопросы владельцу |")
    tree = add_card(repo, "TASK-12", "src/a.py")
    rules, pol = load(repo)
    cycle.approve_auto(tree, "TASK-12", rules, verifier=[], evidence="ok")
    rg.write_record(rg.request_path(repo, "TASK-20"), {"card": "TASK-20"})
    assert claims.reconcile(repo, rules, pol) == {"TASK-12": "в работе"}
    cycle.reject_auto(tree, "TASK-12", "ошибка", [], "result", 1, rules)
    assert claims.reconcile(repo, rules, pol) == {"TASK-12": "на доработке"}
    cycle.reject_auto(tree, "TASK-12", "конфликт с main", [], "result", 2, rules)
    assert claims.reconcile(repo, rules, pol) == {"TASK-12": "конфликт"}
    cycle.hold_auto(pol, "TASK-12", "авто: 3 попыток, нужен владелец")
    assert claims.reconcile(repo, rules, pol) == {"TASK-12": "заблокирована"}
    cycle.hold_auto(pol, "TASK-12", "авто: нужен ответ владельца")
    assert claims.reconcile(repo, rules, pol) == {"TASK-12": "вопросы владельцу"}
    cycle.hold(repo, ["TASK-12"], rules)
    assert claims.reconcile(repo, rules, pol) == {}
    assert "на автоприёмке" in (repo / "QUEUE.md").read_text()


def test_reconcile_request_and_lease_take_precedence(repo):
    queue(repo, "| TASK-12 | в работе |")
    rules, pol = load(repo)
    assert claims.claim(repo, "TASK-12", rules, pol, session="worker").code == 0
    rg.write_record(rg.request_path(repo, "TASK-12"), {"card": "TASK-12", "stage": "design"})
    assert claims.reconcile(repo, rules, pol) == {}
    claims.unclaim(repo, "TASK-12", rules, pol, session="worker")
    assert claims.reconcile(repo, rules, pol) == {"TASK-12": "на автоприёмке"}


def test_reconcile_requires_report_and_ancestor(repo):
    queue(repo, "| TASK-12 | на автоприёмке |")
    tree = add_card(repo, "TASK-12", "src/a.py")
    report = repo / "docs/cycle/TASK-12/report.md"
    report.parent.mkdir(parents=True)
    report.touch()
    git(repo, "add", "docs")
    git(repo, "commit", "-qm", "report")
    assert claims.reconcile(repo, *load(repo)) == {}
    git(repo, "merge", "--no-edit", "card/task-12")
    assert claims.reconcile(repo, *load(repo)) == {"TASK-12": "влита"}
    git(repo, "worktree", "remove", str(tree))
    git(repo, "branch", "-d", "card/task-12")
    assert claims.reconcile(repo, *load(repo)) == {"TASK-12": "влита"}


def test_context_uses_exact_card_worktree_and_rotated_memory(repo, monkeypatch, capsys):
    from harness_kit import cli

    queue(repo, "| TASK-12 | в работе |")
    with (repo / "harness.toml").open("a") as out:
        out.write('[memory]\nroot="notes"\n')
    tree = add_card(repo, "TASK-12", "src/a.py")
    path = tree / "docs/tasks/TASKS.md"
    path.write_text("Общее D-17\n" + CARDS)
    (tree / "docs/cycle/TASK-12/blocker.md").write_text("## Ответы владельца\n\nНужен вариант Б\n")
    folder = repo / "notes"
    folder.mkdir()
    (folder / "DECISIONS.md").write_text("- [D-17](a.md) — решение\n- [D-170](b.md) — соседнее")
    (folder / "RUN_JOURNAL.md").write_text("### 2026-01-03 TASK-120\nСвязано с TASK-12\n")
    (folder / "RUN_JOURNAL.archive.md").write_text("2026-01-02 TASK-12\nНужный шаг\n- 2026-01-03 TASK-13\nЛишнее")
    (folder / "PROGRESS.md").write_text("### 2026-01-02 TASK-12 старое\n### 2026-01-03 TASK-12 свежее")
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "context", "task-12"]) == 0
    text = capsys.readouterr().out
    for part in ["Общее D-17", "Нужный шаг", "свежее", "вариант Б", "a.md", "src/a.py", "в работе"]:
        assert part in text
    for part in ["TASK-120", "TASK-13", "Лишнее", "старое", "соседнее"]:
        assert part not in text


def test_common_block_rules_reach_packets_without_changing_card_hash(repo):
    from harness_kit import auto

    queue(repo, "| TASK-12 | в работе |")
    rules, _ = load(repo)
    card = "TASK-12"
    text = rg.card_text(repo, card, rules)
    (repo / "docs/tasks/TASKS.md").write_text("Общее D-17\n" + CARDS)
    assert rg.card_text(repo, card, rules) == text
    for packet in (
        rg.write_packet(repo, [card], rules).read_text(),
        auto._design_body(repo, card, rules, text, b"spec", b"plan"),
        auto._result_body(repo, card, rules, text, b"spec", b"plan", ""),
    ):
        assert packet.count("Общее D-17") == 1
        assert "TASK-13" not in packet


def test_queue_read_cache_sees_edits_replacements_and_new_files(repo, monkeypatch):
    rules, _ = load(repo)
    path = repo / "docs/tasks/TASKS.md"
    original = Path.read_text
    reads = []

    def read(source, **kwargs):
        reads.append(source)
        return original(source, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    with rg.card_cache():
        assert rg.card_text(repo, "TASK-12", rules)
        assert rg.card_text(repo, "TASK-20", rules)
        assert reads == [path]
        path.write_text(CARDS.replace("a.py", "x.py"))
        assert "x.py" in rg.card_text(repo, "TASK-12", rules)
        other = path.with_suffix(".tmp")
        other.write_text(CARDS.replace("a.py", "y.py"))
        other.replace(path)
        assert "y.py" in rg.card_text(repo, "TASK-12", rules)
        path.with_name("more.md").write_text("## TASK-99 — тест")
        assert rg.card_text(repo, "TASK-99", rules)
    assert rg.card_text(repo, "TASK-12", rules)
    assert reads.count(path) >= 4
