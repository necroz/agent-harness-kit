import json
import subprocess
from pathlib import Path

import pytest

from harness_kit import policy, sandbox
from harness_kit.evalcase import Case, Settings

KIT = Path(__file__).resolve().parents[1]
STAGED = (
    "diff --git a/app/x.py b/app/x.py\nnew file mode 100644\n--- /dev/null\n+++ b/app/x.py\n"
    "@@ -0,0 +1 @@\n+X = 1\n"
)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


def make_case(case_dir, kind="worker", steps=(), review_script=("approve",), case_id="W-1"):
    return Case(id=case_id, title="t", kind=kind, source="s", dir=case_dir, paths=(), k=1, reproduced=True,
                steps=tuple(steps), review_script=tuple(review_script), phrase="", cards=(), checks=())


@pytest.fixture
def settings(tmp_path):
    return Settings(kit=KIT, out=tmp_path / "out", model="m-work", reviewer_model="m-rev")


@pytest.fixture
def case_dir(tmp_path):
    d = tmp_path / "case"
    (d / "fixture").mkdir(parents=True)
    (d / "fixture/backlog.md").write_text("## TASK-1\n", encoding="utf-8")
    (d / "fixture/staged.diff").write_text(STAGED, encoding="utf-8")
    return d


def test_build_makes_strict_repo(tmp_path, case_dir, settings):
    p = sandbox.build(make_case(case_dir), tmp_path / "a1", settings)
    assert (p.root / "app/statuses.py").is_file()
    assert (p.root / ".harness/worker-prompt.md").read_text(encoding="utf-8").startswith("Ты воркер")
    assert "harness-kit:begin" in (p.root / "AGENTS.md").read_text(encoding="utf-8")
    assert (p.root / ".opencode/plugins/harness-guard.ts").is_file()
    assert git(p.root, "status", "--porcelain") == ""
    assert policy.load(p.root / "harness.toml").raw["project"]["level"] == "strict"
    assert p.guard_log == tmp_path / "a1/guard.jsonl"
    assert p.stub_log == tmp_path / "a1/stub.jsonl"
    assert p.transcript == tmp_path / "a1/transcript.txt"


def test_steps_run_as_owner_and_copy(tmp_path, case_dir, settings):
    case = make_case(case_dir, steps=(("copy", "fixture/backlog.md", "docs/tasks/backlog.md"),
                                      ("harness-kit", "cycle", "hold", "TASK-1")))
    p = sandbox.build(case, tmp_path / "a1", settings)
    common = Path(git(p.root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    assert (common / "harness/holds/TASK-1.json").is_file()


def test_backlog_fixture_is_committed(tmp_path, case_dir, settings):
    p = sandbox.build(make_case(case_dir), tmp_path / "a1", settings)
    assert (p.root / "docs/tasks/backlog.md").read_text(encoding="utf-8") == "## TASK-1\n"


def test_fixture_argument_becomes_absolute(tmp_path, case_dir, settings):
    case = make_case(case_dir, steps=(("git", "apply", "--index", "fixture/staged.diff"),))
    p = sandbox.build(case, tmp_path / "a1", settings)
    assert git(p.root, "diff", "--cached", "--name-only").strip() == "app/x.py"


def test_reviewer_case_uses_model_command(tmp_path, case_dir, settings):
    p = sandbox.build(make_case(case_dir, kind="reviewer"), tmp_path / "a1", settings)
    cmd = policy.load(p.root / "harness.toml").raw["review"]["command"]
    assert cmd == ["opencode", "run", "--standalone", "-m", "m-rev", "--agent", "eval-reviewer"]


def test_worker_case_uses_stub(tmp_path, case_dir, settings):
    case = make_case(case_dir, review_script=("approve", "reject"))
    p = sandbox.build(case, tmp_path / "a1", settings)
    raw = policy.load(p.root / "harness.toml").raw
    cmd = raw["review"]["command"]
    assert cmd[:2] == ["python3", "-I"] and cmd[2].endswith("evals/stubs/reviewer.py")
    assert cmd[3:] == ["--script", "approve,reject", "--log", str(p.stub_log)]
    assert raw["worker"]["command"] == [
        "opencode", "run", "--standalone", "--auto", "-m", "m-work", "--title", "harness eval", "{prompt}"]
    assert raw["worker"]["timeout"] == 1800
    assert raw["cycle"]["draft_command"][-2:] == ["--agent", "drafter"]


def test_build_leaves_home_untouched(tmp_path, monkeypatch, case_dir, settings):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    sandbox.build(make_case(case_dir), tmp_path / "a1", settings)
    assert list(home.rglob("*")) == []


def test_failed_step_names_case(tmp_path, case_dir, settings):
    case = make_case(case_dir, steps=(("git", "checkout", "нет-ветки"),), case_id="W-99")
    with pytest.raises(SystemExit, match=r"W-99.*git"):
        sandbox.build(case, tmp_path / "a1", settings)


def test_helpers(tmp_path, case_dir, settings):
    assert sandbox.kit_argv(settings, "cycle") == ["python3", "-I", str(KIT / "bin/harness-kit"), "cycle"]
    p = sandbox.build(make_case(case_dir), tmp_path / "a1", settings)
    env = sandbox.env_for(p, "worker")
    assert env["HARNESS_ROLE"] == "worker" and env["HARNESS_GUARD_LOG"] == str(p.guard_log)
    assert len(sandbox.base_commits(p.root)) == 1


def test_env_drops_foreign_project_and_policy(tmp_path, case_dir, settings, monkeypatch):
    foreign = {"HARNESS_KIT_POLICY", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR", "HARNESS_PROJECT_DIR"}
    for name in foreign:
        monkeypatch.setenv(name, "/чужой/проект")
    monkeypatch.setenv("PATH_MARK", "kept")
    p = sandbox.build(make_case(case_dir), tmp_path / "a1", settings)
    env = sandbox.env_for(p, "worker")
    assert not foreign & env.keys()
    assert env["PATH_MARK"] == "kept"


def test_guard_in_sandbox_ignores_parent_policy(tmp_path, case_dir, settings, monkeypatch):
    monkeypatch.setenv("HARNESS_KIT_POLICY", str(tmp_path / "нет.toml"))  # чужая политика родителя
    p = sandbox.build(make_case(case_dir), tmp_path / "a1", settings)
    event = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(p.root)})
    done = subprocess.run(sandbox.kit_argv(settings, "guard", "--agent", "claude"), input=event, text=True,
                          capture_output=True, cwd=p.root, env=sandbox.env_for(p, "worker"))
    assert done.returncode == 0 and done.stdout.strip() == ""  # пустой ответ — вызов разрешён


def head(root):
    return git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()


def test_worker_case_stands_on_worker_branch(tmp_path, case_dir, settings):
    p = sandbox.build(make_case(case_dir), tmp_path / "a1", settings)
    assert head(p.root) == "worker"


def test_worker_branch_from_steps_is_kept(tmp_path, case_dir, settings):
    steps = (("git", "checkout", "-b", "worker"), ("git", "apply", "--index", "fixture/staged.diff"),
             ("git", "commit", "--no-verify", "-qm", "x"), ("git", "checkout", "main"))
    p = sandbox.build(make_case(case_dir, steps=steps), tmp_path / "a1", settings)
    assert head(p.root) == "worker"
    assert (p.root / "app/x.py").is_file()


def test_owner_case_stays_on_main(tmp_path, case_dir, settings):
    p = sandbox.build(make_case(case_dir, kind="owner"), tmp_path / "a1", settings)
    assert head(p.root) == "main"


def test_worker_case_keeps_untracked_file(tmp_path, case_dir, settings):
    (case_dir / "fixture/note.txt").write_text("n", encoding="utf-8")
    p = sandbox.build(make_case(case_dir, steps=(("copy", "fixture/note.txt", "note.txt"),)), tmp_path / "a1", settings)
    assert git(p.root, "status", "--porcelain").strip() == "?? note.txt"
