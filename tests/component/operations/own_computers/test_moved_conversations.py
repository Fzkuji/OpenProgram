"""A conversation that goes on at another computer: history, files and project; coming back; what stands in the way."""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.support.own_computers import computers, pair


def _db():
    from openprogram.runtime.context.session_database import default_db
    return default_db()


def git(folder: str, *arguments: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=A", "-c", "user.email=a@example.com", "-C", folder, *arguments], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.rstrip()


def make_repository(folder: str, start: str | None = None) -> str:
    Path(folder).parent.mkdir(parents=True, exist_ok=True)
    if start:
        subprocess.run(["git", "clone", "-q", start, folder], check=True)
    else:
        Path(folder).mkdir()
        git(folder, "init", "-q", "-b", "main")
        write(folder, {"code.txt": "one\n", ".gitignore": "*.env\n"})
        git(folder, "add", ".")
        git(folder, "commit", "-qm", "first")
    from openprogram.state.store.project import project_store
    return project_store.resolve_project(folder).id


def write(folder: str, files: dict[str, str]) -> None:
    for name, text in files.items():
        (Path(folder) / name).write_text(text, encoding="utf-8", newline="\n")


def make_conversation(session_id: str, project_id: str | None, texts: list[str]) -> None:
    from openprogram.state.messages.attachment_markers import format_marker
    from openprogram.state.store.session.files.held import hold

    db = _db()
    db.create_session(session_id, "main", title="Fix the parser", **({"project_id": project_id} if project_id else {}))
    kept = hold(db._session_dir(session_id), b"a picture", name="shot.png", type="image/png", attached=True)
    say(session_id, [f"{texts[0]}\n{format_marker('shot.png', str(kept), kept.stat().st_size, 'image/png')}", *texts[1:]])
    db.update_session(session_id, thinking_effort="high", provider_override="nowhere", model_override="big-model", channel_note="x")


def say(session_id: str, texts: list[str]) -> None:
    for number, text in enumerate(texts):
        _db().append_after_head(session_id, {"id": f"{session_id}-{time.time_ns()}-{number}", "role": ("user", "assistant")[number % 2],
                                             "content": text})


def seen(session_id: str) -> dict | None:
    from openprogram.operations.own_computers.conversation import NoSuchConversation, fields
    from openprogram.state.messages.attachment_markers import find_markers
    from openprogram.runtime.conversation.session_settings.workdir import runtime_location_for
    try:
        found = fields(session_id)
    except NoSuchConversation:
        return None
    messages = _db().get_messages(session_id)
    own = Path(_db()._session_dir(session_id))
    files = [Path(path).read_bytes().decode() + ("" if Path(path).is_relative_to(own) else " of another place") for message in messages for _whole, _name, path in find_markers(message["content"])]
    return {
        "title": found["title"], "archived": bool(found.get("archived")), "on": found.get("continued_on"),
        "from": found.get("continued_from"), "count": len(messages), "last": messages[-1]["content"], "files": files,
        "folder": runtime_location_for(session_id, use_context=False)["workdir"], "effort": found.get("thinking_effort"),
        "model": found.get("model_override"), "waits": found.get("pending_view_context"), "note": found.get("channel_note"),
    }


def listed() -> list[str]:
    return sorted(row["id"] for row in _db().list_sessions(limit=None, include_archived=True))


def folder_state(folder: str) -> dict:
    return {"status": git(folder, "status", "--porcelain").splitlines(), "log": git(folder, "log", "--format=%s").splitlines(),
            "branch": git(folder, "branch", "--show-current"), "files": sorted(path.name for path in Path(folder).iterdir() if path.name != ".git"),
            "refs": git(folder, "for-each-ref", "--format=%(refname)", "refs/openprogram")}


def leftovers() -> list[str]:
    from openprogram.operations.own_computers import kept
    return [f"{name}/{path.name}" for name in ("leaving", "arriving") for path in kept.folder(name).iterdir()
            if not (path / "result.json").exists()]


def break_uploads(times: int) -> None:
    """The next parts are lost on their way, as when a laptop leaves the network."""
    from openprogram.operations.own_computers import computer, moves

    ask, left = computer.Computer.ask, [times]

    def lossy(self, method, path, *more, **options):
        if "/files/" in path and left[0]:
            left[0] -= 1
            raise computer.Away("offline", "Laptop cannot be reached.", name="Laptop")
        return ask(self, method, path, *more, **options)
    computer.Computer.ask = lossy
    moves._TRIES = 1


def _capture_worker_originals() -> None:
    """Remember mutable module attributes so worker reuse restores them exactly."""
    from openprogram.operations.own_computers import computer, moves, project_files

    if getattr(sys, "_test_own_computers_orig", None) is None:
        sys._test_own_computers_orig = {
            "ask": computer.Computer.ask,
            "tries": moves._TRIES,
            "keep_long_paths": project_files.keep_long_paths,
            "complete": project_files.complete,
            "lay_out": project_files._lay_out,
        }


def _reset_worker() -> None:
    """Reset per-test state inside a reused own-computers worker while keeping pairing."""
    from openprogram.operations.own_computers import computer, kept, moves, project_files
    from openprogram.runtime.scheduler import service as scheduler_service
    from openprogram.state import paths
    from openprogram.state.store.project import folder_trust, project_store
    from openprogram.state.user import config as user_config

    orig = getattr(sys, "_test_own_computers_orig", None)
    if orig is not None:
        computer.Computer.ask = orig["ask"]
        moves._TRIES = orig["tries"]
        project_files.keep_long_paths = orig["keep_long_paths"]
        project_files.complete = orig["complete"]
        project_files._lay_out = orig["lay_out"]
    else:
        _capture_worker_originals()

    with moves._lock:
        carrying = list(moves._carrying.values())
    for event in carrying:
        event.set()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with moves._lock:
            if not moves._carrying:
                break
        time.sleep(0.02)

    db = _db()
    conversations = Path(db.conversations_path)
    session_ids = {row["id"] for row in db.list_sessions(limit=None, include_archived=True)}
    if conversations.is_dir():
        for entry in list(conversations.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                session_ids.add(entry.name)
    for session_id in session_ids:
        db.delete_session(session_id)
    from openprogram.state.store.record import record as record_mod
    with record_mod._opening:
        for key, rec in list(record_mod._open.items()):
            if Path(key).parent == conversations:
                rec.close()
                record_mod._open.pop(key, None)
    for hidden_dir in (".deleted", ".trash"):
        shutil.rmtree(conversations / hidden_dir, ignore_errors=True)
    with db._index_lock:
        db._own_rows.clear()

    for task in scheduler_service.list_tasks():
        scheduler_service.delete_task(task["id"])

    state_dir = paths.get_state_dir()
    projects_root = state_dir / "projects"
    if projects_root.is_dir():
        for entry in list(projects_root.iterdir()):
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
    project_store.clear_project_settings_cache()

    for name in ("folder-trust.json", "folder-trust.json.bak", "own-computers.json", "own-computers.json.bak"):
        (state_dir / name).unlink(missing_ok=True)
    folder_trust._document._read = None

    for name in ("leaving", "arriving", "moves", "runs"):
        target = kept.folder(name)
        for entry in list(target.iterdir()):
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)

    user_config.update_config(lambda cfg: cfg.get("tools", {}).pop("review_new_folders", None) if isinstance(cfg.get("tools"), dict) else None)
    user_config.clear_config_cache()


def _ensure_worker_up(comp) -> None:
    if comp.process.poll() is not None:
        comp.start()
        comp.call(_capture_worker_originals)


@pytest.fixture(scope="module")
def _shared_two(tmp_path_factory):
    root = tmp_path_factory.mktemp("own_computers")
    with computers(root, "Studio", "Laptop") as (studio, laptop):
        studio.call(_capture_worker_originals)
        laptop.call(_capture_worker_originals)
        other = pair(studio, laptop)
        yield studio, laptop, other


@pytest.fixture
def two(_shared_two):
    studio, laptop, other = _shared_two
    _ensure_worker_up(studio)
    _ensure_worker_up(laptop)
    studio.call(_reset_worker)
    laptop.call(_reset_worker)
    try:
        yield studio, laptop, other
    finally:
        _ensure_worker_up(studio)
        _ensure_worker_up(laptop)
        studio.call(_reset_worker)
        laptop.call(_reset_worker)


def moved(studio, body: dict, *, state: str = "done") -> dict:
    status, move = studio.ask("POST", "/moves", body)
    assert status == 200, move
    return ended(studio, move["id"], state)


def ended(studio, move_id: str, state: str = "done") -> dict:
    until = time.monotonic() + 90
    while True:
        move = next(move for move in studio.ask("GET", "")[1]["moves"] if move["id"] == move_id)
        if move["state"] != "running":
            assert move["state"] == state, move
            return move
        assert time.monotonic() < until, move
        time.sleep(0.05)


def test_it_goes_on_there_with_its_project_and_comes_back(two, tmp_path):
    studio, laptop, other = two
    here, there = str(tmp_path / "work" / "parser"), str(tmp_path / "laptop work" / "parser")
    project = studio.call(make_repository, here)
    laptop.call(make_repository, there, here)
    studio.call(write, here, {"code.txt": "two\n"})
    git(here, "commit", "-qam", "second")
    studio.call(write, here, {"code.txt": "three\n", "new.txt": "new\n", "secret.env": "K=1\n"})
    studio.call(make_conversation, "local_a", project, ["look at this", "done"])

    asked = {"session_id": "local_a", "machine_id": other}
    status, plan = studio.ask("POST", "/moves/plan", asked)
    assert status == 200 and plan["refused"] is None, plan
    assert [choice["how"] for choice in plan["choices"]] == ["forward", "worktree", "new", "none"]
    assert {note["code"] for note in plan["notes"]} == {"ignored", "model"} and "secret.env" in plan["notes"][0]["text"]
    assert laptop.call(listed) == [] and laptop.call(leftovers) == [], "planning writes nothing"

    move = moved(studio, {**asked, "choice": plan["choices"][0]})
    gone, arrived = studio.call(seen, "local_a"), laptop.call(seen, move["new_session_id"])
    assert gone["archived"] and gone["on"]["session_id"] == move["new_session_id"] and gone["on"]["computer"] == "Laptop"
    assert (arrived["title"], arrived["count"], arrived["last"], arrived["files"]) == ("Fix the parser", 2, "done", ["a picture"])
    assert (arrived["effort"], arrived["model"], arrived["note"], arrived["archived"]) == ("high", None, None, False)
    assert arrived["from"]["computer"] == "Studio" and there in arrived["waits"]["own-computers"]
    assert Path(arrived["folder"]) == Path(there)
    state = laptop.call(folder_state, there)
    assert state == {"status": [" M code.txt", "?? new.txt"], "log": ["second", "first"], "branch": "main", "refs": "",
                     "files": [".gitignore", ".openprogram", "code.txt", "new.txt"]} | {"files": state["files"]}
    assert "secret.env" not in state["files"] and folder_state(here)["status"] == [" M code.txt", "?? new.txt"]
    assert studio.call(leftovers) == [] and laptop.call(leftovers) == []

    # It went on there; the project here moved on by itself meanwhile, so the work comes back beside it.
    laptop.call(say, move["new_session_id"], ["and now?", "ready"])
    laptop.call(write, there, {"code.txt": "four\n"})
    git(there, "commit", "-qam", "third")
    back = {"session_id": move["new_session_id"], "machine_id": other, "way": "here"}
    plan = studio.ask("POST", "/moves/plan", back)[1]
    assert [choice["how"] for choice in plan["choices"]] == ["worktree", "new", "none"], "there are changes here"
    returned = moved(studio, {**back, "choice": plan["choices"][0]})
    final = studio.call(seen, returned["new_session_id"])
    assert (final["count"], final["last"], final["files"]) == (4, "ready", ["a picture"])
    beside = studio.call(folder_state, final["folder"])
    assert beside["branch"] == "main-from-Laptop" and beside["log"] == ["third", "second", "first"] and beside["status"] == ["?? new.txt"]
    assert folder_state(here)["status"] == [" M code.txt", "?? new.txt"] and Path(here, "code.txt").read_text() == "three\n"
    assert studio.call(listed) == [returned["new_session_id"]], "the archived copy is in the one that came back"
    assert laptop.call(seen, move["new_session_id"])["on"]["computer"] == "Studio"


def test_a_folder_that_is_not_there_is_made_there(two, tmp_path):
    studio, laptop, other = two
    here = tmp_path / "work" / "notes"
    here.mkdir(parents=True)
    (here / "plan.txt").write_text("plan", encoding="utf-8")
    (here / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (here / "run.log").write_text("log", encoding="utf-8")
    project = studio.call(_open_folder, str(here))
    studio.call(make_conversation, "local_b", project, ["hello"])
    asked = {"session_id": "local_b", "machine_id": other}
    plan = studio.ask("POST", "/moves/plan", asked)[1]
    assert [choice["how"] for choice in plan["choices"]] == ["new", "none"] and plan["notes"][0]["code"] == "plain"
    taken = tmp_path / "taken"
    taken.mkdir()
    (taken / "mine.txt").write_text("mine")
    failed = moved(studio, {**asked, "choice": {"how": "new", "path": str(taken)}}, state="failed")
    assert failed["error"] == "folder_taken" and laptop.call(listed) == [] and [path.name for path in taken.iterdir()] == ["mine.txt"]
    assert not studio.call(seen, "local_b")["archived"]
    studio.ask("POST", f"/moves/{failed['id']}/cancel")
    assert laptop.call(leftovers) == [] and studio.call(leftovers) == []

    move = moved(studio, {**asked, "choice": {"how": "new", "path": str(tmp_path / "laptop work" / "notes")}})
    arrived = laptop.call(seen, move["new_session_id"])
    assert (Path(arrived["folder"]) / "plan.txt").read_text() == "plan"
    assert (Path(arrived["folder"]) / "run.log").read_text() == "log", "without Git nothing is ignored"
    # The folder here is as it was, so what was done there goes straight into it.
    laptop.call(write, arrived["folder"], {"plan.txt": "better plan", "more.txt": "more"})
    back = {"session_id": move["new_session_id"], "machine_id": other, "way": "here"}
    plan = studio.ask("POST", "/moves/plan", back)[1]
    assert plan["choices"][0]["how"] == "forward" and Path(plan["choices"][0]["path"]) == here
    moved(studio, {**back, "choice": plan["choices"][0]})
    assert (here / "plan.txt").read_text() == "better plan" and (here / "more.txt").read_text() == "more"
    assert not (here / ".git").exists()


def schedule(session_id: str) -> None:
    """A daily task, one that is switched off and a reminder, all set in this conversation; and one set nowhere."""
    from openprogram.runtime.scheduler import service, store
    here = store._origin_session
    try:
        store._origin_session = lambda: (session_id, "main")
        service.create_task(title="Daily", task_type="recurring", prompt="Look at it", cron="0 9 * * *")
        service.create_task(title="Off", task_type="recurring", prompt="Look at it", cron="0 9 * * *", enabled=False)
        service.create_task(title="Later", task_type="once", reminder="Go on", wake=True, run_at="2099-01-01T09:00:00Z")
    finally:
        store._origin_session = here
    service.create_task(title="Other", task_type="recurring", prompt="Look at it", cron="0 9 * * *")


def test_the_scheduled_tasks_of_a_conversation_are_said_to_stay(two):
    studio, _laptop, other = two
    studio.call(make_conversation, "local_s", None, ["hello"])
    studio.call(schedule, "local_s")
    notes = {note["code"]: note for note in studio.ask("POST", "/moves/plan", {"session_id": "local_s", "machine_id": other})[1]["notes"]}
    assert notes["scheduled"]["text"].startswith("2 scheduled") and "Laptop" in notes["scheduled"]["text"]
    assert notes["scheduled"]["text_zh"]


def _open_folder(folder: str) -> str:
    from openprogram.state.store.project import project_store
    return project_store.resolve_project(folder).id


def test_a_move_that_breaks_off_goes_on_and_one_that_cannot_says_why(two):
    studio, laptop, other = two
    studio.call(make_conversation, "local_c", None, ["hello", "hi"])
    asked = {"session_id": "local_c", "machine_id": other}
    assert [choice["how"] for choice in studio.ask("POST", "/moves/plan", asked)[1]["choices"]] == ["none"]
    studio.call(break_uploads, 1)
    failed = moved(studio, asked, state="failed")
    assert failed["error"] == "offline" and not studio.call(seen, "local_c")["archived"]
    # Restarted meanwhile: the files that were packed are still there.
    studio.stop()
    studio.start()
    assert studio.ask("POST", f"/moves/{failed['id']}/again")[0] == 200
    move = ended(studio, failed["id"])
    assert laptop.call(seen, move["new_session_id"])["count"] == 2

    # The copy here can be used after all; nothing changes there.
    assert studio.ask("POST", "/stay", {"session_id": "local_c"})[0] == 200
    again = studio.call(seen, "local_c")
    assert not again["archived"] and again["on"] is None and laptop.call(seen, move["new_session_id"])

    studio.call(make_private, "local_p")
    plan = studio.ask("POST", "/moves/plan", {"session_id": "local_p", "machine_id": other})[1]
    assert plan["refused"]["code"] == "private"
    assert studio.ask("POST", "/moves", {"session_id": "local_p", "machine_id": other})[1]["code"] == "private"
    assert studio.ask("POST", "/moves/plan", {"session_id": "nope", "machine_id": other})[0] == 404
    laptop.stop()
    status, said = studio.ask("POST", "/moves/plan", asked)
    assert (status, said["code"], said["name"]) == (409, "offline", "Laptop")


def test_files_git_ignores_go_along_when_named_and_the_files_there_stay(two, tmp_path):
    studio, laptop, other = two
    studio.call(enable_review)
    laptop.call(enable_review)
    here, there = str(tmp_path / "work" / "parser"), str(tmp_path / "laptop work" / "parser")
    project = studio.call(make_repository, here)
    studio.call(write, here, {"AGENTS.md": "Be brief.\n"})
    git(here, "add", ".")
    git(here, "commit", "-qm", "with instructions")
    laptop.call(make_repository, there, here)
    laptop.call(write, there, {"local.env": "MINE=1\n"})
    git(here, "init", "-q", "tools")
    studio.call(write, here, {".env": "KEY=1\n", "local.env": "KEY=2\n", "tools/own.txt": "own"})
    studio.call(agree, here)
    studio.call(make_conversation, "local_i", project, ["hello"])
    asked = {"session_id": "local_i", "machine_id": other}
    plan = studio.ask("POST", "/moves/plan", asked)[1]
    assert [row["path"] for row in plan["ignored_files"]] == [".env", "local.env"], "a file on its own can be chosen"
    assert {note["code"] for note in plan["notes"]} == {"ignored", "nested", "model"}
    assert laptop.call(allowed, there + "/AGENTS.md") is False
    move = moved(studio, {**asked, "choice": {**plan["choices"][0], "ignored": [".env", "local.env", "../outside", "code.txt"]}})
    assert move["project"]["ignored"] == {"written": [".env"], "kept": ["local.env"]} and move["project"]["how"] == "forward"
    assert Path(there, ".env").read_text() == "KEY=1\n" and Path(there, "local.env").read_text() == "MINE=1\n"
    assert not Path(there, "tools").exists() and git(there, "status", "--porcelain") == ""
    # What was agreed to there holds for the files that came along, and for no other one.
    laptop.call(write, there, {"CLAUDE.md": "x"})
    assert laptop.call(allowed, there + "/AGENTS.md") is True and laptop.call(allowed, there + "/CLAUDE.md") is False


@pytest.mark.parametrize("committed", [True, False])
def test_a_project_does_not_go_forward_over_a_file_git_ignores_there(two, tmp_path, committed):
    studio, laptop, other = two
    here, there = str(tmp_path / "work" / "parser"), str(tmp_path / "laptop work" / "parser")
    project = studio.call(make_repository, here)
    laptop.call(make_repository, there, here)
    laptop.call(write, there, {"local.env": "of the laptop\n"})
    studio.call(write, here, {"local.env": "from the studio\n"})
    if committed:
        git(here, "add", "-f", "local.env")
        git(here, "commit", "-qm", "with the file")
    else:
        studio.call(write, here, {".gitignore": ""})
    studio.call(make_conversation, "local_f", project, ["hello"])
    asked = {"session_id": "local_f", "machine_id": other}
    choices = {choice["how"]: choice for choice in studio.ask("POST", "/moves/plan", asked)[1]["choices"]}
    failed = moved(studio, {**asked, "choice": choices["forward"]}, state="failed")
    assert failed["error"] == "in_the_way" and "local.env" in failed["message"] and failed["message_zh"]
    assert Path(there, "local.env").read_text() == "of the laptop\n"
    assert git(there, "log", "--format=%s") == "first" and git(there, "status", "--porcelain") == ""
    move = moved(studio, {**asked, "choice": choices["worktree"]})
    assert Path(move["project"]["folder"], "local.env").read_text() == "from the studio\n"
    assert Path(there, "local.env").read_text() == "of the laptop\n"


def enable_review() -> None:
    from openprogram.state.user import config as user_config
    user_config.update_config(lambda cfg: cfg.setdefault("tools", {}).update({"review_new_folders": True}))
    user_config.clear_config_cache()


def agree(folder: str) -> None:
    from openprogram.state.store.project import folder_trust
    folder_trust.decide(folder, "always")


def allowed(path: str) -> bool:
    from openprogram.state.store.project import folder_trust
    return folder_trust.allows(path)


def try_once() -> None:
    from openprogram.operations.own_computers import moves
    moves._TRIES = 1


def lose_the_answer() -> None:
    """The conversation is made, and the answer that says so is lost."""
    from openprogram.operations.own_computers import computer

    try_once()
    ask, lost = computer.Computer.ask, []

    def lossy(self, method, path, *more, **options):
        said = ask(self, method, path, *more, **options)
        if path.endswith("/finish") and not lost:
            lost.append(path)
            raise computer.Away("no_answer", "Laptop did not answer.", name="Laptop")
        return said
    computer.Computer.ask = lossy


def end_while_placing() -> None:
    """The next project is put in place, and OpenProgram ends right then."""
    end_in("keep_long_paths")


def end_in(name: str) -> None:
    """OpenProgram ends as soon as ``project_files`` calls this function of its own."""
    import os

    from openprogram.operations.own_computers import project_files
    setattr(project_files, name, lambda *_more, **_options: os._exit(1))


def end_after(name: str) -> None:
    """OpenProgram ends right after this function of ``project_files``."""
    import os

    from openprogram.operations.own_computers import project_files
    work = getattr(project_files, name)

    def ending(*more, **options):
        work(*more, **options)
        os._exit(1)
    setattr(project_files, name, ending)


def go_on() -> None:
    """What the Worker does after it started."""
    from openprogram.operations.own_computers import arrivals
    arrivals.go_on()


def worktrees(folder: str) -> list[str]:
    return [line for line in git(folder, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")][1:]


def test_a_lost_answer_and_an_end_in_the_middle_make_no_second_copy(two, tmp_path):
    studio, laptop, other = two
    here = str(tmp_path / "work" / "parser")
    project = studio.call(make_repository, here)
    studio.call(make_conversation, "local_e", project, ["hello"])
    studio.call(write, here, {"code.txt": "first try\n"})
    asked = {"session_id": "local_e", "machine_id": other, "choice": {"how": "new", "path": str(tmp_path / "laptop work" / "parser")}}
    laptop.call(end_while_placing)
    studio.call(try_once)
    failed = moved(studio, asked, state="failed")
    laptop.start()
    assert Path(asked["choice"]["path"]).is_dir() and laptop.call(listed) == [], "what is half made is in no list"
    # The files that changed since the first try are the ones that go along.
    studio.call(write, here, {"code.txt": "second try\n"})
    studio.call(lose_the_answer)
    studio.ask("POST", f"/moves/{failed['id']}/again")
    assert ended(studio, failed["id"], "failed")["error"] == "no_answer"
    status, said = studio.ask("POST", f"/moves/{failed['id']}/cancel")
    assert (status, said["code"]) == (409, "arrived"), "it cannot be taken back any more"
    # Starting it anew is the same move, which only has to be marked here.
    move = moved(studio, asked)
    assert move["id"] == failed["id"] and laptop.call(listed) == [move["new_session_id"]]
    arrived = laptop.call(seen, move["new_session_id"])
    assert Path(arrived["folder"], "code.txt").read_text() == "second try\n" and arrived["count"] == 1
    assert studio.call(seen, "local_e")["archived"]
    assert not any(path.name == "openprogram-move" for path in (Path(arrived["folder"]) / ".git").iterdir())


def test_the_other_computer_starts_again_and_the_move_goes_on_by_itself(two, tmp_path):
    studio, laptop, other = two
    here, there = str(tmp_path / "work" / "parser"), str(tmp_path / "laptop work" / "parser")
    project = studio.call(make_repository, here)
    studio.call(make_conversation, "local_o", project, ["hello"])
    laptop.call(end_in, "complete")
    status, move = studio.ask("POST", "/moves", {"session_id": "local_o", "machine_id": other, "choice": {"how": "new", "path": there}})
    assert status == 200
    laptop.process.wait(60)
    laptop.start()
    move = ended(studio, move["id"])
    assert laptop.call(listed) == [move["new_session_id"]] and move["archived"]
    # The folder that was complete already is the one it works in, not one that is taken.
    assert Path(laptop.call(seen, move["new_session_id"])["folder"]) == Path(there)
    assert not (Path(there) / ".git" / "openprogram-move").exists()


def test_what_was_being_put_together_is_completed_after_the_start(two, tmp_path):
    studio, laptop, other = two
    here, there = str(tmp_path / "work" / "parser"), str(tmp_path / "laptop work" / "parser")
    project = studio.call(make_repository, here)
    studio.call(make_conversation, "local_p", project, ["hello"])
    studio.call(try_once)
    laptop.call(end_in, "complete")
    asked = {"session_id": "local_p", "machine_id": other, "choice": {"how": "new", "path": there}}
    failed = moved(studio, asked, state="failed")
    laptop.start()
    assert laptop.call(listed) == []
    laptop.call(go_on)
    (arrived,) = laptop.call(listed)
    laptop.call(go_on)
    # The files changed here since: the older ones arrived, so neither conversation is put away.
    studio.call(write, here, {"code.txt": "later\n"})
    studio.ask("POST", f"/moves/{failed['id']}/again")
    move = ended(studio, failed["id"])
    assert (move["new_session_id"], move["archived"], move["files_changed"]) == (arrived, False, True)
    assert laptop.call(listed) == [arrived] and not studio.call(seen, "local_p")["archived"]


@pytest.mark.parametrize("how", ["worktree", "forward"])
def test_an_end_while_a_known_project_gets_the_files_leaves_nothing_twice(two, tmp_path, how):
    studio, laptop, other = two
    here, there = str(tmp_path / "work" / "parser"), str(tmp_path / "laptop work" / "parser")
    project = studio.call(make_repository, here)
    known = laptop.call(make_repository, there, here)
    studio.call(make_conversation, "local_w", project, ["hello"])
    studio.call(write, here, {"code.txt": "uncommitted\n", "new.txt": "new\n"})
    asked = {"session_id": "local_w", "machine_id": other, "choice": {"how": how, "project_id": known}}
    studio.call(try_once)
    laptop.call(end_after, "_lay_out")
    failed = moved(studio, asked, state="failed")
    assert failed["error"] == "no_answer", failed["message"]
    laptop.process.wait(60)
    laptop.start()
    studio.ask("POST", f"/moves/{failed['id']}/again")
    move = ended(studio, failed["id"])
    arrived = laptop.call(seen, move["new_session_id"])
    state = laptop.call(folder_state, arrived["folder"])
    # Both had the same commit, so only the uncommitted files went along.
    assert Path(arrived["folder"], "code.txt").read_text() == "uncommitted\n" and state["status"] == [" M code.txt", "?? new.txt"]
    assert len(laptop.call(worktrees, there)) == (1 if how == "worktree" else 0)
    assert (Path(arrived["folder"]) == Path(there)) is (how == "forward") and laptop.call(listed) == [move["new_session_id"]]


def test_what_was_added_after_a_lost_answer_leaves_both_copies(two):
    studio, laptop, other = two
    studio.call(make_conversation, "local_l", None, ["hello"])
    studio.call(lose_the_answer)
    failed = moved(studio, {"session_id": "local_l", "machine_id": other}, state="failed")
    studio.call(say, "local_l", ["one more thing " * 5000])
    studio.ask("POST", f"/moves/{failed['id']}/again")
    move = ended(studio, failed["id"])
    assert move["archived"] is False and not studio.call(seen, "local_l")["archived"], "the new message is only here"
    assert laptop.call(listed) == [move["new_session_id"]] and laptop.call(seen, move["new_session_id"])["count"] == 1


def test_a_new_try_takes_the_place_of_one_that_failed(two, tmp_path):
    studio, laptop, other = two
    studio.call(make_conversation, "local_n", None, ["hello"])
    asked = {"session_id": "local_n", "machine_id": other}
    studio.call(break_uploads, 1)
    failed = moved(studio, asked, state="failed")
    move = moved(studio, asked)
    states = {row["id"]: row["state"] for row in studio.ask("GET", "")[1]["moves"]}
    assert states == {failed["id"]: "cancelled", move["id"]: "done"} and len(laptop.call(listed)) == 1
    assert laptop.call(leftovers) == [] and studio.call(leftovers) == []


def make_private(session_id: str) -> None:
    _db().create_session(session_id, "main", title="Private chat", private=True)
    say(session_id, ["hush"])
