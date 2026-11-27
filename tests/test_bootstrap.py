"""Команда init: проверка найденных гейтов, текст harness.toml, подключение проекта."""

import json
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from harness_kit import bootstrap, cli, detect, gates, install, policy, worker


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: path))
    return path


# --- Гейты и текст политики ------------------------------------------------------

PY = sys.executable
GREEN = detect.Gate((PY, "-c", "pass"), slow=False)
RED = detect.Gate((PY, "-c", "raise SystemExit(1)"), slow=True)
FACTS = detect.Facts("demo", "trunk", r"^(src)/", (GREEN, RED), ())


def test_check_gates_marks_green_and_red(tmp_path):
    missing = detect.Gate(("/nonexistent/tool",), slow=False)
    hang = detect.Gate((PY, "-c", "import time; time.sleep(30)"), slow=True)
    checked = bootstrap.check_gates(tmp_path, [GREEN, RED, missing, hang], timeout_s=3)
    assert [c.green for c in checked] == [True, False, False, False]


def test_check_gates_runs_in_project(tmp_path):
    bootstrap.check_gates(tmp_path, [detect.Gate((PY, "-c", "open('ran', 'w')"), slow=False)])
    assert (tmp_path / "ran").exists()


@pytest.mark.skipif(not Path("/proc/self/fd/0").exists(), reason="нужен /proc")
def test_check_gates_gives_gates_no_input(tmp_path):
    # pytest сам подменяет stdin на /dev/null, поэтому init запускается в процессе со stdin-каналом.
    probe = "import os, sys; sys.exit(0 if os.path.realpath('/proc/self/fd/0') == '/dev/null' else 1)"
    script = (
        "import sys; from pathlib import Path; from harness_kit import bootstrap, detect;"
        f"gate = detect.Gate((sys.executable, '-c', {probe!r}), slow=False);"
        f"sys.exit(0 if bootstrap.check_gates(Path({str(tmp_path)!r}), [gate])[0].green else 1)"
    )
    kit = Path(__file__).resolve().parents[1]
    done = subprocess.run([PY, "-c", script], cwd=kit, stdin=subprocess.PIPE, capture_output=True, check=False)
    assert done.returncode == 0, done.stderr


def test_check_gates_reports_progress(tmp_path, capsys):
    bootstrap.check_gates(tmp_path, [GREEN, RED])
    out = capsys.readouterr().out.splitlines()
    assert out == [f"init: проверяю гейт {gates.gate_name(g.argv)}" for g in (GREEN, RED)]


def rendered(agent="claude", level="light", facts=FACTS, green=(True, False)):
    checked = [bootstrap.Checked(g, ok) for g, ok in zip(facts.gates, green, strict=True)]
    return bootstrap.render(facts, checked, level=level, agent=agent, today="2026-11-16")


def test_render_is_a_full_policy_at_any_level():
    data = tomllib.loads(rendered())
    assert data["project"] == {"name": "demo", "level": "light"}
    assert data["branches"] == {"main": "trunk", "worker": "worker"}
    assert data["review"]["reviewer"] == "harness-reviewer" and data["review"]["runner"] == "subagent"
    assert data["review"]["cards_glob"] == "docs/tasks/*.md" and data["cycle"]["root"] == "docs/cycle"
    assert data["review"]["code_paths"] == data["gates"]["code_paths"] == r"^(src)/"
    assert "command" not in data["review"] and "draft_command" not in data["cycle"]
    assert policy.from_dict(data, Path("/")).level == "light"


def test_render_enables_skills_and_chat_approval():
    data = tomllib.loads(rendered())
    assert data["skills"] == {"build": "ub-mode", "review": "ub-mode"}
    assert data["cycle"]["owner_session_approves"] is True


def test_render_header_names_kit_and_levels():
    text = rendered()
    assert "harness-kit" in text.splitlines()[0]
    assert all(f"# {level}" in text for level in policy.LEVELS)


def test_render_comments_out_red_gates():
    text = rendered()
    data = tomllib.loads(text)
    assert data["gates"]["fast"] == [list(GREEN.argv)] and data["gates"]["slow"] == []
    assert f"# красный при init 2026-11-16: {json.dumps(list(RED.argv))}," in text


@pytest.mark.parametrize(
    ("agent", "command", "draft"),
    [
        ("codex", ["codex", "exec", "--sandbox", "read-only"], ["codex", "exec", "--sandbox", "read-only"]),
        ("opencode", ["opencode", "run", "--agent", "harness-reviewer"], ["opencode", "run", "--agent", "drafter"]),
    ],
)
def test_render_agent_lines(agent, command, draft):
    data = tomllib.loads(rendered(agent=agent))
    assert data["review"]["runner"] == "command" and data["review"]["command"] == command
    assert data["cycle"]["draft_command"] == draft


def test_render_without_facts():
    data = tomllib.loads(rendered(facts=detect.Facts("demo", "main", None, (), ()), green=()))
    assert "code_paths" not in data["gates"] and "code_paths" not in data["review"]
    assert data["gates"]["fast"] == [] and data["gates"]["slow"] == []


def test_render_keeps_odd_names_valid():
    facts = detect.Facts('my "app" \\ ё', "feature/x", r"^(c\+\+)/", (), ())
    data = tomllib.loads(rendered(facts=facts, green=()))
    assert data["project"]["name"] == 'my "app" \\ ё' and data["gates"]["code_paths"] == r"^(c\+\+)/"


@pytest.mark.parametrize("name", ["{level}", "{fast}", "a\x7fb"])
def test_render_keeps_names_with_braces_and_control_chars(name):
    facts = detect.Facts(name, "feat/{reviewer}", None, (), ())
    data = tomllib.loads(rendered(facts=facts, green=()))
    assert data["project"]["name"] == name and data["branches"]["main"] == "feat/{reviewer}"
    assert data["gates"]["fast"] == [] and data["review"]["reviewer"] == "harness-reviewer"


def test_check_gates_stops_grandchildren(tmp_path):
    late = tmp_path / "late"
    child = f"import time; time.sleep(2); open({str(late)!r}, 'w')"
    parent = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)"
    (checked,) = bootstrap.check_gates(tmp_path, [detect.Gate((PY, "-c", parent), slow=False)], timeout_s=1)
    time.sleep(3)
    assert not checked.green and not late.exists()


# --- init ------------------------------------------------------------------------


def project(tmp_path) -> Path:
    repo = tmp_path / "proj"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "trunk")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    return repo


def test_init_creates_working_setup(tmp_path, home):
    repo = project(tmp_path)
    lines, ok = bootstrap.init(repo, "claude", level="light")
    pol = policy.load(repo / "harness.toml")
    assert ok and pol.level == "light" and pol.main_branch == "trunk"
    assert all(done is not False for done, _ in install.doctor(repo, "claude"))
    assert (repo / ".git" / "hooks" / "commit-msg").exists()
    assert lines[-1] == "закоммитьте harness.toml" and "уровень: light" in lines
    assert not (repo / "docs" / "tasks").exists()


def test_init_writes_to_git_root_from_subdirectory(tmp_path, home):
    repo = project(tmp_path)
    bootstrap.init(repo / "src", "claude")
    assert (repo / "harness.toml").exists() and not (repo / "src" / "harness.toml").exists()
    assert policy.load(repo / "harness.toml").level == "standard"


def test_init_outside_git_is_refused(tmp_path, home):
    with pytest.raises(SystemExit, match="нужен репозиторий git"):
        bootstrap.init(tmp_path, "claude")


def test_init_keeps_existing_policy_without_force(tmp_path, home):
    repo = project(tmp_path)
    (repo / "harness.toml").write_text("# моя политика\n", encoding="utf-8")
    with pytest.raises(SystemExit, match=r"project\.level.*--force"):
        bootstrap.init(repo, "claude")
    assert (repo / "harness.toml").read_text(encoding="utf-8") == "# моя политика\n"
    bootstrap.init(repo, "claude", force=True)
    backups = list(repo.glob("harness.toml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "# моя политика\n"


def test_init_strict_creates_sample_card_once(tmp_path, home):
    repo = project(tmp_path)
    bootstrap.init(repo, "claude", level="strict")
    card = repo / "docs" / "tasks" / "backlog.md"
    assert "## TASK-1" in card.read_text(encoding="utf-8")
    assert not [t for ok, t in install.doctor(repo, "claude") if "нет файлов карточек" in t]
    other = project(tmp_path / "second")
    (other / "docs" / "tasks").mkdir(parents=True)
    (other / "docs" / "tasks" / "mine.md").write_text("## TASK-7 — своё\n", encoding="utf-8")
    bootstrap.init(other, "claude", level="strict")
    assert not (other / "docs" / "tasks" / "backlog.md").exists()


def test_init_reports_red_gates_and_no_check(tmp_path, home, monkeypatch):
    red = detect.Gate((sys.executable, "-c", "raise SystemExit(1)"), slow=False)
    monkeypatch.setattr(detect, "detect", lambda root: detect.Facts("p", "trunk", None, (red,), ("совет",)))
    repo = project(tmp_path)
    lines, _ = bootstrap.init(repo, "claude")
    assert lines[0] == "совет" and any(line.startswith("красный гейт:") for line in lines)
    assert tomllib.loads((repo / "harness.toml").read_text(encoding="utf-8"))["gates"]["fast"] == []
    lines, _ = bootstrap.init(repo, "claude", force=True, check=False)
    assert not any(line.startswith("красный гейт:") for line in lines)
    assert tomllib.loads((repo / "harness.toml").read_text(encoding="utf-8"))["gates"]["fast"] == [list(red.argv)]


def test_force_twice_in_one_second_keeps_both_backups(tmp_path, home, monkeypatch):
    monkeypatch.setattr(install, "stamp", lambda: "20261116-000000")
    repo = project(tmp_path)
    (repo / "harness.toml").write_text("# первая\n", encoding="utf-8")
    bootstrap.init(repo, "claude", force=True)
    bootstrap.init(repo, "claude", force=True)
    texts = sorted(p.read_text(encoding="utf-8")[:9] for p in repo.glob("harness.toml.bak-*"))
    assert len(texts) == 2 and "# первая\n" in texts


@pytest.mark.parametrize(("agent", "guide"), [("zcode", "AGENTS.md"), ("claude", "CLAUDE.md")])
def test_init_writes_cycle_guide_for_agent(tmp_path, home, agent, guide):
    repo = project(tmp_path)
    lines, _ = bootstrap.init(repo, agent, level="strict")
    text = (repo / guide).read_text(encoding="utf-8")
    assert f"записан раздел цикла: {repo / guide}" in lines
    assert "harness-kit cycle draft <ID>" in text and "субагента `harness-reviewer`" in text
    assert "только после явного слова владельца" in text and "docs/tasks/*.md" in text
    assert "harness-kit cycle accept-chain <ID>" in text and "harness-kit cycle start <ID>" in text
    assert "| «прими <ID>» | Выполни `harness-kit cycle accept-chain <ID>`" in text
    assert "| «покажи <ID>» | Выполни `harness-kit cycle show <ID>`." in text
    assert "| «что ждёт меня?» | Выполни `harness-kit cycle queue`." in text
    assert "| «ответ по <ID>: текст» | Если у карточки открыт `blocker.md`" in text and "«**Рекомендую:**»" in text
    assert "Запиши его в\n   `docs/cycle/<ID>/blocker.md`" in text
    assert "Если escalate, запиши блокер по шагу 9 и остановись." in text


def test_command_runner_guide_uses_review_run(tmp_path, home):
    repo = project(tmp_path)
    bootstrap.init(repo, "codex")
    text = (repo / "AGENTS.md").read_text(encoding="utf-8")
    assert "harness-kit review run <ID>" in text and "субагента" not in text


def test_cycle_guide_keeps_owner_text_and_is_replaced_once(tmp_path, home):
    repo = project(tmp_path)
    (repo / "AGENTS.md").write_text("# Мои правила\n\nНе трогать.\n", encoding="utf-8")
    bootstrap.init(repo, "zcode")
    bootstrap.init(repo, "zcode", force=True)
    text = (repo / "AGENTS.md").read_text(encoding="utf-8")
    assert text.startswith("# Мои правила\n\nНе трогать.\n")
    assert text.count(bootstrap.GUIDE_BEGIN) == 1 and text.count(bootstrap.GUIDE_END) == 1


def test_cli_init_then_commit_follows_level(tmp_path, home, capsys):
    repo = project(tmp_path)
    assert cli.main(["init", "--agent", "claude", "--level", "light", "--project", str(repo)]) == 0
    assert "ok   сторож отклоняет git push воркера" in capsys.readouterr().out
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "правка без карточки")  # хуки стоят и пропускают


def test_cli_init_rejects_unknown_level(tmp_path, home):
    with pytest.raises(SystemExit):
        cli.main(["init", "--agent", "claude", "--level", "lite", "--project", str(tmp_path)])


def test_install_error_names_init(tmp_path):
    with pytest.raises(SystemExit, match=r"harness\.toml.*harness-kit init"):
        install.install(tmp_path, "claude")


# --- Документация ----------------------------------------------------------------

KIT = Path(__file__).resolve().parents[1]


def test_reference_documents_init_and_levels():
    text = (KIT / "docs" / "reference.ru.md").read_text(encoding="utf-8")
    assert "harness-kit init --agent" in text and "## Уровни строгости" in text
    assert all(f"`{level}`" in text for level in policy.LEVELS)


def test_example_policy_names_level():
    data = tomllib.loads((KIT / "examples" / "harness.toml").read_text(encoding="utf-8"))
    assert data["project"]["level"] == "strict"


# --- Воркер кита: [worker], промпт, строки doctor -------------------------------------


def proc_chain(tmp_path: Path, monkeypatch, tty: int, comm: str = "bash") -> None:
    """Заглушка /proc для doctor: процесс 30 с родителем 20 (comm, tty)."""
    root = tmp_path / "proc"
    for pid, name, parent, nr in ((30, "python3", 20, 0), (20, comm, 1, tty)):
        (root / str(pid)).mkdir(parents=True)
        (root / str(pid) / "stat").write_text(f"{pid} ({name}) S {parent} {pid} {pid} {nr} -1", "utf-8")
    monkeypatch.setenv("HARNESS_KIT_PROC", str(root))
    monkeypatch.setenv("HARNESS_KIT_PROC_PID", "30")
    monkeypatch.delenv("HARNESS_ROLE", raising=False)


def test_init_writes_worker_section_and_prompt(tmp_path, home):
    repo = project(tmp_path)
    lines, _ = bootstrap.init(repo, "opencode", level="strict", check=False)
    section = policy.load(repo / "harness.toml").raw["worker"]
    assert section["prompt_file"] == ".harness/worker-prompt.md"
    assert section["owner_hosts"] == ["claude-desktop"]
    prompt = (repo / ".harness" / "worker-prompt.md").read_text(encoding="utf-8")
    assert "карточк" in prompt and "на приёмке" in prompt
    assert "вопросы владельцу в спеке или блокер в `docs/cycle/<ID>/blocker.md`" in prompt
    assert "выполни `harness-kit cycle queue`" in prompt
    assert any("worker-prompt.md" in line for line in lines)


def test_init_force_keeps_owner_prompt(tmp_path, home):
    repo = project(tmp_path)
    bootstrap.init(repo, "opencode", check=False)
    (repo / ".harness" / "worker-prompt.md").write_text("мой промпт", encoding="utf-8")
    bootstrap.init(repo, "opencode", check=False, force=True)
    assert (repo / ".harness" / "worker-prompt.md").read_text(encoding="utf-8") == "мой промпт"


def test_doctor_shows_owner_by_terminal(tmp_path, home, monkeypatch):
    repo = project(tmp_path)
    bootstrap.init(repo, "opencode", level="strict", check=False)
    proc_chain(tmp_path, monkeypatch, tty=34816)
    assert (True, "роль этой сессии: владелец (терминал)") in install.doctor(repo, "opencode")


def test_doctor_shows_unknown_role(tmp_path, home, monkeypatch):
    repo = project(tmp_path)
    bootstrap.init(repo, "codex", level="strict", check=False)
    proc_chain(tmp_path, monkeypatch, tty=0)
    lines = [text for ok, text in install.doctor(repo, "codex") if ok is None and text.startswith("роль")]
    assert lines and "неизвестна" in lines[0] and "HARNESS_ROLE=owner" in lines[0]


def test_doctor_names_owner_host(tmp_path, home, monkeypatch):
    repo = project(tmp_path)
    bootstrap.init(repo, "claude", level="strict", check=False)
    proc_chain(tmp_path, monkeypatch, tty=0, comm="claude-desktop")
    assert (True, "роль этой сессии: владелец (приложение claude-desktop)") in install.doctor(repo, "claude")


def test_doctor_reports_timer(tmp_path, home, monkeypatch):
    repo = project(tmp_path)
    bootstrap.init(repo, "opencode", check=False)
    hint = [text for _, text in install.doctor(repo, "opencode") if text.startswith("воркер:")]
    assert hint == ["воркер: таймер не установлен — harness-kit worker install --agent opencode --every 60m"]
    units = home / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    (units / f"{worker.unit_name(repo)}.timer").write_text("x", encoding="utf-8")
    monkeypatch.setattr(worker, "UNIT_DIR", units)
    assert (True, f"воркер: таймер {worker.unit_name(repo)}.timer установлен") in install.doctor(repo, "opencode")


def test_doctor_zcode_has_no_kit_worker_lines(tmp_path, home):
    repo = project(tmp_path)
    bootstrap.init(repo, "zcode", check=False)
    texts = [text for _, text in install.doctor(repo, "zcode")]
    assert not any(t.startswith(("роль этой сессии", "воркер:")) for t in texts)


@pytest.mark.parametrize("agent", ["claude", "opencode"])
def test_guide_explains_worker_and_owner_role(tmp_path, home, agent):
    repo = project(tmp_path)
    bootstrap.init(repo, agent, check=False)
    guide = (repo / bootstrap.GUIDE_FILES[agent]).read_text(encoding="utf-8")
    assert "harness-kit worker install" in guide and "HARNESS_ROLE=owner" in guide


def test_worker_prompt_mentions_submit() -> None:
    text = install.template("worker-prompt.md", cards_glob="docs/tasks/*.md")
    assert "cycle submit" in text


def test_agent_guide_mentions_auto() -> None:
    text = install.template("agent-guide.md", cards_glob="docs/tasks/*.md", review_step="review run")
    assert "Авто-приёмка" in text
    assert "cycle submit" in text


def test_harness_template_has_verify_section() -> None:
    text = install.template(
        "harness.toml",
        today="2026-11-24",
        project='"demo"',
        level='"strict"',
        main='"main"',
        reviewer='"r"',
        runner='"subagent"',
        cards_glob='"docs/tasks/*.md"',
        review_command="",
        review_code_paths="",
        draft_command="",
        gates_code_paths="",
        fast="",
        slow="",
    )
    assert "[verify]" in text
    assert "auto = false" in text


def test_worker_prompt_is_conditional() -> None:
    text = install.template("worker-prompt.md", cards_glob="docs/tasks/*.md")
    assert "Если авто-режим выключен" in text
