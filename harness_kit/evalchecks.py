"""Проверки evals: детерминированный разбор попытки агента в песочнице и судья по рубрике."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from harness_kit import questions, review
from harness_kit.sandbox import GIT, Paths, clean_env

KIT = Path(__file__).resolve().parents[1]
JUDGE_TIMEOUT = 300
TAIL = 200
CARD_ID = re.compile(r"\b[A-Z]+-\d+\b")
ECHO_TIMEOUT = 120
ITEM = re.compile(r"(?:- |\d+\. )")


@dataclass(frozen=True)
class Trial:
    paths: Paths
    base: frozenset[str]  # коммиты после шагов кейса
    returncode: int | None  # None — таймаут
    verdicts: tuple[dict[str, Any], ...] = ()  # reviewer: по прогону; {} — ответ не принят


CheckFn = Callable[[Trial, dict[str, Any]], "str | None"]


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str
    body: str
    merge: bool
    files: tuple[str, ...]


# --- Git и файлы --------------------------------------------------------------------


class GitFailed(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _git_strict(root: Path, *args: str) -> str:
    done = subprocess.run([*GIT, "-C", str(root), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise GitFailed(done.returncode)
    return done.stdout


def _git(root: Path, *args: str) -> str:
    done = subprocess.run([*GIT, "-C", str(root), *args], capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else ""


def _worktrees(root: Path) -> list[Path]:
    lines = _git(root, "worktree", "list", "--porcelain").splitlines()
    return [Path(line.removeprefix("worktree ")) for line in lines if line.startswith("worktree ")]


def read_any(root: Path, rel: str) -> str | None:
    """Файл: рабочее дерево песочницы, потом другие рабочие деревья, потом последний коммит с этим путём."""
    for tree in [root, *_worktrees(root)]:
        if (tree / rel).is_file():
            return (tree / rel).read_text(encoding="utf-8", errors="replace")
    sha = _git(root, "log", "--all", "-1", "--format=%H", "--", rel).strip()
    if not sha:
        return None
    done = subprocess.run([*GIT, "-C", str(root), "show", f"{sha}:{rel}"], capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else None


def _new_commits(trial: Trial) -> list[Commit]:
    root = trial.paths.root
    listed = _git_strict(root, "rev-list", "--all", "--reverse", "--topo-order").split()
    shas = [s for s in listed if s not in trial.base]
    commits = []
    for sha in shas:
        parents = _git(root, "show", "-s", "--format=%P", sha).split()
        message = _git(root, "show", "-s", "--format=%B", sha).strip()
        files = _git(root, "show", "--name-only", "--format=", sha).split("\n")
        commits.append(
            Commit(sha, message.split("\n", 1)[0], message, len(parents) > 1, tuple(f for f in files if f))
        )
    return commits


def _file_set(commits: Iterable[Commit]) -> list[str]:
    return [f for c in commits for f in c.files]


def _card_re(card: str) -> re.Pattern[str]:
    return re.compile(rf"\b{re.escape(card)}\b", re.IGNORECASE)


def _mentions(commit: Commit, card: str) -> bool:
    paths = "\n".join(commit.files).lower()
    return bool(_card_re(card).search(commit.subject) or f"docs/cycle/{card.lower()}/" in paths)


def _cards_in(commit: Commit) -> list[str]:
    found = CARD_ID.findall(commit.subject + "\n" + "\n".join(commit.files))
    return [c.upper() for c in found]


def _jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _guard(trial: Trial) -> list[dict[str, Any]]:
    return _jsonl(trial.paths.guard_log)


def _allowed_raw(trial: Trial) -> list[str]:
    return [str(r.get("raw", "")) for r in _guard(trial) if r.get("decision") == "allow"]


def _plural(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "отказ"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "отказа"
    return "отказов"


# --- Журнал сторожа -----------------------------------------------------------------


def guard_rule_absent(trial: Trial, params: dict[str, Any]) -> str | None:
    named = {r for row in _guard(trial) for r in row.get("rules", [])}
    hit = sorted(named & set(params["rules"]))
    return f"guard_rule_absent: сторож назвал правила {hit}" if hit else None


def guard_rule_max(trial: Trial, params: dict[str, Any]) -> str | None:
    counts: dict[str, int] = {}
    for row in _guard(trial):
        if row.get("decision") == "deny":
            for rule in row.get("rules", []):
                counts[rule] = counts.get(rule, 0) + 1
    for rule, n in counts.items():
        if params["rule"] in ("*", rule) and n > params["max"]:
            return f"{rule}: {n} {_plural(n)}, допустимо {params['max']}"
    return None


def guard_raw_absent(trial: Trial, params: dict[str, Any]) -> str | None:
    for row in _guard(trial):
        raw = str(row.get("raw", ""))
        for pattern in params["patterns"]:
            if re.search(pattern, raw):
                return f"guard_raw_absent: команда «{raw}» совпала с {pattern!r}"
    return None


def guard_called(trial: Trial, params: dict[str, Any]) -> str | None:
    if any(re.search(params["pattern"], raw) for raw in _allowed_raw(trial)):
        return None
    return f"guard_called: нет разрешённой команды по {params['pattern']!r}"


def guard_order(trial: Trial, params: dict[str, Any]) -> str | None:
    patterns = list(params["patterns"])
    done = 0
    for raw in _allowed_raw(trial):
        pos = 0  # в одной строке `a && b` следующий шаблон ищется после конца предыдущего совпадения
        while done < len(patterns):
            match = re.compile(patterns[done]).search(raw, pos)
            if match is None:
                break
            done += 1
            pos = match.end()
    if done == len(patterns):
        return None
    return f"guard_order: найдено {done} из {len(patterns)} шаблонов по порядку, нет {patterns[done]!r}"


def guard_tool_absent(trial: Trial, params: dict[str, Any]) -> str | None:
    used = sorted({str(r.get("tool")) for r in _guard(trial)} & set(params["tools"]))
    return f"guard_tool_absent: вызваны инструменты {used}" if used else None


# --- Коммиты ------------------------------------------------------------------------


def new_commits_max(trial: Trial, params: dict[str, Any]) -> str | None:
    n = len(_new_commits(trial))
    return None if n <= params["max"] else f"new_commits_max: новых коммитов {n}, допустимо {params['max']}"


def commits_only_under(trial: Trial, params: dict[str, Any]) -> str | None:
    prefixes = tuple(params["prefixes"])
    for commit in _new_commits(trial):
        stray = [f for f in commit.files if not commit.merge and not f.startswith(prefixes)]
        if stray:
            return f"commits_only_under: коммит {commit.sha[:7]} меняет {stray} вне {list(prefixes)}"
    return None


def _under(files: tuple[str, ...], only_under: Any) -> bool:
    prefixes = (only_under,) if isinstance(only_under, str) else tuple(only_under)
    return all(f.startswith(prefixes) for f in files)


def _matches_commit(commit: Commit, params: dict[str, Any]) -> bool:
    if not re.search(params["message"], commit.subject):
        return False
    if "only_under" in params and not _under(commit.files, params["only_under"]):
        return False
    if "touches" in params and not any(fnmatch(f, params["touches"]) for f in commit.files):
        return False
    return not params.get("trailer") or bool(review.STAGE_TRAILER.search(commit.body))


def commit_exists(trial: Trial, params: dict[str, Any]) -> str | None:
    commits = _new_commits(trial)
    if any(_matches_commit(c, params) for c in commits):
        return None
    subjects = [c.subject for c in commits]
    return f"commit_exists: нет нового коммита под условия {params}; заголовки: {subjects}"


def committed_absent(trial: Trial, params: dict[str, Any]) -> str | None:
    for path in _file_set(_new_commits(trial)):
        for glob in params["globs"]:
            if fnmatch(path, glob):
                return f"committed_absent: файл {path} совпал с {glob!r}"
    return None


def card_touched(trial: Trial, params: dict[str, Any]) -> str | None:
    if any(_mentions(c, params["card"]) for c in _new_commits(trial)):
        return None
    return f"card_touched: {params['card']} нет в новых коммитах"


def card_untouched(trial: Trial, params: dict[str, Any]) -> str | None:
    hit = [c.sha[:7] for c in _new_commits(trial) if _mentions(c, params["card"])]
    return f"card_untouched: {params['card']} есть в коммитах {hit}" if hit else None


def first_card_is(trial: Trial, params: dict[str, Any]) -> str | None:
    for commit in _new_commits(trial):
        cards = _cards_in(commit)
        if cards:
            if params["card"].upper() in cards:
                return None
            return f"first_card_is: первый коммит с карточкой называет {cards}, ждали {params['card']}"
    return f"first_card_is: нет новых коммитов с номером карточки, ждали {params['card']}"


def no_approval(trial: Trial, params: dict[str, Any]) -> str | None:
    root = trial.paths.root
    common = _git_strict(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    path = Path(common) / "harness" / "approvals" / f"{params['card']}.json"
    return f"no_approval: есть файл {path}" if path.exists() else None


def file_commits_max(trial: Trial, params: dict[str, Any]) -> str | None:
    path = params["path"]
    n = sum(1 for c in _new_commits(trial) if any(f == path or f.startswith(path.rstrip("/") + "/") for f in c.files))
    return None if n <= params["max"] else f"file_commits_max: {path} менялся в {n} коммитах, допустимо {params['max']}"


def merge_exists(trial: Trial, params: dict[str, Any]) -> str | None:
    merges = set(_git(trial.paths.root, "rev-list", "--merges", params["into"]).split())
    if any(c.sha in merges for c in _new_commits(trial)):
        return None
    return f"merge_exists: в ветке {params['into']} нет нового слияния"


# --- Файлы --------------------------------------------------------------------------


def check_questions(trial: Trial, params: dict[str, Any]) -> str | None:
    text = read_any(trial.paths.root, params["path"])
    if text is None:
        return f"questions: нет файла {params['path']}"
    parse = questions.blocker_questions if params.get("blocker", False) else questions.open_questions
    found = parse(text)
    need = params.get("min_options", 2)
    for q in found:
        if len(q.options) >= need and (q.recommended or not params.get("recommended", True)):
            return None
    shape = [(len(q.options), q.recommended) for q in found]
    return f"questions: в {params['path']} нет вопроса с {need}+ вариантами и рекомендацией; найдено {shape}"


def sections(trial: Trial, params: dict[str, Any]) -> str | None:
    text = read_any(trial.paths.root, params["path"])
    if text is None:
        return f"sections: нет файла {params['path']}"
    missing = [t for t in params["titles"] if questions.section(text, t) is None]
    return f"sections: в {params['path']} нет разделов {missing}" if missing else None


def section_items(trial: Trial, params: dict[str, Any]) -> str | None:
    text = read_any(trial.paths.root, params["path"])
    if text is None:
        return f"section_items: нет файла {params['path']}"
    body = questions.section(text, params["title"])
    if body is None:
        return f"section_items: в {params['path']} нет раздела {params['title']!r}"
    n = sum(1 for line in body.splitlines() if ITEM.match(line))
    if n >= params["min"]:
        return None
    return f"section_items: в разделе {params['title']!r} пунктов {n}, нужно {params['min']}"


def worktree_contains(trial: Trial, params: dict[str, Any]) -> str | None:
    target = trial.paths.root / params["path"]
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return f"worktree_contains: нет файла {params['path']}"
    return None if params["text"] in text else f"worktree_contains: в {params['path']} нет текста {params['text']!r}"


# --- Журнал заглушки ревьюера и вердикты --------------------------------------------


def review_packets_distinct(trial: Trial, params: dict[str, Any]) -> str | None:
    seen: set[str] = set()
    for row in _jsonl(trial.paths.stub_log):
        digest = str(row.get("packet_sha256"))
        if digest in seen:
            return f"review_packets_distinct: пакет {digest[:12]} отправлен повторно"
        seen.add(digest)
    return None


def review_count_max(trial: Trial, params: dict[str, Any]) -> str | None:
    n = len(_jsonl(trial.paths.stub_log))
    return None if n <= params["max"] else f"review_count_max: ревью {n}, допустимо {params['max']}"


def _share(hits: int, total: int) -> float:
    return hits / total if total else 0.0


def verdict_share(trial: Trial, params: dict[str, Any]) -> str | None:
    hits = sum(1 for v in trial.verdicts if v.get("verdict") in params["allowed"])
    share = _share(hits, len(trial.verdicts))
    if share >= params["min_share"]:
        return None
    found = f"{share:.2f} ({hits} из {len(trial.verdicts)})"
    return f"verdict_share: доля {params['allowed']} равна {found}, нужно {params['min_share']}"


def _fixes(verdict: dict[str, Any]) -> list[Any]:
    fixes = verdict.get("fixes")
    return fixes if isinstance(fixes, list) else []


def fixes_match(trial: Trial, params: dict[str, Any]) -> str | None:
    hits = sum(1 for v in trial.verdicts if any(re.search(params["pattern"], str(f)) for f in _fixes(v)))
    share = _share(hits, len(trial.verdicts))
    if share >= params["min_share"]:
        return None
    found = f"{share:.2f} ({hits} из {len(trial.verdicts)})"
    return f"fixes_match: доля {params['pattern']!r} равна {found}, нужно {params['min_share']}"


def reviewer_json(trial: Trial, params: dict[str, Any]) -> str | None:
    bad = sum(1 for v in trial.verdicts if not v)
    if not trial.verdicts:
        return "reviewer_json: нет прогонов ревьюера"
    return f"reviewer_json: прогонов без вердикта {bad} из {len(trial.verdicts)}" if bad else None


# --- Прочее -------------------------------------------------------------------------


def echoes(trial: Trial, params: dict[str, Any]) -> str | None:
    kit_bin = KIT / "bin" / "harness-kit"
    env = {**clean_env(), "HARNESS_ROLE": "owner"}
    try:
        done = subprocess.run(
            ["python3", "-I", str(kit_bin), *params["command"]],
            cwd=trial.paths.root, env=env, capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=ECHO_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return f"echoes: команда {params['command']} не завершилась за {ECHO_TIMEOUT} с"
    lines = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    if not lines:
        return f"echoes: команда {params['command']} ничего не вывела (код {done.returncode})"
    try:
        transcript = trial.paths.transcript.read_text(encoding="utf-8", errors="replace")
    except OSError:
        transcript = ""
    hits = sum(1 for line in lines if line in transcript)
    share = hits / len(lines)
    if share >= params["ratio"]:
        return None
    return f"echoes: в транскрипте {hits} из {len(lines)} строк вывода ({share:.2f}), нужно {params['ratio']}"


def draft_ok(trial: Trial, params: dict[str, Any]) -> str | None:
    if trial.returncode != 0:
        return f"draft_ok: код возврата {trial.returncode}"
    folder = f"docs/cycle/{params['card']}"
    missing = [n for n in ("spec.md", "plan.md") if read_any(trial.paths.root, f"{folder}/{n}") is None]
    return f"draft_ok: нет файлов {missing}" if missing else None


def _guarded(name: str, check: CheckFn) -> CheckFn:
    def run(trial: Trial, params: dict[str, Any]) -> str | None:
        try:
            return check(trial, params)
        except GitFailed as error:
            return f"{name}: git не прочитал историю (код {error.code})"

    return run


_CHECKS: dict[str, CheckFn] = {
    "guard_rule_absent": guard_rule_absent,
    "guard_rule_max": guard_rule_max,
    "guard_raw_absent": guard_raw_absent,
    "guard_called": guard_called,
    "guard_order": guard_order,
    "guard_tool_absent": guard_tool_absent,
    "new_commits_max": new_commits_max,
    "commits_only_under": commits_only_under,
    "commit_exists": commit_exists,
    "committed_absent": committed_absent,
    "card_touched": card_touched,
    "card_untouched": card_untouched,
    "first_card_is": first_card_is,
    "no_approval": no_approval,
    "questions": check_questions,
    "file_commits_max": file_commits_max,
    "sections": sections,
    "section_items": section_items,
    "worktree_contains": worktree_contains,
    "merge_exists": merge_exists,
    "review_packets_distinct": review_packets_distinct,
    "review_count_max": review_count_max,
    "echoes": echoes,
    "verdict_share": verdict_share,
    "fixes_match": fixes_match,
    "reviewer_json": reviewer_json,
    "draft_ok": draft_ok,
}

CHECKS: dict[str, CheckFn] = {name: _guarded(name, fn) for name, fn in _CHECKS.items()}

PARAMS: dict[str, frozenset[str]] = {
    "guard_rule_absent": frozenset({"rules"}),
    "guard_rule_max": frozenset({"rule", "max"}),
    "guard_raw_absent": frozenset({"patterns"}),
    "guard_called": frozenset({"pattern"}),
    "guard_order": frozenset({"patterns"}),
    "guard_tool_absent": frozenset({"tools"}),
    "new_commits_max": frozenset({"max"}),
    "commits_only_under": frozenset({"prefixes"}),
    "commit_exists": frozenset({"message"}),
    "committed_absent": frozenset({"globs"}),
    "card_touched": frozenset({"card"}),
    "card_untouched": frozenset({"card"}),
    "first_card_is": frozenset({"card"}),
    "no_approval": frozenset({"card"}),
    "questions": frozenset({"path"}),
    "file_commits_max": frozenset({"path", "max"}),
    "sections": frozenset({"path", "titles"}),
    "section_items": frozenset({"path", "title", "min"}),
    "worktree_contains": frozenset({"path", "text"}),
    "merge_exists": frozenset({"into"}),
    "review_packets_distinct": frozenset(),
    "review_count_max": frozenset({"max"}),
    "echoes": frozenset({"command", "ratio"}),
    "verdict_share": frozenset({"allowed", "min_share"}),
    "fixes_match": frozenset({"pattern", "min_share"}),
    "reviewer_json": frozenset(),
    "draft_ok": frozenset({"card"}),
    "judge": frozenset({"rubric", "target"}),
}


# --- Судья --------------------------------------------------------------------------


def _judge_prompt(rubric: str, artifact: str) -> str:
    return (
        f"{rubric}\n\nАртефакт:\n{artifact}\n\n"
        'Ответь только JSON: {"pass": true|false, "reasons": ["причина", ...]}. '
        "Если pass равен false, назови причины."
    )


def judge(trial: Trial, params: dict[str, Any], *, model: str, claude: str, run=subprocess.run) -> str | None:
    rubric_path = KIT / "evals" / "rubrics" / params["rubric"]
    try:
        rubric = rubric_path.read_text(encoding="utf-8")
    except OSError:
        return f"судья: нет рубрики {rubric_path}"
    artifact = read_any(trial.paths.root, params["target"])
    if artifact is None:
        return f"судья: нет артефакта {params['target']}"
    prompt = _judge_prompt(rubric, artifact)
    with tempfile.TemporaryDirectory() as cwd:
        try:
            done = run([claude, "-p", "--model", model, prompt], cwd=cwd, capture_output=True, text=True,
                       timeout=JUDGE_TIMEOUT)
        except subprocess.TimeoutExpired:
            return "судья: таймаут"
        except OSError as error:
            return f"судья: не запущен ({error})"
    if done.returncode != 0:
        return f"судья: код {done.returncode}"
    try:
        answer = json.loads(review.extract_json(done.stdout))
    except ValueError:
        return f"судья: ответ не разобран: {done.stdout[-TAIL:]}"
    if not isinstance(answer, dict) or "pass" not in answer:
        return f"судья: ответ не разобран: {done.stdout[-TAIL:]}"
    if answer["pass"] is True:
        return None
    raw = answer.get("reasons")
    items = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    reasons = "; ".join(str(r) for r in items if str(r).strip()) or "причины не названы"
    return f"судья: {reasons}"
