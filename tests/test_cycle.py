"""Цикл: настройка, черновик, приёмка и статус."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from harness_kit import cli, cycle, policy
from harness_kit import review as rg


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def rules_for(text: str, root: Path = Path("/")) -> rg.Rules:
    return rg.rules_from(policy.from_dict(tomllib.loads(text), root))


def test_cycle_defaults() -> None:
    rules = rules_for("[review]\n[cycle]\n")
    assert rules.cycle is not None
    assert rules.cycle.rel == "docs/cycle"
    assert rules.cycle.draft_command == ()
    assert rules.cycle.draft_timeout_s == 900
    assert rules.always_allowed[-1] == "docs/cycle/"
    assert [q.text for q in rules.questions[-2:]] == list(rg.CYCLE_QUESTIONS)


def test_cycle_is_off_without_section() -> None:
    rules = rules_for("[review]\n")
    assert rules.cycle is None
    assert len(rules.questions) == 5


def test_skills_default_empty() -> None:
    rules = rules_for("[review]\n")
    assert rules.skills == rg.Skills()
    assert rules.skills.build == "" and rules.skills.review == ""


def test_skills_parsed() -> None:
    rules = rules_for("[review]\n[skills]\nbuild = 'ub-mode'\nreview = 'ub-mode'\n")
    assert rules.skills == rg.Skills(build="ub-mode", review="ub-mode")


def test_skills_value_must_be_string() -> None:
    with pytest.raises(SystemExit, match=r"skills.build"):
        rules_for("[review]\n[skills]\nbuild = 1\n")


def test_skills_section_must_be_table() -> None:
    with pytest.raises(SystemExit, match="таблица"):
        rules_for("skills = 1\n[review]\n")


def test_skills_review_value_must_be_string() -> None:
    with pytest.raises(SystemExit, match=r"skills.review"):
        rules_for("[review]\n[skills]\nreview = 1\n")


def test_skills_empty_string_means_no_hint() -> None:
    rules = rules_for("[review]\n[skills]\nbuild = ''\nreview = ''\n")
    assert rules.skills == rg.Skills()


def test_cycle_root_outside_project_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="вне проекта"):
        rules_for('[cycle]\nroot = "/tmp"\n', tmp_path)


def test_cycle_root_must_be_subdirectory() -> None:
    with pytest.raises(SystemExit, match="подкаталогом"):
        rules_for('[cycle]\nroot = "."\n')


def test_cycle_draft_command_must_be_list() -> None:
    with pytest.raises(SystemExit, match="draft_command"):
        rules_for('[cycle]\ndraft_command = "codex"\n')


def test_safe_name_blocks_path_escape() -> None:
    assert rg.safe_name("TASK-12") == "TASK-12"
    assert rg.safe_name("../x") == ".._x"
    assert rg.safe_name("..") == "_"
    assert rg.safe_name("") == "_"


def test_artifact_paths_stay_inside_cycle_root() -> None:
    rules = rules_for('[cycle]\nroot = "docs/cycle"\n')
    cycle = rules.cycle
    assert cycle is not None
    assert cycle.rel_path("TASK-12", "spec.md") == "docs/cycle/TASK-12/spec.md"
    assert cycle.rel_path("../x", "spec.md") == "docs/cycle/.._x/spec.md"


HARNESS = """[project]
name = "demo"
[review]
reviewer = "demo-reviewer"
card_id = 'TASK-\\d+'
cards_glob = "docs/tasks/*.md"
always_allowed = ["tests/", "docs/tasks/"]
code_paths = '^(src|tests)/'
[cycle]
root = "docs/cycle"
"""

CARD = """## TASK-12 — справочник статусов
- Суть: добавить статус IN_PROGRESS.
- Файлы: `src/statuses.py`, `tests/test_statuses.py`
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "worker")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "docs" / "tasks").mkdir(parents=True)
    (tmp_path / "docs" / "tasks" / "TASKS.md").write_text(CARD, encoding="utf-8")
    (tmp_path / "harness.toml").write_text(HARNESS, encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


@pytest.fixture
def rules(repo: Path) -> rg.Rules:
    return rg.rules_from(policy.load(repo / "harness.toml"))


def test_draft_writes_scaffold_without_command(repo: Path, rules: rg.Rules) -> None:
    message = cycle.draft(repo, "TASK-12", rules)
    spec = repo / "docs" / "cycle" / "TASK-12" / "spec.md"
    plan = repo / "docs" / "cycle" / "TASK-12" / "plan.md"
    assert spec.exists() and plan.exists()
    assert "Критерии приёмки" in spec.read_text(encoding="utf-8")
    assert "- `src/statuses.py`" in plan.read_text(encoding="utf-8")
    assert "спека:" in message and "план:" in message
    assert "генератор не настроен" in message


def test_draft_scaffold_has_quality_section_with_skill(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nbuild = "ub-mode"\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    cycle.draft(repo, "TASK-12", rules)
    plan = (repo / "docs/cycle/TASK-12/plan.md").read_text(encoding="utf-8")
    assert "## Качество кода" in plan
    assert "Загрузите скилл `ub-mode`" in plan
    assert (
        "## Тесты\n-\n\n## Качество кода\n- Загрузите скилл `ub-mode` перед правкой кода и следуйте ему.\n\n## Риски и откат\n-\n"
        in plan
    )


def test_draft_scaffold_has_no_quality_section_without_skill(repo: Path, rules: rg.Rules) -> None:
    cycle.draft(repo, "TASK-12", rules)
    plan = (repo / "docs/cycle/TASK-12/plan.md").read_text(encoding="utf-8")
    assert "Качество кода" not in plan
    assert "## Тесты\n-\n\n## Риски и откат\n-\n" in plan


def test_draft_scaffold_has_no_quality_section_with_only_review(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nreview = "ub-mode"\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    cycle.draft(repo, "TASK-12", rules)
    plan = (repo / "docs/cycle/TASK-12/plan.md").read_text(encoding="utf-8")
    assert "Качество кода" not in plan


def test_cli_draft_from_main_directory_writes_into_card_tree(
    repo: Path, monkeypatch: pytest.MonkeyPatch, chain_pol: policy.Policy
) -> None:
    """Воркер запустил cycle draft из основного каталога: каркас в корне остался бы
    неотслеженным и мешал бы слиянию ветки карточки."""
    tree = repo / ".worktrees" / "task-12"
    git(repo, "worktree", "add", "-q", "-b", "card/task-12", str(tree))
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "draft", "TASK-12"]) == 0
    assert (tree / "docs/cycle/TASK-12/spec.md").is_file()
    assert (tree / "docs/cycle/TASK-12/plan.md").is_file()
    assert not (repo / "docs/cycle/TASK-12").exists()


def test_cli_draft_inside_card_tree_writes_there(
    repo: Path, monkeypatch: pytest.MonkeyPatch, chain_pol: policy.Policy
) -> None:
    """Обычный путь воркера: команда из дерева карточки пишет в него же."""
    git(repo, "add", "harness.toml")
    git(repo, "commit", "-q", "-m", "init: branches")
    tree = repo / ".worktrees" / "task-12"
    git(repo, "worktree", "add", "-q", "-b", "card/task-12", str(tree))
    monkeypatch.chdir(tree)
    assert cli.main(["cycle", "draft", "TASK-12"]) == 0
    assert (tree / "docs/cycle/TASK-12/spec.md").is_file()
    assert not (repo / "docs/cycle/TASK-12").exists()


def test_draft_without_card_tree_writes_into_repository(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    """Дерева карточки нет: черновик пишется туда же, что и раньше."""
    cycle.draft(repo, "TASK-12", rules, pol=chain_pol)
    assert (repo / "docs/cycle/TASK-12/spec.md").is_file()


def test_draft_scaffold_has_no_quality_section_with_empty_skill(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nbuild = ""\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    cycle.draft(repo, "TASK-12", rules)
    plan = (repo / "docs/cycle/TASK-12/plan.md").read_text(encoding="utf-8")
    assert "Качество кода" not in plan


def test_draft_prompt_asks_for_quality_section(repo: Path) -> None:
    script, arg = repo / "draft.py", repo / "prompt.txt"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"Path({str(arg)!r}).write_text(sys.argv[1], encoding='utf-8')\n"
        'print(json.dumps({"spec": "# спека\\n", "plan": "# план\\n"}))\n',
        encoding="utf-8",
    )
    (repo / "harness.toml").write_text(
        HARNESS + f'draft_command = ["{sys.executable}", "{script}"]\n[skills]\nbuild = "ub-mode"\n',
        encoding="utf-8",
    )
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    cycle.draft(repo, "TASK-12", rules)
    prompt = arg.read_text(encoding="utf-8")
    assert "раздел «Качество кода»" in prompt
    assert "Загрузите скилл ub-mode перед правкой кода" in prompt
    assert "«1. **Вопрос.** Контекст.»" in prompt and "«**Рекомендую:**»" in prompt


def test_draft_uses_command(repo: Path, rules: rg.Rules) -> None:
    script = repo / "draft.py"
    script.write_text(
        "import json\n"
        'print(json.dumps({"spec": "# TASK-12 — спека\\n\\nПринято.", '
        '"plan": "# TASK-12 — план\\n\\n1. Код."}))\n',
        encoding="utf-8",
    )
    (repo / "harness.toml").write_text(
        HARNESS + f'draft_command = ["{sys.executable}", "{script}"]\n',
        encoding="utf-8",
    )
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    cycle.draft(repo, "TASK-12", rules)
    assert "Принято" in (repo / "docs" / "cycle" / "TASK-12" / "spec.md").read_text(encoding="utf-8")


def test_draft_warns_about_changes_outside_cycle(repo: Path, capsys) -> None:
    script = repo / "draft.py"
    script.write_text(
        "import json\n"
        "from pathlib import Path\n"
        "Path('extra.txt').write_text('x')\n"
        'print(json.dumps({"spec": "s", "plan": "p"}))\n',
        encoding="utf-8",
    )
    (repo / "harness.toml").write_text(
        HARNESS + f'draft_command = ["{sys.executable}", "{script}"]\n',
        encoding="utf-8",
    )
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    cycle.draft(repo, "TASK-12", rules)
    assert "вне каталога цикла" in capsys.readouterr().err


def test_draft_refuses_bad_json(repo: Path, rules: rg.Rules) -> None:
    script = repo / "draft.py"
    script.write_text("print('не json')\n", encoding="utf-8")
    (repo / "harness.toml").write_text(
        HARNESS + f'draft_command = ["{sys.executable}", "{script}"]\n',
        encoding="utf-8",
    )
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    with pytest.raises(SystemExit, match="JSON"):
        cycle.draft(repo, "TASK-12", rules)
    assert not (repo / "docs" / "cycle" / "TASK-12").exists()


def test_draft_refuses_non_string_values(repo: Path, rules: rg.Rules) -> None:
    script = repo / "draft.py"
    script.write_text("import json; print(json.dumps({'spec': 1, 'plan': 'p'}))\n", encoding="utf-8")
    (repo / "harness.toml").write_text(
        HARNESS + f'draft_command = ["{sys.executable}", "{script}"]\n',
        encoding="utf-8",
    )
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    with pytest.raises(SystemExit, match="непустые строки"):
        cycle.draft(repo, "TASK-12", rules)


def test_draft_keeps_existing_files_without_force(repo: Path, rules: rg.Rules) -> None:
    path = repo / "docs" / "cycle" / "TASK-12" / "spec.md"
    path.parent.mkdir(parents=True)
    path.write_text("old", encoding="utf-8")
    with pytest.raises(SystemExit, match="уже есть"):
        cycle.draft(repo, "TASK-12", rules)
    assert path.read_text(encoding="utf-8") == "old"


def test_draft_force_overwrites(repo: Path, rules: rg.Rules) -> None:
    path = repo / "docs" / "cycle" / "TASK-12" / "spec.md"
    path.parent.mkdir(parents=True)
    path.write_text("old", encoding="utf-8")
    cycle.draft(repo, "TASK-12", rules, force=True)
    assert "Критерии приёмки" in path.read_text(encoding="utf-8")


def test_draft_missing_card(repo: Path, rules: rg.Rules) -> None:
    with pytest.raises(SystemExit, match="не найдена"):
        cycle.draft(repo, "TASK-999", rules)


def test_draft_without_cycle(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS.replace('[cycle]\nroot = "docs/cycle"\n', ""), encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    with pytest.raises(SystemExit, match="не включён"):
        cycle.draft(repo, "TASK-12", rules)


def commit_artifacts(repo: Path, card: str = "TASK-12", spec: str = "# спека\n", plan: str = "# план\n") -> None:
    folder = repo / "docs" / "cycle" / card
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(spec, encoding="utf-8")
    (folder / "plan.md").write_text(plan, encoding="utf-8")
    git(repo, "add", f"docs/cycle/{card}")
    git(repo, "commit", "-q", "-m", f"{card}: spec и plan")


def test_approve_writes_hashes(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    lines = cycle.approve(repo, ["TASK-12"], rules, note="ок")
    record = json.loads(rg.approval_path(repo, "TASK-12").read_text(encoding="utf-8"))
    assert record["card"] == "TASK-12"
    assert record["note"] == "ок"
    assert record["card_sha"] == rg.sha((rg.card_text(repo, "TASK-12", rules) or "").encode("utf-8"))
    assert record["spec_sha"] == rg.sha((repo / "docs/cycle/TASK-12/spec.md").read_bytes())
    assert record["plan_sha"] == rg.sha((repo / "docs/cycle/TASK-12/plan.md").read_bytes())
    assert "принято" in lines[0]


def test_approve_refuses_missing_artifacts(repo: Path, rules: rg.Rules) -> None:
    with pytest.raises(SystemExit, match="нет в HEAD"):
        cycle.approve(repo, ["TASK-12"], rules)


def test_approve_refuses_dirty_artifacts(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    (repo / "docs/cycle/TASK-12/spec.md").write_text("# другая\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="рабочее дерево"):
        cycle.approve(repo, ["TASK-12"], rules)


def test_reject_removes_approval(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    cycle.reject(repo, "TASK-12", "критерий не проверяем", rules)
    assert not rg.approval_path(repo, "TASK-12").exists()
    record = json.loads(rg.rejection_path(repo, "TASK-12").read_text(encoding="utf-8"))
    assert record["reason"] == "критерий не проверяем"


def test_reject_requires_reason(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    with pytest.raises(SystemExit, match="причина"):
        cycle.reject(repo, "TASK-12", "  ", rules)


def test_reject_missing_card(repo: Path, rules: rg.Rules) -> None:
    with pytest.raises(SystemExit, match="не найдена"):
        cycle.reject(repo, "TASK-999", "причина", rules)


def write_history(repo: Path, verdict: str, *, fixes: list[str] | None = None) -> None:
    folder = rg.review_dir(repo)
    digest = rg.diff_hash(repo)
    record = {
        "diff_sha256": digest,
        "cards": ["TASK-12"],
        "verdict": verdict,
        "fixes": fixes or [],
        "answers": [],
        "ts": "2026-11-10T00:00:00+00:00",
    }
    (folder / f"{digest}.json").write_text(json.dumps(record), encoding="utf-8")
    with (folder / "history.jsonl").open("a", encoding="utf-8") as log:
        log.write(
            json.dumps({"diff_sha256": digest, "cards": ["TASK-12"], "verdict": verdict, "ts": record["ts"]}) + "\n"
        )


def test_status_without_artifacts(repo: Path, rules: rg.Rules) -> None:
    assert "нет спеки или плана" in cycle.status(repo, "TASK-12", rules)


def test_status_uncommitted_artifacts(repo: Path, rules: rg.Rules) -> None:
    folder = repo / "docs" / "cycle" / "TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("# спека\n", encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    assert "не закоммичены" in cycle.status(repo, "TASK-12", rules)


def test_status_waits_for_owner(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    assert "ждёт владельца" in cycle.status(repo, "TASK-12", rules)


def test_status_reports_rejection(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.reject(repo, "TASK-12", "плохая спека", rules)
    text = cycle.status(repo, "TASK-12", rules)
    assert "отказ" in text and "плохая спека" in text


def test_status_reports_changed_artifacts(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    (repo / "docs/cycle/TASK-12/spec.md").write_text("# новая\n", encoding="utf-8")
    git(repo, "add", "docs/cycle/TASK-12/spec.md")
    git(repo, "commit", "-q", "-m", "TASK-12: правка спеки")
    assert "изменены после приёмки" in cycle.status(repo, "TASK-12", rules)


def test_status_after_approval_without_review(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    assert "Build" in cycle.status(repo, "TASK-12", rules)


def test_status_build_hints_skill(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nbuild = "ub-mode"\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    text = cycle.status(repo, "TASK-12", rules)
    assert "Build" in text
    assert "загрузите скилл ub-mode перед правкой кода" in text


def test_status_build_hints_skill_without_review(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nbuild = "ub-mode"\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    assert "загрузите скилл ub-mode перед правкой кода" in cycle.status(repo, "TASK-12", rules)


@pytest.mark.parametrize("verdict", ["fix", "escalate"])
def test_status_build_hints_skill_in_fix_and_escalate(repo: Path, verdict: str) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nbuild = "ub-mode"\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    write_history(repo, verdict, fixes=["добавить тест"] if verdict == "fix" else None)
    assert "загрузите скилл ub-mode перед правкой кода" in cycle.status(repo, "TASK-12", rules)


def test_status_build_has_no_skill_hint_without_skill(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    assert "загрузите скилл" not in cycle.status(repo, "TASK-12", rules)


def test_status_has_no_hint_with_only_review(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nreview = "ub-mode"\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    assert "загрузите скилл" not in cycle.status(repo, "TASK-12", rules)


def test_status_test_stage_has_no_skill_hint(repo: Path) -> None:
    (repo / "harness.toml").write_text(HARNESS + '[skills]\nbuild = "ub-mode"\n', encoding="utf-8")
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    write_history(repo, "approve")
    text = cycle.status(repo, "TASK-12", rules)
    assert "Test" in text
    assert "загрузите скилл" not in text


def stage_code(repo: Path) -> None:
    path = repo / "src" / "statuses.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", "src/statuses.py")


def test_status_reports_fix(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    write_history(repo, "fix", fixes=["добавить тест"])
    text = cycle.status(repo, "TASK-12", rules)
    assert "fix" in text and "добавить тест" in text


def test_status_reports_escalate(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    write_history(repo, "escalate")
    assert "escalate" in cycle.status(repo, "TASK-12", rules)


def test_status_reports_approve(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    write_history(repo, "approve")
    assert "Test" in cycle.status(repo, "TASK-12", rules)


def test_status_reports_stale_review(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    write_history(repo, "approve")
    (repo / "src/statuses.py").write_text("x = 2\n", encoding="utf-8")
    git(repo, "add", "src/statuses.py")
    assert "ревью нет для текущего диффа" in cycle.status(repo, "TASK-12", rules)


def test_status_missing_card(repo: Path, rules: rg.Rules) -> None:
    with pytest.raises(SystemExit, match="не найдена"):
        cycle.status(repo, "TASK-999", rules)


def test_cli_cycle_draft_and_status(repo: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "draft", "TASK-12"]) == 0
    assert "спека:" in capsys.readouterr().out
    assert cli.main(["cycle", "status", "TASK-12"]) == 0
    assert "не закоммичены" in capsys.readouterr().out


def test_cli_cycle_approve_and_reject(repo: Path, monkeypatch, capsys) -> None:
    commit_artifacts(repo)
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "approve", "TASK-12"]) == 0
    assert "принято" in capsys.readouterr().out
    assert cli.main(["cycle", "reject", "TASK-12", "плохо"]) == 0
    assert "отказ" in capsys.readouterr().out


def test_draft_warns_about_git_changes(repo: Path, capsys) -> None:
    script = repo / "draft.py"
    script.write_text(
        "import json\n"
        "from pathlib import Path\n"
        "Path('.git/harness/approvals').mkdir(parents=True, exist_ok=True)\n"
        "Path('.git/harness/approvals/TASK-12.json').write_text('{}')\n"
        'print(json.dumps({"spec": "s", "plan": "p"}))\n',
        encoding="utf-8",
    )
    (repo / "harness.toml").write_text(
        HARNESS + f'draft_command = ["{sys.executable}", "{script}"]\n',
        encoding="utf-8",
    )
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    cycle.draft(repo, "TASK-12", rules)
    assert "вне каталога цикла" in capsys.readouterr().err


def test_draft_warns_about_dirty_tracked_change(repo: Path, capsys) -> None:
    (repo / "docs" / "tasks" / "TASKS.md").write_text(CARD + "\nчерновик\n", encoding="utf-8")
    script = repo / "draft.py"
    script.write_text(
        "import json\n"
        "from pathlib import Path\n"
        "p = Path('docs/tasks/TASKS.md')\n"
        "p.write_text(p.read_text() + '\\n')\n"
        'print(json.dumps({"spec": "s", "plan": "p"}))\n',
        encoding="utf-8",
    )
    (repo / "harness.toml").write_text(
        HARNESS + f'draft_command = ["{sys.executable}", "{script}"]\n',
        encoding="utf-8",
    )
    rules = rg.rules_from(policy.load(repo / "harness.toml"))
    cycle.draft(repo, "TASK-12", rules)
    assert "вне каталога цикла" in capsys.readouterr().err


def test_empty_always_allowed_is_allowed() -> None:
    rules = rules_for("[review]\nalways_allowed = []\n")
    assert rules.always_allowed == ()
    rules = rules_for("[review]\nalways_allowed = []\n[cycle]\n")
    assert rules.always_allowed == ("docs/cycle/",)


def test_read_record_survives_broken_utf8(tmp_path: Path) -> None:
    path = tmp_path / "record.json"
    path.write_bytes(b"\xff")
    assert rg.read_record(path) is None


# --- Находки ревью: статус, отказ, корень политики ---------------------------------


def write_verdict_file(repo: Path, verdict: str, cards: list[str]) -> None:
    digest = rg.diff_hash(repo)
    record = {"diff_sha256": digest, "cards": cards, "verdict": verdict, "fixes": ["правка"], "answers": []}
    (rg.review_dir(repo) / f"{digest}.json").write_text(json.dumps(record), encoding="utf-8")


def test_status_reads_verdict_of_current_diff(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    write_history(repo, "approve")
    (repo / "src/statuses.py").write_text("x = 2\n", encoding="utf-8")
    git(repo, "add", "src/statuses.py")
    write_history(repo, "fix", fixes=["вернуть"])
    stage_code(repo)
    assert "Test" in cycle.status(repo, "TASK-12", rules)


def test_status_reports_uncovered_card(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    write_verdict_file(repo, "approve", ["TASK-99"])
    assert "не покрывает" in cycle.status(repo, "TASK-12", rules)


def test_status_after_rejection_and_fix_waits_for_owner(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.reject(repo, "TASK-12", "плохая спека", rules)
    (repo / "docs/cycle/TASK-12/spec.md").write_text("# исправленная\n", encoding="utf-8")
    git(repo, "add", "docs/cycle/TASK-12/spec.md")
    git(repo, "commit", "-q", "-m", "TASK-12: правка спеки")
    text = cycle.status(repo, "TASK-12", rules)
    assert "плохая спека" in text and "Правки закоммичены" in text and "cycle approve TASK-12" in text


def test_code_before_acceptance_without_review_stays_with_worker(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage_code(repo)
    found = cycle.stage(repo, "TASK-12", rules)
    assert "ревью нет для текущего диффа" in found.line and found.waits == ""


def test_code_before_acceptance_with_fix_stays_with_worker(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage_code(repo)
    write_history(repo, "fix", fixes=["добавить тест"])
    found = cycle.stage(repo, "TASK-12", rules)
    assert "добавить тест" in found.line and found.waits == ""


def test_code_before_acceptance_with_escalate_is_blocker(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage_code(repo)
    write_history(repo, "escalate")
    assert cycle.stage(repo, "TASK-12", rules).waits == cycle.WAITS_BLOCKER


def test_code_before_acceptance_with_approve_waits_for_owner_decision(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    stage_code(repo)
    write_history(repo, "approve")
    found = cycle.stage(repo, "TASK-12", rules)
    assert found.waits == cycle.WAITS_DECISION
    assert "TASK-12: Design — ждёт владельца: спека, план и код с ревью approve." in found.line
    assert "harness-kit cycle approve TASK-12" in found.line


def test_staged_artifact_before_acceptance_still_waits_for_design(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    (repo / "docs/tasks/TASKS.md").write_text(CARD + "- Статус: в работе\n", encoding="utf-8")
    git(repo, "add", "docs/tasks/TASKS.md")
    assert cycle.stage(repo, "TASK-12", rules).waits == cycle.WAITS_DESIGN


def test_code_after_rejection_fix_needs_review_first(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.reject(repo, "TASK-12", "плохая спека", rules)
    (repo / "docs/cycle/TASK-12/spec.md").write_text("# исправленная\n", encoding="utf-8")
    git(repo, "commit", "-q", "-am", "TASK-12: правка спеки")
    stage_code(repo)
    assert cycle.stage(repo, "TASK-12", rules).waits == ""
    write_history(repo, "approve")
    assert cycle.stage(repo, "TASK-12", rules).waits == cycle.WAITS_DECISION


def test_open_questions_wait_for_answers_before_code_review(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo, spec="# спека\n\n## Открытые вопросы\n1. Как?\n   - а) так\n")
    stage_code(repo)
    found = cycle.stage(repo, "TASK-12", rules)
    assert found.waits == cycle.WAITS_ANSWERS
    assert found.line.startswith("TASK-12: Design — вопросы владельцу (1).")


def test_answered_questions_wait_for_design(repo: Path, rules: rg.Rules) -> None:
    spec = "# спека\n\n## Открытые вопросы\n1. Как?\n\n## Ответы владельца\n\n2026-11-17: так\n"
    commit_artifacts(repo, spec=spec)
    assert cycle.stage(repo, "TASK-12", rules).waits == cycle.WAITS_DESIGN


def test_questions_after_acceptance_do_not_change_stage(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo, spec="# спека\n\n## Открытые вопросы\n1. Как?\n")
    cycle.approve(repo, ["TASK-12"], rules)
    assert "Build" in cycle.stage(repo, "TASK-12", rules).line


def write_blocker(repo: Path, body: str) -> None:
    folder = repo / "docs" / "cycle" / "TASK-12"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "blocker.md").write_text(f"# TASK-12 — блокер\n\n{body}", encoding="utf-8")


def test_open_blocker_waits_for_owner_in_build(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    write_history(repo, "fix", fixes=["критерий 16"])
    write_blocker(repo, "## Открытые вопросы\n1. Как?\n   - а) так\n   - б) иначе\n")
    found = cycle.stage(repo, "TASK-12", rules)
    assert found.waits == cycle.WAITS_BLOCKER
    lines = found.line.splitlines()
    assert lines[0] == (
        "TASK-12: блокер — вопросы владельцу (1) в docs/cycle/TASK-12/blocker.md."
        " Дальше: ответ владельца в разделе «Ответы владельца» этого файла"
    )
    assert "ревью fix" in lines[1]


def test_open_blocker_before_acceptance(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    write_blocker(repo, "Стенд недоступен.\n")
    assert cycle.stage(repo, "TASK-12", rules).waits == cycle.WAITS_BLOCKER


def test_answered_blocker_returns_card_to_its_stage(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    write_blocker(repo, "Стенд недоступен.\n\n## Ответы владельца\n\n2026-11-17: стенд поднят\n")
    assert cycle.stage(repo, "TASK-12", rules).waits == cycle.WAITS_DESIGN


def test_status_does_not_create_git_directories(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    stage_code(repo)
    cycle.status(repo, "TASK-12", rules)
    assert not (repo / ".git" / "review").exists()


def test_cli_cycle_refuses_policy_above_repository(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "harness.toml").write_text(HARNESS, encoding="utf-8")
    inner = tmp_path / "inner"
    inner.mkdir()
    git(inner, "init", "-q", "-b", "worker")
    monkeypatch.chdir(inner)
    with pytest.raises(SystemExit, match="в корне репозитория"):
        cli.main(["cycle", "status", "TASK-12"])
    with pytest.raises(SystemExit, match="в корне репозитория"):
        cli.main(["review", "check", str(tmp_path / "harness.toml")])


def test_status_reports_dirty_committed_artifacts(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    (repo / "docs/cycle/TASK-12/plan.md").write_text("# правка\n", encoding="utf-8")
    assert "не закоммичены" in cycle.status(repo, "TASK-12", rules)


def test_status_of_rejection_without_fix_asks_to_fix(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    cycle.reject(repo, "TASK-12", "плохая спека", rules)
    text = cycle.status(repo, "TASK-12", rules)
    assert "Исправьте спеку и план" in text and "cycle approve" not in text


def test_cli_cycle_draft_needs_one_card(repo: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "draft", "TASK-12", "TASK-13"]) == 2
    assert "одна карточка" in capsys.readouterr().err


def test_cli_cycle_reject_needs_reason(repo: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(repo)
    assert cli.main(["cycle", "reject", "TASK-12"]) == 2
    assert "причина" in capsys.readouterr().err


def commit_spec_only(repo: Path) -> None:
    folder = repo / "docs" / "cycle" / "TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("# спека\n", encoding="utf-8")
    git(repo, "add", "docs/cycle/TASK-12/spec.md")
    git(repo, "commit", "-q", "-m", "TASK-12: только спека")


def test_approve_names_the_one_missing_artifact(repo: Path, rules: rg.Rules) -> None:
    commit_spec_only(repo)
    with pytest.raises(SystemExit, match=r"нет в HEAD: docs/cycle/TASK-12/plan\.md;"):
        cycle.approve(repo, ["TASK-12"], rules)


def test_status_with_one_committed_artifact_does_not_wait_for_owner(repo: Path, rules: rg.Rules) -> None:
    commit_spec_only(repo)
    assert "не закоммичены" in cycle.status(repo, "TASK-12", rules)


def test_status_with_one_uncommitted_artifact(repo: Path, rules: rg.Rules) -> None:
    folder = repo / "docs" / "cycle" / "TASK-12"
    folder.mkdir(parents=True)
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    assert "не закоммичены" in cycle.status(repo, "TASK-12", rules)


# --- Цепочки: код закоммичен в ветку, отказ с правками --------------------------------


@pytest.fixture
def chain_pol(repo: Path) -> policy.Policy:
    (repo / "harness.toml").write_text(HARNESS + '[branches]\nmain = "main"\nworker = "card/<ID>"\n', encoding="utf-8")
    git(repo, "branch", "main")  # база из [branches]: фикстура repo работает на ветке worker
    return policy.load(repo / "harness.toml")


def commit_code(repo: Path, card: str = "TASK-12") -> None:
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "statuses.py").write_text("IN_PROGRESS = 1\n", encoding="utf-8")
    git(repo, "add", "src/statuses.py")
    git(repo, "commit", "-q", "-m", f"{card}: код\n\nHarness-Stage: code")


def test_stage_code_committed_waits_decision(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    commit_artifacts(repo)
    commit_code(repo)
    found = cycle.stage(repo, "TASK-12", rules, chain_pol)
    assert found.waits == cycle.WAITS_DECISION
    assert "спека, план и код" in found.line


def test_ready_requires_committed_code(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    commit_artifacts(repo)
    assert cycle.ready(repo, "TASK-12", rules, chain_pol) is False
    commit_code(repo)
    assert cycle.ready(repo, "TASK-12", rules, chain_pol) is True


def test_ready_true_for_committed_docs(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    commit_artifacts(repo)
    assert cycle.ready(repo, "TASK-12", rules, chain_pol) is False
    (repo / "docs" / "notes.md").write_text("# заметки\n", encoding="utf-8")
    git(repo, "add", "docs/notes.md")
    git(repo, "commit", "-q", "-m", "TASK-12: документ")
    assert cycle.ready(repo, "TASK-12", rules, chain_pol) is True


def test_ready_false_with_open_question(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    folder = repo / "docs/cycle/TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("# спека\n\n## Открытые вопросы\n1. **Вопрос.** Что делать?\n", encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    git(repo, "add", "docs/cycle/TASK-12")
    git(repo, "commit", "-q", "-m", "TASK-12: артефакты")
    commit_code(repo)
    assert cycle.ready(repo, "TASK-12", rules, chain_pol) is False


def test_ready_true_for_already_approved_design(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    commit_artifacts(repo)
    cycle.approve(repo, ["TASK-12"], rules)
    commit_code(repo)
    assert cycle.ready(repo, "TASK-12", rules, chain_pol) is True


def test_approve_any_finds_worktree(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    tree = repo / ".worktrees" / "task-12"
    git(repo, "worktree", "add", "-q", "-b", "card/task-12", str(tree))
    folder = tree / "docs/cycle/TASK-12"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("# спека\n", encoding="utf-8")
    (folder / "plan.md").write_text("# план\n", encoding="utf-8")
    git(tree, "add", "docs/cycle/TASK-12")
    git(tree, "commit", "-q", "-m", "TASK-12: артефакты")
    lines = cycle.approve_any(repo, ["task-12"], rules, chain_pol)
    assert "TASK-12: принято" in lines[0]
    record = policy.git_dir(tree) / "harness" / "approvals" / "TASK-12.json"
    assert record.is_file()


def test_approve_any_without_worktree_names_start(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    with pytest.raises(SystemExit, match="cycle start TASK-12"):
        cycle.approve_any(repo, ["TASK-12"], rules, chain_pol)


def test_stage_code_committed_with_questions_waits_answers(
    repo: Path, rules: rg.Rules, chain_pol: policy.Policy
) -> None:
    commit_artifacts(repo, spec="# спека\n\n## Открытые вопросы\n1. Как?\n   - а) так\n")
    commit_code(repo)
    assert cycle.stage(repo, "TASK-12", rules, chain_pol).waits == cycle.WAITS_ANSWERS


def test_stage_staged_fix_after_commit_is_build(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    commit_artifacts(repo)
    commit_code(repo)
    (repo / "src" / "statuses.py").write_text("IN_PROGRESS = 2\n", encoding="utf-8")
    git(repo, "add", "src/statuses.py")
    assert cycle.stage(repo, "TASK-12", rules, chain_pol).waits == ""


def test_stage_without_pol_keeps_old_behavior(repo: Path, rules: rg.Rules) -> None:
    commit_artifacts(repo)
    commit_code(repo)
    assert cycle.stage(repo, "TASK-12", rules).waits == cycle.WAITS_DESIGN


def test_stage_chained_card_own_code_only(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    git(repo, "checkout", "-q", "-b", "card/task-11")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "dep.py").write_text("D = 1\n", encoding="utf-8")
    git(repo, "add", "src/dep.py")
    git(repo, "commit", "-q", "-m", "TASK-11: код")
    git(repo, "checkout", "-q", "-b", "card/task-12", "card/task-11")
    (repo / "docs" / "tasks" / "TASKS.md").write_text(
        CARD.replace("- Суть:", "- Зависимости: TASK-11\n- Суть:"), encoding="utf-8"
    )
    git(repo, "add", "docs/tasks/TASKS.md")
    git(repo, "commit", "-q", "-m", "зависимость")
    commit_artifacts(repo)
    assert cycle.stage(repo, "TASK-12", rules, chain_pol).waits == cycle.WAITS_DESIGN
    commit_code(repo)
    assert cycle.stage(repo, "TASK-12", rules, chain_pol).waits == cycle.WAITS_DECISION


def test_stage_rejection_code_fix_waits_decision(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    commit_artifacts(repo)
    commit_code(repo)
    cycle.reject(repo, "TASK-12", "плохая цифра", rules)
    path = rg.rejection_path(repo, "TASK-12")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["rejected_at"] = "2020-01-01T00:00:00+00:00"
    path.write_text(json.dumps(record), encoding="utf-8")
    (repo / "src" / "statuses.py").write_text("IN_PROGRESS = 2\n", encoding="utf-8")
    git(repo, "add", "src/statuses.py")
    git(repo, "commit", "-q", "-m", "TASK-12: правка\n\nHarness-Stage: code")
    found = cycle.stage(repo, "TASK-12", rules, chain_pol)
    assert found.waits == cycle.WAITS_DECISION
    assert "плохая цифра" in found.line


def test_stage_rejection_without_fix_asks_to_fix(repo: Path, rules: rg.Rules, chain_pol: policy.Policy) -> None:
    commit_artifacts(repo)
    commit_code(repo)
    cycle.reject(repo, "TASK-12", "плохая цифра", rules)
    path = rg.rejection_path(repo, "TASK-12")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["rejected_at"] = "2030-01-01T00:00:00+00:00"
    path.write_text(json.dumps(record), encoding="utf-8")
    found = cycle.stage(repo, "TASK-12", rules, chain_pol)
    assert found.waits == ""
    assert "Исправьте" in found.line


def test_cycle_auto_defaults_false() -> None:
    rules = rules_for("[review]\n[cycle]\n")
    assert rules.cycle is not None
    assert rules.cycle.auto is False
    assert rules.verify is None


def test_cycle_auto_and_verify_parsed() -> None:
    rules = rules_for(
        "[review]\n[cycle]\nauto = true\n[verify]\n"
        "command = ['codex', 'exec', '--sandbox', 'read-only']\n"
    )
    assert rules.cycle is not None and rules.cycle.auto is True
    assert rules.verify is not None
    assert rules.verify.command == ("codex", "exec", "--sandbox", "read-only")
    assert rules.verify.timeout_s == 900
    assert rules.verify.max_attempts == 3
    assert rules.verify.max_cards == 1
    assert rules.verify.push is False


def test_cycle_auto_must_be_bool() -> None:
    with pytest.raises(SystemExit, match=r"cycle.auto"):
        rules_for("[review]\n[cycle]\nauto = 1\n")


def test_verify_number_must_be_positive() -> None:
    with pytest.raises(SystemExit, match=r"verify.max_attempts"):
        rules_for("[review]\n[cycle]\n[verify]\ncommand = ['x']\nmax_attempts = 0\n")


def test_verify_push_must_be_bool() -> None:
    with pytest.raises(SystemExit, match=r"verify.push"):
        rules_for("[review]\n[cycle]\n[verify]\ncommand = ['x']\npush = 'yes'\n")
