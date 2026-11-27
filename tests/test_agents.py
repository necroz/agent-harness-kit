"""Адаптеры агентов: перевод события, поиск политики, роль сессии, вход хука."""

import json
from pathlib import Path

import pytest

from harness_kit import agents, policy


@pytest.fixture
def project(tmp_path):
    """Проект с harness.toml: секреты .env, защищённый vendor/, основная ветка main."""
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "harness.toml").write_text(
        '[project]\nname = "demo"\n[guard]\nprotected_files = ["vendor"]\n[review]\nreviewer = "demo-reviewer"\n',
        encoding="utf-8",
    )
    return root


def event(tool, tool_input, cwd, **extra):
    return json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd), **extra})


# --- Перевод событий -------------------------------------------------------------


def test_opencode_tool_names_and_args_are_normalized():
    raw = {"tool": "bash", "args": {"command": "git push"}, "directory": "/p", "sessionID": "s1", "agent": "build"}
    assert agents.normalize(raw, "opencode") == {
        "tool_name": "Bash",
        "tool_input": {"command": "git push"},
        "cwd": "/p",
        "session_id": "s1",
        "agent_type": "build",
    }
    assert agents.normalize({"tool": "edit", "args": {"filePath": "/p/a.py"}}, "opencode")["tool_name"] == "Edit"


def test_codex_shell_list_command_becomes_bash_string():
    raw = {"tool_name": "exec_command", "tool_input": {"cmd": ["git", "commit", "-m", "x y"]}, "cwd": "/p"}
    normal = agents.normalize(raw, "codex")
    assert normal["tool_name"] == "Bash" and normal["tool_input"]["command"] == "git commit -m 'x y'"


def test_claude_event_passes_through():
    raw = {"tool_name": "Write", "tool_input": {"file_path": "/p/x"}, "cwd": "/p", "agent_type": "Explore"}
    normal = agents.normalize(raw, "claude")
    assert (normal["tool_name"], normal["agent_type"], normal["tool_input"]) == (
        "Write",
        "Explore",
        {"file_path": "/p/x"},
    )


def test_missing_tool_input_is_empty():
    assert agents.normalize({"tool_name": "Read"}, "zcode")["tool_input"] == {}


# --- Политика проекта -------------------------------------------------------------


def test_policy_is_found_from_cwd(project):
    found = agents.policy_for({"cwd": str(project / "src"), "tool_input": {}}, {})
    assert found is not None and found.name == "demo" and found.root == project.resolve()


def test_policy_is_found_from_file_path_or_cd(project, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    by_path = {"cwd": str(outside), "tool_name": "Write", "tool_input": {"file_path": str(project / "src/a.py")}}
    by_cd = {"cwd": str(outside), "tool_name": "Bash", "tool_input": {"command": f"cd {project} && git push"}}
    assert agents.policy_for(by_path, {}).name == "demo"
    assert agents.policy_for(by_cd, {}).name == "demo"


def test_no_policy_outside_projects(tmp_path):
    assert agents.policy_for({"cwd": str(tmp_path), "tool_input": {}}, {}) is None


def test_forced_policy_wins(project, tmp_path):
    other = tmp_path / "other.toml"
    other.write_text('[project]\nname = "forced"\n', encoding="utf-8")
    found = agents.policy_for({"cwd": str(project), "tool_input": {}}, {"HARNESS_KIT_POLICY": str(other)})
    assert found.name == "forced"


def test_declared_root_and_defaults(tmp_path):
    path = tmp_path / "harness.toml"
    path.write_text('[project]\nroot = "repo"\n', encoding="utf-8")
    loaded = policy.load(path)
    assert loaded.root == (tmp_path / "repo").resolve() and loaded.name == "repo"
    assert loaded.main_branch == "main" and loaded.worker_branch == "worker"
    assert loaded.reviewer == "harness-reviewer" and loaded.prod_db_mark is None and loaded.secret_env is None
    assert loaded.review_dir == loaded.root / ".git" / "review"
    assert Path.home() / ".claude/settings.json" in loaded.hook_files
    assert policy.KIT_ROOT in loaded.hook_files


# --- Роль и вход хука ---------------------------------------------------------------


def test_role_comes_from_environment(project):
    push = event("Bash", {"command": "git push"}, project)
    assert "push" in agents.handle(push, {"HARNESS_ROLE": "worker"}, "claude")
    assert agents.handle(push, {"HARNESS_ROLE": "owner"}, "zcode") is None
    assert agents.handle(push, {}, "claude") is None  # не-ZCode без HARNESS_ROLE=worker: правила воркера не действуют


def test_zcode_without_role_asks_scheduler(project, tmp_path):
    push = event("Bash", {"command": "git push"}, project, session_id="sess_x")
    missing = {"HARNESS_KIT_ZCODE_SCHEDULER_DB": str(tmp_path / "none.sqlite")}
    assert "push" in agents.handle(push, missing, "zcode")  # база недоступна — строже


def test_rules_use_project_policy(project):
    edit = event("Edit", {"file_path": str(project / "vendor/lib.py")}, project)
    assert "защищ" in agents.handle(edit, {"HARNESS_ROLE": "worker"}, "codex")
    secret = event("Read", {"file_path": str(project / ".env")}, project)
    assert "секрет" in agents.handle(secret, {}, "claude")
    verdict = event("Bash", {"command": "harness-kit review verdict L-1"}, project)
    assert "demo-reviewer" in agents.handle(verdict, {}, "claude")
    assert agents.handle(verdict.replace('"cwd"', '"agent_type": "demo-reviewer", "cwd"'), {}, "claude") is None


def test_opencode_event_is_checked(project):
    raw = json.dumps({"tool": "bash", "args": {"command": "git push --force"}, "directory": str(project)})
    assert "push" in agents.handle(raw, {"HARNESS_ROLE": "worker"}, "opencode")


def test_broken_policy_file_denies_inside_project(project):
    (project / "harness.toml").write_text("не toml [", encoding="utf-8")
    reason = agents.handle(event("Bash", {"command": "ls"}, project), {"CLAUDE_PROJECT_DIR": str(project)}, "claude")
    assert "внутренняя ошибка" in reason


def test_scheduler_writes_denied_without_zcode_automation(project):
    toggle = (
        "python3 -c \"import sqlite3; c=sqlite3.connect('/home/u/.zcode/v2/tasks-index.sqlite');"
        ' c.execute(\\"UPDATE automations SET enabled=0 WHERE automation_id=\'automation-1a2b3c4d-x\'\\")"'
    )
    assert "планировщик" in agents.handle(
        event("Bash", {"command": toggle}, project), {"HARNESS_ROLE": "worker"}, "zcode"
    )


def test_kit_itself_is_protected(project):
    edit = event("Edit", {"file_path": str(policy.KIT_ROOT / "harness_kit/guard.py")}, project)
    assert "хук" in agents.handle(edit, {}, "claude")


def test_cli_guard_prints_denial(project, monkeypatch, capsys):
    from harness_kit import cli

    monkeypatch.setenv("HARNESS_ROLE", "worker")
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(event("Bash", {"command": "git push"}, project)))
    assert cli.main(["guard", "--agent", "claude"]) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and out["permissionDecisionReason"].startswith("[harness-kit]")


def test_opencode_v2_shell_tool_is_bash(project):
    """OpenCode 2.3: инструмент оболочки называется shell (проверено вживую 2026-11-16)."""
    assert agents.normalize({"tool": "shell", "args": {"command": "ls"}}, "opencode")["tool_name"] == "Bash"
    raw = json.dumps({"tool": "shell", "args": {"command": "git push"}, "directory": str(project)})
    assert "push" in agents.handle(raw, {"HARNESS_ROLE": "worker"}, "opencode")
