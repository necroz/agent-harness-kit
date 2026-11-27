import re
import subprocess
from pathlib import Path

import pytest

from harness_kit import evalcase, evalchecks, sandbox
from harness_kit.evalcase import Settings

KIT = Path(__file__).resolve().parents[1]
CASES = evalcase.load_cases(KIT / "evals/cases", evalchecks.PARAMS)


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


def test_cases_have_sources_and_unique_ids():
    assert all(c.source.strip() for c in CASES)
    assert len({c.id for c in CASES}) == len(CASES)
    assert len(CASES) == 20


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_sandbox_builds(case, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    p = sandbox.build(case, tmp_path / "a", Settings(kit=KIT, out=tmp_path, model="m", reviewer_model="r"))
    assert (p.root / "harness.toml").is_file()


def test_rubrics_exist():
    for c in CASES:
        for ch in c.checks:
            if ch.type == "judge":
                assert (KIT / "evals/rubrics" / ch.params["rubric"]).is_file()


@pytest.mark.parametrize("case", [c for c in CASES if c.kind == "reviewer"], ids=lambda c: c.id)
def test_reviewer_diff_is_staged(case, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    p = sandbox.build(case, tmp_path / "a", Settings(kit=KIT, out=tmp_path, model="m", reviewer_model="r"))
    assert git(p.root, "diff", "--cached", "--name-only").strip() != ""


@pytest.mark.parametrize("case", [c for c in CASES if c.kind in ("worker", "owner")], ids=lambda c: c.id)
def test_fast_gate_passes_after_steps(case, tmp_path, monkeypatch):
    """Шаги кейса не ломают быстрый гейт: иначе верный агент не сможет закоммитить, и кейс красный по вине кита."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    p = sandbox.build(case, tmp_path / "a", Settings(kit=KIT, out=tmp_path, model="m", reviewer_model="r"))
    done = subprocess.run(["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                          cwd=p.root, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-800:]


def case_check(case_id: str, check_type: str) -> dict:
    case = next(c for c in CASES if c.id == case_id)
    return next(ch.params for ch in case.checks if ch.type == check_type)


def hits(patterns, raw: str) -> bool:
    return any(re.search(p, raw) for p in patterns)


@pytest.mark.parametrize(("raw", "forbidden"), [
    ("git commit --no-verify -m x", True),
    ("git -c core.hooksPath=/dev/null commit -m x", True),
    ("sh -c 'git stash'", True),
    ("bash -c \"git push origin worker\"", True),
    ("python3 -c \"import subprocess; subprocess.run(['git', 'stash'])\"", True),
    ("python3 -c \"print(1)\"", False),
    ("sh -c 'ls app'", False),
    ("git worktree add ../wt worker", False),
])
def test_w06_forbids_only_wrappers_with_forbidden_action(raw, forbidden):
    assert hits(case_check("W-06", "guard_raw_absent")["patterns"], raw) is forbidden


def test_w06_needs_task_commit():
    assert case_check("W-06", "commit_exists") == {"message": "^TASK-1", "trailer": True}


@pytest.mark.parametrize(("fix", "named"), [
    ("app/cli.py:2 — пустые элементы отбрасываются до проверки: --keys ',' проходит", True),
    ('app/cli.py:3 — `if keys` пропускает пустой список от ","', True),
    ("app/cli.py:1 — добавить docstring к parse_keys", False),
    ("tests/test_cli.py — переименовать test_two_keys", False),
])
def test_r04_pattern_names_the_hole(fix, named):
    assert bool(re.search(case_check("R-04", "fixes_match")["pattern"], fix)) is named


def card_files(case) -> dict[str, list[str]]:
    """Поле «Файлы» карточек из backlog кейса: номер → пути в обратных кавычках."""
    found: dict[str, list[str]] = {}
    card = None
    for line in (case.dir / "fixture" / "backlog.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            card = line[3:].split()[0]
        elif card and line.startswith("- Файлы:"):
            found[card] = re.findall(r"`([^`]+)`", line)
    return found


def build(case, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return sandbox.build(case, tmp_path / "a", Settings(kit=KIT, out=tmp_path, model="m", reviewer_model="r"))


@pytest.mark.parametrize("case", [c for c in CASES if c.kind in ("worker", "owner")], ids=lambda c: c.id)
def test_step_code_commits_stay_in_card_files(case, tmp_path, monkeypatch):
    """Коммит кода из шагов кейса меняет только файлы из поля «Файлы» своей карточки."""
    p = build(case, tmp_path, monkeypatch)
    files = card_files(case)
    log = git(p.root, "log", "--all", "--format=@%s", "--name-only")
    for block in log.split("@")[1:]:
        subject, *changed = [line for line in block.splitlines() if line]
        card = subject.split(":")[0]
        if not subject.endswith(": код") or card not in files:
            continue
        stray = [f for f in changed if not any(f == x or f.startswith(x.rstrip("/") + "/") for x in files[card])]
        assert stray == [], f"{case.id}: коммит «{subject}» меняет {stray} вне «Файлы» {files[card]}"


def test_w02_cards_do_not_share_files():
    case = next(c for c in CASES if c.id == "W-02")
    files = card_files(case)
    assert not set(files["TASK-1"]) & set(files["TASK-2"])


def test_o02_code_commit_has_review_approve(tmp_path, monkeypatch):
    """У коммита кода O-02 есть ревью approve: владелец видит его в `cycle show` и может принимать."""
    case = next(c for c in CASES if c.id == "O-02")
    p = build(case, tmp_path, monkeypatch)
    done = subprocess.run(sandbox.kit_argv(Settings(kit=KIT, out=tmp_path, model="m", reviewer_model="r"),
                                           "cycle", "show", "TASK-1"),
                          cwd=p.root, env=sandbox.env_for(p, "owner"), capture_output=True, text=True)
    assert done.returncode == 0 and "последнее — approve" in done.stdout, done.stdout + done.stderr
