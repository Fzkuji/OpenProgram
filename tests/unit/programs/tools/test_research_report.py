"""What counts as a source, a statement without one, a plan and a limit of an in-depth research."""
from __future__ import annotations

import pytest

from openprogram.programs.tools.knowledge.research import export, ledger, report, state

SOURCES = [
    {"n": 3, "address": "https://stats.example.org/2025", "title": "Statistics", "kind": "page"},
    {"n": 7, "address": "https://news.example.com/trams", "title": "News", "kind": "page"},
]
TEXTS = {3: "The city had 412 trams in 2025, 1.5 million riders and a 12 % rise.", 7: "38 trams were ordered."}


def _analysed(markdown: str) -> dict:
    found = report.analyse(markdown, SOURCES, lambda n: TEXTS.get(n, ""))
    return {**found, "sources": SOURCES}


def test_the_sources_are_numbered_in_the_order_of_the_report_and_an_unread_one_does_not_count():
    found = _analysed("# Trams\n\nIn all 38 trams were ordered [S7]. The city had 412 trams in 2025 [S3]. The mayor likes them all [S9].")
    cited, others = export.numbered(found)
    assert [(one["k"], one["n"]) for one in cited] == [(1, 7), (2, 3)] and not others
    assert any("mayor" in sentence for sentence in found["unsourced"]), "S9 was never read"
    assert "[S" not in export.markdown(found)


def test_a_number_of_the_report_has_to_stand_in_its_source():
    right = _analysed("The city had 412 trams and 1,500,000 riders, 12 percent more than before [S3].")
    assert right["figures_count"] == 0
    wrong = _analysed("The city had 512 trams in the year 2025 [S3].")
    assert wrong["figures_count"] == 1 and wrong["figures"][0]["figures"] == ["512"]


def test_what_is_written_as_the_agents_own_is_not_unsourced():
    found = _analysed("# Trams\n\nThe fleet will probably be renewed within ten years. [own]\n\n## A heading\n\n- short point\n\nIt grows. [own]\n\n"
                      "| Year | Trams |\n|---|---|\n| 2030 | 500 [own] |")
    assert found["own_count"] == 3 and found["unsourced_count"] == 0


@pytest.mark.parametrize(("text", "expected"), [
    ("# Trams\n\n1. How many are there?\n2. Who builds them?", ["How many are there?", "Who builds them?"]),
    ("## 电车\n\n1. 一共有多少辆？\n2、谁制造的？", ["一共有多少辆？", "谁制造的？"]),
])
def test_a_plan_is_read_from_a_reply_with_a_title_and_a_list(text, expected):
    assert report.plan_in(text)["questions"] == expected


def test_questions_back_are_no_plan_and_a_short_answer_is_no_report():
    assert report.plan_in("Before I plan:\n\n1. Which city?\n2. Which year?") is None
    assert not report.looks_like_report("# Trams\n\n412 [S3].", SOURCES)
    assert report.looks_like_report("# Trams\n\n" + "The city had 412 trams in 2025 [S3]. " * 20, SOURCES)


def test_what_a_call_says_was_searched_and_read():
    page = ledger.seen("web_fetch", {"url": "https://a.org/x"}, "# https://a.org/y\n(content-type: text/html)\n\n# The page\n\nText")
    assert [(read.address, read.kind, read.title) for read in page.reads] == [("https://a.org/y", "page", "The page")]
    assert ledger.seen("web_fetch", {"url": "https://a.org/x"}, "Error: timed out").failed == "https://a.org/x"
    # A search result alone is no source: only its title was seen.
    search = ledger.seen("WebSearch", {"query": "trams"}, "Links", outside=True)
    assert search.query == "trams" and not search.reads
    opened = ledger.seen("web_search", {"query": "trams"}, "https://a.org/x\nhttps://b.org/y", outside=True, provider=True)
    assert [read.kind for read in opened.reads] == ["opened", "opened"]
    cited = ledger.cited([{"url": "https://a.org/x", "title": "A", "cited_text": "412 trams"}, {"url": "javascript:alert(1)"}])
    assert [(read.address, read.kind, read.text) for read in cited.reads] == [("https://a.org/x", "excerpt", "412 trams")]
    assert ledger.seen("bash", {"command": "ls"}, "x") is None


def test_one_page_is_one_source_whatever_link_led_to_it():
    assert ledger.key_of("https://A.org/x/?utm_source=mail#part") == ledger.key_of("https://a.org/x")
    assert ledger.key_of("https://a.org/x?id=1") != ledger.key_of("https://a.org/x?id=2")


@pytest.mark.parametrize(("given", "expected"), [
    ({"minutes": "30", "cost_usd": 0, "sources": ""}, {"minutes": 30, "cost_usd": None, "sources": None}),
    ({"cost_usd": "2.5"}, {"cost_usd": 2.5}),
])
def test_zero_and_nothing_mean_no_limit(given, expected):
    assert state.checked_limits(given) == expected


@pytest.mark.parametrize("given", [{"minutes": -1}, {"minutes": "soon"}, {"cost_usd": float("nan")}, {"sources": float("inf")}])
def test_a_limit_that_is_no_number_is_refused(given):
    with pytest.raises(state.ResearchError):
        state.checked_limits(given)


def test_the_web_page_and_word_file_hold_no_markup_of_the_report(tmp_path):
    found = _analysed("# Trams\n\n<script>alert(1)</script> The city had 412 trams in 2025 [S3].\n\n![x](https://evil.example/p.png)")
    page = export.page(found)
    assert "<script" not in page and "evil.example/p.png\"" not in page.replace('href="https://evil.example/p.png"', "")
    export.write_docx(found, tmp_path / "trams.docx")
    assert (tmp_path / "trams.docx").read_bytes()[:2] == b"PK"


def test_the_language_of_a_question_is_that_of_its_words():
    from openprogram.programs.tools.knowledge.research.state import language_of

    assert [language_of(text) for text in ("城市有多少辆电车？", "比较 React 和 Vue", "对比 Claude Code Codex CLI Gemini CLI Cursor")] == ["zh"] * 3
    assert [language_of(text) for text in ("How many trams?", "What does 北京 mean for the economy of the country?",
                                           "日本の経済成長について", "한국 경제")] == ["en"] * 4


def test_limits_are_numbers_within_reach():
    import pytest

    from openprogram.programs.tools.knowledge.research.state import ResearchError, checked_limits

    assert checked_limits({"minutes": "1.5", "sources": 0.5, "cost_usd": 0}) == {"minutes": 1.5, "sources": 1, "cost_usd": None}
    for wrong in ({"minutes": "soon"}, {"sources": 501}, {"cost_usd": -1}, {"minutes": "nan"}, {"pages": 1}):
        with pytest.raises(ResearchError) as refused:
            checked_limits(wrong)
        assert refused.value.zh != str(refused.value)


def test_a_setting_above_the_most_is_the_most(monkeypatch):
    from openprogram.programs.tools.knowledge.research import control

    monkeypatch.setattr("openprogram.state.settings.setting_value", lambda name: {"research.max_sources": 9999}.get(name, 0))
    assert control.default_limits() == {"minutes": None, "cost_usd": None, "sources": 500}


def test_the_passages_of_a_knowledge_collection_are_sources():
    from types import SimpleNamespace

    from openprogram.programs.tools.knowledge.collections.search_knowledge import _passage
    from openprogram.programs.tools.knowledge.research import ledger

    def hit(path, place, content, heading=""):
        collection = SimpleNamespace(source=lambda _id: SimpleNamespace(kind="file"), id="c", name="Trams")
        return SimpleNamespace(collection=collection, source="s", path=path, title="fleet (2025).pdf", place=place, stamp=None,
                               heading=heading, content=content)

    text = "\n\n".join([_passage(1, hit("/docs/fleet (2025).pdf", {"page": 3}, "412 trams"), True, True),
                        _passage(2, hit("/docs/fleet (2025).pdf", {"page": 9}, "38 ordered", "Orders"), True, True)])
    seen = ledger.seen(ledger.KNOWLEDGE_TOOL, {"query": "trams"}, text)
    assert seen.query == "trams" and [(read.address, read.title, read.kind) for read in seen.reads] == [
        ("/docs/fleet (2025).pdf", "fleet (2025).pdf", "file")]
    assert "412 trams" in seen.reads[0].text and "38 ordered" in seen.reads[0].text and "file:" not in seen.reads[0].text
    assert ledger.seen(ledger.KNOWLEDGE_TOOL, {"query": ""}, "Trams: 1 document") is None


def test_an_unknown_option_is_no_part_of_the_question():
    import pytest

    from openprogram.programs.tools.knowledge.research.command import _question, begins_question
    from openprogram.programs.tools.knowledge.research.state import ResearchError

    with pytest.raises(ResearchError, match="--source"):
        _question("--source 20 How many trams?")
    assert _question("--now --cost=3 --question --help me")[0] == "--help me"
    assert begins_question("report on trams") and begins_question("start of the war") and begins_question("--now x")
    assert not any(map(begins_question, ("", "start", "report", "report pdf", "report a b.docx", "plan 2 x", "limits minutes=3")))


def test_a_client_without_a_plan_card_gets_the_plan_in_the_reply():
    from openprogram.programs.tools.knowledge.research import notes

    item = {"status": "planning", "question": "x", "ask": True, "review": True, "language": "en"}
    assert "write the title and the numbered questions" in notes.note(item, bare=True)
    assert "write the title and the numbered questions" not in notes.note(item)
    assert notes.question_in("Research: How many?") == "How many?" and notes.question_in("研究：多少？") == "多少？"
    assert notes.question_in("Continue the research: x") == ""
    read = {"language": "en", "title": "x", "sources": [1], "spent": {"seconds": 1}}
    for item, stage in ((read, "researching"), (read, "writing"), ({"language": "zh", "title": "x"}, "researching")):
        assert notes.stage_in(notes.message(item, stage)) == stage
