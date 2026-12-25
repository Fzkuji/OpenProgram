"""Reading the sources of a collection, bringing its index up to them, and searching it.

Design: docs/reference/design/context/knowledge-collections.html.
"""
from __future__ import annotations

import os
import time

import pytest

from openprogram.programs.tools.knowledge.collections import pictures, reading, search_knowledge, updating
from openprogram.state.knowledge import collections as store
from openprogram.state.knowledge.index import KnowledgeIndex
from openprogram.state.knowledge.search import search
from tests.unit.programs.tools.test_office_files import workbook


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(root))
    return root


@pytest.fixture
def docs(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    return folder


@pytest.fixture
def collection(docs):
    item = store.create("Handbook")
    return store.add_sources(item.id, [str(docs)])[0]


def _pdf(pages):
    """A PDF file with one line of text on each page."""
    objects = [b"<</Type/Catalog/Pages 2 0 R>>",
               b"<</Type/Pages/Count %d/Kids[%s]>>" % (len(pages), b" ".join(b"%d 0 R" % (4 + 2 * at) for at in range(len(pages)))),
               b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    for at, text in enumerate(pages):
        content = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % text.encode()
        objects += [b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 3 0 R>>>>/Contents %d 0 R>>" % (5 + 2 * at),
                    b"<</Length %d>>stream\n%s\nendstream" % (len(content), content)]
    data, places = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        places.append(len(data))
        data += b"%d 0 obj" % number + body + b"endobj\n"
    table = b"".join(b"%010d 00000 n \n" % place for place in places)
    return (data + b"xref\n0 %d\n0000000000 65535 f \n%s" % (len(objects) + 1, table)
            + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, len(data)))


def _index(item):
    return KnowledgeIndex.at(store.folder_of(item.id))


def _found(item, query, **options):
    return [(os.path.basename(hit.path), hit.place) for hit in search([store.get(item.id)], query, **options)]


def _states(item):
    return {os.path.basename(row["path"]): row["state"] for row in _index(item).documents()["documents"]}


# -- dividing ----------------------------------------------------------------


def test_a_markdown_passage_ends_at_a_heading_and_names_the_headings_above_it():
    text = "# A\nintro\n## B\nfirst\n```\n# no heading\n```\n# C\nlast"
    passages = list(reading.divided(enumerate(text.split("\n"), 1), markdown=True))
    assert [(one.heading, one.place) for one in passages] == [
        ("A", {"line": 1, "end_line": 2}), ("A › B", {"line": 3, "end_line": 7}), ("C", {"line": 8, "end_line": 9})]


def test_a_long_line_is_cut_behind_a_sentence_and_nothing_is_lost():
    text = "这是一个句子。" * 500
    pieces = [one.content for one in reading.divided([(1, text)])]
    assert len(pieces) > 1 and "".join(pieces) == text
    assert all(piece.endswith("。") for piece in pieces)


def test_a_sheet_is_divided_by_rows_that_keep_their_header(docs):
    rows = "".join(f'<row r="{number}"><c r="A{number}" t="inlineStr"><is><t>thing {number}</t></is></c>'
                   f'<c r="B{number}"><v>{number}</v></c></row>' for number in range(2, 400))
    header = "".join(f'<c r="{column}1" t="inlineStr"><is><t>{name}</t></is></c>' for column, name in (("A", "Item"), ("B", "Price")))
    path = workbook(docs, {"Costs": f'<row r="1">{header}</row>{rows}'})
    found = reading.read_file(str(path), path.stat().st_size)
    assert found.passages[0].place["sheet"] == "Costs" and found.passages[0].place["row"] == 1
    assert found.passages[1].content.startswith("Item\tPrice\n") and found.passages[1].place["row"] > 2


def test_a_pdf_is_divided_by_pages_and_joins_what_its_lines_cut(docs):
    path = docs / "report.pdf"
    path.write_bytes(_pdf(["First page about Leipzig", "Second page about Dresden"]))
    found = reading.read_file(str(path), path.stat().st_size)
    assert [(one.place, one.content) for one in found.passages] == [
        ({"page": 1}, "First page about Leipzig"), ({"page": 2}, "Second page about Dresden")]
    assert reading.page_text("a ware-\nhouse\n仓库搬到\n莱比锡") == "a warehouse\n仓库搬到莱比锡"


# -- updating ----------------------------------------------------------------


def test_only_what_changed_is_read_again_and_what_went_is_dropped(docs, collection):
    (docs / "a.md").write_text("The warehouse is in Leipzig.", encoding="utf-8")
    (docs / "b.txt").write_text("Apples and pears.", encoding="utf-8")
    assert updating.update(collection.id) == {"read": 2, "failed": 0, "gone": 0}
    assert updating.update(collection.id) == {"read": 0, "failed": 0, "gone": 0}
    (docs / "a.md").write_text("The warehouse moved to Dresden.", encoding="utf-8")
    (docs / "b.txt").unlink()
    assert updating.update(collection.id) == {"read": 1, "failed": 0, "gone": 1}
    assert _found(collection, "Leipzig") == [] and _found(collection, "pears") == []
    assert _found(collection, "Dresden") == [("a.md", {"line": 1, "end_line": 1})]


def test_a_folder_that_cannot_be_reached_keeps_its_passages(docs, collection, tmp_path):
    (docs / "a.md").write_text("The warehouse is in Leipzig.", encoding="utf-8")
    updating.update(collection.id)
    docs.rename(tmp_path / "elsewhere")
    assert updating.update(collection.id) == {"read": 0, "failed": 0, "gone": 0}
    (source,) = _index(collection).summary()["sources"].values()
    assert source["state"] == "missing" and "not there" in source["reason"]
    assert _found(collection, "Leipzig")
    (tmp_path / "elsewhere").rename(docs)
    updating.update(collection.id)
    assert _index(collection).summary()["sources"][store.get(collection.id).sources[0].id]["state"] == "ready"


def test_a_folder_left_empty_by_its_drive_keeps_its_passages_until_the_person_updates(docs, collection):
    (docs / "a.md").write_text("The warehouse is in Leipzig.", encoding="utf-8")
    updating.update(collection.id)
    (docs / "a.md").unlink()
    assert updating.update(collection.id)["gone"] == 0 and _found(collection, "Leipzig")
    (source,) = _index(collection).summary()["sources"].values()
    assert (source["state"], source["reason"]) == ("missing", updating.EMPTY_FOLDER)
    assert updating.update(collection.id, every=True)["gone"] == 1 and _found(collection, "Leipzig") == []


def test_files_below_a_folder_that_cannot_be_listed_are_kept(docs, collection, monkeypatch):
    from openprogram.state.files.search_scope import SearchScope

    for name in ("open", "closed"):
        (docs / name).mkdir()
        (docs / name / f"{name}.md").write_text(f"The {name} warehouse", encoding="utf-8")
    updating.update(collection.id)
    monkeypatch.setattr(SearchScope, "rg_files", lambda *_args: ["open/open.md"])
    real = os.scandir

    def refusing(path):
        if os.path.basename(str(path)) == "closed":
            raise PermissionError(13, "denied")
        return real(path)
    monkeypatch.setattr(updating.os, "scandir", refusing)
    assert updating.update(collection.id)["gone"] == 0
    monkeypatch.setattr(updating.os, "scandir", real)
    assert updating.update(collection.id)["gone"] == 1


def test_a_file_that_cannot_be_read_says_why_and_is_tried_again_only_when_asked(docs, collection, monkeypatch):
    (docs / "bad.pdf").write_bytes(b"%PDF-1.4 nothing")
    (docs / "binary.unknown").write_bytes(b"\0\1\2" * 50)
    (docs / "empty.txt").write_text("  \n", encoding="utf-8")
    (docs / "photo.png").write_bytes(b"png")
    (docs / ".env").write_text("KEY=1", encoding="utf-8")
    assert updating.update(collection.id) == {"read": 1, "failed": 2, "gone": 0}
    assert _states(collection) == {"bad.pdf": "damaged", "binary.unknown": "damaged", "empty.txt": "empty"}
    (source,) = _index(collection).summary()["sources"].values()
    assert source["left_out"] == 2
    assert updating.update(collection.id)["failed"] == 0
    assert updating.update(collection.id, every=True)["failed"] == 2


@pytest.mark.parametrize("facts", [{"st_flags": 0x40000000}, {"st_file_attributes": 0x400000}, {"st_file_attributes": 0x1000}])
def test_a_folders_file_that_is_only_in_the_cloud_is_not_opened(docs, collection, monkeypatch, facts):
    """macOS and Windows would download it. The first is iCloud's mark, the others are those of Windows."""
    from types import SimpleNamespace

    (docs / "away.md").write_text("The archive", encoding="utf-8")
    (docs / "here.md").write_text("The archive", encoding="utf-8")
    real = os.stat

    def marked(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if not str(path).endswith("away.md"):
            return info
        return SimpleNamespace(**{name: getattr(info, name) for name in dir(info) if name.startswith("st_")} | facts)
    monkeypatch.setattr(updating.os, "stat", marked)
    read, opened = reading.read_file, []
    monkeypatch.setattr(reading, "read_file", lambda path, *rest: opened.append(os.path.basename(path)) or read(path, *rest))
    updating.update(collection.id)
    assert _states(collection) == {"away.md": "away", "here.md": "ready"} and opened == ["here.md"]


def test_a_file_with_keys_or_passwords_is_left_out_of_a_folder_by_its_name():
    secret = """.env .env.local prod.env id_rsa id_ed25519.pub server.pem credentials credentials.json aws-credentials.json
        service-account.json service_account_prod.json client_secret_12.json secrets.yaml app.secrets.toml .git-credentials
        .htpasswd kubeconfig prod.kubeconfig auth.json token.txt passwords.txt .netrc .npmrc""".split()
    ordinary = """.env.example environment.md authors.json auth.md accounts.json tokenizer.txt trade-secrets.docx password-policy.pdf
        book.asc keys.md""".split()
    assert [name for name in secret if not reading.is_left_out(name)] == []
    assert [name for name in ordinary if reading.is_left_out(name)] == []


def test_a_file_that_is_too_large_is_not_opened(docs, collection, monkeypatch):
    (docs / "large.txt").write_text("word " * 100, encoding="utf-8")
    monkeypatch.setattr(reading, "MOST_TEXT", 100)
    updating.update(collection.id)
    assert _states(collection) == {"large.txt": "too_large"}


def test_a_document_that_ended_the_reader_twice_is_left_out(docs, collection):
    (docs / "a.md").write_text("fine", encoding="utf-8")
    (docs / "b.md").write_text("breaks", encoding="utf-8")
    updating.update(collection.id, starting=lambda path: path is None or not str(path).endswith("b.md"))
    assert _states(collection) == {"a.md": "ready", "b.md": "crashed"}


def test_a_file_that_is_also_in_a_folder_is_there_once(docs, collection):
    (docs / "a.md").write_text("The warehouse", encoding="utf-8")
    _item, (single,) = store.add_sources(collection.id, [str(docs / "a.md")])
    updating.update(collection.id)
    (row,) = _index(collection).documents()["documents"]
    assert row["source"] == single.id
    store.remove_source(collection.id, single.id)
    updating.update(collection.id)
    (row,) = _index(collection).documents()["documents"]
    assert row["source"] == collection.sources[0].id and _found(collection, "warehouse")


def test_a_web_page_is_kept_when_its_server_stops_answering(collection, monkeypatch):
    item, (page,) = store.add_sources(collection.id, ["https://example.com/rules"])
    pages = [("Rules", "# Rules\n\nNo running in the corridor.")]
    monkeypatch.setattr(reading, "fetch_page", lambda _address: pages[0])
    assert updating.update(item.id)["read"] == 1
    assert store.get(item.id).source(page.id).title == "Rules"
    # Within a day it is not asked for again, unless the person asks.
    monkeypatch.setattr(reading, "fetch_page", lambda _address: pytest.fail("fetched"))
    updating.update(item.id)

    def down(_address):
        raise reading.CannotRead("unreachable", "the server does not answer in time")
    monkeypatch.setattr(reading, "fetch_page", down)
    assert updating.update(item.id, every=True) == {"read": 0, "failed": 1, "gone": 0}
    assert _index(item).summary()["sources"][page.id]["state"] == "failed"
    assert _found(item, "corridor")
    # The index is made again from the kept text, also while the server is down.
    _index(item).drop(["https://example.com/rules"])
    updating.update(item.id, every=True)
    assert _found(item, "corridor")


def test_a_note_is_searched_by_its_title_and_text(collection):
    _item, note = store.add_note(collection.id, "It opens at nine.", title="Badge office")
    updating.update(collection.id)
    (hit,) = search([store.get(collection.id)], "badge nine")
    assert (hit.source, hit.title) == (note.id, "Badge office")


def test_a_source_that_was_taken_out_is_gone_from_the_index_file(docs, collection):
    (docs / "a.md").write_text("Rumpelstilzchen", encoding="utf-8")
    updating.update(collection.id)
    store.remove_source(collection.id, collection.sources[0].id)
    updating.update(collection.id)
    assert _index(collection).summary()["documents"] == 0
    from openprogram.state.store.record.database import close_below
    folder = store.folder_of(collection.id)
    close_below(folder)
    assert all(b"Rumpelstilzchen" not in path.read_bytes() for path in folder.glob("knowledge-index*"))


def test_an_update_that_was_cut_off_goes_on_with_the_rest(docs, collection, monkeypatch):
    for number in range(6):
        (docs / f"{number}.txt").write_text(f"document number {number}", encoding="utf-8")
    monkeypatch.setattr(updating, "_BATCH", 1)
    real, seen = reading.read_file, []

    def read(path, *rest):
        if len(seen) == 3:
            raise KeyboardInterrupt
        seen.append(path)
        return real(path, *rest)
    monkeypatch.setattr(reading, "read_file", read)
    with pytest.raises(KeyboardInterrupt):
        updating.update(collection.id)
    assert _index(collection).summary()["begun"] is True and _index(collection).summary()["documents"] == 3
    monkeypatch.setattr(reading, "read_file", real)
    assert updating.update(collection.id)["read"] == 3
    assert _index(collection).summary()["begun"] is False


def test_one_line_of_many_megabytes_is_divided_quickly():
    text = '{"a":"泵 12, yy"},' * 200_000
    begun = time.process_time()
    pieces = list(reading._cut(text))
    assert "".join(pieces) == text and time.process_time() - begun < 5


# -- pictures ----------------------------------------------------------------


def _scan(path, pages=3):
    """A PDF whose pages are pictures."""
    from PIL import Image

    page = Image.new("L", (600, 800), 255)
    page.save(path, "PDF", save_all=True, append_images=[page] * (pages - 1))
    return path


def test_the_pages_of_a_scanned_pdf_are_recognized(docs, collection, monkeypatch):
    _scan(docs / "scan.pdf", 10)
    asked = []
    monkeypatch.setattr(pictures, "texts", lambda found, _alive: asked.append(len(found)) or [
        f"The warehouse {sum(asked) - len(found) + at}" for at in range(1, len(found) + 1)])
    assert updating.update(collection.id)["read"] == 1
    assert asked == [8, 2] and _found(collection, "warehouse 9")[0] == ("scan.pdf", {"page": 9})
    said = []
    reading.read_file(str(docs / "scan.pdf"), 1, lambda **facts: said.append(facts))
    assert {"page": 10, "pages": 10} in said


def test_a_scan_without_a_recognizer_says_so_and_is_tried_again_when_asked(docs, collection, monkeypatch):
    _scan(docs / "scan.pdf")

    def none(*_args):
        raise pictures.NoRecognizer
    monkeypatch.setattr(pictures, "texts", none)
    assert updating.update(collection.id)["failed"] == 1
    (row,) = _index(collection).documents()["documents"]
    assert row["state"] == "needs_program" and row["reason"].startswith("3 of its 3 pages are pictures without text: ")
    monkeypatch.setattr(pictures, "texts", lambda found, _alive: ["Leipzig"] * len(found))
    assert updating.update(collection.id) == {"read": 0, "failed": 0, "gone": 0}
    updating.update(collection.id, every=True)
    assert _found(collection, "Leipzig")


def test_a_picture_is_read_when_it_is_added_by_itself(docs, collection, monkeypatch):
    from PIL import Image

    Image.new("L", (300, 300), 255).save(docs / "board.png")
    monkeypatch.setattr(pictures, "texts", lambda found, _alive: ["Meet in Leipzig"] * len(found))
    updating.update(collection.id)
    assert _states(collection) == {}
    store.add_sources(collection.id, [str(docs / "board.png")])
    updating.update(collection.id)
    assert _found(collection, "Leipzig") == [("board.png", {})]


def test_recognized_words_at_one_height_are_one_line():
    from types import SimpleNamespace as Box

    boxes = [Box(text="right", x=200, y=12, height=20), Box(text="below", x=0, y=60, height=40), Box(text="left", x=0, y=10, height=20)]
    assert pictures._in_rows(boxes) == "left right\nbelow"


# -- web pages ---------------------------------------------------------------


def test_a_public_page_cannot_lead_the_fetch_into_the_own_network(monkeypatch):
    from openprogram.host.security.url_policy import URLPolicyError
    from openprogram.programs.tools.web import web_fetch

    asked = []

    def fetch(blocked):
        def run(_url, _timeout, owner):
            asked.append(owner)
            if not owner:
                raise URLPolicyError("NON_GLOBAL_ADDRESS", blocked)
            return "http://nas.local/a", "text/plain", b"Rules of the house", False
        return run
    monkeypatch.setattr(web_fetch, "_fetch_with_cf_fallback", fetch("http://192.168.1.1"))
    with pytest.raises(reading.CannotRead) as refused:
        reading.fetch_page("https://example.com/a")
    assert refused.value.code == "denied" and asked == [False]
    # An address of the own network that the person named is fetched.
    monkeypatch.setattr(web_fetch, "_fetch_with_cf_fallback", fetch("http://nas.local"))
    assert reading.fetch_page("http://NAS.local/a")[1] == "Rules of the house" and asked == [False, False, True]


# -- searching ---------------------------------------------------------------


def test_a_source_that_was_taken_out_is_not_found_before_the_next_update(collection):
    _item, note = store.add_note(collection.id, "The lift is broken")
    updating.update(collection.id)
    assert _found(collection, "lift")
    store.remove_source(collection.id, note.id)
    assert _found(collection, "lift") == []


def test_a_passage_with_all_words_comes_before_one_that_repeats_one(docs, collection):
    (docs / "all.txt").write_text("Annual leave is fifteen days a year.", encoding="utf-8")
    (docs / "one.txt").write_text("leave leave leave leave the room", encoding="utf-8")
    (docs / "none.txt").write_text("Nothing of this.", encoding="utf-8")
    updating.update(collection.id)
    assert [name for name, _place in _found(collection, "annual leave days")] == ["all.txt", "one.txt"]


def test_chinese_is_found_without_spaces(docs, collection):
    (docs / "休假.md").write_text("# 休假制度\n\n员工每年享有十五天带薪年假。\n\n# 病假\n\n病假需要医院证明。", encoding="utf-8")
    (docs / "食堂.md").write_text("食堂中午十一点开门。", encoding="utf-8")
    updating.update(collection.id)
    assert _found(collection, "带薪年假有几天")[0] == ("休假.md", {"line": 1, "end_line": 3})
    assert _found(collection, "食堂几点开门")[0][0] == "食堂.md"


def test_several_documents_come_before_many_passages_of_one(docs, collection):
    (docs / "long.md").write_text("\n".join(f"# Part {n}\n\nbudget {n}" for n in range(20)), encoding="utf-8")
    (docs / "short.md").write_text("The budget, among many other words that make this passage a weaker one than those.",
                                   encoding="utf-8")
    updating.update(collection.id)
    assert "short.md" in [name for name, _place in _found(collection, "budget", limit=4)]


# -- the tool ----------------------------------------------------------------


def test_the_answer_links_to_the_place_and_says_when_a_file_changed(docs, collection):
    path = docs / "leave (new) 100%.md"
    path.write_text("Annual leave is fifteen days.", encoding="utf-8")
    updating.update(collection.id)
    item = store.get(collection.id)
    text = search_knowledge.answer([item], "annual leave")
    assert "leave%20%28new%29%20100%25.md#L1)" in text and "has changed" not in text
    path.write_text("Annual leave is sixteen days now.", encoding="utf-8")
    assert "it has changed since it was read" in search_knowledge.answer([item], "annual leave")
    path.unlink()
    assert "cannot be reached now" in search_knowledge.answer([item], "annual leave")


@pytest.mark.parametrize(("place", "text", "fragment"), [
    ({"page": 12}, "page 12", "#page=12"),
    ({"slide": 3}, "slide 3", "#slide=3"),
    ({"sheet": "Q1 & Q2", "row": 5, "end_row": 20}, "sheet Q1 & Q2, rows 5-20", "#sheet=Q1%20%26%20Q2&row=5"),
    ({"line": 4, "end_line": 9}, "lines 4-9", "#L4"),
    ({}, "", ""),
])
def test_the_place_of_a_passage_in_words_and_in_its_link(place, text, fragment):
    link = search_knowledge.link_of("/a/b.pdf", "b.pdf", place)
    assert link == f"[b.pdf{', ' + text if text else ''}](/a/b.pdf{fragment})"


def test_a_file_in_a_network_folder_has_a_link_that_is_no_web_address(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(search_knowledge, "os", SimpleNamespace(name="nt", sep="\\"))
    assert search_knowledge.link_of("\\\\srv\\share\\a b.pdf", "a", {"page": 2}) == "[a, page 2](%5C%5Csrv/share/a%20b.pdf#page=2)"


def test_passages_of_web_pages_alone_are_marked_as_written_by_others(docs, collection, monkeypatch):
    from openprogram.runtime.security.taint import inspect_tool_output

    (docs / "a.md").write_text("The warehouse", encoding="utf-8")
    item, _sources = store.add_sources(collection.id, ["https://example.com/rules"])
    monkeypatch.setattr(reading, "fetch_page", lambda _address: ("Rules", "No running in the corridor."))
    updating.update(item.id)
    record = lambda query: inspect_tool_output("search_knowledge", {}, search_knowledge.answer([store.get(item.id)], query))  # noqa: E731
    assert record("corridor").tier == "untrusted_external" and record("warehouse") is None


def test_an_answer_without_hits_says_what_was_not_read(docs, collection):
    (docs / "bad.pdf").write_bytes(b"%PDF-1.4 nothing")
    updating.update(collection.id)
    text = search_knowledge.answer([store.get(collection.id)], "zebra")
    assert text.startswith("No passage in Handbook holds these words.") and "1 of 1 documents" in text
    assert "bad.pdf" in search_knowledge.answer([store.get(collection.id)], "")


def test_an_empty_collection_answers_that_it_has_no_documents():
    item = store.create("Empty")
    assert "Empty has no documents yet." in search_knowledge.answer([item], "anything")
