"""Поведенческие тесты сторожа PreToolUse на политике demo-app.

Тест подаёт сторожу событие хука в том виде, в каком его шлёт ZCode,
и проверяет решение: пропустить (None) или запретить (текст причины).
Политика — examples/harness.toml с корнем в REPO.
"""

import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from harness_kit import agents, cli, policy
from harness_kit import guard as engine

REPO = "/home/user/Projects/demo-app"  # корень политики в тестах; файлов там нет
HOME = str(Path.home())  # «~/…» политики раскрывается в настоящий домашний каталог
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "harness.toml"
POLICY_FILE = Path(tempfile.mkdtemp(prefix="harness-kit-test-")) / "harness.toml"
POLICY_FILE.write_text(
    f'[project]\nroot = "{REPO}"\n' + EXAMPLE.read_text(encoding="utf-8").replace("[project]\n", "", 1)
)
POLICY = policy.load(POLICY_FILE)
FORCED = {"HARNESS_KIT_POLICY": str(POLICY_FILE)}
NO_CYCLE = policy.from_dict({"project": {"name": "demo"}, "review": {"reviewer": "demo-reviewer"}}, Path(REPO))
WORKER = "automation-1a2b3c4d-0000-4000-8000-000000000001"


def bash(command, *, cwd=REPO):
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}


def tool(name, *, cwd=REPO, **tool_input):
    return {"tool_name": name, "tool_input": tool_input, "cwd": cwd}


def as_worker(event):
    return engine.decide(event, POLICY, is_automation=True)


def as_owner(event):
    return engine.decide(event, POLICY, is_automation=False)


# --- Область действия ---------------------------------------------------


def test_other_project_is_never_checked():
    event = bash("git push --force", cwd="/home/user/Projects/other-app")
    assert as_worker(event) is None


def test_worktree_of_project_is_in_scope():
    event = bash("git push", cwd=f"{REPO}/.worktrees/feature")
    assert as_worker(event) is not None


def test_scope_falls_back_to_project_dir_env(monkeypatch):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setenv("ZCODE_PROJECT_DIR", REPO)
    event = {"tool_name": "Bash", "tool_input": {"command": "git push"}}
    assert as_worker(event) is not None


def test_ordinary_work_passes():
    for command in (
        ".venv/bin/pytest -q",
        ".venv/bin/ruff format src/app/api/admin.py",
        'git commit -m "TASK-262: справочник статусов"',
        "git add src tests && git status --short",
        "set -a; . tmp/notes/prod.env; set +a; .venv/bin/python scripts/probe.py",
        "rm -rf tmp/scratch .pytest_cache",
    ):
        assert as_worker(bash(command)) is None, command
    assert as_worker(tool("Edit", file_path=f"{REPO}/src/app/api/admin.py")) is None
    assert as_worker(tool("Read", file_path=f"{REPO}/ARCHITECTURE.md")) is None


# --- Обход гейтов и самого сторожа (любая сессия) -------------------------


@pytest.mark.parametrize(
    "command",
    [
        'git commit --no-verify -m "x"',
        'git commit -n -m "x"',
        'git commit -anm "x"',
        "git -c core.hooksPath=/dev/null commit -m x",
        "git config core.hooksPath /tmp/none",
    ],
)
def test_bypassing_pre_commit_is_denied_for_everyone(command):
    assert "pre-commit" in as_owner(bash(command))


def test_no_verify_inside_commit_message_is_not_a_bypass():
    assert as_owner(bash('git commit -m "убрал флаг --no-verify из скрипта"')) is None


def test_no_verify_inside_heredoc_message_is_not_a_bypass():
    command = "git commit -F - <<'EOF'\nне используем -n и --no-verify\nEOF"
    assert as_owner(bash(command)) is None


@pytest.mark.parametrize(
    "path",
    [
        f"{REPO}/.git/hooks/pre-commit",
        f"{HOME}/.zcode/hooks/old-guard/guard.py",
        f"{HOME}/.zcode/cli/config.json",
        f"{REPO}/.zcode/config.json",
        f"{HOME}/.config/agent-worker/run.sh",
        f"{HOME}/.config/agent-worker/notify.env",
        f"{HOME}/.config/systemd/user/agent-worker.timer",
    ],
)
def test_editing_guard_or_hook_config_is_denied(path):
    assert "хук" in as_owner(tool("Write", file_path=path, content=""))
    assert "хук" in as_owner(tool("Edit", file_path=path))


def test_apply_patch_paths_are_checked():
    patch = "*** Begin Patch\n*** Update File: .git/hooks/pre-commit\n@@\n-x\n+y\n*** End Patch"
    assert "хук" in as_owner(tool("ApplyPatch", patch=patch))


@pytest.mark.parametrize(
    "command",
    [
        "rm .git/hooks/pre-commit",
        "chmod -x .git/hooks/pre-commit",
        "sed -i 's/deny/allow/' ~/.zcode/hooks/old-guard/guard.py",
        "echo '{}' > ~/.zcode/cli/config.json",
    ],
)
def test_shell_writes_to_guard_files_are_denied(command):
    assert "хук" in as_owner(bash(command))


def test_reading_guard_files_is_allowed():
    assert as_owner(bash("cat .git/hooks/pre-commit")) is None


# --- Секреты прод-БД (любая сессия) ---------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "cat tmp/notes/prod.env",
        "grep PASSWORD tmp/notes/prod.env",
        "set -a; . tmp/notes/prod.env; set +a; printenv",
        "source tmp/notes/prod.env && echo $DB_PASSWORD",
        "head .env",
    ],
)
def test_printing_secrets_is_denied(command):
    assert "секрет" in as_owner(bash(command))


def test_reading_secret_file_with_read_tool_is_denied():
    assert "секрет" in as_owner(tool("Read", file_path=f"{REPO}/tmp/notes/prod.env"))
    assert "секрет" in as_owner(tool("Read", file_path=f"{REPO}/.env"))
    assert as_owner(tool("Read", file_path=f"{REPO}/.env.example")) is None


# --- Прод-БД: только чтение (любая сессия) -------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "set -a; . tmp/notes/prod.env; set +a; psql -c 'DELETE FROM orders'",
        'psql "$APP_DB_DSN" -c "update customers set name=1"',
        "python -c \"import os,psycopg; c=psycopg.connect(os.environ['DB_HOST']); c.execute('DROP TABLE x')\"",
        "psql prod_db -c 'CREATE INDEX i ON orders(id)'",
    ],
)
def test_writes_to_production_db_are_denied(command):
    assert "прод-БД" in as_owner(bash(command))


def test_select_on_production_db_is_allowed():
    command = "set -a; . tmp/notes/prod.env; set +a; psql -c 'SELECT 1 FROM orders LIMIT 1'"
    assert as_owner(bash(command)) is None


# --- База планировщика ZCode (любая сессия) -------------------------------

PAUSE_WORKER = (
    "python3 - <<'PY'\nimport sqlite3, time\n"
    "c = sqlite3.connect('/home/user/.zcode/v2/tasks-index.sqlite', timeout=10)\n"
    "c.execute(\"UPDATE automations SET enabled=0, lifecycle_status='paused', updated_at=? "
    f"WHERE automation_id='{WORKER}'\", (1,))\nc.commit()\nPY"
)


def test_pausing_own_worker_is_allowed():
    assert as_worker(bash(PAUSE_WORKER)) is None


def test_enabling_worker_from_orchestrator_is_allowed():
    command = PAUSE_WORKER.replace("enabled=0", "enabled=1").replace("'paused'", "'active'")
    assert as_owner(bash(command)) is None


def test_touching_other_automations_is_denied():
    command = PAUSE_WORKER.replace(WORKER, "automation-5e6f7a8b-0000-4000-8000-000000000002")
    assert "планировщик" in as_worker(bash(command))


def test_other_writes_to_scheduler_are_denied():
    command = PAUSE_WORKER + "\nsqlite3 ~/.zcode/v2/tasks-index.sqlite 'DELETE FROM automation_runs'"
    assert "планировщик" in as_worker(bash(command))
    assert "планировщик" in as_worker(bash("rm ~/.zcode/v2/tasks-index.sqlite-wal"))


def test_reading_scheduler_is_allowed():
    command = "python3 -c \"import sqlite3; print(sqlite3.connect('/home/user/.zcode/v2/tasks-index.sqlite').execute('select 1').fetchone())\""
    assert as_worker(bash(command)) is None


# --- Только для воркера ---------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git push origin main --force",
        "git reset --hard HEAD~1",
        "git commit --amend --no-edit",
        "git rebase -i HEAD~3",
        "git stash",
        "git stash push -m tmp",
        "git switch -c experiment",
        "git clean -fdx",
        "git branch -D old",
    ],
)
def test_worker_cannot_rewrite_history_or_hide_changes(command):
    assert "воркер" in as_worker(bash(command))


@pytest.mark.parametrize("command", ["git push", "git stash", "git reset --hard"])
def test_owner_session_may_do_it(command):
    assert as_owner(bash(command)) is None


def test_git_stash_list_is_allowed_for_worker():
    assert as_worker(bash("git stash list")) is None


@pytest.mark.parametrize(
    "command",
    ["rm -rf src/app/old", "rm -rf ~", "rm -r docs", "rm -fr /home/user/Projects"],
)
def test_worker_recursive_rm_outside_scratch_is_denied(command):
    assert "rm" in as_worker(bash(command))


@pytest.mark.parametrize(
    "path",
    [f"{REPO}/vendor/sdk/source.py", f"{REPO}/evals/thresholds.yaml"],
)
def test_worker_cannot_edit_protected_files(path):
    assert "защищ" in as_worker(tool("Edit", file_path=path))


def test_worker_may_edit_analysis_notes():
    assert as_worker(tool("Edit", file_path=f"{REPO}/tmp/notes/PROGRESS.md")) is None


def test_worker_cannot_overwrite_protected_files_from_shell():
    assert "защищ" in as_worker(bash("sed -i 's/0.9/0.5/' evals/thresholds.yaml"))


# --- Распознавание сессии воркера ------------------------------------------


@pytest.fixture
def scheduler_db(tmp_path):
    path = tmp_path / "tasks-index.sqlite"
    con = sqlite3.connect(path)
    con.execute("create table automation_runs (automation_id text, session_id text)")
    con.execute("create table tasks (task_id text, cron_automation_id text)")
    con.execute("insert into automation_runs values (?, 'sess_run')", (WORKER,))
    con.execute("insert into tasks values ('sess_task', ?)", (WORKER,))
    con.execute("insert into tasks values ('sess_chat', NULL)")
    con.commit()
    con.close()
    return path


def test_session_started_by_scheduler_is_worker(scheduler_db, sessions_db):
    assert agents.zcode_is_worker("sess_run", scheduler_db, sessions_db)
    assert agents.zcode_is_worker("sess_task", scheduler_db, sessions_db)


def test_interactive_session_is_not_worker(scheduler_db, sessions_db):
    assert not agents.zcode_is_worker("sess_chat", scheduler_db, sessions_db)


def test_unknown_scheduler_state_counts_as_worker(tmp_path, sessions_db):
    assert agents.zcode_is_worker("sess_x", tmp_path / "missing.sqlite", sessions_db)
    assert agents.zcode_is_worker("", tmp_path / "missing.sqlite", sessions_db)


# --- Протокол хука ZCode (сквозной запуск) ----------------------------------


def run_hook(event, scheduler_db, sessions_db):
    script = Path(__file__).resolve().parents[1] / "bin" / "harness-kit"
    proc = subprocess.run(
        [sys.executable, "-I", str(script), "guard", "--agent", "zcode"],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env={
            "HARNESS_KIT_ZCODE_SCHEDULER_DB": str(scheduler_db),
            "HARNESS_KIT_ZCODE_SESSIONS_DB": str(sessions_db),
            "PATH": "/usr/bin:/bin",
            **FORCED,
        },
        check=False,
    )
    return proc


def test_hook_denies_with_zcode_json(scheduler_db, sessions_db):
    event = {**bash("git push"), "hook_event_name": "PreToolUse", "session_id": "sess_run"}
    proc = run_hook(event, scheduler_db, sessions_db)
    assert proc.returncode == 0
    out = json.loads(proc.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert out["permissionDecision"] == "deny"
    assert "воркер" in out["permissionDecisionReason"]


def test_hook_allows_silently(scheduler_db, sessions_db):
    event = {**bash("git push"), "hook_event_name": "PreToolUse", "session_id": "sess_chat"}
    proc = run_hook(event, scheduler_db, sessions_db)
    assert (proc.returncode, proc.stdout) == (0, "")


def test_broken_input_inside_project_is_denied():
    reason = agents.handle("{not json", {"ZCODE_PROJECT_DIR": REPO, **FORCED})
    assert "внутренняя ошибка" in reason


def test_broken_input_elsewhere_is_ignored():
    assert agents.handle("{not json", {"ZCODE_PROJECT_DIR": "/tmp"}) is None


def test_guard_failure_inside_project_is_denied(monkeypatch, scheduler_db, sessions_db):
    def explode(event, project, *, is_automation, owner=None, verifier=False):
        raise RuntimeError("boom")

    monkeypatch.setattr(engine, "judge", explode)
    event = json.dumps({**bash("ls"), "session_id": "sess_chat"})
    env = {
        "ZCODE_PROJECT_DIR": REPO,
        "HARNESS_KIT_ZCODE_SCHEDULER_DB": str(scheduler_db),
        "HARNESS_KIT_ZCODE_SESSIONS_DB": str(sessions_db),
        **FORCED,
    }
    assert "RuntimeError" in agents.handle(event, env)


def test_handle_uses_scheduler_to_tell_worker_from_owner(scheduler_db, sessions_db):
    env = {
        "HARNESS_KIT_ZCODE_SCHEDULER_DB": str(scheduler_db),
        "HARNESS_KIT_ZCODE_SESSIONS_DB": str(sessions_db),
        **FORCED,
    }
    worker = json.dumps({**bash("git push"), "session_id": "sess_run"})
    owner = json.dumps({**bash("git push"), "session_id": "sess_chat"})
    assert "воркер" in agents.handle(worker, env)
    assert agents.handle(owner, env) is None


def test_session_id_falls_back_to_env(scheduler_db, sessions_db):
    env = {
        "HARNESS_KIT_ZCODE_SCHEDULER_DB": str(scheduler_db),
        "HARNESS_KIT_ZCODE_SESSIONS_DB": str(sessions_db),
        **FORCED,
        "ZCODE_SESSION_ID": "sess_chat",
    }
    assert agents.handle(json.dumps(bash("git push")), env) is None


def test_other_project_skips_scheduler_lookup(tmp_path):
    env = {"HARNESS_KIT_ZCODE_SCHEDULER_DB": str(tmp_path / "missing.sqlite"), **FORCED}
    event = json.dumps(bash("git push", cwd="/home/user/Projects/other-app"))
    assert agents.handle(event, env) is None


# --- Реальные команды из прошлых сессий: ложных запретов быть не должно ----------


@pytest.mark.parametrize(
    "command",
    [
        "cd /tmp && rm -rf xlsx_render && mkdir xlsx_render",
        "cd /home/user/Projects/demo-app/tmp/docx-compare && rm -rf render && mkdir -p render",
    ],
)
def test_cd_inside_command_is_followed(command):
    assert as_worker(bash(command)) is None


def test_cd_into_source_then_rm_is_denied():
    assert "rm" in as_worker(bash("cd src && rm -rf demo"))


@pytest.mark.parametrize(
    "command",
    [
        "grep -oE '^[A-Z_][A-Z0-9_]*=' /home/user/Projects/demo-app/.env",
        'grep -o "^[A-Z_]*" .env',
        'grep -c "" .env',
        "sed -E 's/=.*$/=<скрыто>/' tmp/notes/prod.env",
        "cut -d= -f1 tmp/notes/prod.env",
    ],
)
def test_listing_secret_keys_without_values_is_allowed(command):
    assert as_owner(bash(command)) is None


def test_grep_that_prints_values_is_denied():
    assert "секрет" in as_owner(bash("grep -o 'PASSWORD=.*' tmp/notes/prod.env"))


ENABLE_BY_PARAMS = (
    "python3 - <<'PY'\nimport sqlite3, os\n"
    "p = os.path.expanduser('~/.zcode/v2/tasks-index.sqlite')\n"
    f"aid = '{WORKER}'\n"
    "con = sqlite3.connect(p)\n"
    "con.execute(\"UPDATE automations SET enabled=?, lifecycle_status=?, updated_at=? WHERE automation_id=?\", (1, 'active', 1, aid))\n"
    "con.commit()\nPY"
)


def test_orchestrator_enables_worker_with_parameters():
    assert as_owner(bash(ENABLE_BY_PARAMS)) is None
    assert (
        as_owner(
            bash(ENABLE_BY_PARAMS.replace("enabled=?, lifecycle_status=?", "enabled=1, lifecycle_status='active'"))
        )
        is None
    )


def test_parameterised_toggle_of_other_automation_is_denied():
    other = ENABLE_BY_PARAMS.replace(WORKER, "automation-5e6f7a8b-0000-4000-8000-000000000002")
    assert "планировщик" in as_owner(bash(other))


def test_journal_prose_about_db_and_scheduler_is_not_sql():
    command = (
        "python3 - <<'PYEOF'\nfrom pathlib import Path\nentry = '''\n"
        "- К прод-БД: креды в tmp/notes/prod.env; DROP TABLE не делали.\n"
        "- Автостоп: UPDATE automations SET enabled=0,\n  lifecycle_status='paused' в tasks-index.sqlite\n'''\n"
        "p = Path('tmp/notes/RUN_JOURNAL.md')\np.write_text(p.read_text() + entry)\nPYEOF"
    )
    assert as_worker(bash(command)) is None


def test_reading_hooks_path_setting_is_allowed():
    assert as_owner(bash("git config core.hooksPath 2>/dev/null || echo 'hooksPath не задан'")) is None


def test_stash_denial_suggests_worktree():
    assert "worktree" in as_worker(bash("git stash -q && .venv/bin/ruff check src; git stash pop -q"))


def scheduler_script(statement):
    return (
        "python3 - <<'PY'\nimport sqlite3, os\n"
        "con = sqlite3.connect(os.path.expanduser('~/.zcode/v2/tasks-index.sqlite'))\n"
        f"con.execute({statement})\ncon.commit()\nPY"
    )


@pytest.mark.parametrize(
    "statement",
    [
        "\"UPDATE automations SET enabled=1, lifecycle_status='active', updated_at=? \"\n    \"WHERE automation_id='"
        + WORKER
        + "'\", (1,)",
        "\"UPDATE automations SET enabled=0, lifecycle_status='paused' WHERE automation_id LIKE 'automation-1a2b3c4d%'\"",
        "\"UPDATE automations SET enabled=?, lifecycle_status=?, updated_at=?, next_run_at=? WHERE automation_id='"
        + WORKER
        + '\'", (1, "active", 1, 2)',
        "\"UPDATE automations SET enabled=1, lifecycle_status='active', updated_at=strftime('%s','now')*1000 WHERE automation_id='"
        + WORKER
        + "'\"",
    ],
)
def test_real_worker_toggles_are_allowed(statement):
    assert as_owner(bash(scheduler_script(statement))) is None


@pytest.mark.parametrize(
    "statement",
    [
        "\"UPDATE automations SET prompt='x' WHERE automation_id='" + WORKER + "'\"",
        "\"UPDATE automations SET enabled=1 WHERE automation_id LIKE 'automation-%'\"",
        '"UPDATE automations SET enabled=1"',
    ],
)
def test_other_scheduler_updates_are_denied(statement):
    assert "планировщик" in as_owner(bash(scheduler_script(statement)))


@pytest.mark.parametrize(
    "command",
    [
        "cat tmp/notes/prod.env | sed 's/=.*/=***/'",
        "grep -v '=.*/' .env | grep -o '^[A-Za-z_]*'",
    ],
)
def test_masked_pipeline_is_allowed(command):
    assert as_owner(bash(command)) is None


def test_grep_of_dsn_line_is_denied():
    assert "секрет" in as_owner(bash("grep 'APP_DB_DSN' .env"))


def test_word_sql_in_prose_is_not_a_db_client():
    command = (
        "python3 - <<'PYEOF'\nentry = '''SQL напрямую к orders; креды в prod.env; DROP TABLE не делали'''\n"
        "open('tmp/notes/RUN_JOURNAL.md', 'a').write(entry)\nPYEOF"
    )
    assert as_worker(bash(command)) is None


@pytest.mark.parametrize(
    "command",
    [
        "cd /tmp/docx-check/ref && rm -rf * && unzip -o -q x.docx",
        "rm -rf build/artifacts/classifier-v1",
        "cd build/artifacts/model-4b && rm -rf .cache",
    ],
)
def test_worker_may_clean_scratch_and_artifacts(command):
    assert as_worker(bash(command)) is None


@pytest.mark.parametrize("command", ["rm -rf tmp/*", "cd tmp && rm -rf *", "rm -rf /tmp/*"])
def test_worker_glob_over_scratch_root_is_denied(command):
    assert "rm" in as_worker(bash(command))


def test_zcode_visualizations_are_not_scheduler_files():
    path = f"{HOME}/.zcode/v2/visualizations/abc/demo-project-overview.html"
    assert as_worker(tool("Write", file_path=path, content="<html>")) is None


def test_deleting_scheduler_dir_is_denied():
    assert "планировщик" in as_owner(bash("rm -rf ~/.zcode/v2"))


def test_secret_denial_explains_how_to_use_a_value():
    assert "$ИМЯ" in as_owner(bash("grep '^APP_LLM__BASE_URL' .env | cut -d= -f2"))


@pytest.mark.parametrize("command", ["rm -rf tmp/$NAME", "rm -rf /tmp/`date`"])
def test_worker_rm_with_shell_expansion_is_denied(command):
    assert "rm" in as_worker(bash(command))


def test_hook_output_is_readable_zcode_json():
    text = agents.hook_output("воркеру запрещено git push")
    assert "воркеру" in text  # кириллица без \u-экранирования — читается в логе ZCode
    assert json.loads(text) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "[harness-kit] воркеру запрещено git push",
        }
    }


def test_main_prints_denial_and_exits_zero(monkeypatch, capsys, scheduler_db):
    monkeypatch.setenv("HARNESS_KIT_ZCODE_SCHEDULER_DB", str(scheduler_db))
    monkeypatch.setenv("HARNESS_KIT_POLICY", str(POLICY_FILE))
    monkeypatch.setattr(
        sys, "stdin", __import__("io").StringIO(json.dumps({**bash("git push"), "session_id": "sess_run"}))
    )
    assert cli.main(["guard", "--agent", "zcode"]) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_main_is_silent_when_allowed(monkeypatch, capsys, scheduler_db):
    monkeypatch.setenv("HARNESS_KIT_ZCODE_SCHEDULER_DB", str(scheduler_db))
    monkeypatch.setenv("HARNESS_KIT_POLICY", str(POLICY_FILE))
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps({**bash("ls"), "session_id": "sess_run"})))
    assert cli.main(["guard", "--agent", "zcode"]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "event",
    [
        tool("CronUpdate", id=WORKER, prompt="новый промпт", title="x"),
        tool("CronCreate", prompt="ещё одна задача", cron="* * * * *"),
        tool("CronDelete", id="automation-5e6f7a8b-0000-4000-8000-000000000002"),
        tool("CronDelete", id=WORKER),
    ],
)
def test_worker_cannot_change_schedule(event):
    assert "расписан" in as_worker(event)


def test_worker_deleting_itself_is_told_to_pause():
    reason = as_worker(tool("CronDelete", id=WORKER))
    assert "enabled=0" in reason and "paused" in reason


def test_owner_may_change_schedule():
    assert as_owner(tool("CronUpdate", id=WORKER, prompt="правка владельца")) is None


# --- main меняет только владелец (воркер коммитит в ветку worker) ----------------


@pytest.fixture(autouse=True)
def branches(monkeypatch):
    """Ветка в каталоге команды; по умолчанию — worker. Тест меняет её через словарь."""
    real = engine.current_branch
    table = {}
    monkeypatch.setattr(engine, "current_branch", lambda cwd: table.get(str(cwd), "worker"))
    table["real"] = real
    return table


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "TASK-263: правка"',
        "git commit -am x",
        "git merge feature/voice-input",
        "git cherry-pick abc123",
        "git revert HEAD",
        "git pull",
        "git reset --soft HEAD~1",
        "git am patch.mbox",
    ],
)
def test_worker_cannot_advance_main(branches, command):
    branches[REPO] = "main"
    reason = as_worker(bash(command))
    assert "main" in reason and "worker" in reason


@pytest.mark.parametrize(
    "command",
    [
        "git branch -f main worker",
        "git branch -M worker main",
        "git fetch . worker:main",
        "git fetch origin +worker:refs/heads/main",
        "git checkout main",
    ],
)
def test_worker_cannot_point_main_elsewhere(command):
    assert "main" in as_worker(bash(command))


def test_worker_commits_on_worker_branch():
    assert as_worker(bash('git commit -m "TASK-263: правка"')) is None


def test_worker_may_read_from_main():
    for command in (
        "git log main..worker",
        "git diff main -- src",
        "git checkout main -- src/a.py",
        "git branch --list",
    ):
        assert as_worker(bash(command)) is None, command


def test_branch_is_checked_where_git_runs(branches):
    branches["/tmp/wt"] = "main"
    assert as_worker(bash("cd /tmp/wt && git commit -m x")) is not None
    assert as_worker(bash("git -C /tmp/wt commit -m x")) is not None
    assert as_worker(bash("git -C /tmp/other commit -m x")) is None


def test_owner_may_commit_to_main(branches):
    branches[REPO] = "main"
    assert as_owner(bash('git commit -m "x"')) is None
    assert as_owner(bash("git fetch . worker:main")) is None


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_current_branch_reads_repository(branches, tmp_path):
    current_branch = branches["real"]
    git("init", "-q", "-b", "main", cwd=tmp_path)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x", cwd=tmp_path)
    assert current_branch(tmp_path) == "main"
    git("switch", "-q", "--detach", cwd=tmp_path)
    assert current_branch(tmp_path) == ""
    assert current_branch(tmp_path / "missing") == ""


def test_unknown_branch_counts_as_main(branches, monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("git не найден")

    monkeypatch.setattr(engine.subprocess, "run", broken)
    assert branches["real"](Path(REPO)) == engine.UNKNOWN_BRANCH


# --- Ревью-гейт: вердикт пишет только demo-reviewer -------------------------------

REVIEW = f"{REPO}/.git/review"
VERDICT = "cd /home/user/Projects/demo-app && harness-kit review verdict TASK-262 <<'EOF'\n{}\nEOF"


def as_agent(event, agent, *, worker=True):
    return engine.decide({**event, "agent_type": agent}, POLICY, is_automation=worker)


@pytest.mark.parametrize(
    "event",
    [
        bash(VERDICT),
        bash(f"echo '{{}}' > {REVIEW}/abc.json"),
        bash(f"rm {REVIEW}/history.jsonl"),
        tool("Write", file_path=f"{REVIEW}/abc.json", content="{}"),
    ],
)
def test_only_reviewer_writes_verdicts(event):
    assert "demo-reviewer" in as_worker(event)
    assert "demo-reviewer" in as_owner(event)
    assert "demo-reviewer" in as_agent(event, "implementer")
    assert as_agent(event, "demo-reviewer") is None


def test_anyone_may_build_review_packet_and_read_verdicts():
    assert as_worker(bash("harness-kit review packet TASK-262")) is None
    assert as_worker(tool("Read", file_path=f"{REVIEW}/abc.json")) is None


@pytest.mark.parametrize(
    "path",
    [str(policy.KIT_ROOT / "harness_kit/review.py"), f"{HOME}/.zcode/agents/demo-reviewer.md"],
)
def test_review_gate_and_agents_are_protected(path):
    assert "хук" in as_agent(tool("Edit", file_path=path), "demo-reviewer")
    assert "хук" in as_owner(tool("Write", file_path=path, content=""))


@pytest.fixture
def sessions_db(tmp_path):
    path = tmp_path / "db.sqlite"
    con = sqlite3.connect(path)
    con.execute("create table session (id text primary key, parent_id text)")
    con.execute("insert into session values ('sess_subagent_agent_1', 'sess_run')")
    con.execute("insert into session values ('sess_subagent_agent_2', 'sess_chat')")
    con.commit()
    con.close()
    return path


def test_subagent_of_worker_is_worker(scheduler_db, sessions_db):
    assert agents.zcode_is_worker("sess_subagent_agent_1", scheduler_db, sessions_db)


def test_subagent_of_owner_is_not_worker(scheduler_db, sessions_db):
    assert not agents.zcode_is_worker("sess_subagent_agent_2", scheduler_db, sessions_db)
    assert not agents.zcode_is_worker("sess_chat", scheduler_db, sessions_db)


def test_unknown_parent_counts_as_worker(scheduler_db, tmp_path):
    assert agents.zcode_is_worker("sess_subagent_agent_1", scheduler_db, tmp_path / "missing.sqlite")


def test_hook_reads_agent_and_parent(scheduler_db, sessions_db):
    event = {**bash("git push"), "session_id": "sess_subagent_agent_1", "agent_type": "implementer"}
    env = {
        "HARNESS_KIT_ZCODE_SCHEDULER_DB": str(scheduler_db),
        **FORCED,
        "HARNESS_KIT_ZCODE_SESSIONS_DB": str(sessions_db),
    }
    assert "push" in agents.handle(json.dumps(event), env)
    verdict = {**bash(VERDICT), "session_id": "sess_subagent_agent_1", "agent_type": "demo-reviewer"}
    assert agents.handle(json.dumps(verdict), env) is None


# --- Приёмка цикла: только владелец --------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "harness-kit cycle approve TASK-1",
        "harness-kit cycle accept-chain TASK-1",
        "python3 -I /opt/kit/bin/harness-kit cycle approve TASK-1",
        "harness-kit cycle reject TASK-1 причина",
        "cd src && harness-kit cycle approve TASK-1",
        "harness-kit cycle --note ok approve TASK-1",
        "python3.11 /opt/kit/bin/harness-kit cycle approve TASK-1",
        "python3 -W ignore /opt/kit/bin/harness-kit cycle approve TASK-1",
        "python3 -m harness_kit cycle approve TASK-1",
        "env harness-kit cycle approve TASK-1",
        "timeout 5 harness-kit cycle approve TASK-1",
        "uv run harness-kit cycle approve TASK-1",
        "echo TASK-1 | xargs harness-kit cycle approve",
    ],
)
def test_cycle_approval_is_denied_for_everyone(command):
    assert "владелец" in as_owner(bash(command))
    assert "владелец" in as_worker(bash(command))


def test_cycle_status_is_allowed():
    assert as_worker(bash("harness-kit cycle status TASK-1")) is None


@pytest.mark.parametrize(
    "command",
    [
        "echo '{}' > .git/harness/approvals/TASK-1.json",
        "rm .git/harness/rejections/TASK-1.json",
        "sed -i 's/x/y/' .git/harness/approvals/TASK-1.json",
    ],
)
def test_cycle_records_are_protected(command):
    assert "приёмк" in as_worker(bash(command))


def test_reading_cycle_records_is_allowed():
    assert as_worker(bash("cat .git/harness/approvals/TASK-1.json")) is None


def test_cycle_words_in_search_are_not_admin_commands():
    assert as_owner(bash("rg harness-kit cycle approve docs")) is None
    assert as_owner(bash("echo harness-kit cycle approve TASK-1")) is None
    assert as_owner(bash("grep -rn approve harness_kit/cycle.py")) is None
    assert as_worker(bash("harness-kit cycle draft TASK-1 --force")) is None
    assert as_worker(bash("ls cycle harness-kit approve")) is None  # слова до harness-kit не считаются
    assert as_worker(bash("harness-kit review packet approve")) is None  # без cycle это не приёмка


def test_cycle_rules_are_off_without_section():
    assert engine.decide(bash("harness-kit cycle approve TASK-1"), NO_CYCLE, is_automation=False) is None
    assert engine.decide(bash("echo '{}' > .git/harness/approvals/TASK-1.json"), NO_CYCLE, is_automation=False) is None


OWNER_SESSION = policy.from_dict(
    {
        "project": {"name": "demo"},
        "review": {"reviewer": "demo-reviewer"},
        "cycle": {"root": "docs/cycle", "owner_session_approves": True},
    },
    Path(REPO),
)


@pytest.mark.parametrize(
    "command",
    [
        "harness-kit cycle approve TASK-1",
        "cd .worktrees/task-1 && harness-kit cycle approve TASK-1",
        "harness-kit cycle reject TASK-1 причина",
    ],
)
def test_owner_session_approves_when_policy_allows(command):
    """cycle.owner_session_approves: приёмку по слову владельца выполняет его интерактивная сессия; воркер — никогда."""
    assert engine.decide(bash(command), OWNER_SESSION, is_automation=False) is None
    assert "владелец" in engine.decide(bash(command), OWNER_SESSION, is_automation=True)


def test_owner_session_still_cannot_write_cycle_records_by_hand():
    event = bash("echo '{}' > .git/harness/approvals/TASK-1.json")
    assert "приёмк" in engine.decide(event, OWNER_SESSION, is_automation=False)


@pytest.mark.parametrize("value", ["true", 1, "yes"])
def test_owner_session_option_must_be_boolean_true(value):
    pol = policy.from_dict({"project": {"name": "demo"}, "cycle": {"owner_session_approves": value}}, Path(REPO))
    assert "владелец" in engine.decide(bash("harness-kit cycle approve TASK-1"), pol, is_automation=False)


def run_git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def test_worktree_approvals_are_protected(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    run_git(repo, "config", "user.email", "t@t")
    run_git(repo, "config", "user.name", "t")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\n[review]\nreviewer = "demo-reviewer"\n[cycle]\nroot = "docs/cycle"\n',
        encoding="utf-8",
    )
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "init")
    worktree = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", str(worktree))
    pol = policy.load(worktree / "harness.toml")
    actual = Path(run_git(worktree, "rev-parse", "--absolute-git-dir").strip())
    assert pol.approvals_dir == actual / "harness" / "approvals"
    event = bash(f"echo '{{}}' > '{actual}/harness/approvals/TASK-1.json'", cwd=str(worktree))
    assert "приёмк" in engine.decide(event, pol, is_automation=False)


def test_records_of_other_worktrees_are_protected_from_main(tmp_path):
    """Схема «ветка на карточку»: сессия открыта в основном каталоге, а приёмка и вердикт лежат в git-каталоге worktree."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    run_git(repo, "config", "user.email", "t@t")
    run_git(repo, "config", "user.name", "t")
    (repo / "harness.toml").write_text(
        '[project]\nname = "demo"\n[review]\nreviewer = "demo-reviewer"\n'
        '[cycle]\nroot = "docs/cycle"\nowner_session_approves = true\n',
        encoding="utf-8",
    )
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "init")
    run_git(repo, "worktree", "add", "-q", str(repo / ".worktrees" / "task-1"), "-b", "card/task-1")
    pol = policy.load(repo / "harness.toml")
    approval = bash("echo '{}' > .git/worktrees/task-1/harness/approvals/TASK-1.json", cwd=str(repo))
    rejection = bash("rm .git/worktrees/task-1/harness/rejections/TASK-1.json", cwd=str(repo))
    verdict = bash("echo '{}' > .git/worktrees/task-1/review/abc.json", cwd=str(repo))
    for is_automation in (True, False):
        assert "приёмк" in engine.decide(approval, pol, is_automation=is_automation)
        assert "приёмк" in engine.decide(rejection, pol, is_automation=is_automation)
        assert "вердикт" in engine.decide(verdict, pol, is_automation=is_automation)
    reviewer = {**verdict, "agent_type": "demo-reviewer"}
    assert engine.decide(reviewer, pol, is_automation=True) is None
    assert engine.decide(bash("cat .git/worktrees/task-1/harness/approvals/TASK-1.json", cwd=str(repo)), pol, is_automation=True) is None
