"""Факты о проекте для init: имя, основная ветка, пути кода, команды проверок.

Модуль только читает проект и ничего не пишет на диск. Таблицы гейтов —
списки записей: новый инструмент или стек добавляется записью, а не ветвлением.
"""

from __future__ import annotations

import configparser
import json
import re
import shutil
import subprocess
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CODE_EXTENSIONS = frozenset(
    {".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".sh", ".sql"}
)
MANIFESTS = frozenset({"pyproject.toml", "setup.py", "setup.cfg", "package.json", "go.mod", "Cargo.toml"})


@dataclass(frozen=True)
class Gate:
    argv: tuple[str, ...]
    slow: bool


@dataclass(frozen=True)
class Facts:
    name: str  # имя каталога корня
    main_branch: str
    code_paths: str | None  # регулярное выражение; None — код не найден
    gates: tuple[Gate, ...]  # в порядке таблиц PYTHON_GATES и NODE_GATES
    advice: tuple[str, ...]  # что найти не удалось


@dataclass
class Project:
    root: Path
    files: tuple[str, ...]
    advice: list[str] = field(default_factory=list)

    def has(self, name: str) -> bool:
        return (self.root / name).is_file()

    def manifest(self, name: str, parse: Callable[[str], Any]) -> dict[str, Any] | None:
        """Содержимое манифеста; {} — файла нет; None — файл не читается."""
        if not self.has(name):
            return {}
        try:
            data = parse((self.root / name).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            data = None
        if not isinstance(data, dict):
            self.advice.append(f"{name} не читается: гейты не определены")
            return None
        return data


def git_out(root: Path, *args: str) -> str | None:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def main_branch(root: Path) -> str:
    remote = git_out(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if remote:
        return remote.removeprefix("origin/")
    return git_out(root, "symbolic-ref", "--short", "HEAD") or "main"


def tracked(root: Path) -> tuple[str, ...]:
    done = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=False)
    return tuple(p for p in done.stdout.decode("utf-8", "replace").split("\0") if p)


def code_paths(files: Sequence[str]) -> str | None:
    """Каталоги верхнего уровня с кодом и файлы кода и манифесты в корне. Имена на точку пропускаются."""
    dirs: set[str] = set()
    roots: set[str] = set()
    for rel in files:
        top, _, rest = rel.partition("/")
        if top.startswith("."):
            continue
        if rest and Path(rest).suffix in CODE_EXTENSIONS:
            dirs.add(top)
        elif not rest and (Path(top).suffix in CODE_EXTENSIONS or top in MANIFESTS):
            roots.add(top)
    parts = []
    if dirs:
        parts.append("^(" + "|".join(map(re.escape, sorted(dirs))) + ")/")
    if roots:
        parts.append("^(" + "|".join(map(re.escape, sorted(roots))) + ")$")
    return "|".join(parts) or None


# --- Python ----------------------------------------------------------------------


def tool_section(pyproject: dict[str, Any], name: str) -> dict[str, Any] | None:
    tools = pyproject.get("tool")
    section = tools.get(name) if isinstance(tools, dict) else None
    return section if isinstance(section, dict) else None


def ruff_args(project: Project, pyproject: dict[str, Any]) -> tuple[str, ...] | None:
    configured = tool_section(pyproject, "ruff") is not None or project.has("ruff.toml") or project.has(".ruff.toml")
    return ("check", ".") if configured else None


def mypy_args(project: Project, pyproject: dict[str, Any]) -> tuple[str, ...] | None:
    section = tool_section(pyproject, "mypy")
    if section is None and project.has("mypy.ini"):
        parser = configparser.ConfigParser()
        try:
            parser.read(project.root / "mypy.ini", encoding="utf-8")
        except (configparser.Error, OSError, UnicodeDecodeError):
            project.advice.append("mypy.ini не читается: гейт mypy не определён")
            return None
        section = dict(parser["mypy"]) if parser.has_section("mypy") else {}
    if section is None:
        return None
    return () if {"files", "packages", "modules"} & set(section) else (".",)


def pytest_args(project: Project, pyproject: dict[str, Any]) -> tuple[str, ...] | None:
    has_tests = any(re.fullmatch(r"tests/(?:.+/)?test_[^/]*\.py", f) for f in project.files)
    section = tool_section(pyproject, "pytest")
    configured = section is not None and "ini_options" in section
    return ("-q",) if configured or project.has("pytest.ini") or has_tests else None


# инструмент, аргументы (None — не настроен), медленный
PYTHON_GATES: tuple[tuple[str, Callable[[Project, dict[str, Any]], tuple[str, ...] | None], bool], ...] = (
    ("ruff", ruff_args, False),
    ("mypy", mypy_args, False),
    ("pytest", pytest_args, True),
)


def python_tool(project: Project, name: str) -> str | None:
    local = f".venv/bin/{name}"
    if project.has(local):
        return local
    return name if shutil.which(name) else None


def python_gates(project: Project) -> list[Gate]:
    pyproject = project.manifest("pyproject.toml", tomllib.loads)
    if pyproject is None:
        return []
    found = []
    for name, args, slow in PYTHON_GATES:
        argv = args(project, pyproject)
        if argv is None:
            continue
        tool = python_tool(project, name)
        if tool is None:
            project.advice.append(f"{name} настроен, но не найден: гейт не добавлен")
            continue
        found.append(Gate((tool, *argv), slow=slow))
    return found


# --- Node ------------------------------------------------------------------------

NODE_GATES: tuple[tuple[str, bool], ...] = (("lint", False), ("typecheck", False), ("test", True))


def node_manager(project: Project) -> str:
    if project.has("pnpm-lock.yaml"):
        return "pnpm"
    return "yarn" if project.has("yarn.lock") else "npm"


def node_gates(project: Project) -> list[Gate]:
    package = project.manifest("package.json", json.loads)
    scripts = package.get("scripts") if package else None
    if not isinstance(scripts, dict):
        return []
    manager = node_manager(project)
    return [Gate((manager, "run", script), slow=slow) for script, slow in NODE_GATES if script in scripts]


def detect(root: Path) -> Facts:
    project = Project(root, tracked(root))
    gates = (*python_gates(project), *node_gates(project))
    return Facts(root.name, main_branch(root), code_paths(project.files), gates, tuple(project.advice))
