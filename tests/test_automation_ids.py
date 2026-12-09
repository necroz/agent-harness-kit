"""Несколько автозадач воркера: policy и сторож пускают паузу любой из списка."""

from __future__ import annotations

import json
from pathlib import Path

from harness_kit import agents, policy

FIRST = "automation-11111111-1111-1111-1111-111111111111"
SECOND = "automation-22222222-2222-2222-2222-222222222222"
UNKNOWN = "automation-33333333-3333-3333-3333-333333333333"


def project(tmp_path: Path, worker: str) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "harness.toml").write_text(f'[project]\nname = "demo"\n{worker}', encoding="utf-8")
    return root


def toggle(automation: str, cwd: Path, columns: str = "enabled=0") -> dict:
    command = (
        "python3 -c \"import sqlite3; c=sqlite3.connect('/home/u/.zcode/v2/tasks-index.sqlite');"
        f" c.execute(\\\"UPDATE automations SET {columns} WHERE automation_id='{automation}'\\\")\""
    )
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


def test_policy_reads_list_and_keeps_single_id(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        f'[worker]\nzcode_automation_ids = ["{FIRST}", "{SECOND}"]\nzcode_automation_id = "{UNKNOWN}"\n',
    )
    pol = policy.load(root / "harness.toml")
    assert pol.zcode_worker_ids == (FIRST, SECOND, UNKNOWN)
    assert pol.zcode_worker_id == FIRST


def test_single_id_still_works(tmp_path: Path) -> None:
    root = project(tmp_path, f'[worker]\nzcode_automation_id = "{FIRST}"\n')
    pol = policy.load(root / "harness.toml")
    assert pol.zcode_worker_ids == (FIRST,) and pol.zcode_worker_id == FIRST


def test_worker_may_pause_any_listed_automation(tmp_path: Path) -> None:
    root = project(tmp_path, f'[worker]\nzcode_automation_ids = ["{FIRST}", "{SECOND}"]\n')
    for automation in (FIRST, SECOND):
        raw = json.dumps(toggle(automation, root))
        assert agents.handle(raw, {"HARNESS_ROLE": "worker"}, "zcode") is None


def test_worker_may_not_pause_unknown_automation(tmp_path: Path) -> None:
    root = project(tmp_path, f'[worker]\nzcode_automation_ids = ["{FIRST}"]\n')
    raw = json.dumps(toggle(UNKNOWN, root))
    reason = agents.handle(raw, {"HARNESS_ROLE": "worker"}, "zcode")
    assert reason is not None and "планировщик" in reason


def test_worker_may_not_change_prompt_of_listed_automation(tmp_path: Path) -> None:
    root = project(tmp_path, f'[worker]\nzcode_automation_ids = ["{FIRST}"]\n')
    raw = json.dumps(toggle(FIRST, root, columns="prompt='новый'"))
    reason = agents.handle(raw, {"HARNESS_ROLE": "worker"}, "zcode")
    assert reason is not None and "планировщик" in reason
