#!/usr/bin/python3 -I
"""Адаптер systemd для проектов с scripts/queue_stage.py и scripts/worker_slots.py."""

from __future__ import annotations

import argparse
import fcntl
import json
import runpy
import subprocess
from pathlib import Path

KIT = Path.home() / ".local/bin/harness-kit"
SLOTS = [".venv/bin/python", "scripts/worker_slots.py", "--free"]
WAKE = {"на доработке", "конфликт", "в работе", "влита"}


def output(*args: str | Path) -> str:
    return subprocess.check_output(args, text=True).strip()


def sync(root: Path, pending: Path, *, preview: bool = False) -> None:
    """Снимок и все замены под тем же замком, что и у воркера."""
    stage = runpy.run_path(str(root / "scripts/queue_stage.py"))
    path = root / stage["QUEUE_PATH"]
    with stage["notes_lock"](root / stage["NOTES_DIR"]):
        changes = json.loads(output(KIT, "cycle", "reconcile"))
        if preview:
            print(json.dumps(changes, ensure_ascii=False))
            return
        if not changes:
            return
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        allowed = stage["allowed_stages"](text)
        for card, target in changes.items():
            if target not in allowed:
                raise ValueError(f"{card}: неизвестный этап {target}")
            text = stage["replace_stage"](text, card, target)
        if path.read_bytes() != raw:
            raise RuntimeError("Очередь изменена вне замка, повторите сверку")
        if WAKE.intersection(changes.values()):
            pending.touch()
        stage["write_atomic"](path, text.encode("utf-8"))
        print("Сверка очереди", changes, flush=True)


def wake(pending: Path) -> None:
    if not pending.exists():
        return
    free = int(output(*SLOTS))
    if free < 1:
        return
    probe = [KIT, "cycle", "next", "--check", "--session", "timer-preview"]
    result = subprocess.run(probe, check=False)
    if result.returncode == 0:
        subprocess.run([KIT, "cycle", "wake", "--count", str(min(free, 2))], check=True)
    elif result.returncode != 2:
        result.check_returncode()
    pending.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true", help="только показать расхождения")
    parser.add_argument("--stage", choices=("design", "result"))
    args = parser.parse_args()
    root = Path.cwd()
    folder = Path(output("git", "rev-parse", "--git-common-dir")) / "harness"
    pending = folder / "queue-wake.pending"
    if args.preview:
        sync(root, pending, preview=True)
        return
    folder.mkdir(exist_ok=True)
    # Общий маркер пробуждения. Саму проверку и длительные гейты под этим замком не держим.
    lock = folder / "queue-timer.lock"
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        sync(root, pending)
    selection = ["--stage", args.stage] if args.stage else []
    subprocess.run([KIT, "cycle", "auto", *selection], check=True)
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        sync(root, pending)
        wake(pending)


if __name__ == "__main__":
    main()
