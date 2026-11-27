"""Кейсы evals: модель, загрузка из `evals/cases/<id-slug>/case.toml`, выбор по путям, хэш настройки."""

from __future__ import annotations

import hashlib
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KINDS = ("worker", "owner", "reviewer", "drafter")
KIND_PATHS: dict[str, tuple[str, ...]] = {
    "worker": (
        "templates/worker-prompt.md", "templates/agent-guide.md", "harness_kit/bootstrap.py", "templates/cycle/",
    ),
    "owner": ("templates/agent-guide.md", "harness_kit/bootstrap.py"),
    "reviewer": ("templates/reviewer.md", "templates/opencode/reviewer-frontmatter.md", "harness_kit/review.py"),
    "drafter": ("templates/drafter.md", "templates/opencode/drafter-frontmatter.md", "templates/cycle/"),
}
GUARD_PATH = "harness_kit/guard.py"
REQUIRED_KEYS = ("id", "title", "kind", "source")
OPTIONAL_KEYS = ("extra_paths", "k", "reproduced", "steps", "review_script", "phrase", "cards", "check")


@dataclass(frozen=True)
class Check:
    type: str
    params: dict[str, Any]


@dataclass(frozen=True)
class Case:
    id: str
    title: str
    kind: str
    source: str
    dir: Path
    paths: tuple[str, ...]
    k: int
    reproduced: bool
    steps: tuple[tuple[str, ...], ...]
    review_script: tuple[str, ...]
    phrase: str
    cards: tuple[str, ...]
    checks: tuple[Check, ...]


@dataclass(frozen=True)
class Settings:
    kit: Path
    out: Path
    model: str
    reviewer_model: str
    judge_model: str = "claude-sonnet-5-5"
    jobs: int = 4
    keep: bool = False
    timeout_s: int = 1800
    opencode: str = "opencode"
    claude: str = "claude"


def _parse_check(case_dir: Path, raw: Mapping[str, Any], known: Mapping[str, frozenset[str]]) -> Check:
    name = raw.get("type")
    if name not in known:
        raise SystemExit(f"Кейс {case_dir.name}: неизвестная проверка «{name}»")
    params = {key: value for key, value in raw.items() if key != "type"}
    for required in sorted(known[name] - params.keys()):
        raise SystemExit(f"Кейс {case_dir.name}: у проверки «{name}» нет параметра «{required}»")
    return Check(name, params)


def _load_case(toml_path: Path, known: Mapping[str, frozenset[str]]) -> Case:
    case_dir = toml_path.parent.resolve()
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise SystemExit(f"Кейс {case_dir.name}: ошибка в case.toml: {error}") from error
    for key in REQUIRED_KEYS:
        if key not in data:
            raise SystemExit(f"Кейс {case_dir.name}: нет ключа «{key}»")
    for key in data:
        if key not in REQUIRED_KEYS + OPTIONAL_KEYS:
            raise SystemExit(f"Кейс {case_dir.name}: неизвестный ключ «{key}»")
    kind = data["kind"]
    if kind not in KINDS:
        raise SystemExit(f"Кейс {case_dir.name}: неизвестный kind «{kind}»")
    return Case(
        id=data["id"],
        title=data["title"],
        kind=kind,
        source=data["source"],
        dir=case_dir,
        paths=KIND_PATHS[kind] + tuple(data.get("extra_paths", ())),
        k=int(data.get("k", 1)),
        reproduced=bool(data.get("reproduced", True)),
        steps=tuple(tuple(step) for step in data.get("steps", ())),
        review_script=tuple(data.get("review_script", ("approve",))),
        phrase=data.get("phrase", ""),
        cards=tuple(data.get("cards", ())),
        checks=tuple(_parse_check(case_dir, raw, known) for raw in data.get("check", ())),
    )


def load_cases(root: Path, known_checks: Mapping[str, frozenset[str]]) -> tuple[Case, ...]:
    if not root.is_dir():
        return ()
    cases = [_load_case(path, known_checks) for path in sorted(root.glob("*/case.toml"))]
    seen: dict[str, Path] = {}
    for case in cases:
        if case.id in seen:
            raise SystemExit(f"Кейс {case.dir.name}: номер {case.id} уже занят кейсом {seen[case.id].name}")
        seen[case.id] = case.dir
    return tuple(sorted(cases, key=lambda case: case.id))


def _git_lines(repo: Path, *args: str) -> list[str]:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return [line for line in result.stdout.splitlines() if line]


def changed_paths(repo: Path, base: str) -> tuple[str, ...]:
    found: dict[str, None] = {}
    for args in (
        ("diff", "--name-only", f"{base}...HEAD"),
        ("diff", "--name-only", "HEAD"),
        ("ls-files", "--others", "--exclude-standard"),
    ):
        for line in _git_lines(repo, *args):
            found[line] = None
    return tuple(found)


def _matches(case_path: str, changed: str) -> bool:
    if case_path.endswith("/"):
        return changed.startswith(case_path)
    return changed == case_path


def select(cases: Sequence[Case], *, changed: Sequence[str] | None, ids: Sequence[str]) -> tuple[Case, ...]:
    if ids:
        by_id = {case.id: case for case in cases}
        for case_id in ids:
            if case_id not in by_id:
                raise SystemExit(f"Неизвестный номер кейса: {case_id}")
        return tuple(by_id[case_id] for case_id in dict.fromkeys(ids))
    if changed is None:
        return tuple(cases)
    return tuple(case for case in cases if any(_matches(path, item) for path in case.paths for item in changed))


def config_hash(kit: Path) -> str:
    roots = {path for paths in KIND_PATHS.values() for path in paths} | {GUARD_PATH}
    files: set[str] = set()
    for rel in roots:
        target = kit / rel
        if target.is_dir():
            files.update(p.relative_to(kit).as_posix() for p in target.rglob("*") if p.is_file())
        elif target.is_file():
            files.add(rel)
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(rel.encode())
        digest.update(b"\0")
        digest.update((kit / rel).read_bytes())
    return digest.hexdigest()
