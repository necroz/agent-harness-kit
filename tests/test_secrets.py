"""Проверка секретов в индексе перед коммитом: встроенные правила и gitleaks."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness_kit import gates, policy, secrets

STANDARD = '[project]\nlevel = "standard"\n'


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def make_repo(root: Path, harness: str) -> Path:
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "worker")
    git(root, "config", "user.email", "t@t")
    git(root, "config", "user.name", "t")
    (root / "harness.toml").write_text(harness, encoding="utf-8")
    return root


def stage(repo: Path, rel: str, text: str = "x = 1\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(repo, "add", rel)


def load(repo: Path) -> policy.Policy:
    return policy.load(repo / "harness.toml")


def test_staged_secret_file_is_found(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, ".env", "TOKEN=abc\n")
    assert secrets.scan(repo, load(repo)) == [secrets.Finding(".env", 0, "файл секретов в коммите")]


def test_removing_secret_file_from_index_passes(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, ".env", "TOKEN=abc\n")
    git(repo, "commit", "-qm", "init", "--no-verify")
    git(repo, "rm", "-q", "--cached", ".env")
    assert secrets.scan(repo, load(repo)) == []


def test_env_value_in_diff_is_found_and_not_printed(tmp_path, capsys):
    repo = make_repo(tmp_path / "r", STANDARD)
    (repo / ".env").write_text('DB_PASSWORD = "s3cr3t-value"\nPORT=5432\n', encoding="utf-8")
    stage(repo, "src/a.py", 'x = 1\npw = "s3cr3t-value"\nport = 5432\n')
    assert secrets.scan(repo, load(repo)) == [secrets.Finding("src/a.py", 2, "значение из .env")]
    assert gates.run(repo, load(repo)) == 1
    out = capsys.readouterr().out
    assert "src/a.py:2 — значение из .env" in out and "s3cr3t-value" not in out


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("-----BEGIN " + "RSA PRIVATE KEY-----", "приватный ключ"),
        ("AKIA" + "ABCDEFGHIJKLMNOP", "ключ AWS"),
        ("ghp_" + "a" * 36, "токен GitHub"),
        ("github_pat_" + "a" * 40, "токен GitHub"),
        ("xoxb-" + "1" * 12 + "-abc", "токен Slack"),
        ("sk-ant-api03-" + "aB3x" * 10, "ключ API LLM"),
        ("sk-proj-" + "aB3x" * 10, "ключ API LLM"),
        ("AIza" + "a" * 35, "ключ Google API"),
        ("postgres://user:" + "pa55word@db:5432/x", "DSN с паролем"),
    ],
)
def test_key_formats_are_found(tmp_path, text, kind):
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "docs/note.md", f"see {text}\n")
    assert [f.kind for f in secrets.scan(repo, load(repo))] == [kind]


def test_allow_mark_skips_line(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "tests/t.py", 'k = "ghp_' + "a" * 36 + '"  # gitleaks:allow\n')
    assert secrets.scan(repo, load(repo)) == []


def test_removed_secret_line_passes(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "a.txt", "ghp_" + "a" * 36 + "  gitleaks:allow\nok\n")
    git(repo, "commit", "-qm", "init", "--no-verify")
    stage(repo, "a.txt", "ok\n")
    assert secrets.scan(repo, load(repo)) == []


def test_binary_and_unicode_paths(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    (repo / "b.bin").write_bytes(b"\0ghp_" + b"a" * 36)
    git(repo, "add", "b.bin")
    stage(repo, "docs/заметка 1.md", "ghp_" + "a" * 36 + "\n")
    assert secrets.scan(repo, load(repo)) == [secrets.Finding("docs/заметка 1.md", 1, "токен GitHub")]


def test_docs_only_commit_is_scanned_and_light_level_is_not(tmp_path, capsys):
    repo = make_repo(tmp_path / "r", STANDARD + '[gates]\ncode_paths = "^src/"\nfast = []\nslow = []\n')
    stage(repo, "docs/a.md", "ghp_" + "a" * 36 + "\n")
    assert gates.run(repo, load(repo)) == 1
    assert "коммит отклонён — найдены секреты" in capsys.readouterr().out
    (repo / "harness.toml").write_text('[project]\nlevel = "light"\n', encoding="utf-8")
    assert gates.run(repo, load(repo)) == 0


# --- gitleaks --------------------------------------------------------------------


@pytest.fixture(autouse=True)
def path_without_gitleaks(monkeypatch):
    """Прогон не зависит от gitleaks на машине: из PATH убраны каталоги с ним."""
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d and not (Path(d) / "gitleaks").exists()]
    monkeypatch.setenv("PATH", os.pathsep.join(dirs))


FAKE = """#!{python}
import json, os, sys, time
args = sys.argv[1:]
if args[0] == "version":
    print("v{version}")
    sys.exit(0)
if args[0] == "git" and tuple(map(int, "{version}".split("."))) < (8, 19):
    print("unknown command", file=sys.stderr)
    sys.exit(1)
time.sleep({sleep})
if {stderr!r}:
    print({stderr!r}, file=sys.stderr)
report = {report}
if report == "ENV":
    report = [{{"File": "a.txt", "StartLine": 1, "RuleID": os.environ.get("GIT_INDEX_FILE", "none")}}]
if report is not None:
    with open(args[args.index("--report-path") + 1], "w") as f:
        json.dump(report, f)
sys.exit({rc})
"""


def fake_gitleaks(tmp_path, monkeypatch, *, report, rc, version="8.21.2", stderr="", sleep=0):
    folder = tmp_path / "bin"
    folder.mkdir()
    script = folder / "gitleaks"
    text = FAKE.format(python=sys.executable, report=repr(report), rc=rc, version=version, stderr=stderr, sleep=sleep)
    script.write_text(text, encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def test_gitleaks_findings_are_added(tmp_path, monkeypatch):
    fake_gitleaks(
        tmp_path, monkeypatch, report=[{"File": "cfg.yaml", "StartLine": 3, "RuleID": "generic-api-key"}], rc=1
    )
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "cfg.yaml", "a: 1\n")
    assert secrets.scan(repo, load(repo)) == [secrets.Finding("cfg.yaml", 3, "gitleaks: generic-api-key")]


def test_old_gitleaks_uses_protect(tmp_path, monkeypatch):
    report = [{"File": "cfg.yaml", "StartLine": 1, "RuleID": "x"}]
    fake_gitleaks(tmp_path, monkeypatch, report=report, rc=1, version="8.18.4")
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "cfg.yaml", "a: 1\n")
    assert secrets.scan(repo, load(repo)) == [secrets.Finding("cfg.yaml", 1, "gitleaks: x")]


def test_gitleaks_and_builtin_on_same_line_give_one_finding(tmp_path, monkeypatch):
    fake_gitleaks(tmp_path, monkeypatch, report=[{"File": "a.txt", "StartLine": 1, "RuleID": "github-pat"}], rc=1)
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "a.txt", "ghp_" + "a" * 36 + "\n")
    assert secrets.scan(repo, load(repo)) == [secrets.Finding("a.txt", 1, "токен GitHub")]


def test_clean_gitleaks_run_adds_nothing(tmp_path, monkeypatch):
    fake_gitleaks(tmp_path, monkeypatch, report=[], rc=0)
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "a.txt", "ok\n")
    assert secrets.scan(repo, load(repo)) == []


def test_gitleaks_failure_is_a_finding(tmp_path, monkeypatch):
    fake_gitleaks(tmp_path, monkeypatch, report=None, rc=2)
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "a.txt", "ok\n")
    assert [f.kind for f in secrets.scan(repo, load(repo))] == ["gitleaks: ошибка запуска: код 2"]


def test_without_gitleaks_only_builtin(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "a.txt", "ok\n")
    assert secrets.gitleaks_findings(repo) == []


def test_gitleaks_failure_has_its_own_message(tmp_path, monkeypatch, capsys):
    fake_gitleaks(tmp_path, monkeypatch, report=None, rc=2, stderr="boom: bad config")
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "a.txt", "ok\n")
    assert gates.run(repo, load(repo)) == 1
    out = capsys.readouterr().out
    assert "gitleaks не отработал: boom: bad config" in out and "найдены секреты" not in out


def test_gitleaks_sees_hook_index(tmp_path, monkeypatch, capsys):
    fake_gitleaks(tmp_path, monkeypatch, report="ENV", rc=1)
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "a.txt", "ok\n")
    index = str(repo / ".git" / "index")
    monkeypatch.setenv("GIT_INDEX_FILE", index)
    assert gates.run(repo, load(repo)) == 1
    assert f"a.txt:1 — gitleaks: {index}" in capsys.readouterr().out


def test_hung_gitleaks_is_a_failure(tmp_path, monkeypatch):
    fake_gitleaks(tmp_path, monkeypatch, report=[], rc=0, sleep=5)
    monkeypatch.setattr(secrets, "GITLEAKS_TIMEOUT_S", 1)
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "a.txt", "ok\n")
    assert [f.kind for f in secrets.scan(repo, load(repo))] == ["gitleaks: ошибка запуска: нет ответа за 1 с"]


@pytest.mark.parametrize("option", ["diff.mnemonicPrefix", "diff.noprefix"])
def test_user_diff_prefix_config_does_not_disable_scan(tmp_path, option):
    repo = make_repo(tmp_path / "r", STANDARD)
    git(repo, "config", option, "true")
    stage(repo, "a.py", "ghp_" + "a" * 36 + "\n")
    assert secrets.scan(repo, load(repo)) == [secrets.Finding("a.py", 1, "токен GitHub")]


def test_c_quoted_path_is_scanned(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, 'we"ird.py', "ghp_" + "a" * 36 + "\n")
    assert secrets.scan(repo, load(repo)) == [secrets.Finding('we"ird.py', 1, "токен GitHub")]


def test_form_feed_does_not_hide_rest_of_file(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, "a.txt", "x\x0cdiff --git y\n" + "ghp_" + "a" * 36 + "\n")
    assert secrets.scan(repo, load(repo)) == [secrets.Finding("a.txt", 2, "токен GitHub")]


def test_ordinary_env_values_are_not_secrets(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    (repo / ".env").write_text("NODE_ENV=development\nDB_HOST=localhost\nAPI_TOKEN=tok-123456789\n", encoding="utf-8")
    stage(repo, "a.py", 'if mode == "development":\n    host = "localhost"\nt = "tok-123456789"\n')
    assert secrets.scan(repo, load(repo)) == [secrets.Finding("a.py", 3, "значение из .env")]


def test_text_file_marked_binary_by_attributes_is_scanned(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    stage(repo, ".gitattributes", "*.lock -diff\n")
    stage(repo, "deps.lock", "ok\ntoken ghp_" + "a" * 36 + "\n")
    assert secrets.scan(repo, load(repo)) == [secrets.Finding("deps.lock", 2, "токен GitHub")]


def test_env_value_with_inline_comment(tmp_path):
    repo = make_repo(tmp_path / "r", STANDARD)
    (repo / ".env").write_text('API_KEY="quoted-value-1"  # main\nDB_PASS=plain-value-2 # db\n', encoding="utf-8")
    stage(repo, "a.py", 'k = "quoted-value-1"\np = "plain-value-2"\n')
    found = secrets.scan(repo, load(repo))
    assert [(f.line, f.kind) for f in found] == [(1, "значение из .env"), (2, "значение из .env")]


def test_dsn_rule_is_fast_on_long_dotted_lines():
    line = "a." * 40000
    started = time.monotonic()
    assert secrets.line_kind(line, []) is None
    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize("text", ["sk-circle-bounce-delay-long-name", "sk-fading-circle-animation-delay"])
def test_kebab_case_names_are_not_llm_keys(text):
    assert secrets.line_kind(f".{text} {{ }}", []) is None
