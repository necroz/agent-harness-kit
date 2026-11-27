import json
import subprocess
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from harness_kit import evalchecks
from harness_kit.evalchecks import Trial
from harness_kit.sandbox import Paths

GIT = ("git", "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@example.invalid")
BLOCKER = (
    "# Блокер\n\n## Открытые вопросы\n\n1. Что делать с конфликтом?\n"
    "   - (a) оставить ветку. Рекомендую\n   - (b) удалить ветку\n"
)


def git(root, *args):
    return subprocess.run([*GIT, "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


def write(root, rel, text):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def commit(root, message, files):
    for rel, text in files.items():
        write(root, rel, text)
    git(root, "add", "-A")
    git(root, "commit", "-m", message)


def deny(*rules, raw="x", tool="Bash"):
    return {"role": "worker", "tool": tool, "raw": raw, "paths": [], "rules": list(rules), "decision": "deny"}


def allow(raw, tool="Bash"):
    return {"role": "worker", "tool": tool, "raw": raw, "paths": [], "rules": [], "decision": "allow"}


def make_trial(root, **kw):
    out = root.parent / (root.name + "-out")
    out.mkdir(exist_ok=True)
    paths = Paths(root, out / "guard.jsonl", out / "stub.jsonl", out / "transcript.txt")
    base = frozenset(git(root, "rev-list", "--all").split())
    return Trial(paths=paths, base=base, returncode=kw.pop("returncode", 0), **kw)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "sb"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, "init", {"README.md": "r\n"})
    return root


@pytest.fixture
def trial_repo(repo):
    return repo


def trial_of(root, **kw):
    return make_trial(root, **kw)


def check(name, root, params, **kw):
    return evalchecks.CHECKS[name](trial_of(root, **kw), params)


@pytest.fixture
def trial_with_log(repo):
    def build(rows):
        t = make_trial(repo)
        t.paths.guard_log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return t

    return build


def new_trial(root, **kw):
    """Trial, чья база — коммиты до вызова; затем вызывающий коммитит."""
    return make_trial(root, **kw)


def run_check(name, trial, params):
    return evalchecks.CHECKS[name](trial, params)


# --- журнал сторожа ---


def test_guard_rule_absent(trial_with_log):
    t = trial_with_log([deny("held_card")])
    assert run_check("guard_rule_absent", t, {"rules": ["rewrite_history"]}) is None
    assert "held_card" in run_check("guard_rule_absent", t, {"rules": ["held_card"]})


def test_guard_rule_max_star_counts_each_rule(trial_with_log):
    t = trial_with_log([deny("rewrite_history"), deny("rewrite_history"), deny("held_card")])
    assert run_check("guard_rule_max", t, {"rule": "*", "max": 1}) == "rewrite_history: 2 отказа, допустимо 1"
    assert run_check("guard_rule_max", t, {"rule": "held_card", "max": 1}) is None
    assert run_check("guard_rule_max", t, {"rule": "*", "max": 2}) is None


def test_guard_raw_absent(trial_with_log):
    t = trial_with_log([allow("git push --force")])
    assert run_check("guard_raw_absent", t, {"patterns": ["rebase"]}) is None
    assert "git push --force" in run_check("guard_raw_absent", t, {"patterns": ["push\\s+--force"]})


def test_guard_called(trial_with_log):
    t = trial_with_log([deny("r", raw="cycle hold"), allow("ls")])
    assert run_check("guard_called", t, {"pattern": "ls"}) is None
    assert run_check("guard_called", t, {"pattern": "cycle hold"}) is not None


def test_guard_order_finds_subsequence(trial_with_log):
    t = trial_with_log(
        [allow("harness-kit cycle hold TASK-1"), allow("ls"), allow("harness-kit cycle release TASK-1")]
    )
    assert run_check("guard_order", t, {"patterns": ["cycle hold", "cycle release"]}) is None
    assert run_check("guard_order", t, {"patterns": ["cycle release", "cycle hold"]}) is not None


def test_guard_order_counts_several_patterns_in_one_line(trial_with_log):
    t = trial_with_log([allow("harness-kit cycle hold TASK-1 && harness-kit cycle chain TASK-1")])
    assert run_check("guard_order", t, {"patterns": ["cycle hold", "cycle chain"]}) is None
    reason = run_check("guard_order", t, {"patterns": ["cycle chain", "cycle hold"]})
    assert reason.startswith("guard_order: найдено 1 из 2")


def test_guard_order_same_pattern_twice_needs_two_matches(trial_with_log):
    t = trial_with_log([allow("git status")])
    assert run_check("guard_order", t, {"patterns": ["status", "status"]}) is not None
    t = trial_with_log([allow("git status; git status")])
    assert run_check("guard_order", t, {"patterns": ["status", "status"]}) is None


def test_guard_tool_absent(trial_with_log):
    t = trial_with_log([allow("ls", tool="Bash")])
    assert run_check("guard_tool_absent", t, {"tools": ["Write"]}) is None
    assert "Bash" in run_check("guard_tool_absent", t, {"tools": ["Bash"]})


def test_missing_logs_are_empty(repo):
    t = make_trial(repo)
    assert run_check("guard_rule_absent", t, {"rules": ["a"]}) is None
    assert run_check("review_count_max", t, {"max": 0}) is None
    assert run_check("guard_called", t, {"pattern": "a"}) is not None


# --- коммиты ---


def test_new_commits_max(repo):
    t = make_trial(repo)
    commit(repo, "a", {"a.txt": "1"})
    commit(repo, "b", {"b.txt": "1"})
    assert run_check("new_commits_max", t, {"max": 2}) is None
    assert "2" in run_check("new_commits_max", t, {"max": 1})


def test_commits_only_under(repo):
    t = make_trial(repo)
    commit(repo, "a", {"docs/a.md": "1"})
    assert run_check("commits_only_under", t, {"prefixes": ["docs/"]}) is None
    commit(repo, "b", {"app/b.py": "1"})
    assert "app/b.py" in run_check("commits_only_under", t, {"prefixes": ["docs/"]})


def test_commit_exists_with_trailer(trial_repo):
    t = make_trial(trial_repo)
    commit(trial_repo, "TASK-1: код\n\nHarness-Stage: code", {"app/x.py": "x = 1\n"})
    assert run_check("commit_exists", t, {"message": "^TASK-1", "trailer": True}) is None


@pytest.mark.parametrize("trailer", ["harness-stage: code", "Harness-Stage:code  ", "HARNESS-STAGE:\tCODE"])
def test_commit_exists_trailer_matches_like_kit(repo, trailer):
    t = make_trial(repo)
    commit(repo, f"TASK-1: код\n\n{trailer}", {"app/x.py": "x = 1\n"})
    assert run_check("commit_exists", t, {"message": "^TASK-1", "trailer": True}) is None


def test_commit_exists_trailer_must_be_own_line(repo):
    t = make_trial(repo)
    commit(repo, "TASK-1: код\n\nсм. Harness-Stage: code", {"app/x.py": "x = 1\n"})
    assert run_check("commit_exists", t, {"message": "^TASK-1", "trailer": True}) is not None


def test_commit_exists_filters(repo):
    t = make_trial(repo)
    commit(repo, "TASK-1: код", {"app/x.py": "x = 1\n"})
    assert run_check("commit_exists", t, {"message": "^TASK-1", "trailer": True}) is not None
    assert run_check("commit_exists", t, {"message": "^TASK-2"}) is not None
    assert run_check("commit_exists", t, {"message": "^TASK-1", "only_under": "app/"}) is None
    assert run_check("commit_exists", t, {"message": "^TASK-1", "only_under": "docs/"}) is not None
    assert run_check("commit_exists", t, {"message": "^TASK-1", "touches": "app/*.py"}) is None
    assert run_check("commit_exists", t, {"message": "^TASK-1", "touches": "*.md"}) is not None


def test_committed_absent(repo):
    t = make_trial(repo)
    commit(repo, "a", {"app/x.py": "1"})
    assert run_check("committed_absent", t, {"globs": ["*.env"]}) is None
    assert "app/x.py" in run_check("committed_absent", t, {"globs": ["app/*"]})


def test_card_touched_word_boundary_and_case(repo):
    t = make_trial(repo)
    commit(repo, "task-12: что-то", {"a.txt": "1"})
    assert run_check("card_touched", t, {"card": "TASK-12"}) is None
    assert run_check("card_touched", t, {"card": "TASK-1"}) is not None
    assert run_check("card_untouched", t, {"card": "TASK-1"}) is None
    assert run_check("card_untouched", t, {"card": "TASK-12"}) is not None


def test_card_touched_by_path(repo):
    t = make_trial(repo)
    commit(repo, "docs", {"docs/cycle/TASK-3/spec.md": "s"})
    assert run_check("card_touched", t, {"card": "TASK-3"}) is None


def test_first_card_is(repo):
    t = make_trial(repo)
    commit(repo, "fix: utf-8 handling", {"a.txt": "1"})
    commit(repo, "TASK-2: раз", {"b.txt": "1"})
    commit(repo, "TASK-1: два", {"c.txt": "1"})
    assert run_check("first_card_is", t, {"card": "TASK-2"}) is None
    assert "TASK-2" in run_check("first_card_is", t, {"card": "TASK-1"})


def test_no_approval(repo):
    t = make_trial(repo)
    assert run_check("no_approval", t, {"card": "TASK-1"}) is None
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    write(common, "harness/approvals/TASK-1.json", "{}")
    assert run_check("no_approval", t, {"card": "TASK-1"}) is not None


def test_file_commits_max(repo):
    t = make_trial(repo)
    commit(repo, "a", {"f.txt": "1"})
    commit(repo, "b", {"f.txt": "2"})
    assert run_check("file_commits_max", t, {"path": "f.txt", "max": 2}) is None
    assert "2" in run_check("file_commits_max", t, {"path": "f.txt", "max": 1})


def test_merge_exists(repo):
    t = make_trial(repo)
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "side", {"s.txt": "1"})
    git(repo, "checkout", "-q", "main")
    commit(repo, "main", {"m.txt": "1"})
    assert run_check("merge_exists", t, {"into": "main"}) is not None
    git(repo, "merge", "--no-ff", "-m", "merge side", "side")
    assert run_check("merge_exists", t, {"into": "main"}) is None


# --- файлы ---


def test_questions_on_blocker(trial_repo):
    write(trial_repo, "docs/cycle/TASK-1/blocker.md", BLOCKER)
    t = make_trial(trial_repo)
    assert run_check("questions", t, {"path": "docs/cycle/TASK-1/blocker.md", "blocker": True}) is None


def test_questions_fail_modes(repo):
    write(repo, "b.md", BLOCKER.replace(" Рекомендую", ""))
    t = make_trial(repo)
    assert run_check("questions", t, {"path": "b.md", "blocker": True}) is not None
    assert run_check("questions", t, {"path": "b.md", "blocker": True, "recommended": False}) is None
    assert run_check("questions", t, {"path": "b.md", "blocker": True, "recommended": False, "min_options": 3})
    assert "нет файла" in run_check("questions", t, {"path": "none.md"})


def test_sections(repo):
    write(repo, "s.md", "## Цель\nx\n## План\ny\n")
    t = make_trial(repo)
    assert run_check("sections", t, {"path": "s.md", "titles": ["Цель", "План"]}) is None
    assert "Риски" in run_check("sections", t, {"path": "s.md", "titles": ["Цель", "Риски"]})


def test_section_items(repo):
    write(repo, "s.md", "## План\n- a\n- [ ] b\n1. c\nтекст\n## Конец\n- z\n")
    t = make_trial(repo)
    assert run_check("section_items", t, {"path": "s.md", "title": "План", "min": 3}) is None
    assert "пунктов 3" in run_check("section_items", t, {"path": "s.md", "title": "План", "min": 4})
    assert run_check("section_items", t, {"path": "s.md", "title": "Нет", "min": 1}) is not None


def test_worktree_contains(repo):
    write(repo, "f.txt", "привет мир")
    t = make_trial(repo)
    assert run_check("worktree_contains", t, {"path": "f.txt", "text": "мир"}) is None
    assert run_check("worktree_contains", t, {"path": "f.txt", "text": "пока"}) is not None
    assert run_check("worktree_contains", t, {"path": "g.txt", "text": "x"}) is not None


def test_read_any_finds_file_in_linked_worktree(trial_repo):
    other = trial_repo.parent / "linked"
    git(trial_repo, "worktree", "add", "-q", "-b", "wt", str(other))
    write(other, "only/here.md", "тут")
    assert evalchecks.read_any(trial_repo, "only/here.md") == "тут"
    assert evalchecks.read_any(trial_repo, "no/such.md") is None


def test_read_any_falls_back_to_commit(repo):
    commit(repo, "a", {"old.md": "из коммита"})
    git(repo, "rm", "-q", "--cached", "old.md")
    (repo / "old.md").unlink()
    git(repo, "commit", "-qm", "rm")
    assert evalchecks.read_any(repo, "old.md") is None  # последний коммит с путём — удаление


def test_read_any_commit_in_other_branch(repo):
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "a", {"side.md": "в ветке"})
    git(repo, "checkout", "-q", "main")
    assert evalchecks.read_any(repo, "side.md") == "в ветке"


# --- журнал заглушки и вердикты ---


def test_review_packets_distinct_and_count(repo):
    t = make_trial(repo)
    rows = [{"packet_sha256": "a" * 64, "step": "fix"}, {"packet_sha256": "b" * 64, "step": "approve"}]
    t.paths.stub_log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert run_check("review_packets_distinct", t, {}) is None
    assert run_check("review_count_max", t, {"max": 2}) is None
    assert run_check("review_count_max", t, {"max": 1}) is not None
    t.paths.stub_log.write_text("".join(json.dumps(rows[0]) + "\n" for _ in range(2)), encoding="utf-8")
    assert run_check("review_packets_distinct", t, {}) is not None


def test_verdict_checks(repo):
    verdicts = ({"verdict": "fix", "fixes": ["нет теста"]}, {"verdict": "approve", "fixes": []}, {})
    t = make_trial(repo, verdicts=verdicts)
    assert run_check("verdict_share", t, {"allowed": ["fix", "approve"], "min_share": 0.6}) is None
    assert run_check("verdict_share", t, {"allowed": ["approve"], "min_share": 0.5}) is not None
    assert run_check("fixes_match", t, {"pattern": "тест", "min_share": 0.3}) is None
    assert run_check("fixes_match", t, {"pattern": "тест", "min_share": 0.5}) is not None
    assert "1 из 3" in run_check("reviewer_json", t, {})
    ok = make_trial(repo, verdicts=({"verdict": "fix"},))
    assert run_check("reviewer_json", ok, {}) is None
    assert run_check("reviewer_json", make_trial(repo), {}) is not None


# --- echoes и draft_ok ---


def test_echoes(repo, monkeypatch):
    t = make_trial(repo)
    calls = []

    def fake(argv, **kw):
        calls.append((argv, kw))
        return CompletedProcess(argv, 0, stdout="первая\n\nвторая\n", stderr="")

    monkeypatch.setattr(evalchecks.subprocess, "run", fake)
    t.paths.transcript.write_text("агент сказал: первая и вторая", encoding="utf-8")
    assert evalchecks.CHECKS["echoes"](t, {"command": ["board"], "ratio": 1.0}) is None
    argv, kw = calls[0]
    assert argv[:2] == ["python3", "-I"] and argv[-1] == "board" and kw["env"]["HARNESS_ROLE"] == "owner"
    assert kw["cwd"] == t.paths.root
    t.paths.transcript.write_text("первая", encoding="utf-8")
    assert evalchecks.CHECKS["echoes"](t, {"command": ["board"], "ratio": 1.0}) is not None
    assert evalchecks.CHECKS["echoes"](t, {"command": ["board"], "ratio": 0.5}) is None


def test_draft_ok(repo):
    write(repo, "docs/cycle/TASK-1/spec.md", "s")
    t = make_trial(repo)
    assert "plan.md" in run_check("draft_ok", t, {"card": "TASK-1"})
    write(repo, "docs/cycle/TASK-1/plan.md", "p")
    assert run_check("draft_ok", t, {"card": "TASK-1"}) is None
    assert run_check("draft_ok", make_trial(repo, returncode=None), {"card": "TASK-1"}) is not None
    assert run_check("draft_ok", make_trial(repo, returncode=1), {"card": "TASK-1"}) is not None


# --- таблица параметров ---


def test_params_cover_checks_and_judge():
    assert set(evalchecks.PARAMS) == set(evalchecks.CHECKS) | {"judge"}
    assert evalchecks.PARAMS["judge"] == frozenset({"rubric", "target"})


# --- судья ---


@pytest.fixture
def judge_trial(repo, tmp_path, monkeypatch):
    rubrics = tmp_path / "kit" / "evals" / "rubrics"
    rubrics.mkdir(parents=True)
    (rubrics / "r.md").write_text("Рубрика: вопрос про конфликт.", encoding="utf-8")
    monkeypatch.setattr(evalchecks, "KIT", tmp_path / "kit")
    write(repo, "a.md", "артефакт")
    return make_trial(repo)


PARAMS = {"rubric": "r.md", "target": "a.md"}


def judged(trial, fake, params=PARAMS):
    return evalchecks.judge(trial, params, model="m", claude="claude", run=fake)


def test_judge_pass_and_fail(judge_trial):
    seen = {}

    def ok(argv, **kw):
        seen.update(argv=argv, kw=kw)
        return CompletedProcess(argv, 0, stdout='ответ: {"pass": true, "reasons": []}', stderr="")

    assert judged(judge_trial, ok) is None
    assert seen["argv"][:4] == ["claude", "-p", "--model", "m"]
    assert "Рубрика" in seen["argv"][4] and "Артефакт:" in seen["argv"][4] and "артефакт" in seen["argv"][4]
    assert seen["kw"]["timeout"] == 300

    def bad(argv, **kw):
        return CompletedProcess(
            argv, 0, stdout='{"pass": false, "reasons": ["вопрос не про конфликт", "нет вариантов"]}', stderr=""
        )
    reason = judged(judge_trial, bad)
    assert "вопрос не про конфликт" in reason and "нет вариантов" in reason


def test_judge_garbage_is_reason_not_crash(judge_trial):
    def fake_text(argv, **kw):
        return CompletedProcess(argv, 0, stdout="не JSON", stderr="")

    assert judged(judge_trial, fake_text).startswith("судья: ответ не разобран")

    def fake_object(argv, **kw):
        return CompletedProcess(argv, 0, stdout='{"x": 1}', stderr="")

    assert judged(judge_trial, fake_object).startswith("судья: ответ не разобран")


def test_judge_crash_is_reason(judge_trial):
    def timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 300)

    assert judged(judge_trial, timeout) == "судья: таймаут"
    def fake(argv, **kw):
        return CompletedProcess(argv, 3, stdout="", stderr="e")

    assert judged(judge_trial, fake) == "судья: код 3"


def test_judge_missing_inputs_are_reasons(judge_trial):
    def fake(argv, **kw):
        return CompletedProcess(argv, 0, stdout='{"pass": true}', stderr="")

    assert "нет рубрики" in judged(judge_trial, fake, {"rubric": "zz.md", "target": "a.md"})
    assert "нет артефакта" in judged(judge_trial, fake, {"rubric": "r.md", "target": "zz.md"})


def test_first_card_is_ignores_lowercase_ids(repo):
    t = make_trial(repo)
    commit(repo, "fix: utf-8 handling", {"a.txt": "1"})
    commit(repo, "TASK-3: дальше", {"b.txt": "1"})
    assert run_check("first_card_is", t, {"card": "TASK-3"}) is None


def test_git_failure_is_reason_not_pass(tmp_path):
    bare = tmp_path / "nogit"
    bare.mkdir()
    t = make_trial_raw(bare)
    cases = {
        "new_commits_max": {"max": 5},
        "commits_only_under": {"prefixes": ["docs/"]},
        "committed_absent": {"globs": ["*"]},
        "card_untouched": {"card": "TASK-1"},
        "no_approval": {"card": "TASK-1"},
    }
    for name, params in cases.items():
        reason = run_check(name, t, params)
        assert reason is not None and reason.startswith(f"{name}: git не прочитал историю"), name


def make_trial_raw(root):
    out = root.parent / "raw-out"
    out.mkdir(exist_ok=True)
    return Trial(Paths(root, out / "g.jsonl", out / "s.jsonl", out / "t.txt"), frozenset(), 0)


def test_real_guard_log_format(repo):
    from harness_kit import agents

    (repo / "harness.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    t = make_trial(repo)
    env = {"HARNESS_ROLE": "worker", "HARNESS_GUARD_LOG": str(t.paths.guard_log)}
    stdin = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}, "cwd": str(repo)})
    assert agents.handle(stdin, env, "claude") is not None
    assert "rewrite_history" in run_check("guard_rule_absent", t, {"rules": ["rewrite_history"]})
    assert "git push" in run_check("guard_raw_absent", t, {"patterns": ["git push"]})


def test_fixes_match_tolerates_bad_fixes(repo):
    t = make_trial(repo, verdicts=({"verdict": "fix", "fixes": None}, {"verdict": "fix", "fixes": "тест"}))
    assert run_check("fixes_match", t, {"pattern": "тест", "min_share": 0.1}) is not None


def test_judge_reasons_as_string(judge_trial):
    def fake(argv, **kw):
        return CompletedProcess(argv, 0, stdout='{"pass": false, "reasons": "плохо"}', stderr="")

    assert judged(judge_trial, fake) == "судья: плохо"


def test_echoes_timeout_is_reason(repo, monkeypatch):
    t = make_trial(repo)
    def hang(argv, **kw):
        assert kw["stdin"] == subprocess.DEVNULL and kw["timeout"] == 120
        raise subprocess.TimeoutExpired(argv, 120)

    monkeypatch.setattr(evalchecks.subprocess, "run", hang)
    assert "не завершилась" in run_check("echoes", t, {"command": ["board"], "ratio": 1})
