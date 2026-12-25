"""What each kind of event finds: a folder, a page, a repository, a connected service."""
from __future__ import annotations

import json
import os

import pytest

from openprogram.runtime.scheduler import event_sources as sources
from openprogram.runtime.scheduler.event_sources import SourceError, folder, page, repository, service


@pytest.mark.parametrize("event, wrong", [
    ({"kind": "fire"}, "kind"), ({"kind": "mail"}, "account"), ({"kind": "folder", "path": "relative"}, "full path"),
    ({"kind": "page", "url": "ftp://x"}, "web page"), ({"kind": "repository", "repository": "just-a-name"}, "owner/name"),
    ({"kind": "calendar", "account": "a", "minutes_before": 5000}, "minutes_before"),
    ({"kind": "chat", "url": "x"}, "no field"), ({"kind": "chat", "most_runs": 0}, "most_runs"),
    ({"kind": "repository", "repository": "a/b", "events": ["stars"]}, "events"),
    ({"kind": "mail", "account": "a", "from": "a\nb"}, "one line"),
])
def test_a_wrong_event_is_refused_with_its_field(event, wrong):
    with pytest.raises(ValueError, match=wrong):
        sources.normalized(event)


def test_an_event_is_kept_without_empty_fields_and_with_whole_addresses():
    assert sources.normalized({"kind": "page", "url": "example.com/news", "contains": " "}) == {
        "kind": "page", "url": "https://example.com/news"}
    assert sources.normalized({"kind": "repository", "repository": "https://github.com/a/b/issues", "events": "push"}) == {
        "kind": "repository", "repository": "a/b", "events": ["push"]}
    assert repository.normalized("git@gitlab.example.com:group/sub/name.git") == "https://gitlab.example.com/group/sub/name"


def test_changing_the_filter_does_not_begin_anew():
    mail = {"kind": "mail", "account": "a", "from": "boss"}
    assert sources.looked_at(mail) == sources.looked_at({**mail, "from": "other", "most_runs": 3})
    assert sources.looked_at(mail) != sources.looked_at({**mail, "account": "b"})


def test_filters_are_alternatives_in_either_comma():
    assert sources.fits("invoice，Rechnung", "Ihre RECHNUNG") and not sources.fits("invoice", "receipt") and sources.fits("", "x")


def test_a_new_file_is_found_and_a_growing_one_waits(tmp_path, monkeypatch):
    event = sources.normalized({"kind": "folder", "path": str(tmp_path), "pattern": "*.pdf"})
    (tmp_path / "old.pdf").write_text("x")
    growing = tmp_path / "big.pdf"
    monkeypatch.setattr(folder.time, "sleep", lambda _s: growing.write_text("more " * 9) if growing.exists() else None)
    first = folder.check(event, None, 0)
    assert not first.items and "1 files" in first.note[0]
    for name in ("new.pdf", "note.txt", "part.pdf.crdownload", "~$new.pdf"):
        (tmp_path / name).write_text("x")
    growing.write_text("x")
    second = folder.check(event, first.seen, 0)
    assert [item.title for item in second.items] == ["new.pdf"]
    assert [row[0] for row in second.passed_over] == ["note.txt"]
    monkeypatch.setattr(folder.time, "sleep", lambda _s: None)
    third = folder.check(event, second.seen, 0)
    assert [item.title for item in third.items] == ["big.pdf"] and str(tmp_path) in third.items[0].text


@pytest.fixture
def watched(tmp_path, monkeypatch):
    """A folder with one file and its baseline."""
    monkeypatch.setattr(folder.time, "sleep", lambda _s: None)
    (tmp_path / "old.pdf").write_text("old")
    event = sources.normalized({"kind": "folder", "path": f'"{tmp_path}"', "subfolders": True})
    return tmp_path, event, folder.check(event, None, 0).seen


def _titles(reading):
    return [item.title for item in reading.items]


def test_a_copy_with_an_old_date_counts_and_a_new_name_does_not(watched):
    root, event, seen = watched
    (root / "copy.pdf").write_text("x")
    os.utime(root / "copy.pdf", (1e9, 1e9) if os.name != "nt" else (-1e9, -1e9))
    (root / "old.pdf").rename(root / "Invoice 2026.pdf")
    second = folder.check(event, seen, 2e9)
    assert _titles(second) == ["copy.pdf"] and second.items[0].at is None and not second.passed_over
    assert not folder.check(event, second.seen, 2e9).items
    # A name that fits only now is new to the task.
    (root / "copy.pdf").rename(root / "copy.txt")
    assert _titles(folder.check({**event, "pattern": "*.txt"}, second.seen, 2e9)) == ["copy.txt"]


def test_a_file_that_comes_back_counts_again(watched):
    root, event, seen = watched
    (root / "old.pdf").rename(root.parent / "aside.pdf")
    away = folder.check(event, seen, 0)
    (root.parent / "aside.pdf").rename(root / "old.pdf")
    [item] = folder.check(event, away.seen, 0).items
    assert item.again and folder.path_of(event, item.key)[0] == str(root / "old.pdf")


def test_a_file_a_program_has_only_reserved_waits(watched):
    root, event, seen = watched
    now = (root / "old.pdf").stat().st_mtime
    (root / "empty.txt").touch()
    (root / "film.mp4").write_text("begun")
    (root / "film.mp4.part").write_text("x")
    waiting = folder.check(event, seen, now)
    assert not waiting.items
    (root / "film.mp4.part").unlink()
    assert sorted(_titles(folder.check(event, waiting.seen, now + 700))) == ["empty.txt", "film.mp4"]


def test_files_that_cannot_be_read_for_a_while_are_not_new_afterwards(watched, monkeypatch):
    root, event, _seen = watched
    (root / "sub").mkdir()
    (root / "sub" / "a.pdf").write_text("a")
    seen = folder.check(event, None, 0).seen
    real = os.scandir

    def scandir(path):
        if str(path).endswith("sub"):
            raise PermissionError(13, "no")
        return real(path)

    monkeypatch.setattr(folder.os, "scandir", scandir)
    denied = folder.check(event, seen, 0)
    monkeypatch.setattr(folder.os, "scandir", real)
    assert not denied.items and not folder.check(event, denied.seen, 0).items
    # The same path on another drive, as when one is unplugged: a baseline of its own, and the first one is kept.
    elsewhere = {"disks": {"another": seen["disks"][next(iter(seen["disks"]))]}}
    moved = folder.check(event, elsewhere, 0)
    assert not moved.items and moved.begun_again and set(moved.seen["disks"]) > {"another"}


def test_text_that_no_file_can_hold_is_made_writable():
    assert sources.one_line("a\udc80b\0") == "a?b" and sources.cut("x\ud83d", 9) == "x?"


def test_a_folder_that_is_gone_says_so(tmp_path):
    with pytest.raises(SourceError, match="not there"):
        folder.check({"kind": "folder", "path": str(tmp_path / "gone")}, None, 0)


def _page(monkeypatch, body, kind="text/html; charset=utf-8"):
    monkeypatch.setattr(page, "fetch", lambda url, accept: (kind, body.encode(), url))


LONG = "A page with enough text to be read without a browser."


def test_only_a_change_of_the_text_counts(monkeypatch):
    event = sources.normalized({"kind": "page", "url": "https://example.com"})
    html = "<html><title>News</title><script>var a=1</script><p>{0}</p><p>{1}</p></html>"
    _page(monkeypatch, html.format(LONG, "Price 10"))
    first = page.check(event, None, 0)
    assert not first.items
    _page(monkeypatch, html.replace("a=1", "a=2").format(LONG, "Price 10"))
    second = page.check(event, first.seen, 0)
    assert not second.items
    _page(monkeypatch, html.format(LONG, "Price 12"))
    changed = page.check(event, second.seen, 0).items
    assert len(changed) == 1 and "-Price 10" in changed[0].text and "+Price 12" in changed[0].text
    third = page.check(event, second.seen, 0)
    _page(monkeypatch, html.format(LONG, "Price 10"))
    fourth = page.check(event, third.seen, 0)
    _page(monkeypatch, html.format(LONG, "Price 12"))
    [again] = page.check(event, fourth.seen, 0).items
    assert again.key != third.items[0].key  # the same text as before is another change
    kept_out = page.check({**event, "contains": "sold out"}, second.seen, 0)
    assert not kept_out.items and "sold out" in kept_out.passed_over[0][1]


def test_a_page_without_text_or_a_file_is_refused(monkeypatch):
    event = sources.normalized({"kind": "page", "url": "https://example.com"})
    _page(monkeypatch, "<html><div id=root></div></html>")
    with pytest.raises(SourceError, match="only in a browser"):
        page.check(event, None, 0)
    _page(monkeypatch, "x", kind="application/zip")
    with pytest.raises(SourceError, match="leads to a file"):
        page.check(event, None, 0)


def test_new_issues_of_a_repository(monkeypatch):
    rows = [{"number": 1, "title": "Crash", "user": {"login": "ann"}, "html_url": "u", "created_at": "2026-01-01T00:00:00Z", "body": "b"}]
    monkeypatch.setattr(repository, "_token", lambda event: "")
    monkeypatch.setattr(repository, "_gh", lambda path: list(rows))
    event = sources.normalized({"kind": "repository", "repository": "a/b", "events": ["issue"], "contains": "crash"})
    first = repository.check(event, None, 0)
    assert not first.items
    rows.insert(0, {**rows[0], "number": 3, "title": "Question"})
    rows.insert(0, {**rows[0], "number": 4, "title": "Crash again", "pull_request": {}})
    rows.insert(0, {**rows[1], "number": 2, "title": "Another crash"})
    second = repository.check(event, first.seen, 0)
    assert [item.title for item in second.items] == ["New issue: #2 Another crash"]
    assert "Question" in second.passed_over[0][0]


def _failed(number):
    return {"id": number, "run_attempt": 1, "name": f"run {number}", "head_branch": "main", "updated_at": "2026-01-01T00:00:00Z"}


def test_an_older_entry_that_moves_up_is_not_new(monkeypatch):
    rows = [_failed(number) for number in range(100, 40, -1)]

    def answer(path):
        page = 2 if "page=2" in path.replace("per_page", "") else 1
        asked.append(page)
        return {"workflow_runs": rows[(page - 1) * 30:page * 30]}

    asked = []
    monkeypatch.setattr(repository, "_token", lambda event: "")
    monkeypatch.setattr(repository, "_gh", answer)
    event = sources.normalized({"kind": "repository", "repository": "a/b", "events": ["failed_run"]})
    first = repository.check(event, None, 0)
    del rows[3]  # repeated with success: it leaves the list, and the 31st moves up
    second = repository.check(event, first.seen, 0)
    assert not second.items and not second.passed_over and asked == [1, 1]
    rows[:0] = [_failed(number) for number in range(145, 100, -1)]  # more than a page since the last look
    third = repository.check(event, second.seen, 0)
    assert len(third.items) == 45 and asked[2:] == [1, 2] and not repository.check(event, third.seen, 0).items


def test_a_commit_counts_when_it_is_pushed_and_a_moved_repository_says_so(monkeypatch):
    rows = [{"sha": "a", "commit": {"message": "one", "committer": {"date": "2020-01-01T00:00:00Z"}}}]
    monkeypatch.setattr(repository, "_token", lambda event: "")
    monkeypatch.setattr(repository, "_gh", lambda path: list(rows))
    event = sources.normalized({"kind": "repository", "repository": "a/b", "events": ["push"]})
    first = repository.check(event, None, 0)
    rows.insert(0, {**rows[0], "sha": "b"})
    assert [item.at for item in repository.check(event, first.seen, 0).items] == [None]
    assert "new name" in repository._refused(301, "GitHub", True).en


def test_a_token_goes_only_to_its_server(monkeypatch):
    from openprogram.state import event_accounts

    monkeypatch.setattr(event_accounts, "with_secret", lambda _id: {
        "kind": "repository", "host": "https://gitlab.example.com", "secret": "t"})
    with pytest.raises(SourceError, match="not for https://gitlab.com"):
        repository._token({"repository": "https://gitlab.com/a/b", "account": "x"})


# --- a connected service ----------------------------------------------------

@pytest.fixture
def server(monkeypatch):
    from openprogram.models.gateway.mcp import port

    state = {"answer": [], "calls": [], "error": False}
    tools = [{"name": "list_messages", "inputSchema": {"properties": {"q": {"type": "string"}}}},
             {"name": "send_message"}, {"name": "delete_event", "annotations": {"readOnlyHint": False}},
             {"name": "agenda", "annotations": {"readOnlyHint": True},
              "inputSchema": {"properties": {"timeMin": {"type": "string"}, "timeMax": {"type": "string"}}}}]

    async def call(name, tool, arguments):
        state["calls"].append((name, tool, arguments))
        return {"content": [{"type": "text", "text": json.dumps(state["answer"]) if not state["error"] else "no permission"}],
                "isError": state["error"]}

    monkeypatch.setattr(port, "hub_servers", lambda: [{"name": "post", "title": "Post", "tools": tools}])
    monkeypatch.setattr(port, "call_tool", call)
    return state


def test_only_tools_that_read_are_offered_the_fitting_ones_first(server):
    [mail] = service.services("mail")
    assert [tool["name"] for tool in mail["tools"]] == ["list_messages", "agenda"]
    assert mail["tools"][0]["arguments"] == {"q": "in:inbox newer_than:2d"}
    [calendar] = service.services("calendar")
    assert calendar["tools"][0]["arguments"] == {"timeMin": "{now}", "timeMax": "{now+48h}"}


@pytest.mark.parametrize("name, says", [("listMessages", True), ("gmail.search", True), ("budget", False), ("getaway_book", False),
                                        ("send_message", False), ("GET_ISSUE", True), ("get_or_create_event", False)])
def test_a_reading_name(name, says):
    assert service.reads({"name": name}) is says


def _event(kind="mail", **fields):
    return sources.normalized({"kind": kind, "service": {"server": "post", "tool": "list_messages"}, **fields})


def test_new_mail_of_a_service(server):
    server["answer"] = {"messages": [{"id": "1", "subject": "Hi", "from": {"email": "ann@example.com"}}]}
    event = _event(**{"from": "bob"})
    first = service.check(event, None, 0)
    assert not first.items
    server["answer"]["messages"] = [{"id": "3", "subject": "C", "from": "bob@example.com"},
                                    {"id": "2", "subject": "B", "from": "ann@example.com"}, *server["answer"]["messages"]]
    second = service.check(event, first.seen, 0)
    assert [item.title for item in second.items] == ["C — bob@example.com"] and len(second.passed_over) == 1
    assert not service.check(event, second.seen, 0).items


def test_a_service_that_says_in_words_that_there_is_nothing(server):
    event = _event()
    server["answer"] = "No messages found."
    first = service.check(event, None, 0)
    server["answer"] = [{"id": "1", "subject": "Hi"}]
    second = service.check(event, first.seen, 0)
    assert [item.title for item in second.items] == ["Hi"]
    server["answer"] = "No messages found."
    third = service.check(event, second.seen, 0)
    server["answer"] = [{"id": "1", "subject": "Hi"}, {"id": "2", "subject": "Ho"}]
    assert not third.items and [item.title for item in service.check(event, third.seen, 0).items] == ["Ho"]


def test_an_answer_that_is_only_text_keeps_to_the_whole_filter(server):
    server["answer"] = "Inbox"
    event = _event(**{"from": "boss", "subject": "invoice"})
    first = service.check(event, None, 0)
    server["answer"] = "Inbox\nInvoice 7 from ann@example.com"
    second = service.check(event, first.seen, 0)
    assert not second.items and "boss" in second.passed_over[0][1]
    server["answer"] += "\nInvoice 8 from boss@example.com"
    assert len(service.check(event, second.seen, 0).items) == 1


def test_a_service_that_refuses_or_is_gone_says_so(server):
    server["error"] = True
    with pytest.raises(SourceError, match="no permission"):
        service.check(_event(), None, 0)
    with pytest.raises(SourceError, match="not connected"):
        service.check(sources.normalized({"kind": "service", "service": {"server": "gone", "tool": "x"}}), None, 0)
    with pytest.raises(SourceError, match="can change something"):
        service.check(sources.normalized({"kind": "service", "service": {"server": "post", "tool": "send_message"}}), None, 0)
    assert not [call for call in server["calls"] if call[1] == "send_message"]


def test_entries_of_a_calendar_service_and_times_in_arguments(server):
    server["answer"] = {"items": [{"id": "e", "summary": "Review", "start": {"dateTime": "2026-01-05T10:00:00Z"},
                                   "end": {"dateTime": "2026-01-05T11:00:00Z"}, "location": "Room"},
                                  {"id": "d", "summary": "Holiday", "start": {"date": "2026-01-06"}}]}
    event = sources.normalized({"kind": "calendar", "minutes_before": 5, "service": {
        "server": "post", "tool": "agenda", "arguments": {"timeMin": "{now}", "timeMax": "{today+2d}"}}})
    found = service.calendar_entries(event, 0, 4e9)
    assert [(entry.title, entry.all_day, entry.place) for entry in found] == [("Review", False, "Room"), ("Holiday", True, "")]
    sent = server["calls"][0][2]
    assert "T" in sent["timeMin"] and len(sent["timeMax"]) == 10 and "{" not in "".join(sent.values())


def test_what_an_event_is_in_words():
    assert sources.told({"kind": "mail", "from": "boss"}) == "new mail arrives (boss)"
    assert sources.told({"kind": "folder", "path": os.sep}, zh=True).endswith("中出现新文件")


@pytest.mark.parametrize("sender, fits", [
    ("Boss <boss@corp.com>", True),
    ({"emailAddress": {"name": "Boss", "address": "Boss@Corp.com"}}, True),
    ([{"name": "Boss", "email": "boss@corp.com"}], True),
    ('"boss@corp.com" <x@evil.example>', False),
    ("boss@corp.com <x@evil.example>", False),
    ("boss@corp.com, <x@evil.example>", False),
    ("boss@corp.com.evil.example", False),
    ({"name": "boss@corp.com", "address": "x@evil.example"}, False),
    (None, False),
])
@pytest.mark.parametrize("wanted", ["boss@corp.com", "@corp.com", "other@corp.com, Boss <boss@corp.com>"])
def test_an_address_of_a_service_is_the_real_one(sender, fits, wanted):
    row = {"id": "1", "subject": "from boss@corp.com", "from": sender}
    assert (service._wrong(_event(**{"from": wanted}), row) is None) is fits


def test_lines_of_text_do_not_say_which_address_is_the_sender():
    line = "Invoice 8 from boss@corp.com"
    assert service._wrong_text(_event(**{"from": "boss@corp.com"}), line) and not service._wrong_text(_event(**{"from": "boss"}), line)
