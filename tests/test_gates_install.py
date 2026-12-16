"""Гейты pre-commit, ревьюер-команда, установка в проект и проверка установки."""

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from harness_kit import cli, gates, install, policy, review, secrets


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


PY = sys.executable


def gates_toml(fast: list[list[str]], slow: list[list[str]]) -> str:
    return f'[gates]\ncode_paths = "^src/"\nfast = {json.dumps(fast)}\nslow = {json.dumps(slow)}\n'


# --- Гейты ---------------------------------------------------------------------


def test_failed_gate_rejects_commit_with_log_tail(tmp_path, capsys):
    repo = make_repo(tmp_path / "r", gates_toml([[PY, "-c", "print('ok')"]], [[PY, "-c", "print('boom'); exit(3)"]]))
    stage(repo, "src/a.py")
    assert gates.run(repo, policy.load(repo / "harness.toml")) == 1
    out = capsys.readouterr().out
    assert "ok (" in out and "УПАЛ rc=3" in out and "    boom" in out and "коммит отклонён" in out


def test_slow_gates_wait_for_fast_ones(tmp_path, capsys):
    marker = tmp_path / "slow-ran"
    repo = make_repo(tmp_path / "r", gates_toml([[PY, "-c", "exit(1)"]], [[PY, "-c", f"open({str(marker)!r}, 'w')"]]))
    stage(repo, "src/a.py")
    assert gates.run(repo, policy.load(repo / "harness.toml")) == 1
    assert not marker.exists()


def test_green_gates_pass_and_docs_skip(tmp_path, capsys):
    repo = make_repo(tmp_path / "r", gates_toml([[PY, "-c", "pass"]], [[PY, "-c", "pass"]]))
    stage(repo, "docs/a.md")
    assert gates.run(repo, policy.load(repo / "harness.toml")) == 0
    assert "нет кода" in capsys.readouterr().out
    stage(repo, "src/a.py")
    assert gates.run(repo, policy.load(repo / "harness.toml")) == 0
    assert "все гейты зелёные" in capsys.readouterr().out


def test_missing_gate_binary_is_a_failure(tmp_path, capsys):
    repo = make_repo(tmp_path / "r", gates_toml([["/nonexistent/tool"]], []))
    stage(repo, "src/a.py")
    assert gates.run(repo, policy.load(repo / "harness.toml")) == 1
    assert "rc=127" in capsys.readouterr().out


# --- Ревьюер-команда ---------------------------------------------------------


def answers(*, bad: bool = False) -> dict:
    items = [{"q": q.number, "answer": q.expected, "evidence": "src/a.py:1"} for q in review.DEFAULT_QUESTIONS]
    if bad:
        items[1]["answer"] = "да"
    return {"answers": items, "fixes": ["убрать лишнее"] if bad else []}


def command_repo(tmp_path, script: str) -> Path:
    harness = (
        '[review]\nrunner = "command"\ncard_id = \'T-\\d+\'\ncards_glob = "cards.md"\n'
        f"command = {json.dumps([PY, '-c', script])}\n"
    )
    repo = make_repo(tmp_path / "r", harness)
    (repo / "cards.md").write_text("## T-1 — x\n- Файлы: `src/a.py`.\n", encoding="utf-8")
    stage(repo, "src/a.py")
    return repo


def test_command_reviewer_writes_verdict_from_its_answer(tmp_path):
    script = (
        f"import sys; print('Ответ:', {json.dumps(answers(), ensure_ascii=False)!r}); assert 'packet-' in sys.argv[-1]"
    )
    repo = command_repo(tmp_path, script)
    path = review.run_reviewer(repo, ["T-1"], review.rules_from(policy.load(repo / "harness.toml")))
    assert json.loads(path.read_text(encoding="utf-8"))["verdict"] == "approve"
    assert review.check(repo, "T-1: x", review.rules_from(policy.load(repo / "harness.toml"))) == []


def test_command_reviewer_failure_is_reported(tmp_path):
    repo = command_repo(tmp_path, "import sys; sys.stderr.write('нет сети'); sys.exit(4)")
    with pytest.raises(ValueError, match="кодом 4: нет сети"):
        review.run_reviewer(repo, ["T-1"], review.rules_from(policy.load(repo / "harness.toml")))


def test_command_reviewer_without_json_is_refused(tmp_path):
    repo = command_repo(tmp_path, "print('не знаю')")
    with pytest.raises(ValueError, match="нет JSON"):
        review.run_reviewer(repo, ["T-1"], review.rules_from(policy.load(repo / "harness.toml")))


def test_subagent_mode_cannot_run_command(tmp_path):
    repo = make_repo(tmp_path / "r", "[review]\n")
    stage(repo, "src/a.py")
    with pytest.raises(ValueError, match="runner = command"):
        review.run_reviewer(repo, ["T-1"], review.rules_from(policy.load(repo / "harness.toml")))


def test_command_mode_hint_and_packet_text(tmp_path):
    repo = command_repo(tmp_path, "pass")
    rules = review.rules_from(policy.load(repo / "harness.toml"))
    (problem,) = review.check(repo, "T-1: x", rules)
    assert "harness-kit review run T-1" in problem
    assert "Верни ТОЛЬКО JSON" in review.write_packet(repo, ["T-1"], rules).read_text(encoding="utf-8")


def test_cli_review_run_reports_bad_answer(tmp_path, monkeypatch, capsys):
    script = f"print({json.dumps({'answers': []})!r})"
    repo = command_repo(tmp_path, script)
    monkeypatch.chdir(repo)
    assert cli.main(["review", "run", "T-1"]) == 2
    assert "ответы не приняты" in capsys.readouterr().err


def test_questions_can_come_from_policy(tmp_path):
    harness = '[[review.questions]]\ntext = "Есть ли SQL мимо ToolGuard?"\nexpected = "нет"\n'
    repo = make_repo(tmp_path / "r", harness)
    rules = review.rules_from(policy.load(repo / "harness.toml"))
    assert [(q.number, q.text, q.expected, q.not_applicable) for q in rules.questions] == [
        (1, "Есть ли SQL мимо ToolGuard?", "нет", False)
    ]


# --- Установка и проверка -----------------------------------------------------


HARNESS = '[project]\nname = "demo"\n[review]\nreviewer = "demo-reviewer"\n'


def test_install_claude_writes_hooks_and_is_idempotent(tmp_path, home):
    repo = make_repo(tmp_path / "r", HARNESS)
    settings = repo / ".claude" / "settings.json"
    settings.parent.mkdir()
    foreign = {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-check"}]}
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [foreign]}, "model": "x"}), encoding="utf-8")
    (repo / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\necho old\n", encoding="utf-8")
    first = install.install(repo, "claude")
    data = json.loads(settings.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    assert groups[0] == foreign and data["model"] == "x"
    assert "guard --agent claude" in groups[1]["hooks"][0]["command"]
    assert "harness-kit review packet" in (repo / ".claude" / "agents" / "demo-reviewer.md").read_text(encoding="utf-8")
    assert list((repo / ".git" / "hooks").glob("pre-commit.bak-*"))
    assert any("ссылка" in line for line in first)
    second = install.install(repo, "claude")
    assert all(line.startswith(("без изменений", "пропущен")) for line in second)
    assert len(json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]) == 2


def test_doctor_after_install(tmp_path, home):
    repo = make_repo(tmp_path / "r", HARNESS)
    assert not all(ok for ok, _ in install.doctor(repo, "claude"))
    install.install(repo, "claude")
    checks = install.doctor(repo, "claude")
    assert all(ok for ok, _ in checks), checks


def test_doctor_without_policy(tmp_path):
    assert install.doctor(tmp_path, "claude") == [(False, "нет harness.toml")]


def test_install_without_policy_is_refused(tmp_path):
    with pytest.raises(SystemExit, match=r"harness\.toml"):
        install.install(tmp_path, "claude")


@pytest.mark.parametrize(
    ("kind", "rel", "needle"),
    [
        ("codex", ".codex/hooks.json", "guard --agent codex"),
        ("opencode", ".opencode/plugins/harness-guard.ts", '"guard", "--agent", "opencode"'),
        ("opencode", ".opencode/agents/demo-reviewer.md", "mode: subagent\nmodel: oc/m"),
    ],
)
def test_install_other_agents(tmp_path, home, kind, rel, needle):
    repo = make_repo(tmp_path / "r", HARNESS)
    install.install(repo, kind, model="oc/m")
    assert needle in (repo / rel).read_text(encoding="utf-8")


def test_install_zcode_goes_to_user_config(tmp_path, home):
    repo = make_repo(tmp_path / "r", HARNESS)
    install.install(repo, "zcode", model="prov/model")
    config = json.loads((home / ".zcode" / "cli" / "config.json").read_text(encoding="utf-8"))
    hook = config["hooks"]["events"]["PreToolUse"][0]["hooks"][0]
    assert hook["args"][-2:] == ["--agent", "zcode"] and hook["onError"] == "allow"
    agent = (home / ".zcode" / "agents" / "demo-reviewer.md").read_text(encoding="utf-8")
    assert "model: prov/model\nthoughtLevel: max" in agent


def test_launcher_link_is_not_overwritten(home):
    link = home / ".local" / "bin" / "harness-kit"
    link.parent.mkdir(parents=True)
    link.write_text("чужой", encoding="utf-8")
    assert install.link_launcher().startswith("пропущен")


def test_cli_install_and_doctor(tmp_path, home, monkeypatch, capsys):
    repo = make_repo(tmp_path / "r", HARNESS)
    assert cli.main(["install", "--agent", "claude", "--project", str(repo)]) == 0
    assert cli.main(["doctor", "--agent", "claude", "--project", str(repo)]) == 0
    assert "ok   сторож отклоняет git push воркера" in capsys.readouterr().out


def test_cli_memory_uses_policy_root(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path / "r", '[memory]\nroot = "notes"\n')
    (repo / "notes").mkdir()
    (repo / "notes" / "DECISIONS.md").write_text("## D-1. Первое\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    assert cli.main(["memory", "split", "decisions"]) == 0
    assert cli.main(["memory", "add", "decisions", "Второе"]) == 0
    assert capsys.readouterr().out.strip().endswith("0002-D-2.md")


def test_cli_gates_without_policy_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match=r"harness\.toml"):
        cli.main(["gates"])


def test_install_opencode_writes_drafter(tmp_path, home):
    repo = make_repo(tmp_path / "r", HARNESS)
    install.install(repo, "opencode")
    text = (repo / ".opencode" / "agents" / "drafter.md").read_text(encoding="utf-8")
    assert "Верни ТОЛЬКО JSON" in text
    assert "effect: deny" in text


def test_opencode_drafter_allows_only_reading(tmp_path, home):
    """Проектировщик не меняет файлы: запрещено всё, разрешены только read, grep и glob (не shell и не edit)."""
    repo = make_repo(tmp_path / "r", HARNESS)
    install.install(repo, "opencode")
    text = (repo / ".opencode" / "agents" / "drafter.md").read_text(encoding="utf-8")
    front = text.split("---")[1]
    rules = [tuple(line.split(": ", 1)[1].strip('"') for line in block.strip().splitlines()) for block in front.split("  - ")[1:]]
    assert rules[0] == ("*", "*", "deny")
    assert {action for action, _, effect in rules if effect == "allow"} == {"read", "grep", "glob"}


def test_install_codex_prints_draft_hint(tmp_path, home):
    repo = make_repo(tmp_path / "r", HARNESS)
    lines = install.install(repo, "codex")
    assert any("cycle.draft_command" in line for line in lines)


def test_example_policy_has_cycle():
    text = (Path(__file__).resolve().parents[1] / "examples" / "harness.toml").read_text(encoding="utf-8")
    assert tomllib.loads(text)["cycle"]["root"] == "docs/cycle"


def test_reference_documents_skills():
    text = (Path(__file__).resolve().parents[1] / "docs" / "reference.ru.md").read_text(encoding="utf-8")
    assert "[skills]" in text
    assert "ub-mode" in text


def test_reference_documents_cycle():
    text = (Path(__file__).resolve().parents[1] / "docs" / "reference.ru.md").read_text(encoding="utf-8")
    assert "cycle draft" in text and "cycle approve" in text


@pytest.mark.parametrize(
    ("argv", "name"),
    [
        (["/v/.venv/bin/ruff", "check", "src"], "ruff check"),
        (["env", "PYTHONPATH=src", "/v/.venv/bin/mypy"], "mypy"),
        (["env", "A=1", "B=2", "/v/.venv/bin/pytest", "-q"], "pytest"),
        (["env", "PYTHONPATH=src", "/v/python", "evals/run.py"], "python evals/run.py"),
    ],
)
def test_gate_name_skips_env_assignments(argv, name):
    assert gates.gate_name(argv) == name


def test_gates_do_not_inherit_repo_bound_git_env(tmp_path, monkeypatch, capsys):
    # В hook-е worktree git передаёт абсолютные GIT_DIR и GIT_INDEX_FILE: вложенный git
    # в тестах проекта писал бы в репозиторий карточки (core.bare, user.email).
    probe = "import os, sys; sys.exit(any(k in os.environ for k in ('GIT_DIR', 'GIT_INDEX_FILE', 'GIT_WORK_TREE')))"
    repo = make_repo(tmp_path / "r", gates_toml([[PY, "-c", probe]], []))
    stage(repo, "src/a.py")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git" / "index"))
    monkeypatch.setenv("GIT_EDITOR", ":")
    assert gates.run(repo, policy.load(repo / "harness.toml")) == 0


# --- doctor: секреты, gitleaks, lock-файл ---------------------------------------


def test_secret_file_checks(tmp_path):
    repo = make_repo(tmp_path / "r", '[project]\nlevel = "standard"\n')
    pol = policy.load(repo / "harness.toml")
    assert (None, ".env: не в .gitignore — файла нет, но добавьте .env в .gitignore заранее") in install.secret_checks(
        pol
    )
    (repo / ".env").write_text("A=1\n", encoding="utf-8")
    assert (False, ".env: не в .gitignore") in install.secret_checks(pol)
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    assert (True, ".env: в .gitignore, git не отслеживает") in install.secret_checks(pol)
    git(repo, "add", "-f", ".env")
    assert (False, ".env: отслеживается git — удалите из индекса: git rm --cached .env") in install.secret_checks(pol)


def test_gitleaks_line(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "r", "")
    pol = policy.load(repo / "harness.toml")
    monkeypatch.setattr(secrets.shutil, "which", lambda name, path=None: None)
    assert (
        None,
        "gitleaks не найден: проверка секретов работает только на встроенных правилах",
    ) in install.secret_checks(pol)
    monkeypatch.setattr(secrets.shutil, "which", lambda name, path=None: "/usr/bin/gitleaks")
    assert (True, "gitleaks: /usr/bin/gitleaks") in install.secret_checks(pol)


PY_DEPS = '[project]\nname = "x"\ndependencies = ["requests"]\n'


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {"pyproject.toml": PY_DEPS},
            (None, "lock-файл: pyproject.toml есть, а uv.lock | poetry.lock | pdm.lock в git нет"),
        ),
        ({"pyproject.toml": PY_DEPS, "uv.lock": ""}, (True, "lock-файл: uv.lock")),
        ({"pyproject.toml": '[project]\nname = "x"\ndependencies = []\n'}, None),
        ({"pyproject.toml": '[tool.poetry.dependencies]\npython = "^3.11"\n'}, None),
        (
            {"pyproject.toml": '[tool.poetry.dependencies]\npython = "^3.11"\nrequests = "*"\n', "poetry.lock": ""},
            (True, "lock-файл: poetry.lock"),
        ),
        ({"pyproject.toml": "not toml ["}, None),
        (
            {"package.json": '{"devDependencies": {"a": "1"}}'},
            (
                None,
                "lock-файл: package.json есть, а package-lock.json | pnpm-lock.yaml | yarn.lock | bun.lock | bun.lockb в git нет",
            ),
        ),
        ({"go.mod": "module x\nrequire a v1\n", "go.sum": ""}, (True, "lock-файл: go.sum")),
        ({"Cargo.toml": '[dependencies]\nserde = "1"\n'}, (None, "lock-файл: Cargo.toml есть, а Cargo.lock в git нет")),
    ],
)
def test_lock_checks(tmp_path, files, expected):
    repo = make_repo(tmp_path / "r", "")
    for rel, text in files.items():
        stage(repo, rel, text)
    assert install.lock_checks(repo) == ([] if expected is None else [expected])


def test_untracked_lock_file_does_not_count(tmp_path):
    repo = make_repo(tmp_path / "r", "")
    stage(repo, "pyproject.toml", PY_DEPS)
    (repo / "uv.lock").write_text("", encoding="utf-8")
    assert install.lock_checks(repo) == [
        (None, "lock-файл: pyproject.toml есть, а uv.lock | poetry.lock | pdm.lock в git нет")
    ]


def test_doctor_advice_on_secrets_only_with_explicit_level(tmp_path, home, monkeypatch):
    monkeypatch.setattr(secrets.shutil, "which", lambda name, path=None: None)
    standard = make_repo(tmp_path / "s", '[project]\nlevel = "standard"\n')
    assert any(t.startswith("gitleaks не найден") for ok, t in install.doctor(standard, "claude") if ok is None)
    for name, text in (("l", '[project]\nlevel = "light"\n'), ("o", '[project]\nname = "demo"\n')):
        repo = make_repo(tmp_path / name, text)
        (repo / ".env").write_text("A=1\n", encoding="utf-8")
        checks = install.doctor(repo, "claude")
        assert not [t for ok, t in checks if ok is None and ("gitleaks" in t or ".env" in t)]
        assert (False, ".env: не в .gitignore") in checks


def test_doctor_finds_gitleaks_on_hook_path(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "gitleaks").write_text("#!/bin/sh\n", encoding="utf-8")
    (folder / "gitleaks").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    repo = make_repo(tmp_path / "r", "")
    assert (True, f"gitleaks: {folder / 'gitleaks'}") in install.secret_checks(policy.load(repo / "harness.toml"))
    assert secrets.gitleaks_binary(gates.secrets_env()) == str(folder / "gitleaks")


def test_bun_text_lock_counts(tmp_path):
    repo = make_repo(tmp_path / "r", "")
    stage(repo, "package.json", '{"dependencies": {"a": "1"}}')
    stage(repo, "bun.lock", "")
    assert install.lock_checks(repo) == [(True, "lock-файл: bun.lock")]


def test_reference_documents_doctor_exit_code_for_env():
    text = (Path(__file__).parents[1] / "docs" / "reference.ru.md").read_text(encoding="utf-8")
    assert "кодом возврата 1" in text and ".gitignore" in text


def test_verify_checks_missing_command(tmp_path):
    pol = policy.from_dict({"project": {"level": "strict"}, "cycle": {"auto": True}}, tmp_path)
    checks = install.verify_checks(pol)
    assert (False, "авто-режим: нет verify.command") in checks


def test_verify_checks_section_without_auto(tmp_path):
    pol = policy.from_dict({"project": {"level": "strict"}, "verify": {"command": ["codex"]}}, tmp_path)
    checks = install.verify_checks(pol)
    assert (None, "verify: секция есть, cycle.auto выключен") in checks


def test_verify_checks_requires_card_placeholder(tmp_path):
    pol = policy.from_dict(
        {
            "project": {"level": "strict"},
            "branches": {"worker": "worker"},
            "cycle": {"auto": True},
            "verify": {"command": ["codex"]},
        },
        tmp_path,
    )
    checks = install.verify_checks(pol)
    assert (False, "авто-режим: в branches.worker нет <ID>") in checks


def test_verify_checks_warns_same_command(tmp_path):
    pol = policy.from_dict(
        {
            "project": {"level": "strict"},
            "branches": {"worker": "card/<ID>"},
            "worker": {"command": ["codex", "exec"]},
            "cycle": {"auto": True},
            "verify": {"command": ["codex", "exec"]},
        },
        tmp_path,
    )
    checks = install.verify_checks(pol)
    assert (None, "verify.command совпадает с worker.command: задайте другую модель") in checks


def test_fast_preview_does_not_change_commit_or_branch_gates(tmp_path, monkeypatch, capsys):
    fast = [[PY, "-c", "open('ran', 'w').close()"]]
    repo = make_repo(tmp_path / "r", gates_toml(fast, [[PY, "-c", "exit(1)"]]))
    monkeypatch.chdir(repo)
    assert cli.main(["gates", "--fast"]) == 1
    stage(repo, "src/a.py")
    assert cli.main(["gates", "--fast"]) == 0
    assert (repo / "ran").exists()
    assert "медленные не запускались" in capsys.readouterr().out
    assert cli.main(["gates"]) == 1
    assert gates.run_all(repo, policy.load(repo / "harness.toml"), tmp_path / "logs")


def test_fast_preview_blocks_failures_and_secrets(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "r", gates_toml([[PY, "-c", "exit(1)"]], []))
    monkeypatch.chdir(repo)
    stage(repo, "src/a.py")
    assert cli.main(["gates", "--fast"]) == 1
    stage(repo, "docs/key.md", "-----BEGIN RSA PRIVATE KEY-----\n")
    git(repo, "rm", "--cached", "src/a.py")
    assert cli.main(["gates", "--fast"]) == 1


@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize("rel", ["src/a.py", "src/untracked.py"])
def test_worker_checks_only_complete_code_index(tmp_path, fast, rel):
    repo = make_repo(tmp_path / "r", gates_toml([], []) + "[cycle]\nauto = true\n")
    stage(repo, "src/a.py")
    pol = policy.load(repo / "harness.toml")
    (repo / rel).write_text("extra = 2\n")
    assert gates.run(repo, pol, fast_only=fast) == 1
    git(repo, "add", rel)
    (repo / "notes.md").write_text("local")
    assert gates.run(repo, pol, fast_only=fast) == 0


@pytest.mark.parametrize("restage", [False, True])
def test_fast_gate_cannot_silently_change_checked_code(tmp_path, restage):
    cmd = "open('src/a.py', 'w').write('changed')"
    if restage:
        cmd += "; import subprocess; subprocess.check_call(['git', 'add', 'src/a.py'])"
    repo = make_repo(tmp_path / "r", gates_toml([[PY, "-c", cmd]], []))
    stage(repo, "src/a.py")
    assert gates.run(repo, policy.load(repo / "harness.toml"), fast_only=True) == 1


def test_docs_commit_still_allowed_but_fast_preview_catches_unstaged_code(tmp_path):
    repo = make_repo(tmp_path / "r", gates_toml([], []) + "[cycle]\nauto = true\n")
    stage(repo, "docs/status.md")
    (repo / "src").mkdir()
    (repo / "src/new.py").touch()
    pol = policy.load(repo / "harness.toml")
    assert gates.run(repo, pol, fast_only=True) == 1
    assert gates.run(repo, pol) == 0


def test_auto_gates_preserve_distinct_success_logs_and_timings(tmp_path):
    cmd = [PY, "-c", "print('unit ok')"]
    repo = make_repo(tmp_path / "r", gates_toml([cmd], [cmd]) + "[cycle]\nauto = true\n")
    stage(repo, "src/a.py")
    pol = policy.load(repo / "harness.toml")
    for fast in (True, False):
        assert gates.run(repo, pol, fast_only=fast) == 0
    reports = list((repo / ".git/harness/gates").glob("*/summary.json"))
    assert len(reports) == 2
    for report in reports:
        data = json.loads(report.read_text())
        assert data["diff_sha256"] == review.diff_hash(repo)
        assert data["branch"] == "worker"
        assert len(data["checks"]) == (1 if data["fast_only"] else 2)
        for check in data["checks"]:
            assert check["seconds"] >= 0
            assert (report.parent / check["log"]).read_text().strip() == "unit ok"
        assert len(list(report.parent.glob("*.log"))) == len(data["checks"])
