"""Журнал решений сторожа: HARNESS_GUARD_LOG, имена сработавших правил."""

import json

import pytest

from harness_kit import agents, guard


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "harness.toml").write_text(
        '[project]\nname = "demo"\n[guard]\nprotected_files = ["vendor"]\n[review]\nreviewer = "demo-reviewer"\n',
        encoding="utf-8",
    )
    return root


def event(tool, tool_input, cwd, **extra):
    return json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd), **extra})


def test_allow_is_logged(project, tmp_path):
    log = tmp_path / "guard.jsonl"
    env = {"HARNESS_ROLE": "worker", "HARNESS_GUARD_LOG": str(log)}
    assert agents.handle(event("Bash", {"command": "git status"}, project), env, "claude") is None
    entry = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["decision"] == "allow" and entry["rules"] == [] and entry["raw"] == "git status"
    assert entry["role"] == "worker"


def test_deny_names_rule(project, tmp_path):
    log = tmp_path / "guard.jsonl"
    env = {"HARNESS_ROLE": "worker", "HARNESS_GUARD_LOG": str(log)}
    reason = agents.handle(event("Bash", {"command": "git push"}, project), env, "claude")
    entry = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["decision"] == "deny" and entry["rules"] == ["rewrite_history"] and entry["reason"] == reason


def test_write_ban_rules_have_names():
    assert guard.edit_hooks.__name__ == "edit_hooks"
    assert guard.edit_protected.__name__ == "edit_protected"


def test_no_variable_no_file(project, tmp_path):
    agents.handle(event("Bash", {"command": "git push"}, project), {"HARNESS_ROLE": "worker"}, "claude")
    assert list(tmp_path.glob("*.jsonl")) == []


def test_unwritable_log_keeps_decision(project, tmp_path):
    env = {"HARNESS_ROLE": "worker", "HARNESS_GUARD_LOG": str(tmp_path / "нет" / "каталога" / "g.jsonl")}
    assert agents.handle(event("Bash", {"command": "git push"}, project), env, "claude") is not None


def test_call_outside_project_skips_role_lookup(project, tmp_path, monkeypatch):
    def explode(*_args, **_kwargs):
        raise RuntimeError("role не должен вызываться")

    monkeypatch.setattr(agents, "role", explode)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    assert agents.handle(event("Bash", {"command": "git push"}, outside), {"HARNESS_KIT_POLICY": str(project / "harness.toml")}, "claude") is None
