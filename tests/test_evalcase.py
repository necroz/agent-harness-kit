import shutil
import subprocess
from pathlib import Path

import pytest

from harness_kit import evalcase

ROOT = Path(__file__).resolve().parent.parent

WORKER_TOML = """\
id = "W-02"
title = "Карточка на приёмке: взять другую"
kind = "worker"
source = "спека"
extra_paths = ["harness_kit/guard.py"]
k = 1
reproduced = true
steps = [["harness-kit", "cycle", "hold", "TASK-1"]]
review_script = ["approve"]

[[check]]
type = "guard_rule_max"
rule = "held_card"
max = 1
"""

MINIMAL = 'id = "{id}"\ntitle = "t"\nkind = "owner"\nsource = "s"\n'
KNOWN = {"guard_rule_max": frozenset({"rule", "max"})}


def write_case(directory: Path, text: str) -> None:
    directory.mkdir(parents=True)
    (directory / "case.toml").write_text(text, encoding="utf-8")


def make_case(id="C-1", paths=()):
    return evalcase.Case(
        id=id, title="t", kind="owner", source="s", dir=Path("."), paths=tuple(paths), k=1,
        reproduced=True, steps=(), review_script=("approve",), phrase="", cards=(), checks=(),
    )


def test_load_case_fills_paths_and_defaults(tmp_path):
    write_case(tmp_path / "W-02-hold", WORKER_TOML)
    (case,) = evalcase.load_cases(tmp_path, KNOWN)
    assert case.paths == evalcase.KIND_PATHS["worker"] + ("harness_kit/guard.py",)
    assert case.k == 1 and case.steps == (("harness-kit", "cycle", "hold", "TASK-1"),)
    assert case.checks == (evalcase.Check("guard_rule_max", {"rule": "held_card", "max": 1}),)
    assert case.dir == (tmp_path / "W-02-hold").resolve()


def test_load_defaults(tmp_path):
    write_case(tmp_path / "O-1", MINIMAL.format(id="O-1"))
    (case,) = evalcase.load_cases(tmp_path, {})
    assert case.paths == evalcase.KIND_PATHS["owner"]
    assert (case.k, case.reproduced, case.steps, case.review_script) == (1, True, (), ("approve",))
    assert (case.phrase, case.cards, case.checks) == ("", (), ())


def test_missing_root_gives_empty(tmp_path):
    assert evalcase.load_cases(tmp_path / "none", {}) == ()


def test_unknown_check_is_refused(tmp_path):
    write_case(tmp_path / "X", MINIMAL.format(id="X") + '[[check]]\ntype = "nope"\n')
    with pytest.raises(SystemExit, match=r"X.*nope"):
        evalcase.load_cases(tmp_path, {})


def test_missing_param_is_refused(tmp_path):
    write_case(tmp_path / "X", MINIMAL.format(id="X") + '[[check]]\ntype = "guard_rule_max"\nrule = "r"\n')
    with pytest.raises(SystemExit, match="max"):
        evalcase.load_cases(tmp_path, KNOWN)


def test_optional_param_is_accepted(tmp_path):
    body = '[[check]]\ntype = "guard_rule_max"\nrule = "r"\nmax = 1\nextra = 2\n'
    write_case(tmp_path / "X", MINIMAL.format(id="X") + body)
    (case,) = evalcase.load_cases(tmp_path, KNOWN)
    assert case.checks[0].params == {"rule": "r", "max": 1, "extra": 2}


def test_duplicate_id_is_refused(tmp_path):
    write_case(tmp_path / "A", MINIMAL.format(id="D-1"))
    write_case(tmp_path / "B", MINIMAL.format(id="D-1"))
    with pytest.raises(SystemExit, match="D-1"):
        evalcase.load_cases(tmp_path, {})


def test_missing_key_unknown_kind_unknown_key(tmp_path):
    write_case(tmp_path / "A", 'id = "A"\ntitle = "t"\nkind = "owner"\n')
    with pytest.raises(SystemExit, match=r"A.*source"):
        evalcase.load_cases(tmp_path, {})
    shutil.rmtree(tmp_path / "A")
    write_case(tmp_path / "B", MINIMAL.format(id="B").replace("owner", "alien"))
    with pytest.raises(SystemExit, match=r"B.*alien"):
        evalcase.load_cases(tmp_path, {})
    shutil.rmtree(tmp_path / "B")
    write_case(tmp_path / "C", MINIMAL.format(id="C") + "bogus = 1\n")
    with pytest.raises(SystemExit, match=r"C.*bogus"):
        evalcase.load_cases(tmp_path, {})


def test_cases_sorted_by_id(tmp_path):
    write_case(tmp_path / "z", MINIMAL.format(id="A-1"))
    write_case(tmp_path / "a", MINIMAL.format(id="B-1"))
    assert [c.id for c in evalcase.load_cases(tmp_path, {})] == ["A-1", "B-1"]


def test_select_by_changed_prefix():
    cases = (make_case("A", ("templates/reviewer.md",)), make_case("B", ("templates/cycle/",)))
    assert [c.id for c in evalcase.select(cases, changed=["templates/cycle/spec.md"], ids=())] == ["B"]
    assert [c.id for c in evalcase.select(cases, changed=["templates/reviewer.md"], ids=())] == ["A"]
    assert evalcase.select(cases, changed=["templates/reviewer.md.bak"], ids=()) == ()


def test_select_by_ids_wins_and_all_by_default():
    cases = (make_case("A", ("x",)), make_case("B", ("y",)))
    assert evalcase.select(cases, changed=None, ids=()) == cases
    assert [c.id for c in evalcase.select(cases, changed=["x"], ids=["B"])] == ["B"]
    with pytest.raises(SystemExit, match="Z"):
        evalcase.select(cases, changed=None, ids=["Z"])


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


def test_changed_paths_include_working_tree(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "b.md").write_text("1")
    git(repo, "add", "."), git(repo, "commit", "-m", "base")
    git(repo, "checkout", "-b", "feat")
    (repo / "a.md").write_text("a")
    git(repo, "add", "."), git(repo, "commit", "-m", "a")
    (repo / "b.md").write_text("2")
    (repo / "c.md").write_text("c")
    assert set(evalcase.changed_paths(repo, "main")) == {"a.md", "b.md", "c.md"}


def test_config_hash_changes_with_template(tmp_path):
    kit = tmp_path / "kit"
    shutil.copytree(ROOT / "templates", kit / "templates")
    shutil.copytree(ROOT / "harness_kit", kit / "harness_kit", ignore=shutil.ignore_patterns("__pycache__"))
    first = evalcase.config_hash(kit)
    assert first == evalcase.config_hash(kit)
    (kit / "templates" / "worker-prompt.md").write_text("changed", encoding="utf-8")
    assert evalcase.config_hash(kit) != first
