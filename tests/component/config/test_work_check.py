"""The whole check of counted work, with raises judged against a committed budget file."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

from scripts.testing.perf import budgets, work_check

WORK = {"tolerance": {}, "budgets": {"send": {
    "files_opened": {"most": 10, "reason": "the log", "from": {"log.py append": 6, "index.py write": 4}}}}}


def test_the_check_fails_over_a_budget_and_passes_within_it(tmp_path: Path, monkeypatch, capsys) -> None:
    file = tmp_path / "budgets.json"
    file.write_text(json.dumps({"work": WORK}), encoding="utf-8")
    for command in (["init", "--quiet"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                                       "commit", "--quiet", "-m", "First"]):
        subprocess.run(["git", *command], cwd=tmp_path, check=True)
    monkeypatch.setattr(budgets, "BUDGETS", file)
    monkeypatch.setattr(budgets, "load", lambda: json.loads(file.read_text(encoding="utf-8")))
    monkeypatch.setattr(work_check, "ROOT", tmp_path)
    slow = {"send": {"files_opened": {"log.py append": 6, "titles.py read": 9}}}

    def run(*arguments: str) -> tuple[int, str]:
        status = work_check.main("worker", ["send"], lambda: slow.items(), ["--base", "HEAD", *arguments])
        captured = capsys.readouterr()
        return status, captured.out + captured.err

    status, output = run()
    assert status == 1 and "budget 10, now 15; grew most: titles.py read: 9, was 0" in output
    assert "raise the budget in budgets.json (section work) with the reason" in output
    assert run("--update-budgets")[0] == 1, "raised without a reason"
    file.write_text(json.dumps({"work": WORK}), encoding="utf-8")
    assert run("--update-budgets", "--reason", "titles are read")[0] == 0
    assert run()[0] == 0
