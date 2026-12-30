"""Multi-image prompt-cache preservation within the active uncompacted epoch.

Verifies that sending multiple images across turns does NOT silently rewrite
earlier user messages to ``as_references()`` and wipe the KV prefix cache:

- Within the active uncompacted epoch (up to ``ACTIVE_EPOCH_MEDIA_TRIGGER``),
  every sent user image stays inline so each turn extends the prior turn's
  wire bytes with 0 prefix-cache breaks.
- Once the active epoch exceeds the cap, older images age out in one chunked
  hysteresis step down to ``ACTIVE_EPOCH_MEDIA_TARGET`` and announce
  ``expect_break("media_aged")`` on the exact transition turn (and NOT on
  subsequent stable turns).
- Across a compaction summary, the active epoch resets cleanly.
- Resumed turns (``_continuation_agent_context``) pin the pre-anchor active
  epoch media identically to the pre-pause request.
"""
from __future__ import annotations

import base64
import struct
from types import SimpleNamespace
import zlib

import pytest

from openprogram.models.providers.types import ImageContent, TextContent
from openprogram.models.usage import prefix_fingerprint
from openprogram.models.usage.context import UsageContext
from openprogram.models.usage.ledger import UsageLedger
from openprogram.runtime.context.session_dag.render import (
    ACTIVE_EPOCH_MEDIA_TARGET,
    ACTIVE_EPOCH_MEDIA_TRIGGER,
    active_epoch_media_ids,
    render_dag_messages,
)
from openprogram.state.store.session.files import media
from openprogram.state.store.session.nodes import Call, Graph, ROLE_LLM, ROLE_USER
from tests.support.request_bytes import assert_extends, install_bench, lookup_tool, reply


def _make_png(r: int, g: int, b: int) -> str:
    def _chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", crc)

    ihdr = _chunk(b"IHDR", struct.pack("!IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    idat = _chunk(b"IDAT", zlib.compress(bytes([0, r, g, b])))
    iend = _chunk(b"IEND", b"")
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend).decode()


PNG_1 = _make_png(255, 0, 0)
PNG_2 = _make_png(0, 255, 0)
PNG_3 = _make_png(0, 0, 255)


@pytest.fixture(autouse=True)
def _no_memory(monkeypatch):
    class Nothing:
        def search(self, query, **_kwargs):
            return ""

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: Nothing())


def _checks(bench, tmp_path):
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    lane = UsageContext(session_id="c1", call_kind="chat", agent_id="main")
    return [
        prefix_fingerprint.settle_check(
            prefix_fingerprint.check_request(request, context=lane, ledger=ledger, now=float(n)),
            None,
            ledger=ledger,
        )
        for n, request in enumerate(bench.requests)
    ]


@pytest.mark.parametrize("wire", ["anthropic", "responses", "codex"])
def test_multi_image_conversation_preserves_prefix_cache_across_turns(wire, monkeypatch, tmp_path):
    """Sending 3 images across turns keeps all prior inline images intact in
    the active epoch so every turn extends the previous one with 0 breaks."""
    bench = install_bench(monkeypatch, tmp_path, wire, [lookup_tool()])
    model = bench.model

    bench.turn(
        "first screenshot",
        reply(model, TextContent(text="I see screenshot 1.")),
        attachments=[{"type": "image", "data": PNG_1, "media_type": "image/png"}],
    )
    bench.turn("follow up", reply(model, TextContent(text="Still looking at 1.")))
    bench.turn(
        "second screenshot",
        reply(model, TextContent(text="I see screenshot 2.")),
        attachments=[{"type": "image", "data": PNG_2, "media_type": "image/png"}],
    )
    bench.turn("compare 1 and 2", reply(model, TextContent(text="Compared 1 and 2.")))
    bench.turn(
        "third screenshot",
        reply(model, TextContent(text="I see screenshot 3.")),
        attachments=[{"type": "image", "data": PNG_3, "media_type": "image/png"}],
    )
    bench.turn("summarize all three", reply(model, TextContent(text="Summary of 1, 2, 3.")))

    assert len(bench.requests) == 6
    for earlier, later in zip(bench.requests, bench.requests[1:]):
        assert_extends(earlier.history_bytes(), later.history_bytes())

    final_wire = "\n".join(bench.history(-1))
    assert PNG_1 in final_wire and PNG_2 in final_wire and PNG_3 in final_wire
    assert "no longer attached to save context" not in final_wire
    assert [c.break_cause for c in _checks(bench, tmp_path)] == [None] * 6


def test_active_epoch_media_ids_hysteresis_and_transition_flag(tmp_path):
    """Images stay pinned up to ``trigger``, age out once in a chunk down to
    ``target``, and only signal ``aged_now=True`` on the exact turn that
    crossed the threshold."""
    assert ACTIVE_EPOCH_MEDIA_TRIGGER == 12
    assert ACTIVE_EPOCH_MEDIA_TARGET == 6

    graph = Graph()
    ids: list[str] = []
    img_ids: list[str] = []
    pred = "ROOT"
    for n in range(1, 6):
        payload = base64.b64encode(b"\x89PNG\r\n\x1a\n" + f"img-{n:02d}".encode() * 4).decode()
        recs = media.records_for_attachments(tmp_path, [{"type": "image", "data": payload, "media_type": "image/png"}], 1)
        u = graph.add(Call(id=f"u{n}", role=ROLE_USER, output=f"pic {n}", predecessor=pred, metadata={"media": recs}))
        a = graph.add(Call(id=f"a{n}", role=ROLE_LLM, output=f"seen {n}", predecessor=u.id))
        ids.extend([u.id, a.id])
        img_ids.append(u.id)
        pred = a.id

    # Up to trigger=3: all 3 stay pinned, aged_now=False.
    pinned_3, aged_3 = active_epoch_media_ids(graph, ids[:6], trigger=3, target=1)
    assert pinned_3 == img_ids[:3] and aged_3 is False

    # Turn after 4th image crosses trigger=3 -> ages u1..u3 down to [u4], aged_now=True!
    pinned_4, aged_4 = active_epoch_media_ids(graph, ids[:8], trigger=3, target=1)
    assert pinned_4 == [img_ids[3]] and aged_4 is True

    # Follow-up text turn after 4th image: same cut, aged_now=False (does not excuse unrelated breaks).
    u_txt = graph.add(Call(id="u_txt", role=ROLE_USER, output="what changed?", predecessor="a4"))
    a_txt = graph.add(Call(id="a_txt", role=ROLE_LLM, output="colors", predecessor=u_txt.id))
    pinned_after_txt, aged_after_txt = active_epoch_media_ids(
        graph, [*ids[:8], u_txt.id, a_txt.id], trigger=3, target=1,
    )
    assert pinned_after_txt == [img_ids[3]] and aged_after_txt is False

    # 5th image arrives: kept=2 <= trigger=3, cut stays at 3, aged_now=False!
    pinned_5, aged_5 = active_epoch_media_ids(graph, ids[:10], trigger=3, target=1)
    assert pinned_5 == img_ids[3:5] and aged_5 is False


def test_engine_announces_media_aged_only_when_cap_crossed(monkeypatch, tmp_path):
    """When active-epoch media exceeds the cap, DefaultContextEngine ages older
    media to references and calls ``expect_break(session_id, 'media_aged')``
    on that exact transition turn (and not on subsequent turns)."""
    from openprogram.runtime.context.session_dag import render as dag_render

    monkeypatch.setattr(dag_render, "ACTIVE_EPOCH_MEDIA_TRIGGER", 2)
    monkeypatch.setattr(dag_render, "ACTIVE_EPOCH_MEDIA_TARGET", 1)

    announced: list[tuple[str | None, str]] = []
    monkeypatch.setattr(
        "openprogram.models.usage.prefix_fingerprint.expect_break",
        lambda sid, cause, **_kw: announced.append((sid, cause)),
    )

    bench = install_bench(monkeypatch, tmp_path, "anthropic", [lookup_tool()])
    model = bench.model

    # Turn 1 (img 1) -> Turn 2 (img 2) -> Turn 3 (img 3, history has 2 <= trigger: no break!)
    bench.turn("pic 1", reply(model, TextContent(text="ok 1")),
               attachments=[{"type": "image", "data": PNG_1, "media_type": "image/png"}])
    bench.turn("pic 2", reply(model, TextContent(text="ok 2")),
               attachments=[{"type": "image", "data": PNG_2, "media_type": "image/png"}])
    bench.turn("pic 3", reply(model, TextContent(text="ok 3")),
               attachments=[{"type": "image", "data": PNG_3, "media_type": "image/png"}])
    assert announced == []
    assert_extends(bench.history(0), bench.history(1))
    assert_extends(bench.history(1), bench.history(2))

    # Turn 4 (text): history now holds 3 images > trigger=2 -> ages u1 & u2, announces media_aged once!
    bench.turn("after 3", reply(model, TextContent(text="ok 4")))
    assert announced == [("c1", "media_aged")]
    wire_4 = "\n".join(bench.history(3))
    assert PNG_3 in wire_4 and PNG_1 not in wire_4 and PNG_2 not in wire_4
    assert "no longer attached to save context" in wire_4

    # Turn 5 (text): cut unchanged -> 0 new announcements and prefix extends Turn 4 byte-for-byte!
    bench.turn("after 4", reply(model, TextContent(text="ok 5")))
    assert announced == [("c1", "media_aged")]
    assert_extends(bench.history(3), bench.history(4))


def test_compaction_summary_resets_active_epoch_media_window(tmp_path):
    graph = Graph()
    recs = media.records_for_attachments(tmp_path, [{"type": "image", "data": PNG_1, "media_type": "image/png"}], 1)
    u_old = graph.add(Call(id="u_old", role=ROLE_USER, output="before compact", metadata={"media": recs}))
    summary = graph.add(Call(
        id="sum_1", role=ROLE_LLM, name="context/summary", output="summary",
        metadata={"covers_ids": [u_old.id], "render_role": "user"},
    ))
    u_new1 = graph.add(Call(id="u_new1", role=ROLE_USER, output="after 1", metadata={"media": recs}))
    u_new2 = graph.add(Call(id="u_new2", role=ROLE_USER, output="after 2", metadata={"media": recs}))

    pinned, aged_now = active_epoch_media_ids(
        graph, [u_old.id, summary.id, u_new1.id, u_new2.id], trigger=2, target=1,
    )
    assert pinned == [u_new1.id, u_new2.id]
    assert aged_now is False


def test_resumed_turn_keeps_active_epoch_media_pinned(monkeypatch, tmp_path):
    """``_continuation_agent_context`` pins pre-anchor active-epoch media so a
    resumed turn sends identical inline images to the original request."""
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.conversation.turn_runtime.loop_runner import _continuation_agent_context

    bench = install_bench(monkeypatch, tmp_path, "anthropic", [lookup_tool()])
    model = bench.model
    bench.turn("pic 1", reply(model, TextContent(text="ok 1")),
               attachments=[{"type": "image", "data": PNG_1, "media_type": "image/png"}])
    turn2 = bench.turn("pic 2", reply(model, TextContent(text="ok 2")),
                       attachments=[{"type": "image", "data": PNG_2, "media_type": "image/png"}])

    continuation = SimpleNamespace(
        resolved_snapshot={"system_prompt": "you are helpful", "model": {"id": model.id}},
        user_message_id=turn2.user_msg_id,
        prior_messages=lambda: [],
    )
    req = turn_request.TurnRequest(session_id="c1", user_text="pic 2", agent_id="main", source="tui")
    ctx = _continuation_agent_context(req, continuation, db=bench.db, model=model, tools=[], runtime_contract=None)
    user_msgs = [m for m in ctx.messages if m.role == "user"]
    assert len(user_msgs) == 2
    assert any(isinstance(b, ImageContent) and b.data == PNG_1 for b in user_msgs[0].content)
    assert any(isinstance(b, ImageContent) and b.data == PNG_2 for b in user_msgs[1].content)
