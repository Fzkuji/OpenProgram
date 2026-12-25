"""The translation of whole documents: parts, terms, marks, a stop, what is kept, the new file and its tool."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading

import pytest

from openprogram.programs.tools.files import _translation as engine
from openprogram.programs.tools.files import translate_document as tool
from openprogram.state.paths import get_state_dir
from tests.unit.programs.tools.test_office_translate import _parts, scripts  # noqa: F401 - the fixture with the skill's writers


class Model:
    """Answers as a model would: every word with a mark of the language. ``rules`` change single answers."""

    def __init__(self, change=None):
        self.stop = threading.Event()
        self.asked: list[dict[str, str]] = []
        self.messages: list[str] = []
        self.change = change or (lambda _number, reply: reply)

    def __call__(self, system: str, text: str, room: int) -> str:
        assert "German" in system and room > 1000
        self.messages.append(text)
        if system.startswith("You prepare"):
            return '```json\n{"Turnover": "Umsatz"}\n```'
        texts = json.loads(text[text.index("Texts:\n") + 7:].split("\n\nThe last answer")[0])
        self.asked.append(texts)
        reply = {key: re.sub(r"(?<![<\w/])[A-Za-z]+(?![\w>])", lambda word: "ü" + word[0], value) for key, value in texts.items()}
        return json.dumps(self.change(len(self.asked), reply), ensure_ascii=False)


@pytest.fixture(autouse=True)
def nothing_kept():
    """The state folder is the same for all tests of the file."""
    for kept in (get_state_dir() / "translations").glob("*.json"):
        kept.unlink()


@pytest.fixture
def report(scripts, tmp_path):  # noqa: F811
    doc = scripts["word"].Document("Report")
    doc.heading("Turnover")
    for number in range(80):
        doc.text(f"Turnover of the region number {number} grew by **{number} percent** in the third quarter of the year, as [the table](https://example.com) shows.")
    doc.save(tmp_path / "report.docx")
    return tmp_path / "report.docx"


def test_a_long_document_goes_in_parts_with_the_same_terms(report, tmp_path):
    model, said = Model(), []
    result = engine.translate(str(report), str(tmp_path / "out.docx"), "Deutsch", ask=model, glossary={"region": "Gebiet"}, progress=lambda *row: said.append(row))
    assert result.language == "German" and result.left == {} and result.terms == {"Turnover": "Umsatz"} and result.remarks == []
    assert len(model.asked) > 3 and all(sum(map(len, part.values())) <= engine.PART_CHARS + 500 for part in model.asked)
    assert all("Turnover = Umsatz" in text and "region = Gebiet" in text for text in model.messages[1:] if "region number" in text)
    assert said[0][0].startswith("Looking for the terms") and any(re.match(r"Translated \d+ % \(\d+ of \d+ parts\)", row[0]) for row in said)
    assert all(re.search("[\u4e00-\u9fff]", row[1]) for row in said) and [row[2] for row in said if len(row) > 2] == sorted(row[2] for row in said if len(row) > 2)
    xml = _parts(tmp_path / "out.docx")["word/document.xml"].decode()
    assert "Turnover" not in xml.replace("üTurnover", "") and "<w:b/></w:rPr>" in xml and xml.count("w:hyperlink ") == 80
    # What was done is kept until the new file is in its place.
    assert result.kept.is_file()
    engine.forget(result)
    assert not list((get_state_dir() / "translations").glob("*.json"))


def test_what_comes_back_wrong_is_asked_for_again_in_smaller_pieces(report, tmp_path):
    def change(number, reply):
        if number == 1:
            return {}  # nothing came back
        if number == 2:
            return {key: re.sub(r"</?1>", "", value) for key, value in reply.items()}  # a format was lost
        return reply

    result = engine.translate(str(report), str(tmp_path / "out.docx"), "German", ask=Model(change), glossary={})
    assert result.left == {}
    assert _parts(tmp_path / "out.docx")["word/document.xml"].decode().count("<w:b/></w:rPr>") == 80


def test_a_text_whose_formats_never_come_back_is_translated_piece_by_piece(scripts, tmp_path):  # noqa: F811
    doc = scripts["word"].Document("X")
    doc.text("Sales **grew** a lot")
    doc.save(tmp_path / "in.docx")
    model = Model(lambda _number, reply: {key: re.sub(r"</?\d+/?>", "", value) for key, value in reply.items()})
    result = engine.translate(str(tmp_path / "in.docx"), str(tmp_path / "out.docx"), "de", ask=model)
    assert result.left == {} and "<w:b/></w:rPr><w:t xml:space=\"preserve\">ügrew</w:t>" in _parts(tmp_path / "out.docx")["word/document.xml"].decode().replace("<w:t>ü", '<w:t xml:space="preserve">ü')


def test_a_stopped_translation_goes_on_where_it_was(report, tmp_path, monkeypatch):
    from openprogram.host.cancellation import Cancelled, cancel_scope

    monkeypatch.setattr(engine, "AT_ONCE", 1)
    stop = threading.Event()

    def change(number, reply):
        if number == 2:
            stop.set()
        return reply

    first = Model(change)
    with pytest.raises(Cancelled), cancel_scope(stop):
        engine.translate(str(report), str(tmp_path / "out.docx"), "German", ask=first)
    assert first.stop.is_set() and not (tmp_path / "out.docx").exists()
    (kept,) = (get_state_dir() / "translations").glob("*.json")
    done = json.loads(kept.read_text(encoding="utf-8"))
    assert done["texts"] and done["terms"] == {"Turnover": "Umsatz"}
    second, said = Model(), []
    engine.translate(str(report), str(tmp_path / "out.docx"), "German", ask=second, progress=lambda row, *_more: said.append(row))
    asked = {text for part in second.asked for text in part.values()}
    assert not asked & set(done["texts"]) and "Going on with a translation" in said[0]


def test_a_model_that_does_not_answer_keeps_what_is_done(report, tmp_path):
    class Broken(Model):
        def __call__(self, system, text, room):
            if len(self.asked) >= 2:
                raise engine.TranslationError("The model did not answer: no credit")
            return super().__call__(system, text, room)

    with pytest.raises(engine.TranslationError, match="no credit"):
        engine.translate(str(report), str(tmp_path / "out.docx"), "German", ask=Broken())
    assert len(list((get_state_dir() / "translations").glob("*.json"))) == 1


@pytest.mark.parametrize("said, code, name", [("german", "de", "German"), ("中文", "zh-CN", "Simplified Chinese"), ("zh_TW", "zh-TW", "Traditional Chinese"),
                                              ("de-at", "de-AT", "German (de-at)"), ("Latin", "", "Latin"),
                                              ("Chinese (Simplified)", "zh-CN", "Simplified Chinese"), ("zh-Hant-HK", "zh-TW", "Traditional Chinese"),
                                              ("Portuguese (Brazil)", "pt-BR", "Brazilian Portuguese"), ("English (UK)", "en", "English (UK)"), ("Latin (old)", "", "Latin (old)"), ("Français", "fr", "French")])
def test_a_language_is_known_by_its_names(said, code, name):
    assert engine.language_of(said) == (code, name)


def test_a_glossary_is_read_from_lines_and_the_name_of_the_new_file_is_free():
    assert engine.glossary_of("Kunde = customer\n- Umsatz -> revenue; 毛利 = gross margin\nno term here") == {"Kunde": "customer", "Umsatz": "revenue", "毛利": "gross margin"}
    taken = {"/a/report.de.docx"}
    assert engine.new_name("/a/report.docx", "German", taken.__contains__) == "/a/report.de 2.docx"
    assert engine.new_name("/a/report.pdf", "Swiss German", taken.__contains__) == "/a/report.swiss-german.docx"
    assert ".docx" in engine.unsupported("a.odt") and "PowerPoint" in engine.unsupported("a.txt") and not engine.unsupported("A.PPTX")


@pytest.fixture
def called(monkeypatch):
    """The tool with a model that answers here."""
    models = []

    def asker(_models, _session):
        models.append(Model())
        return models[-1]

    monkeypatch.setattr(engine, "models_for", lambda *_args: [("p", "m")])
    monkeypatch.setattr(engine, "Asker", asker)
    monkeypatch.setattr(tool, "_own_glossary", lambda: "quarter = Quartal")
    return models


def _run(**args):
    import asyncio

    answer = asyncio.run(tool.translate_document.execute("call", args, None, None))
    return answer.content[0].text, bool(answer.is_error)


def test_the_tool_writes_a_new_file_beside_the_original(report, tmp_path, called):
    before = report.read_bytes()
    text, wrong = _run(file_path=str(report), language="German")
    assert not wrong, text
    assert "report.de.docx" in text and (tmp_path / "report.de.docx").is_file() and report.read_bytes() == before
    assert any("quarter = Quartal" in message for message in called[0].messages)
    text, wrong = _run(file_path=str(report), language="German")
    assert not wrong and (tmp_path / "report.de 2.docx").is_file()


def test_the_tool_says_what_it_cannot_do(report, tmp_path, called):
    (tmp_path / "old.doc").write_bytes(b"x")
    for args, said in (({"file_path": str(tmp_path / "old.doc"), "language": "de"}, "Save it as .docx"),
                       ({"file_path": str(tmp_path / "none.docx"), "language": "de"}, "not found"),
                       ({"file_path": str(report), "language": "de", "output_path": str(report)}, "exists already"),
                       ({"file_path": str(report), "language": "de", "output_path": str(tmp_path / "a.pdf")}, ".docx file"),
                       ({"file_path": str(report), "language": ""}, "Say the language")):
        text, wrong = _run(**args)
        assert wrong and said in text, text


def test_the_permission_decision_knows_the_file_it_writes(report, tmp_path):
    from openprogram.runtime.permissions import tool_profiles
    from openprogram.runtime.permissions.tool_authority import capability_for_tool

    (change,) = tool_profiles.file_changes("translate_document", {"file_path": str(report), "language": "de"})
    assert change.kind == "add" and change.path == str(tmp_path / "report.de.docx")
    assert capability_for_tool("translate_document", {}) == "fs.write"


def _cli(monkeypatch, *args):
    import sys

    from openprogram.interfaces.cli.application import main

    monkeypatch.setattr(sys, "argv", ["openprogram", "translate", *map(str, args)])
    with pytest.raises(SystemExit) as ended:
        main()
    return ended.value.code


def test_the_command_line_translates_and_goes_on_after_ctrl_c(report, tmp_path, monkeypatch, capsys):
    from openprogram.state.settings import set_setting

    models: list[Model] = []
    monkeypatch.setattr(engine, "models_for", lambda _session, chosen="": models.append(chosen) or [("p", "m")])
    monkeypatch.setattr(engine, "Asker", lambda _pairs: Model())
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, "report.docx") == 1 and "--to German" in capsys.readouterr().err
    set_setting("documents.language", "German")
    set_setting("documents.glossary", "quarter = Quartal")
    (tmp_path / "terms.txt").write_text("region = Gebiet\n", encoding="utf-8")
    assert _cli(monkeypatch, "report.docx", "--glossary", "terms.txt", "--model", "a/b", "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["file"] == str(tmp_path / "report.de.docx") and out["left"] == {} and models == ["a/b"]
    assert _cli(monkeypatch, "report.docx", "--output", "report.docx") == 1 and "exists already" in capsys.readouterr().err

    def interrupted(*_args, **_named):
        raise KeyboardInterrupt

    monkeypatch.setattr(engine, "translate", interrupted)
    assert _cli(monkeypatch, "report.docx") == 130 and "goes on from there" in capsys.readouterr().err


def test_a_request_is_sent_again_and_then_to_the_next_model(monkeypatch):
    from openprogram.models.providers.streaming import background_llm

    calls: list[str] = []

    def build(kind, room, *, pair, session_id, whole, stopped):
        assert (kind, whole, session_id) == ("document_translation", True, "s1") and stopped() is False

        def call(system, text):
            calls.append(pair[1])
            if pair[1] == "busy":
                raise ConnectionError("overloaded")
            if text == "long":
                raise background_llm.ReplyCutOff("cut")
            return f"{pair[1]}: {text}"

        return None if pair[1] == "gone" else call

    monkeypatch.setattr(background_llm, "build_background_llm", build)
    monkeypatch.setattr(engine, "PAUSES", (0.0, 0.0))
    ask = engine.Asker([("p", "gone"), ("p", "busy"), ("p", "good")], "s1")
    assert ask("sys", "text", 100) == "good: text" and calls == ["busy", "busy", "busy", "good"]
    with pytest.raises(background_llm.ReplyCutOff):
        engine.Asker([("p", "good")], "s1")("sys", "long", 100)
    with pytest.raises(engine.TranslationError, match="did not answer: overloaded"):
        engine.Asker([("p", "busy")], "s1")("sys", "text", 100)


def test_the_model_is_the_conversations_own_then_the_one_used_last(monkeypatch):
    from openprogram.models.providers.streaming import background_llm
    from openprogram.runtime.conversation.session_settings import session_model

    monkeypatch.setattr(background_llm, "background_model", lambda: ("p", "last"))
    monkeypatch.setattr(session_model, "models_beside", lambda session: [("q", "own"), (None, None)])
    built = {"own"}
    monkeypatch.setattr(background_llm, "build_background_llm", lambda _kind, pair: pair[1] in built or None)
    # The document does not go to another provider because the conversation's fails.
    assert engine.models_for("s1") == [("q", "own")]
    built.clear()
    assert engine.models_for("s1") == [("p", "last")]
    assert engine.models_for(None) == [("p", "last")] and engine.models_for("s1", "a/b/c") == [("a", "b/c")]
    with pytest.raises(engine.TranslationError, match="provider/model"):
        engine.models_for(None, "gpt")
    monkeypatch.setattr(background_llm, "background_model", lambda: None)
    with pytest.raises(engine.TranslationError, match="No model has been used"):
        engine.models_for(None)


def test_a_request_that_cannot_succeed_is_not_repeated_and_a_refused_text_is_left(report, tmp_path, monkeypatch):
    from openprogram.models.providers.streaming import background_llm

    calls: list[str] = []

    def build(_kind, _room, *, pair, session_id, whole, stopped):
        def call(_system, _text):
            calls.append(pair[1])
            raise RuntimeError({"spent": "insufficient_quota", "strict": "blocked by our content policy"}[pair[1]])

        return call

    monkeypatch.setattr(background_llm, "build_background_llm", build)
    monkeypatch.setattr(engine, "PAUSES", (60.0,))
    with pytest.raises(engine.TranslationError, match="insufficient_quota"):
        engine.Asker([("p", "spent")])("sys", "text", 100)
    with pytest.raises(engine.Refused):
        engine.Asker([("p", "strict")])("sys", "text", 100)
    assert calls == ["spent", "strict"]

    class Strict(Model):
        def __call__(self, system, text, room):
            if "number 7 " in text.split("Texts:\n")[-1]:
                raise engine.Refused("the provider refuses this text")
            return super().__call__(system, text, room)

    result = engine.translate(str(report), str(tmp_path / "out.docx"), "German", ask=Strict())
    ((left, why),) = result.left.items()
    assert "number 7 " in left and why == "the provider refuses this text"


def test_a_model_that_cannot_translate_ends_the_work_soon(report, tmp_path):
    class Chatty(Model):
        def __call__(self, system, text, room):
            self.asked.append({})
            return "I am sorry, I can only talk about cooking."

    model = Chatty()
    with pytest.raises(engine.TranslationError, match="only talk about cooking.*Choose another model"):
        engine.translate(str(report), str(tmp_path / "out.docx"), "German", ask=model)
    assert len(model.asked) <= engine.USELESS + engine.AT_ONCE + 1 and not (tmp_path / "out.docx").exists()


def test_a_second_translation_of_the_same_file_waits_for_the_first(report, tmp_path):
    seen = []

    def change(_number, reply):
        if not seen:
            seen.append("")
            try:
                engine.translate(str(report), str(tmp_path / "second.docx"), "German", ask=Model())
            except engine.TranslationError as exc:
                seen[0] = str(exc)
        return reply

    engine.translate(str(report), str(tmp_path / "out.docx"), "German", ask=Model(change))
    assert "being translated into German already" in seen[0]


def test_another_process_does_not_pay_for_the_same_translation_again(report, tmp_path):
    kept = engine._kept(f":{report}", "de", {})
    # As the command line holds it while the Worker is asked, and the other way round.
    other = subprocess.Popen([sys.executable, "-c", (
        "import sys, pathlib\n"
        "from openprogram.programs.tools.files import _translation as engine\n"
        "with engine._only_one(pathlib.Path(sys.argv[1]), 'German'):\n"
        "    print('has it', flush=True)\n"
        "    sys.stdin.read()\n"), str(kept)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    make = lambda model: engine.translate(str(report), str(tmp_path / "out.docx"), "German", ask=model, known_as=f":{report}")  # noqa: E731
    try:
        assert "has it" in other.stdout.readline()
        model = Model()
        with pytest.raises(engine.TranslationError, match="already, by another OpenProgram process"):
            make(model)
        assert model.asked == [] and not (tmp_path / "out.docx").exists()
    finally:
        # It ends without a word, as in a crash.
        other.kill()
        other.wait(30)
        other.stdin.close()
        other.stdout.close()
    assert make(Model()).texts and kept.with_suffix(".lock").exists()


def test_a_file_that_cannot_be_written_costs_no_second_translation(report, tmp_path, called, monkeypatch):
    from openprogram.programs.tools.files import write

    real = write.execute
    monkeypatch.setattr(write, "execute", lambda *_args, **_named: "Error writing: no room")
    text, wrong = _run(file_path=str(report), language="German")
    assert wrong and "no room" in text and "call translate_document again" in text
    monkeypatch.setattr(write, "execute", real)
    text, wrong = _run(file_path=str(report), language="German")
    assert not wrong and called[1].asked == [] and (tmp_path / "report.de.docx").is_file()
    assert not list((get_state_dir() / "translations").glob("*.json"))


def test_the_calls_row_says_how_far_it_is(report, called):
    import asyncio
    from types import SimpleNamespace

    from openprogram.runtime.conversation.event_parsing import agent_event_to_envelope

    said = []
    asyncio.run(tool.translate_document.execute("call", {"file_path": str(report), "language": "German"}, None, said.append))
    request = SimpleNamespace(session_id="s1", user_msg_id="u1")
    events = [agent_event_to_envelope(SimpleNamespace(type="tool_execution_update", tool_name=tool.NAME, tool_call_id="c1", partial_result=update), request)["data"]["event"]
              for update in said]
    assert {event["type"] for event in events} == {"tool_progress"} and events[-1]["progress"] == 99 and events[-1]["total"] == 100
    assert any(re.fullmatch(r"Translated \d+ % \(\d+ of \d+ parts\)", event["text"]) and event["text_zh"].startswith("已翻译") for event in events)


def test_a_pdf_becomes_a_word_file_and_a_workbook_keeps_its_formulas(scripts, tmp_path):  # noqa: F811
    import shutil
    from pathlib import Path

    shutil.copy(Path(__file__).parents[4] / "examples/applications/pdf_editor/tests/fixtures/sample-paper.pdf", tmp_path / "paper.pdf")
    result = engine.translate(str(tmp_path / "paper.pdf"), str(tmp_path / "paper.docx"), "German", ask=Model())
    assert "\u00fc" in _parts(tmp_path / "paper.docx")["word/document.xml"].decode() and any("not its pages" in remark for remark in result.remarks)
    book = scripts["excel"].Workbook("B")
    book.sheet("Data", [["Region", "Sales"], ["North", 5], ["South", 7], ["Total", "=SUM(B2:B3)"]])
    book.save(tmp_path / "b.xlsx")
    result = engine.translate(str(tmp_path / "b.xlsx"), str(tmp_path / "b.de.xlsx"), "German", ask=Model())
    sheet = _parts(tmp_path / "b.de.xlsx")["xl/worksheets/sheet1.xml"].decode()
    assert result.left == {} and "<f>SUM(B2:B3)</f><v>12</v>" in sheet


def test_a_file_of_the_conversations_machine_is_read_and_written_there(report, called, monkeypatch):
    from types import SimpleNamespace

    from openprogram.host.machines.remote import ABSENT
    from openprogram.programs.tools.files import _remote

    files = {"/home/me/report.docx": report.read_bytes()}
    there = SimpleNamespace(machine=SimpleNamespace(id="box"), label="box", read_bytes=files.__getitem__, stat=lambda path: SimpleNamespace(exists=path in files, is_dir=False),
                            write_bytes=lambda path, data, mode, expected: files.__setitem__(path, data) if expected == ABSENT else pytest.fail("the file is new"))
    monkeypatch.setattr(_remote, "remote_target", lambda: there)
    monkeypatch.setattr(_remote, "resolve_remote", lambda path, _fs: (path if path.startswith("/") else f"/home/me/{path}", None))
    text, wrong = _run(file_path="report.docx", language="German")
    assert not wrong and "/home/me/report.de.docx" in text and files["/home/me/report.de.docx"][:2] == b"PK"
    text, wrong = _run(file_path="none.docx", language="German")
    assert wrong and "file not found: /home/me/none.docx" in text
