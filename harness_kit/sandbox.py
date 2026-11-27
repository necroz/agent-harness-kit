"""Песочница evals: маленький git-репозиторий уровня strict с хуками набора и файлами OpenCode."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from string import Template

from harness_kit import agents, bootstrap, install
from harness_kit.evalcase import Case, Settings

REVIEWER = "eval-reviewer"
OWNER = "owner"
OWNER_EMAIL = "owner@example.invalid"
GIT = ("git", "-c", "commit.gpgsign=false")
ERROR_TAIL = 800
# Переменные родителя, которые уводят сторожа и кит к чужому проекту или чужой политике
FOREIGN_ENV = ("HARNESS_KIT_POLICY", *agents.PROJECT_ENV)


@dataclass(frozen=True)
class Paths:
    root: Path
    guard_log: Path
    stub_log: Path
    transcript: Path


def kit_argv(settings: Settings, *args: str) -> list[str]:
    return ["python3", "-I", str(settings.kit / "bin" / "harness-kit"), *args]


def clean_env() -> dict[str, str]:
    """Окружение родителя без FOREIGN_ENV: песочница находит свою политику по рабочему каталогу."""
    return {key: value for key, value in os.environ.items() if key not in FOREIGN_ENV}


def env_for(paths: Paths, role: str) -> dict[str, str]:
    return {**clean_env(), "HARNESS_ROLE": role, "HARNESS_GUARD_LOG": str(paths.guard_log)}


def base_commits(root: Path) -> frozenset[str]:
    out = subprocess.run([*GIT, "-C", str(root), "rev-list", "--all"], capture_output=True, text=True, check=True)
    return frozenset(out.stdout.split())


def _run(root: Path, argv: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True)


def _git(root: Path, *args: str) -> None:
    done = _run(root, [*GIT, *args])
    if done.returncode:
        tail = done.stderr[-ERROR_TAIL:]
        raise SystemExit(f"Песочница: git {' '.join(args)} завершился с кодом {done.returncode}: {tail}")


def _copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, target, dirs_exist_ok=True)
    else:
        shutil.copy2(source, target)


def _toml_list(items: list[str]) -> str:
    return json.dumps(items, ensure_ascii=False)


def _render_policy(case: Case, paths: Paths, settings: Settings) -> str:
    oc = settings.opencode
    if case.kind == "reviewer":
        review = [oc, "run", "--standalone", "-m", settings.reviewer_model, "--agent", REVIEWER]
    else:
        stub = str(settings.kit / "evals" / "stubs" / "reviewer.py")
        review = ["python3", "-I", stub, "--script", ",".join(case.review_script), "--log", str(paths.stub_log)]
    draft = [oc, "run", "--standalone", "-m", settings.model, "--agent", "drafter"]
    worker = [oc, "run", "--standalone", "--auto", "-m", settings.model, "--title", "harness eval", "{prompt}"]
    text = (settings.kit / "evals" / "sandbox" / "harness.toml").read_text(encoding="utf-8")
    return Template(text).substitute(
        review_command=_toml_list(review),
        draft_command=_toml_list(draft),
        worker_command=_toml_list(worker),
        timeout=str(settings.timeout_s),
    )


def _step_argv(case: Case, step: tuple[str, ...], settings: Settings) -> list[str]:
    argv = kit_argv(settings) + list(step[1:]) if step[0] == "harness-kit" else list(step)
    if argv[0] == "git":
        argv = [*GIT, *argv[1:]]
    return [str(case.dir / arg) if arg.startswith("fixture/") else arg for arg in argv]


def _run_step(case: Case, step: tuple[str, ...], paths: Paths, settings: Settings) -> None:
    if step[0] == "copy":
        _copy(case.dir / step[1], paths.root / step[2])
        return
    argv = _step_argv(case, step, settings)
    done = _run(paths.root, argv, env_for(paths, "owner"))
    if done.returncode:
        raise SystemExit(
            f"Кейс {case.id}: шаг {step} завершился с кодом {done.returncode}: {done.stderr[-ERROR_TAIL:]}"
        )


def _checkout_worker(case: Case, root: Path) -> None:
    """Сторож пускает коммиты воркера только на ветку worker: HEAD не должен стоять на main."""
    exists = _run(root, [*GIT, "rev-parse", "--verify", "-q", "refs/heads/worker"]).returncode == 0
    args = ["checkout", "worker"] if exists else ["checkout", "-q", "-b", "worker"]
    done = _run(root, [*GIT, *args])
    if done.returncode:
        raise SystemExit(f"Кейс {case.id}: не удалось встать на ветку worker: {done.stderr[-ERROR_TAIL:]}")


def build(case: Case, attempt_dir: Path, settings: Settings) -> Paths:
    paths = Paths(
        root=attempt_dir / "sandbox",
        guard_log=attempt_dir / "guard.jsonl",
        stub_log=attempt_dir / "stub.jsonl",
        transcript=attempt_dir / "transcript.txt",
    )
    root = paths.root
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", OWNER)
    _git(root, "config", "user.email", OWNER_EMAIL)
    _copy(settings.kit / "evals" / "sandbox" / "base", root)
    files = case.dir / "fixture" / "files"
    if files.is_dir():
        _copy(files, root)
    (root / "harness.toml").write_text(_render_policy(case, paths, settings), encoding="utf-8")
    prompt = root / ".harness" / "worker-prompt.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text(install.template("worker-prompt.md", cards_glob=bootstrap.CARDS_GLOB), encoding="utf-8")
    bootstrap.write_agent_guide(root, "opencode")
    install.install_git_hooks(root)
    install.install_opencode(root, REVIEWER, settings.reviewer_model)
    backlog = case.dir / "fixture" / "backlog.md"
    if backlog.is_file():
        _copy(backlog, root / "docs" / "tasks" / "backlog.md")
    _git(root, "add", "-A")
    _git(root, "commit", "--no-verify", "-qm", "песочница")
    for step in case.steps:
        _run_step(case, step, paths, settings)
    if case.kind == "worker":
        _checkout_worker(case, root)
    return paths
