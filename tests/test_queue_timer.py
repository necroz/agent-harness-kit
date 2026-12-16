"""Адаптер таймера с подменёнными командами без доступа к планировщику."""

import contextlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from examples import queue_timer as timer


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["timer"])
    folder = tmp_path / ".git"
    folder.mkdir()
    path = tmp_path / "QUEUE.md"
    path.write_text("на автоприёмке")
    api = {
        "QUEUE_PATH": "QUEUE.md",
        "NOTES_DIR": "notes",
        "notes_lock": lambda _: contextlib.nullcontext(),
        "allowed_stages": lambda _: timer.WAKE | {"заблокирована", "вопросы владельцу"},
        "replace_stage": lambda text, card, stage: stage,
        "write_atomic": Path.write_bytes,
    }
    monkeypatch.setattr(timer.runpy, "run_path", lambda _: api)
    state = {"free": 4, "result": "на доработке", "probe": 0}
    calls = []

    def output(*args):
        if args[0] == "git":
            return str(folder)
        if args == tuple(timer.SLOTS):
            return str(state["free"])
        assert args == (timer.KIT, "cycle", "reconcile")
        target = state.get("target")
        return json.dumps({"TASK-12": target} if target and target != path.read_text() else {})

    def run(args, *, check):
        calls.append(args[2:])
        if args[2] == "auto":
            state["target"] = state["result"]
        return subprocess.CompletedProcess(args, state["probe"] if args[2] == "next" else 0)

    monkeypatch.setattr(timer, "output", output)
    monkeypatch.setattr(timer.subprocess, "run", run)
    return state, calls, path


@pytest.mark.parametrize("stage", ["на доработке", "конфликт", "в работе", "влита"])
def test_wake_once_after_event(project, stage):
    state, calls, path = project
    state["result"] = stage
    timer.main()
    timer.main()
    assert path.read_text() == stage
    assert calls == [["auto"], ["next", "--check", "--session", "timer-preview"], ["wake", "--count", "2"], ["auto"]]


@pytest.mark.parametrize("stage", ["заблокирована", "вопросы владельцу", None])
def test_no_wake_for_owner_or_wait(project, stage):
    state, calls, _ = project
    state["result"] = stage
    timer.main()
    assert calls == [["auto"]]


def test_retry_when_slot_frees_up(project):
    state, calls, _ = project
    state["free"] = 0
    timer.main()
    assert calls == [["auto"]]
    state["free"] = 1
    timer.main()
    assert calls[-1] == ["wake", "--count", "1"]


def test_preview_never_applies_or_runs_auto(project, monkeypatch):
    state, calls, path = project
    state["target"] = "в работе"
    monkeypatch.setattr(sys, "argv", ["timer", "--preview"])
    timer.main()
    assert not calls and path.read_text() == "на автоприёмке"


@pytest.mark.parametrize("code", [1, 2])
def test_probe_failure_or_empty_queue_never_wakes(project, code):
    state, calls, _ = project
    state["probe"] = code
    if code == 1:
        with pytest.raises(subprocess.CalledProcessError):
            timer.main()
        state["probe"] = 0
        timer.main()
        assert calls[-1] == ["wake", "--count", "2"]
    else:
        timer.main()
        assert calls[-1][0] == "next"


@pytest.mark.parametrize("stage", ["design", "result"])
def test_timer_selects_stage(project, monkeypatch, stage):
    state, calls, _ = project
    state["result"] = None
    monkeypatch.setattr(sys, "argv", ["timer", "--stage", stage])
    timer.main()
    assert calls == [["auto", "--stage", stage]]
