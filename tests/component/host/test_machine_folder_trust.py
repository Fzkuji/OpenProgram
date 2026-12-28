"""The review of a folder on another machine, whose client is a stand-in over this computer's POSIX shell."""
from __future__ import annotations

import json

import pytest

from openprogram.host.machines import folder_trust as there
from openprogram.host.machines import status
from openprogram.state.store.project import folder_trust
from tests.component.host.machine_stand_in import KINDS, set_up, shell_folder

pytestmark = pytest.mark.skipif(shell_folder() is None, reason="needs a POSIX shell")
CLAUDE = "claude-code-harness"


@pytest.fixture(params=KINDS)
def box(request, tmp_path, monkeypatch):
    from openprogram.state.user import config as user_config

    status.forget()
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    orig_read = user_config.read_config_value
    monkeypatch.setattr(
        user_config, "read_config_value",
        lambda key: {**(orig_read("tools") or {}), "review_new_folders": True} if key == "tools" else orig_read(key),
    )
    monkeypatch.setattr(there, "_kept", {})
    value = set_up(request.param, tmp_path, monkeypatch)
    # What the machine calls the folder: the stand-in's own path of it.
    code, out, _err = there_run(value, "cd 'my app' 2>/dev/null || cd \"$HOME/my app\"; pwd -P")
    assert code == 0
    value.path = out.decode().strip()
    (value.folder / ".git").mkdir()
    yield value
    status.forget()


def there_run(box, command):
    from openprogram.host.machines.remote import RemoteFS
    return RemoteFS(box.machine()).run(command, None, 60)


def _write(box, name, text):
    path = box.folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def _agree(box, engine=CLAUDE):
    waiting = there.review(box.machine(), box.path, engine).pending
    there.decide(box.machine(), box.path, "files", {item.path: item.sha256 for item in waiting})


def test_the_files_of_an_agent_there_wait_with_their_scripts_until_agreed(box):
    _write(box, ".claude/settings.json", json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": '"$CLAUDE_PROJECT_DIR"/my\\ hooks/a.sh'}]}]}}))
    script = _write(box, "my hooks/a.sh", "true\n")
    _write(box, "CLAUDE.md", "Read @docs/a.md.\n")
    _write(box, "docs/a.md", "@b.md\n")
    _write(box, "docs/b.md", "Text.\n")
    _write(box, "sub dir/.claude/skills/x/SKILL.md", "Skill.\n")
    _write(box, "node_modules/x/CLAUDE.md", "Theirs.\n")
    machine = box.machine()
    review = there.review(machine, box.path, CLAUDE)
    assert {(item.path, item.kind) for item in review.pending} == {
        (".claude/settings.json", "settings"), ("my hooks/a.sh", "script"), ("CLAUDE.md", "instructions"),
        ("docs/a.md", "instructions"), ("docs/b.md", "instructions"), ("sub dir/.claude/skills/x/SKILL.md", "skill")}
    assert review.computer == "The box" and review.folder == box.path and not review.partial
    assert review.leave_out == (f"{box.path}/**/*.md",)
    assert next(item for item in review.pending if item.kind == "script").text == "true\n"
    # OpenProgram's own loop reads none of them there.
    assert there.review(machine, box.path).pending == ()

    _agree(box)
    agreed = there.review(machine, box.path, CLAUDE)
    assert agreed.for_engine() == [] and agreed.leave_out == (f"{box.path}/**/node_modules/**/*.md",)
    script.write_bytes(b"other\n")
    [changed] = there.review(machine, box.path, CLAUDE).pending
    assert (changed.path, changed.changed) == ("my hooks/a.sh", True)
    # A folder of the same path on this computer has an answer of its own.
    assert folder_trust.record_there("other", box.path, "")[1] is None

    there.decide(machine, box.path, "always")
    assert there.review(machine, f"{box.path}/docs", CLAUDE).state == "all"
    there.decide(machine, box.path, "off")
    off = there.review(machine, box.path, "opencode-harness")
    assert off.state == "off" and off.pending == () and off.stops_engine()


def test_a_long_file_is_known_by_its_sum_and_a_large_folder_is_said_to_be_one(box, monkeypatch):
    monkeypatch.setattr(there, "MAX_FILES", 3)
    long = _write(box, "GEMINI.md", "x" * (there.MAX_BYTES + 10))
    for number in range(6):
        _write(box, f"d{number}/GEMINI.md", "Text.\n")
    review = there.review(box.machine(), box.path, "gemini-cli-harness")
    assert review.partial and review.pending[0].public()["cut"] and review.pending[0].size == there.MAX_BYTES + 10
    _agree(box, "gemini-cli-harness")
    assert "GEMINI.md" in there.review(box.machine(), box.path, "gemini-cli-harness").agreed
    long.write_bytes(b"x" * (there.MAX_BYTES + 9) + b"y")
    assert "GEMINI.md" in [item.path for item in there.review(box.machine(), box.path, "gemini-cli-harness").pending]


def test_a_machine_that_does_not_answer_is_no_empty_folder(box):
    if box.method != "ssh":
        pytest.skip("a distribution starts by itself")
    box.state.up = False
    with pytest.raises(ConnectionError):
        there.review(box.machine(), box.path, CLAUDE)


def test_a_folder_with_nothing_to_run_asks_nothing_there(box):
    _write(box, "main.py", "1\n")
    review = there.review(box.machine(), box.path, "opencode-harness")
    assert (review.state, review.pending, review.stops_engine(), review.partial) == ("ask", (), [], False)
