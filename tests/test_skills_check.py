"""Скиллы ролей: doctor и install рекомендуют установить, цикл работает и без скилла."""

import subprocess
from pathlib import Path

import pytest

from harness_kit import cli, install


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


HARNESS = """[project]
name = "demo"
[review]
reviewer = "demo-reviewer"
[skills]
build = "ub-mode"
review = "ub-mode"
"""


def test_doctor_recommends_missing_skill(tmp_path, home):
    repo = make_repo(tmp_path / "r", HARNESS)
    (check,) = [c for c in install.doctor(repo, "claude") if "скилл ub-mode" in c[1]]
    assert check[0] is None
    assert "Рекомендация: установите скилл ub-mode" in check[1]


def test_doctor_accepts_installed_skill(tmp_path, home):
    repo = make_repo(tmp_path / "r", HARNESS)
    skill = home / ".claude" / "skills" / "ub-mode" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: ub-mode\n---\n", encoding="utf-8")
    (check,) = [c for c in install.doctor(repo, "claude") if "скилл ub-mode" in c[1]]
    assert check[0] is True


def test_install_prints_recommendation(tmp_path, home):
    repo = make_repo(tmp_path / "r", HARNESS)
    lines = install.install(repo, "claude")
    assert any("Рекомендация: установите скилл ub-mode" in line for line in lines)


def test_install_has_no_recommendation_when_skill_present(tmp_path, home):
    repo = make_repo(tmp_path / "r", HARNESS)
    skill = home / ".claude" / "skills" / "ub-mode" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: ub-mode\n---\n", encoding="utf-8")
    lines = install.install(repo, "claude")
    assert not any("Рекомендация" in line for line in lines)


def test_doctor_recommendation_does_not_fail_cli(tmp_path, home, capsys):
    repo = make_repo(tmp_path / "r", HARNESS)
    install.install(repo, "claude")
    assert cli.main(["doctor", "--agent", "claude", "--project", str(repo)]) == 0
    assert "Рекомендация: установите скилл ub-mode" in capsys.readouterr().out


def test_no_skills_section_has_no_checks(tmp_path, home):
    repo = make_repo(tmp_path / "r", '[project]\nname = "demo"\n[review]\nreviewer = "demo-reviewer"\n')
    assert not [c for c in install.doctor(repo, "claude") if "скилл" in c[1]]
