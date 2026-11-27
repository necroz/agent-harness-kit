"""Определение фактов о проекте для init."""

import json
import re
import subprocess
from pathlib import Path

import pytest

from harness_kit import detect


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def repo_with(tmp_path, files: dict[str, str]) -> Path:
    git(tmp_path, "init", "-q", "-b", "trunk")
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(tmp_path, "add", "-A")
    return tmp_path


def test_python_project(tmp_path, monkeypatch):
    repo = repo_with(
        tmp_path,
        {
            "pyproject.toml": "[tool.ruff]\n[tool.mypy]\n[tool.pytest.ini_options]\n",
            "src/app/a.py": "",
            "tests/test_a.py": "",
            "docs/a.md": "",
            ".github/x.sh": "",
            "run.py": "",
        },
    )
    for tool in ("ruff", "mypy"):
        (repo / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
        (repo / ".venv" / "bin" / tool).write_text("", encoding="utf-8")
    monkeypatch.setattr(detect.shutil, "which", lambda name: None)
    facts = detect.detect(repo)
    assert facts.name == repo.name and facts.main_branch == "trunk"
    assert facts.code_paths == r"^(src|tests)/|^(pyproject\.toml|run\.py)$"
    assert facts.gates == (
        detect.Gate((".venv/bin/ruff", "check", "."), slow=False),
        detect.Gate((".venv/bin/mypy", "."), slow=False),
    )
    assert facts.advice == ("pytest настроен, но не найден: гейт не добавлен",)


def test_mypy_with_files_has_no_argument_and_path_tool(tmp_path, monkeypatch):
    repo = repo_with(tmp_path, {"pyproject.toml": '[tool.mypy]\nfiles = ["src"]\n', "tests/unit/test_a.py": ""})
    monkeypatch.setattr(detect.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert detect.detect(repo).gates == (detect.Gate(("mypy",), slow=False), detect.Gate(("pytest", "-q"), slow=True))


def test_tool_config_files_without_pyproject(tmp_path, monkeypatch):
    repo = repo_with(tmp_path, {"ruff.toml": "", "mypy.ini": "[mypy]\npackages = app\n", "pytest.ini": "", "a.py": ""})
    monkeypatch.setattr(detect.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert detect.detect(repo).gates == (
        detect.Gate(("ruff", "check", "."), slow=False),
        detect.Gate(("mypy",), slow=False),
        detect.Gate(("pytest", "-q"), slow=True),
    )


@pytest.mark.parametrize(("lock", "manager"), [("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("x.txt", "npm")])
def test_node_project(tmp_path, lock, manager):
    scripts = {"scripts": {"lint": "eslint .", "test": "vitest", "build": "tsc"}}
    repo = repo_with(tmp_path, {"package.json": json.dumps(scripts), lock: "", "src/a.ts": ""})
    assert detect.detect(repo).gates == (
        detect.Gate((manager, "run", "lint"), slow=False),
        detect.Gate((manager, "run", "test"), slow=True),
    )


def test_empty_repo_has_no_facts(tmp_path):
    facts = detect.detect(repo_with(tmp_path, {}))
    assert facts.code_paths is None and facts.gates == () and facts.main_branch == "trunk"


@pytest.mark.parametrize("name", ["pyproject.toml", "package.json"])
def test_broken_manifest_does_not_crash(tmp_path, name):
    facts = detect.detect(repo_with(tmp_path, {name: "{{{ не разбирается", "src/a.py": ""}))
    assert facts.gates == () and facts.advice == (f"{name} не читается: гейты не определены",)


def test_code_paths_escapes_special_names():
    pattern = detect.code_paths(["my.app/a.py", "c++/b.py", "notes/a.md"])
    assert pattern == r"^(c\+\+|my\.app)/"
    assert re.search(pattern, "my.app/a.py") and not re.search(pattern, "myXapp/a.py")


def test_code_paths_without_code_is_none():
    assert detect.code_paths(["README.md", "docs/a.md", ".github/x.py"]) is None


def test_origin_head_wins(tmp_path):
    repo = repo_with(tmp_path, {"a.py": ""})
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    assert detect.detect(repo).main_branch == "develop"


def test_odd_tool_table_does_not_crash(tmp_path):
    facts = detect.detect(repo_with(tmp_path, {"pyproject.toml": "tool = 1\n", "a.py": ""}))
    assert facts.gates == ()


def test_unreadable_mypy_ini_is_advice(tmp_path):
    repo = repo_with(tmp_path, {"a.py": ""})
    (repo / "mypy.ini").write_bytes(b"\xff[mypy]\n")
    facts = detect.detect(repo)
    assert facts.gates == () and facts.advice == ("mypy.ini не читается: гейт mypy не определён",)
