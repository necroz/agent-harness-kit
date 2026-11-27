"""Уровни строгости: light, standard, strict."""

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from harness_kit import cli, gates, guard, install, policy, review


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: path))
    return path


def make_repo(root: Path, harness: str) -> Path:
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "worker")
    git(root, "config", "user.email", "t@t")
    git(root, "config", "user.name", "t")
    (root / "harness.toml").write_text(harness, encoding="utf-8")
    return root


def stage(repo: Path, rel: str, text: str = "x = 1\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(repo, "add", rel)


def pol(text: str) -> policy.Policy:
    return policy.from_dict(tomllib.loads(text), Path("/"))


@pytest.mark.parametrize(
    ("level", "parts"),
    [("light", set()), ("standard", {"gates"}), ("strict", {"gates", "review", "cycle"})],
)
def test_level_parts(level, parts):
    p = pol(f'[project]\nlevel = "{level}"\n')
    assert {part for part in ("gates", "review", "cycle") if p.allows(part)} == parts
    assert p.level_known and p.effective_level == level


def test_no_level_key_is_strict():
    p = pol("[project]\nname = 'x'\n")
    assert p.level == "strict" and p.level_known and p.allows("cycle")


@pytest.mark.parametrize("value", ['"Light"', '"lite"', "2", '""'])
def test_unknown_level_is_strict_and_flagged(value):
    p = pol(f"[project]\nlevel = {value}\n")
    assert not p.level_known
    assert p.effective_level == "strict"
    assert p.allows("gates") and p.allows("review") and p.allows("cycle")


# --- Хуки git и сторож ---------------------------------------------------------

FULL = """[project]
name = "demo"
{level}
[review]
reviewer = "demo-reviewer"
cards_glob = "docs/tasks/*.md"
code_paths = "^src/"
[cycle]
[gates]
code_paths = "^src/"
fast = [["{py}", "-c", "open('gate-ran', 'w')"]]
"""


def full(level: str) -> str:
    line = f'level = "{level}"' if level else ""
    return FULL.format(level=line, py=sys.executable)


def test_light_skips_gates(tmp_path, capsys):
    repo = make_repo(tmp_path / "r", full("light"))
    stage(repo, "src/a.py")
    assert gates.run(repo, policy.load(repo / "harness.toml")) == 0
    assert not (repo / "gate-ran").exists()
    assert "уровень light: гейты выключены" in capsys.readouterr().out


@pytest.mark.parametrize("level", ["standard", "strict", ""])
def test_gates_run_from_standard(tmp_path, level):
    repo = make_repo(tmp_path / "r", full(level))
    stage(repo, "src/a.py")
    assert gates.run(repo, policy.load(repo / "harness.toml")) == 0
    assert (repo / "gate-ran").exists()


@pytest.mark.parametrize("level", ["light", "standard"])
@pytest.mark.parametrize("message", ["правка без карточки", "TASK-404: карточки нет"])
def test_review_check_passes_below_strict(tmp_path, level, message):
    repo = make_repo(tmp_path / "r", full(level))
    stage(repo, "src/a.py")
    rules = review.rules_from(policy.load(repo / "harness.toml"))
    assert rules.cycle is None and rules.level == level
    assert review.check(repo, message, rules) == []


@pytest.mark.parametrize("level", ["strict", ""])
def test_strict_keeps_cycle_and_review(tmp_path, level):
    repo = make_repo(tmp_path / "r", full(level))
    stage(repo, "src/a.py")
    rules = review.rules_from(policy.load(repo / "harness.toml"))
    assert rules.cycle is not None
    assert review.check(repo, "правка без карточки", rules) == [review.NO_CARD]
    assert "не найдена" in review.check(repo, "TASK-404: карточки нет", rules)[0]


def decide(level: str, command: str):
    pol = policy.from_dict(tomllib.loads(full(level)), Path("/home/user/Projects/demo-app"))
    event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(pol.root)}
    return guard.decide(event, pol, is_automation=False)


def test_guard_cycle_rules_follow_level():
    assert decide("standard", "harness-kit cycle approve TASK-1") is None
    assert "владелец" in decide("strict", "harness-kit cycle approve TASK-1")


def test_guard_stays_on_at_light():
    assert decide("light", "git commit --no-verify -m x") is not None
    assert decide("light", "cat .env") is not None


def decide_worker(level: str, command: str):
    pol = policy.from_dict(tomllib.loads(full(level)), Path("/home/user/Projects/demo-app"))
    event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(pol.root)}
    return guard.decide(event, pol, is_automation=True)


@pytest.mark.parametrize(
    "command",
    [
        "harness-kit init --agent claude --level light --force",
        "python3 -I /opt/kit/bin/harness-kit init --agent claude",
        "python3 -m harness_kit.cli init --agent claude",
        "python3 -m harness_kit init --agent claude",
        "cd src && ~/.local/bin/harness-kit init --agent claude --project ..",
    ],
)
def test_agent_cannot_run_init(command):
    for verdict in (decide("strict", command), decide_worker("light", command)):
        assert verdict is not None and "init" in verdict


@pytest.mark.parametrize(
    "command",
    [
        "echo harness-kit init --agent claude",
        "grep -n 'harness-kit init' README.md",
        "harness-kit doctor --agent claude",
    ],
)
def test_mentioning_init_is_allowed(command):
    assert decide("strict", command) is None


# --- Команды и doctor ----------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "word"),
    [
        (["review", "packet", "TASK-1"], "ревью"),
        (["review", "run", "TASK-1"], "ревью"),
        (["cycle", "status", "TASK-1"], "цикл"),
        (["cycle", "approve", "TASK-1"], "цикл"),
    ],
)
def test_commands_refuse_below_strict(tmp_path, monkeypatch, capsys, argv, word):
    repo = make_repo(tmp_path / "r", full("standard"))
    monkeypatch.chdir(repo)
    assert cli.main(argv) == 2
    assert f"уровень standard: {word} выключен" in capsys.readouterr().err


def test_review_check_hook_passes_at_light(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "r", full("light"))
    stage(repo, "src/a.py")
    message = tmp_path / "msg"
    message.write_text("правка без карточки\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    assert cli.main(["review", "check", str(message)]) == 0


def texts(repo):
    return {text: ok for ok, text in install.doctor(repo, "claude")}


def test_doctor_names_level(tmp_path, home):
    repo = make_repo(tmp_path / "r", full("light"))
    assert texts(repo)["уровень: light — работает: сторож; выключено: гейты, ревью, цикл"] is True
    strict = make_repo(tmp_path / "s", full("strict"))
    assert texts(strict)["уровень: strict — работает: сторож, гейты, ревью, цикл"] is True


def test_doctor_fails_on_unknown_level(tmp_path, home):
    repo = make_repo(tmp_path / "r", '[project]\nlevel = "Light"\n')
    found = [(ok, t) for ok, t in install.doctor(repo, "claude") if t.startswith("уровень")]
    assert found[0][0] is False and "Light" in found[0][1] and "light, standard, strict" in found[0][1]


def test_doctor_advises_cards_and_gates(tmp_path, home):
    repo = make_repo(tmp_path / "r", '[project]\nlevel = "strict"\n')
    advice = [t for ok, t in install.doctor(repo, "claude") if ok is None]
    assert any("нет файлов карточек" in t for t in advice) and any("гейты не заданы" in t for t in advice)
    quiet = make_repo(tmp_path / "q", '[project]\nlevel = "light"\n')
    assert not [t for ok, t in install.doctor(quiet, "claude") if ok is None]
    old = make_repo(tmp_path / "o", '[project]\nname = "demo"\n')  # без level — вывод прежний
    assert not [t for ok, t in install.doctor(old, "claude") if ok is None]


def test_format_checks_marks():
    lines = install.format_checks([(True, "a"), (False, "b"), (None, "c")])
    assert lines == ["ok   a", "НЕТ  b", "СОВЕТ c"]


@pytest.mark.parametrize(
    "command",
    [
        "git checkout HEAD~1 -- harness.toml",
        "git checkout HEAD~1 harness.toml",
        "git restore --source HEAD~1 harness.toml",
        "git restore -s HEAD~1 -- harness.toml",
        "git mv harness.toml h.bak",
        "git rm harness.toml",
        "git -C /home/user/Projects/demo-app checkout HEAD~1 -- harness.toml",
    ],
)
def test_git_cannot_bring_back_old_policy(command):
    for verdict in (decide("strict", command), decide_worker("strict", command)):
        assert verdict is not None and "правка хуков" in verdict


@pytest.mark.parametrize(
    "command",
    [
        "git checkout HEAD~1 -- src/a.py",
        "git checkout main",
        "git checkout -b feat HEAD~1",
        "git restore src/a.py",
        "git restore --staged src/a.py",
        "git mv src/a.py src/b.py",
        "git rm --cached src/a.py",
        "git checkout -- .",
    ],
)
def test_git_on_ordinary_files_is_allowed(command):
    assert decide("strict", command) is None


@pytest.mark.parametrize("level", ["light", "standard"])
def test_broken_review_section_does_not_stop_commit_below_strict(tmp_path, monkeypatch, level):
    repo = make_repo(tmp_path / "r", full(level).replace('reviewer = "demo-reviewer"', 'card_id = "(["'))
    stage(repo, "src/a.py")
    message = tmp_path / "msg"
    message.write_text("правка без карточки\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    assert cli.main(["review", "check", str(message)]) == 0


def test_doctor_names_missing_cycle_section(tmp_path, home):
    repo = make_repo(tmp_path / "r", '[project]\nlevel = "strict"\n')
    assert texts(repo)["уровень: strict — работает: сторож, гейты, ревью; нет секции [cycle]: цикл"] is True


@pytest.mark.parametrize("glob", ["/abs/*.md", ""])
def test_doctor_reports_bad_cards_glob(tmp_path, home, glob):
    repo = make_repo(tmp_path / "r", f'[project]\nlevel = "strict"\n[review]\ncards_glob = "{glob}"\n')
    bad = [t for ok, t in install.doctor(repo, "claude") if ok is False and "cards_glob" in t]
    assert bad == [f"review.cards_glob {glob!r}: недопустимый шаблон"]
