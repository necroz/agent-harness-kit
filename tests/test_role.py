"""Роль сессии: worker | owner | unknown — по переменной, базе ZCode, предку с терминалом и owner_hosts."""

import json
from pathlib import Path

import pytest

from harness_kit import agents, policy


def fake_chain(tmp_path: Path, chain: list[tuple[int, str, int]]) -> dict[str, str]:
    """Заглушка /proc: цепочка (pid, comm, tty_nr) от процесса сторожа вверх; последний — потомок PID 1."""
    root = tmp_path / "proc"
    for i, (pid, comm, tty) in enumerate(chain):
        parent = chain[i + 1][0] if i + 1 < len(chain) else 1
        (root / str(pid)).mkdir(parents=True, exist_ok=True)
        (root / str(pid) / "stat").write_text(f"{pid} ({comm}) S {parent} {pid} {pid} {tty} -1 4194560 0 0", "utf-8")
    return {"HARNESS_KIT_PROC": str(root), "HARNESS_KIT_PROC_PID": str(chain[0][0] if chain else 999)}


NO_EVIDENCE = [(30, "python3", 0), (20, "opencode", 0), (10, "systemd", 0)]
TTY_CHAIN = [(30, "python3", 0), (20, "opencode.exe", 0), (10, "opencode", 34816)]


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "harness.toml").write_text(
        '[project]\nname = "demo"\n[cycle]\nroot = "docs/cycle"\nowner_session_approves = true\n', encoding="utf-8"
    )
    return root


def bash(project: Path, command: str) -> str:
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(project)})


def load(project: Path) -> policy.Policy:
    return policy.load(project / "harness.toml")


def test_env_wins_over_terminal(tmp_path):
    env = {"HARNESS_ROLE": "worker", **fake_chain(tmp_path, TTY_CHAIN)}
    assert agents.role({}, "claude", env) == "worker"


def test_tty_ancestor_is_owner(tmp_path):
    assert agents.role({}, "opencode", fake_chain(tmp_path, TTY_CHAIN)) == "owner"


def test_owner_host_is_owner(tmp_path):
    env = fake_chain(tmp_path, [(30, "claude", 0), (20, "claude-desktop", 0)])
    assert agents.role({}, "claude", env) == "owner"


def test_empty_owner_hosts_gives_unknown(tmp_path, project):
    (project / "harness.toml").write_text('[project]\nname = "demo"\n[worker]\nowner_hosts = []\n', encoding="utf-8")
    env = fake_chain(tmp_path, [(30, "claude", 0), (20, "claude-desktop", 0)])
    assert agents.role({}, "claude", env, load(project)) == "unknown"


def test_long_host_name_matches_truncated_comm(tmp_path, project):
    (project / "harness.toml").write_text(
        '[project]\nname = "demo"\n[worker]\nowner_hosts = ["my-very-long-desktop-app"]\n', encoding="utf-8"
    )
    env = fake_chain(tmp_path, [(30, "python3", 0), (20, "my-very-long-de", 0)])
    assert agents.role({}, "codex", env, load(project)) == "owner"


def test_no_evidence_is_unknown(tmp_path):
    assert agents.role({}, "codex", fake_chain(tmp_path, NO_EVIDENCE)) == "unknown"


def test_missing_proc_is_unknown(tmp_path):
    env = {"HARNESS_KIT_PROC": str(tmp_path / "nothing"), "HARNESS_KIT_PROC_PID": "42"}
    assert agents.role({}, "claude", env) == "unknown"


def test_comm_with_parens_and_spaces(tmp_path):
    assert agents.role({}, "claude", fake_chain(tmp_path, [(30, "a) b", 5)])) == "owner"


def test_parent_loop_stops(tmp_path):
    root = tmp_path / "proc" / "30"
    root.mkdir(parents=True)
    (root / "stat").write_text("30 (loop) S 30 30 30 0 -1", "utf-8")
    env = {"HARNESS_KIT_PROC": str(tmp_path / "proc"), "HARNESS_KIT_PROC_PID": "30"}
    assert agents.role({}, "claude", env) == "unknown"


def test_depth_limit(tmp_path):
    chain = [(1000 + i, "sh", 0) for i in range(70)]
    chain[-1] = (chain[-1][0], "bash", 34816)
    assert agents.role({}, "claude", fake_chain(tmp_path, chain)) == "unknown"


def test_ancestors_reads_name_and_tty(tmp_path):
    env = fake_chain(tmp_path, TTY_CHAIN)
    assert agents.ancestors(Path(env["HARNESS_KIT_PROC"]), 30) == [
        ("python3", 0),
        ("opencode.exe", 0),
        ("opencode", 34816),
    ]


def test_zcode_unknown_session_is_worker(tmp_path):
    env = {"HARNESS_KIT_ZCODE_SCHEDULER_DB": str(tmp_path / "missing.sqlite"), **fake_chain(tmp_path, TTY_CHAIN)}
    assert agents.role({"session_id": "s"}, "zcode", env) == "worker"


# --- Сторож ------------------------------------------------------------------------


def test_unknown_cannot_approve(tmp_path, project):
    reason = agents.handle(bash(project, "harness-kit cycle approve T-1"), fake_chain(tmp_path, NO_EVIDENCE), "claude")
    assert reason and "признака владельца" in reason


def test_owner_can_approve(tmp_path, project):
    assert (
        agents.handle(bash(project, "harness-kit cycle approve T-1"), fake_chain(tmp_path, TTY_CHAIN), "opencode")
        is None
    )


def test_owner_env_can_approve(tmp_path, project):
    env = {"HARNESS_ROLE": "owner", **fake_chain(tmp_path, NO_EVIDENCE)}
    assert agents.handle(bash(project, "harness-kit cycle hold T-1"), env, "codex") is None


def test_worker_still_cannot_approve(tmp_path, project):
    env = {"HARNESS_ROLE": "worker", **fake_chain(tmp_path, TTY_CHAIN)}
    reason = agents.handle(bash(project, "harness-kit cycle approve T-1"), env, "claude")
    assert reason and "владелец" in reason and "признака" not in reason


def test_unknown_gets_no_worker_rules(tmp_path, project):
    assert agents.handle(bash(project, "git push"), fake_chain(tmp_path, NO_EVIDENCE), "claude") is None


@pytest.mark.parametrize("action", ["install", "remove"])
def test_worker_cannot_change_own_schedule(tmp_path, project, action):
    env = {"HARNESS_ROLE": "worker", **fake_chain(tmp_path, NO_EVIDENCE)}
    reason = agents.handle(bash(project, f"harness-kit worker {action} --agent opencode"), env, "opencode")
    assert reason and "расписание воркера" in reason


def test_owner_may_install_timer(tmp_path, project):
    command = bash(project, "harness-kit worker install --agent opencode")
    assert agents.handle(command, fake_chain(tmp_path, TTY_CHAIN), "opencode") is None


def test_unknown_role_value_is_unknown(tmp_path):
    """Опечатка в HARNESS_ROLE не уходит в проверку терминала: роль неизвестна, приёмка закрыта."""
    env = {"HARNESS_ROLE": "wroker", **fake_chain(tmp_path, TTY_CHAIN)}
    assert agents.role({}, "claude", env) == "unknown"


def test_role_verifier_from_env() -> None:
    assert agents.role_evidence({}, "claude", {"HARNESS_ROLE": "verifier"}) == ("verifier", "HARNESS_ROLE")
