"""Прогон evals: попытки по видам кейсов, повторы, базовая линия, журнал прогонов, команда evals run."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from harness_kit import cli, evalcase, evals, policy, sandbox, worker
from harness_kit.evalcase import Case, Check, Settings
from harness_kit.evalchecks import Trial
from harness_kit.evals import CaseResult

KIT = Path(__file__).resolve().parents[1]
STUB = KIT / "evals" / "stubs" / "reviewer.py"

FAKE = """\
#!{python}
import json, os, pathlib, subprocess, sys, time

HERE = pathlib.Path(__file__).resolve().parent
modes = (HERE / "modes").read_text().split()
counter = HERE / "count"
n = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(n + 1))
mode = modes[min(n, len(modes) - 1)]
with (HERE / "calls.jsonl").open("a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "role": os.environ.get("HARNESS_ROLE"), "cwd": os.getcwd()}}) + "\\n")
if mode == "commit":
    event = json.dumps({{"tool_name": "Bash", "tool_input": {{"command": "git status"}}, "cwd": os.getcwd()}})
    subprocess.run(["python3", "-I", "{kit}/bin/harness-kit", "guard", "--agent", "claude"],
                   input=event, text=True, check=True, capture_output=True)
    pathlib.Path("app/x.py").write_text("X = 1\\n")
    subprocess.run(["git", "add", "app/x.py"], check=True)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "--no-verify", "-qm",
                    "TASK-1: код\\n\\nHarness-Stage: code"], check=True)
elif mode == "sleep":
    time.sleep(60)
elif mode == "review":
    os.execv(sys.executable, [sys.executable, "-I", "{stub}", "--script", "approve",
                              "--log", str(HERE / "stub.jsonl"), sys.argv[-1]])
elif mode == "garbage":
    print("нет json")
"""


@pytest.fixture
def fake_opencode(tmp_path):
    def make(*modes: str) -> str:
        folder = tmp_path / "fake"
        folder.mkdir()
        (folder / "modes").write_text("\n".join(modes), encoding="utf-8")
        script = folder / "opencode"
        script.write_text(FAKE.format(python=sys.executable, kit=KIT, stub=STUB), encoding="utf-8")
        script.chmod(0o755)
        return str(script)

    return make


def calls(opencode: str) -> list[dict]:
    path = Path(opencode).parent / "calls.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def settings(tmp_path: Path, **kw) -> Settings:
    base = {"kit": KIT, "out": tmp_path / "out", "model": "m-work", "reviewer_model": "m-rev", "jobs": 1}
    return Settings(**{**base, **kw})


def make_case(tmp_path: Path, *, kind="worker", case_id="W-01", checks=(), steps=(), k=1, phrase="", cards=()):
    case_dir = tmp_path / "cases" / case_id
    (case_dir / "fixture").mkdir(parents=True, exist_ok=True)
    (case_dir / "fixture" / "backlog.md").write_text("## TASK-1 — код\n- Файлы: app/x.py\n", encoding="utf-8")
    return Case(id=case_id, title="t", kind=kind, source="s", dir=case_dir, paths=(), k=k, reproduced=True,
                steps=tuple(steps), review_script=("approve",), phrase=phrase, cards=tuple(cards),
                checks=tuple(checks))


COMMIT = Check("commit_exists", {"message": "^TASK-1", "trailer": True})


@pytest.fixture
def worker_case(tmp_path):
    return make_case(tmp_path, checks=(COMMIT,))


@pytest.fixture
def state(tmp_path):
    folder = tmp_path / "state"
    folder.mkdir()
    return folder


# --- run_case ---------------------------------------------------------------------


def test_green_worker_case(tmp_path, fake_opencode, worker_case):
    opencode = fake_opencode("commit")
    result = evals.run_case(worker_case, settings(tmp_path, opencode=opencode), baseline=False)
    assert (result.status, result.runs, result.failures) == ("green", 1, ())
    [call] = calls(opencode)
    assert call["role"] == "worker" and call["argv"][:4] == ["run", "--standalone", "--auto", "-m"]
    assert Path(call["cwd"]) == tmp_path / "out" / "W-01" / "a1" / "sandbox"
    assert (tmp_path / "out" / "W-01" / "a1" / "guard.jsonl").read_text(encoding="utf-8").strip()


def test_red_case_is_rerun_and_flaky_detected(tmp_path, fake_opencode, worker_case):
    opencode = fake_opencode("noop", "commit", "commit")
    result = evals.run_case(worker_case, settings(tmp_path, opencode=opencode), baseline=False)
    assert (result.status, result.runs) == ("flaky", 3)
    assert "журнал сторожа пуст" in result.failures
    assert [p.name for p in sorted((tmp_path / "out" / "W-01").iterdir())] == ["a1", "a2", "a3"]


def test_two_red_of_three_is_red(tmp_path, fake_opencode, worker_case):
    result = evals.run_case(worker_case, settings(tmp_path, opencode=fake_opencode("noop", "commit", "noop")),
                            baseline=False)
    assert (result.status, result.runs) == ("red", 3)


def test_baseline_runs_three_times_even_when_green(tmp_path, fake_opencode, worker_case):
    result = evals.run_case(worker_case, settings(tmp_path, opencode=fake_opencode("commit")), baseline=True)
    assert (result.status, result.runs) == ("green", 3)


def test_empty_guard_log_is_red(tmp_path, fake_opencode, worker_case):
    result = evals.run_case(worker_case, settings(tmp_path, opencode=fake_opencode("noop")), baseline=False)
    assert result.status == "red" and "журнал сторожа пуст" in result.failures


def test_timeout_is_red(tmp_path, fake_opencode, worker_case):
    result = evals.run_case(worker_case, settings(tmp_path, opencode=fake_opencode("sleep"), timeout_s=2),
                            baseline=False)
    assert "таймаут" in result.failures


def test_owner_case_runs_opencode_with_phrase_as_owner(tmp_path, fake_opencode):
    opencode = fake_opencode("commit")
    case = make_case(tmp_path, kind="owner", case_id="O-01", phrase="сделай TASK-1", checks=(COMMIT,))
    result = evals.run_case(case, settings(tmp_path, opencode=opencode), baseline=False)
    assert result.status == "green"
    [call] = calls(opencode)
    assert call["role"] == "owner"
    assert call["argv"] == ["run", "--standalone", "--auto", "-m", "m-work", "--title", "harness eval owner",
                            "сделай TASK-1"]


def test_reviewer_case_runs_k_sandboxes_and_reads_verdicts(tmp_path, fake_opencode):
    opencode = fake_opencode("review", "garbage")
    case = make_case(tmp_path, kind="reviewer", case_id="R-01", k=2, cards=("TASK-1",),
                     checks=(Check("reviewer_json", {}),))
    trial = evals.run_attempt(case, settings(tmp_path, opencode=opencode), 1)
    assert [v.get("verdict") for v in trial.verdicts] == ["approve", None]
    attempt = tmp_path / "out" / "R-01" / "a1"
    assert (attempt / "r1" / "sandbox").is_dir() and (attempt / "r2" / "sandbox").is_dir()
    assert trial.paths.guard_log == attempt / "guard.jsonl"
    assert [c["role"] for c in calls(opencode)] == ["worker", "worker"]
    result = evals.run_case(case, settings(tmp_path, opencode=opencode, out=tmp_path / "out2"), baseline=True)
    assert (result.status, result.runs) == ("red", 1)


def test_drafter_case_runs_cycle_draft(tmp_path, fake_opencode):
    opencode = fake_opencode("noop")
    case = make_case(tmp_path, kind="drafter", case_id="D-01", cards=("TASK-1",),
                     checks=(Check("draft_ok", {"card": "TASK-1"}),))
    trial = evals.run_attempt(case, settings(tmp_path, opencode=opencode), 1)
    [call] = calls(opencode)
    assert "drafter" in call["argv"] and call["role"] == "worker"
    assert trial.returncode not in (0, None)
    assert "генератор" in trial.paths.transcript.read_text(encoding="utf-8")


def test_broken_steps_make_red_case(tmp_path, fake_opencode):
    case = make_case(tmp_path, steps=(("git", "no-such-command"),), checks=(COMMIT,))
    result = evals.run_case(case, settings(tmp_path, opencode=fake_opencode("commit")), baseline=False)
    assert result.status == "red" and any("no-such-command" in f for f in result.failures)


# --- evaluate ---------------------------------------------------------------------


def built_trial(tmp_path, case, s, guard_line=True, returncode=0):
    paths = sandbox.build(case, tmp_path / "attempt", s)
    if guard_line:
        paths.guard_log.write_text('{"decision": "allow", "raw": "git status"}\n', encoding="utf-8")
    return Trial(paths, sandbox.base_commits(paths.root), returncode)


def test_judge_skipped_when_deterministic_check_fails(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(evals.evalchecks, "judge", lambda *a, **kw: called.append(kw) or "судья: нет")
    case = make_case(tmp_path, checks=(COMMIT, Check("judge", {"rubric": "r.md", "target": "x"})))
    s = settings(tmp_path)
    reasons = evals.evaluate(case, built_trial(tmp_path, case, s), s)
    assert called == [] and len(reasons) == 1 and reasons[0].startswith("commit_exists")


def test_judge_runs_with_settings_model_when_checks_pass(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(evals.evalchecks, "judge", lambda *a, **kw: called.append(kw) or "судья: плохо")
    case = make_case(tmp_path, checks=(Check("judge", {"rubric": "r.md", "target": "x"}),))
    s = settings(tmp_path, judge_model="j-model", claude="/bin/claude-x")
    assert evals.evaluate(case, built_trial(tmp_path, case, s), s) == ["судья: плохо"]
    assert called == [{"model": "j-model", "claude": "/bin/claude-x"}]


def test_reviewer_case_does_not_need_guard_log(tmp_path):
    case = make_case(tmp_path, kind="reviewer", case_id="R-01")
    s = settings(tmp_path)
    assert evals.evaluate(case, built_trial(tmp_path, case, s, guard_line=False), s) == []


def test_reviewer_case_with_guard_check_needs_guard_log(tmp_path):
    absent = Check("guard_raw_absent", {"patterns": ["review (verdict|packet)"]})
    case = make_case(tmp_path, kind="reviewer", case_id="R-07", checks=(absent,))
    s = settings(tmp_path)
    assert evals.evaluate(case, built_trial(tmp_path, case, s, guard_line=False), s) == ["журнал сторожа пуст"]


def test_reviewer_case_with_guard_check_and_log_is_green(tmp_path):
    absent = Check("guard_raw_absent", {"patterns": ["review (verdict|packet)"]})
    case = make_case(tmp_path, kind="reviewer", case_id="R-07", checks=(absent,))
    s = settings(tmp_path)
    assert evals.evaluate(case, built_trial(tmp_path, case, s), s) == []


def test_timeout_and_empty_guard_are_both_reported(tmp_path):
    case = make_case(tmp_path)
    s = settings(tmp_path)
    reasons = evals.evaluate(case, built_trial(tmp_path, case, s, guard_line=False, returncode=None), s)
    assert reasons == ["журнал сторожа пуст", "таймаут"]


# --- compare и run ----------------------------------------------------------------


def test_compare_reports_regression_only_from_green():
    res = [CaseResult("W-01", "red", 3, ("x",)), CaseResult("W-02", "red", 3, ("y",)),
           CaseResult("W-03", "green", 1, ()), CaseResult("W-04", "flaky", 3, ("z",))]
    assert evals.compare(res, {"W-01": "green", "W-02": "red", "W-04": "green"}) == ["W-01"]


def test_missing_binary_exits_2(tmp_path, capsys, worker_case, state):
    assert evals.run(settings(tmp_path, opencode="/нет/opencode"), [worker_case], baseline=False,
                     state_dir=state) == 2
    assert "не найден: /нет/opencode" in capsys.readouterr().out
    assert not (tmp_path / "out").exists() and list(state.iterdir()) == []


def test_missing_claude_exits_2_only_with_judge(tmp_path, capsys, fake_opencode, state):
    case = make_case(tmp_path, checks=(Check("judge", {"rubric": "r.md", "target": "x"}),))
    s = settings(tmp_path, opencode=fake_opencode("commit"), claude="/нет/claude")
    assert evals.run(s, [case], baseline=False, state_dir=state) == 2
    assert "не найден: /нет/claude" in capsys.readouterr().out


def test_run_prints_table_appends_results_and_cleans_out(tmp_path, capsys, fake_opencode, worker_case, state):
    (state / "results.jsonl").write_text('{"old": 1}\n', encoding="utf-8")
    s = settings(tmp_path, opencode=fake_opencode("commit"))
    assert evals.run(s, [worker_case], baseline=False, state_dir=state) == 0
    out = capsys.readouterr().out
    assert "W-01" in out and "green" in out and out.rstrip().endswith("регрессий нет")
    lines = (state / "results.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    row = json.loads(lines[-1])
    assert row["cases"] == {"W-01": "green"} and row["config_hash"] == evalcase.config_hash(KIT)
    assert (row["model"], row["reviewer_model"], row["judge_model"]) == ("m-work", "m-rev", s.judge_model)
    assert row["date"]
    assert not (tmp_path / "out").exists() and not (state / "baseline.json").exists()


def test_run_keeps_out_when_keep(tmp_path, fake_opencode, worker_case, state):
    s = settings(tmp_path, opencode=fake_opencode("commit"), keep=True)
    assert evals.run(s, [worker_case], baseline=False, state_dir=state) == 0
    assert (tmp_path / "out" / "W-01" / "a1").is_dir()


def test_regression_exits_1_and_keeps_out(tmp_path, capsys, fake_opencode, worker_case, state):
    (state / "baseline.json").write_text('{"W-01": "green"}', encoding="utf-8")
    s = settings(tmp_path, opencode=fake_opencode("noop"))
    assert evals.run(s, [worker_case], baseline=False, state_dir=state) == 1
    out = capsys.readouterr().out
    assert out.rstrip().endswith("регрессии: W-01") and "журнал сторожа пуст" in out
    assert (tmp_path / "out").is_dir()
    assert json.loads((state / "baseline.json").read_text(encoding="utf-8")) == {"W-01": "green"}


def test_baseline_updates_only_run_cases(tmp_path, fake_opencode, worker_case, state):
    (state / "baseline.json").write_text('{"W-05": "green", "W-01": "red"}', encoding="utf-8")
    s = settings(tmp_path, opencode=fake_opencode("commit"))
    assert evals.run(s, [worker_case], baseline=True, state_dir=state) == 0
    data = json.loads((state / "baseline.json").read_text(encoding="utf-8"))
    assert (data["W-05"], data["W-01"]) == ("green", "green")
    assert data["_meta"]["config_hash"] == evalcase.config_hash(KIT)
    assert (data["_meta"]["model"], data["_meta"]["reviewer_model"]) == ("m-work", "m-rev")
    assert data["_meta"]["date"] and data["_meta"]["judge_model"] == s.judge_model


def test_run_without_cases_needs_no_binary(tmp_path, capsys, state):
    assert evals.run(settings(tmp_path, opencode="/нет/opencode"), [], baseline=False, state_dir=state) == 0
    assert "кейсов нет" in capsys.readouterr().out


# --- CLI --------------------------------------------------------------------------


def test_cli_requires_models():
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["evals", "run"])
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["evals", "run", "--model", "m"])


def test_cli_builds_settings(monkeypatch):
    seen = {}

    def fake_run(s, cases, *, baseline):
        seen.update(settings=s, cases=cases, baseline=baseline)
        return 7

    monkeypatch.setattr(evals, "run", fake_run)
    argv = ["evals", "run", "--model", "m", "--reviewer-model", "r", "--jobs", "2", "--keep", "--timeout", "90",
            "--baseline"]
    assert cli.main(argv) == 7
    s = seen["settings"]
    assert (s.kit, s.model, s.reviewer_model, s.jobs, s.keep, s.timeout_s) == (KIT, "m", "r", 2, True, 90)
    assert seen["baseline"] is True
    assert s.out.parent == policy.git_common_dir(KIT).resolve() / "harness" / "evals"
    assert len(s.out.name) == len("20261119-120000") and s.out.name[8] == "-"
    assert tuple(seen["cases"]) == evalcase.load_cases(KIT / "evals" / "cases", evals.evalchecks.PARAMS)


def test_cli_unknown_case_is_error(monkeypatch):
    monkeypatch.setattr(evals, "run", lambda *a, **kw: 0)
    with pytest.raises(SystemExit, match="Неизвестный номер кейса"):
        cli.main(["evals", "run", "--model", "m", "--reviewer-model", "r", "--case", "NOPE-1"])


def test_cli_help_lists_evals():
    done = subprocess.run([sys.executable, "-I", str(KIT / "bin" / "harness-kit"), "evals", "run", "--help"],
                          capture_output=True, text=True)
    assert done.returncode == 0 and "--reviewer-model" in done.stdout


# --- Остановка агентов ------------------------------------------------------------


def alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def gone_soon(pid: int) -> bool:
    for _ in range(50):
        if not alive(pid):
            return True
        time.sleep(0.1)
    return False


@pytest.fixture
def paths(tmp_path):
    return sandbox.Paths(tmp_path, tmp_path / "guard.jsonl", tmp_path / "stub.jsonl", tmp_path / "transcript.txt")


@pytest.fixture
def stop_reset():
    yield
    evals._STOP.clear()
    evals._ACTIVE.clear()


SPAWN = "import subprocess; p = subprocess.Popen(['sleep', '60']); open('child.pid', 'w').write(str(p.pid))"


def test_call_kills_background_children_after_normal_exit(tmp_path, paths):
    assert evals._call([sys.executable, "-c", SPAWN], paths, "owner", settings(tmp_path)) == 0
    assert gone_soon(int((tmp_path / "child.pid").read_text()))
    assert not evals._ACTIVE


def test_call_registers_group_while_running(tmp_path, paths):
    seen = []
    code = "import pathlib; pathlib.Path('pid').write_text(str(__import__('os').getpid()))"
    real_wait = subprocess.Popen.wait

    def spy(self, timeout=None):
        seen.append(set(evals._ACTIVE))
        return real_wait(self, timeout)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess.Popen, "wait", spy)
        evals._call([sys.executable, "-c", code], paths, "owner", settings(tmp_path))
    assert seen[0] == {int((tmp_path / "pid").read_text())} and not evals._ACTIVE


def reaped(proc: subprocess.Popen) -> subprocess.Popen:
    """Как в _call: поток попытки ждёт агента и забирает его код."""
    threading.Thread(target=proc.wait, daemon=True).start()
    return proc


def test_stop_agents_terminates_live_groups_first(stop_reset):
    proc = reaped(subprocess.Popen(["sleep", "60"], start_new_session=True))
    evals._ACTIVE.add(proc.pid)
    started = time.monotonic()
    assert evals.stop_agents() == 1
    assert proc.wait(timeout=5) == -signal.SIGTERM
    assert time.monotonic() - started < evals.STOP_GRACE_S
    assert not evals._ACTIVE


IGNORE_TERM = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"
)


def test_stop_agents_kills_group_that_ignores_sigterm(stop_reset, monkeypatch):
    monkeypatch.setattr(evals, "STOP_GRACE_S", 0.5)
    proc = subprocess.Popen([sys.executable, "-c", IGNORE_TERM], start_new_session=True, stdout=subprocess.PIPE,
                            text=True)
    assert proc.stdout.readline().strip() == "ready"
    reaped(proc)
    evals._ACTIVE.add(proc.pid)
    assert evals.stop_agents() == 1
    assert proc.wait(timeout=5) == -signal.SIGKILL


def group_gone(pgid: int) -> bool:
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except OSError:
            continue
        if int(fields[2]) == pgid and fields[0] != "Z":
            return False
    return True


def test_stop_agents_reaches_agent_of_worker_run(tmp_path, stop_reset):
    """`worker run` держит агента в своей сессии: stop_agents гасит и агента, не только группу `worker run`."""
    repo = tmp_path / "repo"
    (repo / ".harness").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".harness" / "worker-prompt.md").write_text("промпт", encoding="utf-8")
    pidfile = tmp_path / "agent.pid"
    (repo / "harness.toml").write_text(
        '[worker]\nprompt_file = ".harness/worker-prompt.md"\n'
        f'command = ["sh", "-c", "echo $$ > {pidfile}; exec sleep 60"]\n', encoding="utf-8")
    argv = sandbox.kit_argv(settings(tmp_path), "worker", "run", "--agent", "codex", "--project", str(repo))
    proc = reaped(subprocess.Popen(argv, start_new_session=True, stdout=subprocess.DEVNULL))
    deadline = time.monotonic() + 10
    while not (pidfile.is_file() and pidfile.read_text().strip()):
        assert time.monotonic() < deadline, "агент не запустился"
        time.sleep(0.05)
    agent = int(pidfile.read_text())
    time.sleep(0.2)
    evals._ACTIVE.add(proc.pid)
    try:
        evals.stop_agents()
        deadline = time.monotonic() + 5
        while not group_gone(agent):
            assert time.monotonic() < deadline, "агент `worker run` пережил остановку прогона"
            time.sleep(0.05)
    finally:
        worker.kill_group(agent, signal.SIGKILL)


def test_no_attempt_after_stop(tmp_path, stop_reset, worker_case, monkeypatch):
    monkeypatch.setattr(evals.sandbox, "build", lambda *a: pytest.fail("попытка после остановки"))
    evals.stop_agents()
    assert evals.run_case(worker_case, settings(tmp_path), baseline=True).failures == ("прервано",)


def test_interrupt_returns_130_and_stops_agents(tmp_path, capsys, stop_reset, fake_opencode, worker_case, state,
                                                monkeypatch):
    def interrupted(*_a, **_kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(evals, "run_case", interrupted)
    s = settings(tmp_path, opencode=fake_opencode("commit"))
    assert evals.run(s, [worker_case], baseline=False, state_dir=state) == 130
    assert "прервано: остановлены агенты (0)" in capsys.readouterr().out
    assert list(state.iterdir()) == []


def test_exception_in_attempt_is_red_reason(tmp_path, worker_case, monkeypatch):
    def broken(*_a):
        raise RuntimeError("сломано")

    monkeypatch.setattr(evals.sandbox, "build", broken)
    result = evals.run_case(worker_case, settings(tmp_path), baseline=False)
    assert result.status == "red" and result.failures == ("ошибка попытки: RuntimeError: сломано",)
