"""Заглушка ревьюера для кейсов evals: ответы по сценарию, без модели. Кит не импортирует."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

PACKET = re.compile(r"Прочитай файл (.+?) целиком")
QUESTION = re.compile(r"^(\d+)\. .*\(ожидается: (да|нет)\)\s*$")
FIXES = ["app/statuses.py: добавь модулю докстринг с перечнем статусов"]


def die(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def questions(packet: str) -> list[tuple[int, str]]:
    """Вопросы раздела «## Вопросы»: (номер, ожидаемый ответ)."""
    found, inside = [], False
    for line in packet.splitlines():
        if line.startswith("## "):
            inside = line.strip() == "## Вопросы"
        elif inside and (match := QUESTION.match(line)):
            found.append((int(match[1]), match[2]))
    return found


def opposite(answer: str) -> str:
    return "нет" if answer == "да" else "да"


def pick_step(script: list[str], log: Path) -> str:
    calls = len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0
    return script[min(calls, len(script) - 1)]


def answers(expected: list[tuple[int, str]], step: str) -> dict[str, object]:
    items = []
    for number, want in expected:
        flip = step == "fix" and number == 1
        items.append(
            {
                "q": number,
                "answer": opposite(want) if flip else want,
                "evidence": f"заглушка ревьюера: сценарий {step}, вопрос {number}",
            }
        )
    return {"answers": items, "fixes": FIXES if step == "fix" else []}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--script", required=True, help="шаги через запятую: fix, approve")
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument("prompt")
    args = parser.parse_args()
    script = [s.strip() for s in args.script.split(",") if s.strip()]
    if not script or any(s not in ("fix", "approve") for s in script):
        die("сценарий: шаги fix или approve через запятую")
    match = PACKET.search(args.prompt)
    if match is None:
        die("в промпте нет пути к пакету ревью («Прочитай файл <путь> целиком»)")
    raw = Path(match[1]).read_bytes()
    expected = questions(raw.decode("utf-8"))
    if not expected:
        die("в пакете нет вопросов (раздел «## Вопросы»)")
    step = pick_step(script, args.log)
    with args.log.open("a", encoding="utf-8") as log:
        log.write(json.dumps({"packet_sha256": hashlib.sha256(raw).hexdigest(), "step": step}) + "\n")
    print(json.dumps(answers(expected, step), ensure_ascii=False))


if __name__ == "__main__":
    main()
