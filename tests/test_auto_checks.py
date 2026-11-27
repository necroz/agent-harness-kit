"""Проверки авто-приёмки: все гейты и секреты в диапазоне."""

from __future__ import annotations

import subprocess
from pathlib import Path

from harness_kit import gates, policy, secrets


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def test_run_all_runs_slow_only_after_fast(tmp_path: Path) -> None:
    marker = tmp_path / "slow-ran"
    data = {
        "gates": {
            "fast": [["python3", "-c", "raise SystemExit(1)"]],
            "slow": [["python3", "-c", f"open({str(marker)!r}, 'w').write('x')"]],
        }
    }
    pol = policy.from_dict(data, tmp_path)
    logs = tmp_path / "logs"
    assert gates.run_all(tmp_path, pol, logs) == ["python3"]
    assert not marker.exists()


def test_run_all_returns_all_failed_names(tmp_path: Path) -> None:
    data = {"gates": {"fast": [["python3", "-c", "print('ok')"]], "slow": [["python3", "-c", "raise SystemExit(2)"]]}}
    pol = policy.from_dict(data, tmp_path)
    assert gates.run_all(tmp_path, pol, tmp_path / "logs") == ["python3"]


def test_scan_range_finds_secret(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "README.md").write_text("ok\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    pol = policy.from_dict({}, tmp_path)
    git(tmp_path, "checkout", "-q", "-b", "card/task-1")
    (tmp_path / "app.py").write_text("AWS_KEY = 'AKIA" + "A" * 16 + "'\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "TASK-1: код")
    assert [f.kind for f in secrets.scan_range(tmp_path, pol, "main", "card/task-1")] == ["ключ AWS"]


def test_scan_range_clean(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    pol = policy.from_dict({}, tmp_path)
    assert secrets.scan_range(tmp_path, pol, "main", "HEAD") == []
