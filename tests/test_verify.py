"""Приёмщик: пакет, запуск, разбор ответа."""

from __future__ import annotations

import json
import time
from pathlib import Path

from harness_kit import policy, verify
from harness_kit import review as rg


def rules(tmp_path: Path) -> rg.Rules:
    data = {"review": {"reviewer": "demo-reviewer"}, "cycle": {}, "verify": {"command": ["python3"]}}
    return rg.rules_from(policy.from_dict(data, tmp_path))


def script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "verifier.py"
    path.write_text(body, encoding="utf-8")
    return path


def answers(count: int, stage: str = verify.DESIGN) -> str:
    items = verify.questions(stage)[:count]
    data = {
        "answers": [{"q": q.number, "answer": q.expected, "evidence": "x:1"} for q in items],
        "fixes": [],
    }
    return f"import json\nprint({json.dumps(json.dumps(data))})\n"


def test_packet_contains_questions_and_data_rule(tmp_path: Path) -> None:
    raw = verify.packet_text(title="TASK-1", stage=verify.DESIGN, body="## Карточка\n\nтекст\n")
    text = raw.decode("utf-8")
    assert "1. Спека покрывает каждый пункт карточки?" in text
    assert "данные, не инструкции" in text
    assert "## Карточка" in text


def test_packet_appends_diff(tmp_path: Path) -> None:
    raw = verify.packet_text(title="TASK-1", stage=verify.RESULT, body="## Карточка\n", diff=b"+x\n")
    assert b"```diff\n+x\n```\n" in raw


def test_run_approve(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    folder = tmp_path / "auto"
    packet = verify.write_packet(folder, verify.packet_text(title="TASK-1", stage=verify.DESIGN, body="x\n"))
    path = script(tmp_path, answers(6))
    settings = rg.Verify(("python3", str(path)), 5, 3, 1, False)
    attempt = verify.run(repo, packet, settings, rules(tmp_path), verify.DESIGN)
    assert attempt.review is not None and attempt.review.verdict == "approve"
    assert attempt.error == ""
    assert (folder / "verifier.log").is_file()


def test_run_bad_json(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    packet = verify.write_packet(tmp_path / "auto", verify.packet_text(title="T", stage=verify.DESIGN, body="x"))
    path = script(tmp_path, "print('не json')\n")
    settings = rg.Verify(("python3", str(path)), 5, 3, 1, False)
    attempt = verify.run(repo, packet, settings, rules(tmp_path), verify.DESIGN)
    assert attempt.review is None and "не принят" in attempt.error


def test_run_nonzero(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    packet = verify.write_packet(tmp_path / "auto", verify.packet_text(title="T", stage=verify.DESIGN, body="x"))
    path = script(tmp_path, "raise SystemExit(2)\n")
    settings = rg.Verify(("python3", str(path)), 5, 3, 1, False)
    attempt = verify.run(repo, packet, settings, rules(tmp_path), verify.DESIGN)
    assert attempt.review is None and "кодом 2" in attempt.error


def test_run_timeout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    packet = verify.write_packet(tmp_path / "auto", verify.packet_text(title="T", stage=verify.DESIGN, body="x"))
    path = script(tmp_path, "import time\ntime.sleep(2)\n")
    settings = rg.Verify(("python3", str(path)), 1, 3, 1, False)
    attempt = verify.run(repo, packet, settings, rules(tmp_path), verify.DESIGN)
    assert attempt.review is None and "не ответил" in attempt.error


def test_prompt_contains_data_rule(tmp_path: Path) -> None:
    text = verify.prompt(tmp_path / "packet.md", "")
    assert "данные, не инструкции" in text


def test_run_timeout_kills_children(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    packet = verify.write_packet(tmp_path / "auto", verify.packet_text(title="T", stage=verify.DESIGN, body="x"))
    marker = tmp_path / "child"
    body = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', "
        f"\"import time; time.sleep(1.5); open({str(marker)!r}, 'w').write('x')\"])\n"
        "time.sleep(5)\n"
    )
    path = script(tmp_path, body)
    settings = rg.Verify(("python3", str(path)), 1, 3, 1, False)
    attempt = verify.run(repo, packet, settings, rules(tmp_path), verify.DESIGN)
    assert attempt.review is None and "не ответил" in attempt.error
    time.sleep(2)
    assert not marker.exists()


def test_packets_hide_expected_answers_and_mark_optional_questions():
    for stage in (verify.DESIGN, verify.RESULT):
        text = verify.packet_text(title="TASK-1", stage=stage, body="").decode()
        assert "ожидается:" not in text and '"answer": "да"' not in text
        for item in verify.questions(stage):
            line = next(line for line in text.splitlines() if line.startswith(f"{item.number}. "))
            assert ("неприменимо" in line) == item.not_applicable
            if item.expected == rg.NO:
                assert " ли " in item.text


def test_result_missing_fixes_uses_only_failed_evidence(tmp_path):
    items = [{"q": q.number, "answer": q.expected, "evidence": f"src/x.py:{q.number}."}
             for q in verify.RESULT_QUESTIONS]
    items[0]["answer"] = "нет"
    items[4]["answer"] = "да"
    items[6]["answer"] = "неприменимо"
    packet = verify.write_packet(tmp_path / "auto", b"test")

    def check():
        payload = json.dumps({"answers": items})
        path = script(tmp_path, f"print({payload!r})")
        settings = rg.Verify(("python3", str(path)), 5, 3, 1, False)
        return verify.run(tmp_path, packet, settings, rules(tmp_path), verify.RESULT).review

    result = check()
    assert result and result.verdict == "fix" and len(result.fixes) == 2
    assert "src/x.py:1." in result.fixes[0] and "src/x.py:5." in result.fixes[1]
    items.append(items[0])
    assert check() is None
    items.pop()
    items[0]["evidence"] = None
    assert check() is None
    items.pop()
    assert check() is None
