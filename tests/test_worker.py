"""Воркер кита: запуск агента без интерфейса с ролью worker и таймер systemd."""

import contextlib
import fcntl
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import ClassVar

import pytest

from harness_kit import policy, worker

PROMPT = "Возьми следующую карточку {не формат}"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def make_repo(tmp_path: Path, worker_section: str) -> Path:
    repo = tmp_path / "demo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "harness.toml").write_text(f'[project]\nname = "demo"\n{worker_section}', encoding="utf-8")
    (repo / ".harness").mkdir()
    (repo / ".harness" / "worker-prompt.md").write_text(PROMPT, encoding="utf-8")
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path, '[worker]\nprompt_file = ".harness/worker-prompt.md"\n')


def settings_of(repo: Path) -> worker.Settings:
    return worker.settings(policy.load(repo / "harness.toml"))


class FakePopen:
    calls: ClassVar[list[dict]] = []

    def __init__(self, argv, **kwargs):
        FakePopen.calls.append({"argv": argv, **kwargs})
        self.pid = 999_999_999  # нет такого процесса: killpg безопасен

    def wait(self, timeout=None):
        return 0


# --- Команда агента -------------------------------------------------------------


def test_opencode_command_is_standalone(repo):
    argv = worker.command_for("opencode", "P", settings_of(repo))
    assert argv == ["opencode", "run", "--standalone", "--auto", "--title", "harness worker", "P"]


def test_claude_and_codex_defaults(repo):
    s = settings_of(repo)
    assert worker.command_for("claude", "P", s) == ["claude", "-p", "P", "--permission-mode", "bypassPermissions"]
    assert worker.command_for("codex", "P", s) == ["codex", "exec", "--sandbox", "workspace-write", "P"]


def test_custom_command_replaces_whole_word_only(tmp_path):
    repo = make_repo(
        tmp_path, '[worker]\nprompt_file = ".harness/worker-prompt.md"\ncommand = ["x", "{prompt}", "a{prompt}b"]\n'
    )
    assert worker.command_for("codex", "P {}", settings_of(repo)) == ["x", "P {}", "a{prompt}b"]


def test_zcode_refused(repo):
    with pytest.raises(SystemExit, match="планировщик"):
        worker.command_for("zcode", "P", settings_of(repo))


def test_missing_section_hint(tmp_path):
    repo = make_repo(tmp_path, "")
    with pytest.raises(SystemExit, match=r"\[worker\]"):
        settings_of(repo)


def test_missing_prompt_file_hint(tmp_path):
    repo = make_repo(tmp_path, '[worker]\nprompt_file = "nope.md"\n')
    with pytest.raises(SystemExit, match=r"nope\.md"):
        settings_of(repo)


def test_default_timeout(repo):
    assert settings_of(repo).timeout == 3600


# --- Запуск ----------------------------------------------------------------------


def test_run_sets_worker_role_and_cwd(repo):
    FakePopen.calls = []
    code, _ = worker.run(repo, "opencode", popen=FakePopen)
    (call,) = FakePopen.calls
    assert code == 0
    assert call["env"]["HARNESS_ROLE"] == "worker"
    assert Path(call["cwd"]) == repo
    assert call["argv"][-1] == PROMPT
    assert call["start_new_session"] is True


def test_busy_lock_skips_agent(repo):
    FakePopen.calls = []
    lock = repo / ".git" / "harness" / "worker.lock"
    lock.parent.mkdir(parents=True)
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, message = worker.run(repo, "opencode", popen=FakePopen)
    assert (code, FakePopen.calls) == (0, [])
    assert "уже работает" in message


def test_timeout_kills_agent_group(tmp_path):
    repo = make_repo(
        tmp_path,
        '[worker]\nprompt_file = ".harness/worker-prompt.md"\ncommand = ["sh", "-c", "sleep 30 & sleep 30"]\ntimeout = 1\n',
    )
    started = time.monotonic()
    code, message = worker.run(repo, "codex")
    assert code != 0 and "таймаут" in message
    assert time.monotonic() - started < 10


def test_cli_worker_run(tmp_path, capsys):
    from harness_kit import cli

    repo = make_repo(
        tmp_path, '[worker]\nprompt_file = ".harness/worker-prompt.md"\ncommand = ["sh", "-c", "exit 3"]\n'
    )
    assert cli.main(["worker", "run", "--agent", "codex", "--project", str(repo)]) == 3
    assert "кодом 3" in capsys.readouterr().out


# --- Таймер systemd -------------------------------------------------------------


class FakeSystemctl:
    def __init__(self):
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> None:
        self.calls.append(args)


def test_unit_name_is_stable_and_readable(tmp_path):
    root = tmp_path / "my project"
    name = worker.unit_name(root)
    assert name == worker.unit_name(root)
    assert re.fullmatch(r"harness-worker-my-project-[0-9a-f]{6}", name)
    assert worker.unit_name(tmp_path / "other" / "my project") != name


def test_unit_texts(tmp_path):
    root = tmp_path / "my project"
    service, timer = worker.unit_texts(root, "opencode", "60m", Path("/kit/bin/harness-kit"), "/usr/bin:/bin")
    assert "Type=oneshot" in service
    assert f"WorkingDirectory={root}" in service
    assert f'ExecStart=/kit/bin/harness-kit worker run --agent opencode --project "{root}"' in service
    assert 'Environment="PATH=/usr/bin:/bin"' in service
    assert "OnBootSec=5min" in timer and "OnUnitActiveSec=60m" in timer and "Persistent=true" in timer


def test_percent_is_escaped(tmp_path):
    service, _ = worker.unit_texts(tmp_path / "a%b", "codex", "1h", Path("/kit/bin/harness-kit"), "/bin")
    assert "a%%b" in service and "a%b" not in service.replace("a%%b", "")


@pytest.mark.parametrize("every", ["1h30", "", "m", "10 m", "-5m", "60", "0m", "00h"])
def test_bad_every_refused(tmp_path, every):
    with pytest.raises(SystemExit, match="--every"):
        worker.install_timer(tmp_path, "opencode", every, unit_dir=tmp_path / "u", systemctl=FakeSystemctl())


def test_install_writes_units_and_enables_timer(repo, tmp_path):
    systemctl = FakeSystemctl()
    lines = worker.install_timer(repo, "opencode", "30m", unit_dir=tmp_path / "units", systemctl=systemctl)
    name = worker.unit_name(repo)
    assert (tmp_path / "units" / f"{name}.service").is_file()
    assert (tmp_path / "units" / f"{name}.timer").is_file()
    assert systemctl.calls == [("daemon-reload",), ("enable", "--now", f"{name}.timer")]
    assert any(name in line for line in lines)
    assert worker.timer_installed(repo, unit_dir=tmp_path / "units")


def test_install_needs_worker_section(tmp_path):
    repo = make_repo(tmp_path, "")
    with pytest.raises(SystemExit, match=r"\[worker\]"):
        worker.install_timer(repo, "opencode", "60m", unit_dir=tmp_path / "u", systemctl=FakeSystemctl())


def test_remove_disables_and_deletes(repo, tmp_path):
    units = tmp_path / "units"
    worker.install_timer(repo, "opencode", "60m", unit_dir=units, systemctl=FakeSystemctl())
    systemctl = FakeSystemctl()
    worker.remove_timer(repo, unit_dir=units, systemctl=systemctl)
    name = worker.unit_name(repo)
    assert systemctl.calls == [("disable", "--now", f"{name}.timer"), ("daemon-reload",)]
    assert not worker.timer_installed(repo, unit_dir=units)
    assert worker.remove_timer(repo, unit_dir=units, systemctl=FakeSystemctl())  # повтор не падает


def test_install_refuses_zcode(repo, tmp_path):
    with pytest.raises(SystemExit, match="планировщик"):
        worker.install_timer(repo, "zcode", "60m", unit_dir=tmp_path / "u", systemctl=FakeSystemctl())


def test_install_refuses_non_linux(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(worker.sys, "platform", "darwin")
    with pytest.raises(SystemExit, match="systemd"):
        worker.install_timer(repo, "opencode", "60m", unit_dir=tmp_path / "u", systemctl=FakeSystemctl())


def test_cli_install_and_remove(repo, tmp_path, monkeypatch, capsys):
    from harness_kit import cli

    systemctl = FakeSystemctl()
    monkeypatch.setattr(worker, "UNIT_DIR", tmp_path / "units")
    monkeypatch.setattr(worker, "systemctl_user", systemctl)
    args = ["worker", "install", "--agent", "codex", "--every", "2h", "--project", str(repo)]
    assert cli.main(args) == 0
    assert worker.timer_installed(repo, unit_dir=tmp_path / "units")
    assert cli.main(["worker", "remove", "--project", str(repo)]) == 0
    assert "снят" in capsys.readouterr().out
    assert len(systemctl.calls) == 4


def test_cli_run_needs_agent(repo):
    from harness_kit import cli

    with pytest.raises(SystemExit, match="--agent"):
        cli.main(["worker", "run", "--project", str(repo)])


# --- Замечания финального ревью ---------------------------------------------------


def test_opencode_custom_command_needs_standalone(tmp_path):
    """Без --standalone плагин в общем сервисе не видит HARNESS_ROLE: воркер стал бы владельцем."""
    repo = make_repo(
        tmp_path, '[worker]\nprompt_file = ".harness/worker-prompt.md"\ncommand = ["opencode", "run", "{prompt}"]\n'
    )
    with pytest.raises(SystemExit, match="--standalone"):
        worker.command_for("opencode", "P", settings_of(repo))


def test_interrupt_kills_agent_group_and_reraises(repo, monkeypatch):
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(worker.os, "killpg", lambda pid, sig: killed.append((pid, sig)))

    class Interrupted(FakePopen):
        def wait(self, timeout=None):
            if timeout is not None:
                raise KeyboardInterrupt
            return -9

    with pytest.raises(KeyboardInterrupt):
        worker.run(repo, "opencode", popen=Interrupted)
    assert killed and killed[0][0] == 999_999_999


def test_agent_holds_lock_fd(repo):
    FakePopen.calls = []
    worker.run(repo, "opencode", popen=FakePopen)
    (call,) = FakePopen.calls
    assert len(call["pass_fds"]) == 1


def test_background_children_die_after_agent_exits(tmp_path):
    pidfile = tmp_path / "child.pid"
    repo = make_repo(
        tmp_path,
        '[worker]\nprompt_file = ".harness/worker-prompt.md"\n'
        f'command = ["sh", "-c", "sleep 30 & echo $! > {pidfile}; exit 0"]\n',
    )
    assert worker.run(repo, "codex")[0] == 0
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        stat = Path(f"/proc/{child}/stat")
        if not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            break
        time.sleep(0.05)
    else:
        pytest.fail("фоновый потомок агента жив")


KIT = Path(__file__).resolve().parents[1]
RUN_WORKER = (
    "import sys; from pathlib import Path; from harness_kit import worker; worker.run(Path(sys.argv[1]), 'codex')"
)


def group_gone(pgid: int) -> bool:
    """Группы нет или в ней одни зомби."""
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except OSError:
            continue
        if int(fields[2]) == pgid and fields[0] != "Z":
            return False
    return True


def test_sigterm_to_worker_run_kills_agent_group(tmp_path):
    pidfile = tmp_path / "agent.pid"
    repo = make_repo(
        tmp_path,
        '[worker]\nprompt_file = ".harness/worker-prompt.md"\n'
        f'command = ["sh", "-c", "echo $$ > {pidfile}; exec sleep 60"]\n',
    )
    env = {**os.environ, "PYTHONPATH": str(KIT)}
    proc = subprocess.Popen([sys.executable, "-c", RUN_WORKER, str(repo)], env=env)
    deadline = time.monotonic() + 10
    while not (pidfile.is_file() and pidfile.read_text().strip()):
        assert time.monotonic() < deadline, "агент не запустился"
        time.sleep(0.05)
    agent = int(pidfile.read_text())
    time.sleep(0.2)  # worker.run дошёл до ожидания агента и поставил обработчик
    proc.send_signal(signal.SIGTERM)
    try:
        assert proc.wait(timeout=10) == 128 + signal.SIGTERM
        deadline = time.monotonic() + 5
        while not group_gone(agent):
            assert time.monotonic() < deadline, "группа агента жива после SIGTERM воркеру"
            time.sleep(0.05)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(agent, signal.SIGKILL)


def test_run_restores_sigterm_handler(repo):
    before = signal.getsignal(signal.SIGTERM)
    worker.run(repo, "opencode", popen=FakePopen)
    assert signal.getsignal(signal.SIGTERM) is before


def test_remove_from_subdirectory_finds_timer(repo, tmp_path):
    units = tmp_path / "units"
    worker.install_timer(repo, "opencode", "60m", unit_dir=units, systemctl=FakeSystemctl())
    (repo / "src").mkdir()
    worker.remove_timer(repo / "src", unit_dir=units, systemctl=FakeSystemctl())
    assert not worker.timer_installed(repo, unit_dir=units)


def test_worker_runs_auto_after_agent(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "harness.toml").write_text(
        """[project]
name = "demo"
level = "strict"
[branches]
main = "main"
worker = "card/<ID>"
[review]
reviewer = "demo-reviewer"
[cycle]
auto = true
[verify]
command = ["python3", "-c", "print('{}')"]
[worker]
prompt_file = ".harness/worker-prompt.md"
""",
        encoding="utf-8",
    )
    (root / ".harness").mkdir()
    (root / ".harness" / "worker-prompt.md").write_text("работай\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "init", "-q", "-b", "main"], check=True)

    class Proc:
        pid = 12345

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(worker, "kill_group", lambda *args: None)
    monkeypatch.setattr(worker.auto, "run_locked", lambda *args: ["авто: заявка design"])

    code, message = worker.run(root, "opencode", popen=lambda *a, **k: Proc())
    assert code == 0
    assert "авто: заявка design" in message
