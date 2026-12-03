"""What automatic recall puts in front of a message, and what the prompt
shows of ``MEMORY.md``.

Recall names nothing for a message that names nothing, keeps only hits
about the message, labels each with the paragraph it came from and stays
within a byte budget. The map is fit to its budget by whole sections, and
the core reaches the prompt without its evidence footnotes.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

TOPICS = {
    "tools/flclash.md": (
        "# FlClash\n\n"
        "The FlClash profile routes through the residential exit of the SixtyNet VPS. ^aa000001\n\n"
        "FlClash replaced Clash Verge for every subscription. ^aa000002\n"
    ),
    "life/dog.md": "# Dog\n\nThe dog hurt its neck in a fall and the vet is still unsure. ^bb000001\n",
    "projects/meeting.md": (
        "# Meeting remote\n\n"
        "In the meeting the participants explored a remote control design for the TV. ^cc000001\n"
    ),
    "work/report.md": "# Report\n\nThe weekly report goes to the team on Friday. ^dd000001\n",
}


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "memory"
    for name, text in TOPICS.items():
        path = root / "topics" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def recall(tmp_path, monkeypatch):
    from openprogram.state.memory import project_layer
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.retrieval.layers import Layer, LayeredMemory

    root = _root(tmp_path)
    monkeypatch.setattr(
        project_layer, "read_layers",
        lambda session_id=None, **_: LayeredMemory([Layer("personal", root)]),
    )
    return lambda query: LocalMemoryBackend().search(query, session_id="s1")


@pytest.mark.parametrize("message", ["ok 继续", "继续", "好的", "thanks!", "ok, go on", "好的，谢谢"])
def test_a_message_that_names_nothing_recalls_nothing(recall, message):
    from openprogram.state.memory.retrieval.bm25 import content_terms

    assert content_terms(message) == []
    assert recall(message) == ""


def test_content_words_survive_the_fillers():
    from openprogram.state.memory.retrieval.bm25 import content_terms

    assert content_terms("fix the sidebar bug") == ["fix", "sidebar", "bug"]
    # A Chinese run loses its fillers and binding characters, then pairs.
    assert content_terms("继续看狗的兽医结论") == ["看狗", "兽医", "医结", "结论"]


def test_only_hits_about_the_message_are_recalled(recall):
    text = recall("what did the vet say about the dog")
    assert "neck in a fall" in text
    # BM25Plus scores every paragraph above zero; none of these hold a
    # word of the message that names something.
    for unrelated in ("FlClash", "remote control", "weekly report"):
        assert unrelated not in text


def test_a_message_whose_words_memory_never_holds_recalls_nothing(recall):
    assert recall("what is my passport number") == ""


def test_the_floor_keeps_hits_near_the_best_that_cover_the_message():
    from openprogram.state.memory.local_backend import relevant

    hits = [
        {"content": "best", "final_score": 1.1, "coverage": 1.0},
        {"content": "close", "final_score": 0.9, "coverage": 0.5},
        {"content": "far below the best", "final_score": 0.5, "coverage": 1.0},
        {"content": "ranked but off the subject", "final_score": 1.0, "coverage": 0.2},
        # Only the embedding ranking found it: no coverage to judge.
        {"content": "paraphrase", "final_score": 0.8},
    ]
    assert [hit["content"] for hit in relevant(hits)] == ["best", "close", "paraphrase"]


def test_each_recalled_paragraph_names_its_source(recall):
    text = recall("FlClash residential exit")
    assert "Source: topics/tools/flclash.md#^aa000001\n" in text
    assert text.index("#^aa000001") < text.index("residential exit of the SixtyNet")


def test_a_claim_event_is_labelled_with_its_paragraph():
    from openprogram.state.memory.local_backend import recall_source

    assert recall_source({"path": "topics/a.md", "event_id": "abc12345:2"}) == "topics/a.md#^abc12345"
    assert recall_source({"path": "topics/a.md", "event_id": "99e814d2-r6"}) == "topics/a.md#^99e814d2-r6"


def test_recall_stays_within_its_byte_budget():
    from openprogram.state.memory.local_backend import RECALL_MAX_BYTES, render_recall

    def hit(name, content):
        return {"path": f"topics/{name}.md", "event_id": f"{name}:1", "content": content}

    text = render_recall([
        hit("first", "事实" * 300),   # 1,800 bytes
        hit("second", "事实" * 300),  # no longer fits
        hit("small", "short fact"),
    ])
    assert len(text.encode("utf-8")) <= RECALL_MAX_BYTES
    # One that does not fit is passed over; a smaller one after it gets in.
    assert text.startswith("Source: topics/first.md#^first\n")
    assert "topics/second.md" not in text
    assert text.endswith("Source: topics/small.md#^small\nshort fact")
    # A first paragraph longer than the budget is cut to fit.
    alone = render_recall([hit("long", "事实" * 1_000), hit("small", "short fact")])
    assert len(alone.encode("utf-8")) <= RECALL_MAX_BYTES and alone.endswith("…")


def _map(*sections: tuple[str, str]) -> str:
    return "# Memory map\n\nWhere things are.\n\n" + "\n\n".join(
        f"## {title}\n\n{body}" for title, body in sections)


def test_a_map_over_budget_loses_its_least_recently_active_sections_whole(tmp_path):
    from openprogram.state.memory.runtime import memory_guide

    filler = "x" * 1_500
    text = _map(
        ("People", f"- `topics/people/` {filler}"),
        ("Trips", f"- `topics/projects/trip/` {filler}"),
        ("Tools", f"- `topics/tools/` {filler}"),
        ("Work", f"- `topics/work/` {filler}"),
        ("Devices", f"- `topics/devices/` {filler}"),
    )
    (tmp_path / "recent_events.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"memory_id": "a", "topic_path": "topics/people/ann.md"},
        {"memory_id": "b", "topic_path": "topics/tools/flclash.md"},
        {"memory_id": "c", "topic_path": "topics/projects/trip/visa.md"},
    ]) + "\n", encoding="utf-8")
    shown = memory_guide.fit_map(text, 5_000, tmp_path)
    assert len(shown.encode("utf-8")) <= 5_000
    # The three a recent change touched stay, most recent first to be
    # kept; the two untouched are left out whole and named.
    for kept in ("## People", "## Trips", "## Tools"):
        assert kept in shown
    assert "## Work" not in shown and "## Devices" not in shown
    assert shown.count(filler) == 3
    assert shown.endswith("read MEMORY.md for them: Work; Devices)")


def test_a_section_too_long_for_the_budget_gives_way_to_smaller_ones(tmp_path):
    from openprogram.state.memory.runtime import memory_guide

    text = _map(
        ("Projects", "- `topics/projects/` " + "y" * 6_000),
        ("People", "- `topics/people/` short"),
    )
    (tmp_path / "recent_events.jsonl").write_text(
        json.dumps({"memory_id": "a", "topic_path": "topics/projects/x.md"}) + "\n",
        encoding="utf-8")
    shown = memory_guide.fit_map(text, 2_000, tmp_path)
    assert "## People" in shown and "y" * 100 not in shown
    assert shown.endswith("read MEMORY.md for them: Projects)")


def test_a_map_within_budget_is_shown_as_written(tmp_path):
    from openprogram.state.memory.runtime import memory_guide

    text = _map(("People", "- `topics/people/`"))
    assert memory_guide.fit_map(text, 5_000, tmp_path) == text


def test_the_prompt_core_carries_no_evidence_footnotes(tmp_path):
    from openprogram.state.memory.runtime import memory_guide

    core = (
        "# Core\n\n"
        "Owner prefers Chinese.[^e-2f4c7a2b91] ^def45678\n\n"
        "[^e-2f4c7a2b91]: Time: `2026-01-02`; Sources: [said](/s/s1#d1-1)\n\n"
        "Owner's card is in [the photo](topics/trip.md#^b10202f1).[^e-3f4c7a2b92][^e-4f4c7a2b93] ^abc12345\n\n"
        "[^e-3f4c7a2b92]: Time: `2026-01-03`; Sources: [said](/s/s1#d1-2)\n"
        "[^e-4f4c7a2b93]: Time: `2026-01-04`; Sources: [said](/s/s1#d1-3)\n"
    )
    memory_guide.write_core(tmp_path, core)
    text = memory_guide.prompt_text(tmp_path)
    assert "[^e-" not in text and "/s/s1" not in text
    assert "Owner prefers Chinese. ^def45678" in text
    assert "[the photo](topics/trip.md#^b10202f1). ^abc12345" in text
    # The file keeps them.
    assert "[^e-2f4c7a2b91]: Time:" in (tmp_path / "MEMORY.md").read_text(encoding="utf-8")


def test_the_map_keepers_see_its_budget(tmp_path):
    from openprogram.state.memory.runtime import memory_guide

    assert memory_guide.map_size_note(tmp_path, 1_200) == (
        f"  (map 1,200 of {memory_guide.GUIDE_MAX_BYTES:,} bytes)")
    over = memory_guide.map_size_note(tmp_path, 11_221)
    assert f"over its {memory_guide.GUIDE_MAX_BYTES:,}-byte budget" in over
    assert "least recently active sections left out whole" in over


def test_a_long_section_is_shortened_instead_of_left_out(tmp_path):
    from openprogram.state.memory.runtime import memory_guide

    lines = "\n".join(f"- `topics/research/p{i}.md` paper {i} " + "z" * 60 for i in range(40))
    text = _map(("Research", lines), ("People", "- `topics/people/` short"))
    shown = memory_guide.fit_map(text, 1_500, tmp_path)
    assert len(shown.encode("utf-8")) <= 1_500
    assert "## Research" in shown and "p0.md" in shown and "p39.md" not in shown
    assert "the rest of this section is in MEMORY.md" in shown


def test_bm25plus_scores_are_the_textbook_formula():
    """BM25+ with k1 1.5, b 0.75, delta 1 and idf log((N + 1) / df), as rank-bm25 gave."""
    import math

    from openprogram.state.memory.retrieval.bm25 import bm25plus_scores

    idf = math.log(3 / 2)
    expected = [idf * (1 + 2.5 / (1.5 * (0.25 + 0.75 * 2 / 1.5) + 1)),
                idf * (1 + 2.5 / (1.5 * (0.25 + 0.75 * 1 / 1.5) + 1))]
    assert bm25plus_scores([["a", "b"], ["a"]], ["a", "missing"]) == pytest.approx(expected)
    assert bm25plus_scores([], ["a"]) == []
    assert bm25plus_scores([[], []], ["a"]) == [0.0, 0.0]
