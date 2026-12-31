"""Unit tests for Memory Freshness, Auto Hybrid Retrieval, Bilingual/CJK quality,
configurable multilingual ONNX models, and Citation-Usage feedback in organizing."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# 1. Memory Freshness: prompt triggers, idle defaults, trivial greeting guard
# ---------------------------------------------------------------------------


def test_should_incremental_write_turn_and_idle_thresholds():
    from openprogram.state.memory.runtime.state import should_incremental_write

    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    recent = now - timedelta(minutes=2)

    # Below both token and turn thresholds -> do not flush.
    assert not should_incremental_write(
        500, recent, now, token_threshold=16_000, unprocessed_turns=6, turn_threshold=12,
    )
    # 12 tiny filler turns under MIN_TURN_TRIGGER_TOKENS -> do not flush.
    assert not should_incremental_write(
        40, recent, now, token_threshold=16_000, unprocessed_turns=12, turn_threshold=12,
    )
    # 12 substantive turns (>= 120 tokens) -> flush promptly without waiting for 16k!
    assert should_incremental_write(
        350, recent, now, token_threshold=16_000, unprocessed_turns=12, turn_threshold=12,
    )
    # Idle 20+ minutes -> default idle_after triggers flush.
    assert should_incremental_write(
        50, now - timedelta(minutes=21), now, token_threshold=16_000,
    )
    # Still active (10 min idle) -> does not trigger idle flush.
    assert not should_incremental_write(
        50, now - timedelta(minutes=10), now, token_threshold=16_000,
    )


@pytest.mark.parametrize("greeting", [
    "hi", "hello!", "hey", "ok", "thanks", "你好", "您好", "嗨", "好的，谢谢", "ok 继续",
])
def test_trivial_one_turn_greetings_skip_llm_on_idle_and_live(
    tmp_path, monkeypatch, greeting,
):
    import openprogram.state.paths as paths
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.state.memory import store, writing

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    db = SessionDB(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(writing, "_counter", lambda: len)
    monkeypatch.setattr(
        writing, "_agent",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("trivial greeting must not call LLM")),
    )
    store.ensure()
    owner = local_owner_authority()
    db.append_message("greet", {"id": "u1", "role": "user", "content": greeting, **owner})
    db.append_message("greet", {
        "id": "a1", "role": "assistant", "content": "Hello! How can I help?",
        "predecessor": "u1", **owner,
    })
    try:
        branch = db.get_branch("greet")
        # Live turn: does not flush.
        assert writing.write_session("greet", branch, token_threshold=1, force=False) is False
        # Idle flush (force=True): marks turns cleanly with zero LLM calls and zero organize counters.
        assert writing.write_session("greet", branch, token_threshold=16_000, force=True) is True
        updated = db.get_branch("greet")
        assert all(row.get(writing.WRITTEN_NODE_MARKER) == store.workspace_id() for row in updated)
        from openprogram.state.memory.runtime.state import RuntimeStateStore

        state = RuntimeStateStore(store.root()).load()
        assert state.local_batches == 0 and state.write_commits_since_global == 0
    finally:
        db.close()


def test_substantive_single_turn_and_long_reply_after_continue_are_still_written(
    tmp_path, monkeypatch,
):
    from openprogram.state.memory.runtime.state import ChatTurn
    from openprogram.state.memory.writing import is_trivial_batch

    # Real preference in 1 turn -> NOT trivial.
    pref = [ChatTurn("s1", "u1", 0, "user", "Remember I prefer dark mode and concise answers.")]
    assert is_trivial_batch(pref) is False

    # User said "继续" but assistant produced a long substantive plan -> NOT trivial.
    long_reply = [
        ChatTurn("s1", "u1", 0, "user", "继续"),
        ChatTurn("s1", "a1", 1, "assistant", "Architecture decision: " + "detailed spec " * 30),
    ]
    assert is_trivial_batch(long_reply) is False

    # Multi-turn conversation (2 user turns) -> NOT trivial even if brief.
    two_turns = [
        ChatTurn("s1", "u1", 0, "user", "hi"),
        ChatTurn("s1", "a1", 1, "assistant", "hello"),
        ChatTurn("s1", "u2", 2, "user", "ok"),
    ]
    assert is_trivial_batch(two_turns) is False


def test_config_backwards_compatibility_for_all_writer_and_retrieval_modes():
    from openprogram.state.memory import session_watcher
    from openprogram.state.memory.management.config import (
        COMPACTION_BATCH_TOKENS,
        DEFAULT_RETRIEVAL_METHOD,
        DEFAULT_WRITER_IDLE_MINUTES,
        DEFAULT_WRITER_TRIGGER,
        DEFAULT_WRITER_TRIGGER_TURNS,
        load_memory_config,
    )

    assert DEFAULT_WRITER_TRIGGER == "auto"
    assert DEFAULT_WRITER_IDLE_MINUTES == 20
    assert DEFAULT_WRITER_TRIGGER_TURNS == 12
    assert DEFAULT_RETRIEVAL_METHOD == "auto"
    assert session_watcher.DEFAULT_IDLE_MINUTES == 20

    # Explicit legacy settings continue to work identically.
    legacy = load_memory_config({
        "memory": {
            "writer": {"trigger": "compaction", "idle_minutes": 360, "trigger_turns": 0},
            "retrieval": {"method": "bm25", "embedding_model": "multilingual-e5-small"},
        }
    })
    assert legacy.writer_trigger == "compaction"
    assert legacy.write_batch_tokens == COMPACTION_BATCH_TOKENS
    assert legacy.writer_idle_minutes == 360
    assert legacy.writer_trigger_turns == 0
    assert legacy.retrieval_method == "bm25"
    assert legacy.retrieval_embedding_model == "multilingual-e5-small"


# ---------------------------------------------------------------------------
# 2. Auto Hybrid Retrieval, CJK/Bilingual Quality & Multilingual ONNX Models
# ---------------------------------------------------------------------------


def _write_topic(root: Path, rel: str, body: str) -> Path:
    path = root / "topics" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_auto_retrieval_activates_hybrid_when_available_and_falls_back_cleanly(
    tmp_path, monkeypatch,
):
    from openprogram.state.memory.management.transaction import TransactionError
    from openprogram.state.memory.retrieval import inspect

    _write_topic(tmp_path, "tools/cache.md", "# Cache\n\nRedis caches user sessions for one hour. ^c1000001\n")
    inspect._clear_search_index_cache_for_tests()

    # 1. Unavailable embeddings -> auto falls back seamlessly to bm25.
    monkeypatch.setattr(inspect, "embedding_is_available", lambda: False)
    res_offline = inspect.search(tmp_path, "Redis sessions", method="auto", top_k=5)
    assert res_offline["method"] == "bm25"
    assert res_offline["results"][0]["event_id"] == "c1000001"

    # 2. Available embeddings -> auto runs hybrid fusion automatically.
    class FakeEmbedding:
        def search(self, query, **kwargs):
            return [{
                "event": "c1000001", "path": "topics/tools/cache.md", "line": 3,
                "content": "Redis caches user sessions for one hour.", "similarity": 0.88,
            }]

    monkeypatch.setattr(inspect, "embedding_is_available", lambda: True)
    monkeypatch.setattr(inspect, "_embedding_index", lambda _root: FakeEmbedding())
    res_hybrid = inspect.search(tmp_path, "Redis sessions", method="auto", top_k=5)
    assert res_hybrid["method"] == "hybrid"
    assert res_hybrid["results"][0]["matched_by"] == ["bm25", "embedding"]

    # 3. Runtime EMBEDDING_UNAVAILABLE during auto -> graceful BM25 fallback,
    #    while explicit method="hybrid" still raises strictly.
    def broken_embed(*_a, **_k):
        raise TransactionError("EMBEDDING_UNAVAILABLE", "onnx failed at runtime")

    monkeypatch.setattr(inspect, "_embedding_search", broken_embed)
    res_fallback = inspect.search(tmp_path, "Redis sessions", method="auto", top_k=5)
    assert res_fallback["method"] == "bm25"
    assert res_fallback["results"][0]["event_id"] == "c1000001"
    with pytest.raises(TransactionError) as exc:
        inspect.search(tmp_path, "Redis sessions", method="hybrid", top_k=5)
    assert exc.value.code == "EMBEDDING_UNAVAILABLE"


def test_cjk_bigrams_fullwidth_and_mixed_bilingual_ranking(tmp_path):
    from openprogram.state.memory.retrieval import bm25, fusion, inspect, words

    # Fullwidth IME normalization matches ASCII terms.
    assert "redis" in words.tokenize("用Ｒｅｄｉｓ实现缓存")
    assert "a100" in words.tokenize("使用Ａ１００训练模型")
    # Chinese greetings yield no content terms.
    for greeting in ("你好", "您好", "嗨", "哈喽"):
        assert words.content_terms(greeting) == []

    # Mixed CJK + English query rescues substantive lone CJK noun ("狗", "猫")
    # without diluting content_terms coverage.
    assert "狗" in words.search_terms("狗的vet报告")
    assert "猫" in words.search_terms("猫的vaccine计划")
    assert "看" not in words.search_terms("帮我看一下PostgreSQL迁移脚本")

    # CJK bigrams now qualify for _tells() exact_terms + path_heading boosts.
    assert bm25._tells("青鸟") is True
    assert bm25._tells("缓存") is True
    assert bm25._tells("a") is False
    assert bm25._tells("ab") is False
    assert bm25._tells("abc") is True

    _write_topic(
        tmp_path, "项目/青鸟/缓存策略.md",
        "# 缓存策略\n\n青鸟用户资料在Redis中缓存一小时，修改头像后立即失效。 ^zh000001\n",
    )
    _write_topic(
        tmp_path, "生活/宠物.md",
        "# 宠物\n\n家里的狗上周去vet做了颈椎复查。 ^pet00001\n\n"
        "家里的猫下周去vet打vaccine疫苗。 ^pet00002\n",
    )
    inspect._clear_search_index_cache_for_tests()

    # Pure Chinese query gets exact_terms and path_heading rule boosts.
    zh_hits = bm25.MemoryBM25Index(tmp_path).search("青鸟缓存策略")
    assert zh_hits[0]["event_id"] == "zh000001"
    features = " ".join(zh_hits[0]["rule_features"])
    assert "exact_terms=" in features and "path_heading=" in features

    # Fullwidth mixed IME query finds the Redis note.
    fw_hits = inspect.search(tmp_path, "Ｒｅｄｉｓ缓存")
    assert fw_hits["results"][0]["event_id"] == "zh000001"

    # Mixed CJK single-char noun + English distinguishes dog vs cat.
    assert inspect.search(tmp_path, "狗的vet复查")["results"][0]["event_id"] == "pet00001"
    assert inspect.search(tmp_path, "猫的vet计划")["results"][0]["event_id"] == "pet00002"

    # Fusion auto-weighting recognizes bilingual code/product literals and
    # shifts weight toward BM25 when an English-only encoder handles CJK.
    assert fusion.embedding_weight("帮我查一下ResponseCache的配置") == 0.3
    assert fusion.embedding_weight("青鸟的PostgreSQL迁移脚本") == 0.3
    assert fusion.embedding_weight("请查看《架构文档》") == 0.3
    assert fusion.embedding_weight("我们平时喝什么茶", multilingual_encoder=False) == 0.25
    assert fusion.embedding_weight("我们平时喝什么茶", multilingual_encoder=True) == 0.5


def test_multilingual_onnx_model_presets_local_dir_and_pooling(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    from openprogram.state.memory.retrieval import embedding, embedding_model

    # Preset resolution.
    e5 = embedding_model.resolve_model_spec("multilingual-e5-small")
    assert e5.model_id == "intfloat/multilingual-e5-small"
    assert e5.multilingual is True
    assert e5.query_prefix == "query: " and e5.passage_prefix == "passage: "
    assert e5.pooling == "mean" and e5.max_seq_length == 512

    bge = embedding_model.resolve_model_spec("bge-small-zh")
    assert bge.model_id == "BAAI/bge-small-zh-v1.5"
    assert bge.multilingual is True and bge.pooling == "cls"
    assert bge.query_prefix != ""

    default_spec = embedding_model.resolve_model_spec("")
    assert default_spec.model_id == embedding_model.MODEL_ID
    assert default_spec.multilingual is False

    # Local ONNX directory resolution and offline cache detection.
    local_model_dir = tmp_path / "local-multilingual-e5"
    (local_model_dir / "onnx").mkdir(parents=True)
    (local_model_dir / "onnx" / "model.onnx").write_bytes(b"fake-onnx")
    (local_model_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
    local_spec = embedding_model.resolve_model_spec(str(local_model_dir))
    assert local_spec.local_dir == local_model_dir.resolve()
    assert local_spec.multilingual is True
    assert embedding_model.model_is_cached(str(local_model_dir)) is True

    # Verify OnnxEncoder handles E5 prefixes + CLS vs mean pooling cleanly.
    seen_texts: list[list[str]] = []

    class FakeEncoding:
        def __init__(self, n: int):
            self.ids = [1] * n
            self.attention_mask = [1] * n

    class FakeTokenizer:
        def enable_truncation(self, _n):
            pass

        def enable_padding(self):
            pass

        def encode_batch(self, items):
            seen_texts.append(list(items))
            return [FakeEncoding(2) for _ in items]

    class FakeSession:
        def __init__(self, *_a, **_k):
            pass

        def get_inputs(self):
            return [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")]

        def run(self, _out, feeds):
            bsz = feeds["input_ids"].shape[0]
            # Token 0 = [3, 0], Token 1 = [0, 4]: CLS -> [1, 0], Mean -> [0.6, 0.8].
            arr = np.tile(np.array([[[3.0, 0.0], [0.0, 4.0]]], dtype=np.float32), (bsz, 1, 1))
            return [arr]

    fake_ort = SimpleNamespace(
        SessionOptions=lambda: SimpleNamespace(log_severity_level=0),
        InferenceSession=FakeSession,
    )
    fake_tok = SimpleNamespace(Tokenizer=SimpleNamespace(from_file=lambda _p: FakeTokenizer()))
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setitem(sys.modules, "tokenizers", fake_tok)

    e5_enc = embedding_model.OnnxEncoder(local_model_dir, spec=e5)
    q_vec = e5_enc.encode_queries(["你好"])
    p_vec = e5_enc.encode_passages(["世界"])
    assert seen_texts == [["query: 你好"], ["passage: 世界"]]
    assert np.allclose(q_vec[0], [0.6, 0.8], atol=1e-5)
    assert np.allclose(p_vec[0], [0.6, 0.8], atol=1e-5)
    assert e5_enc.model_id == "intfloat/multilingual-e5-small"

    bge_enc = embedding_model.OnnxEncoder(local_model_dir, spec=bge)
    cls_vec = bge_enc.encode_queries(["测试"])
    assert np.allclose(cls_vec[0], [1.0, 0.0], atol=1e-5)

    # Live model switch reloads default encoder cleanly and isolates disk cache keys.
    loaded_models: list[str | None] = []
    current_cfg = {"model": ""}

    def fake_load_encoder(*, local_files_only=True, model=None):
        loaded_models.append(model)
        return SimpleNamespace(
            model_id=model or embedding_model.MODEL_ID,
            encode=lambda vals: np.ones((len(vals), 2), dtype="<f4"),
        )

    monkeypatch.setattr(embedding, "configured_model_id", lambda: current_cfg["model"])
    monkeypatch.setattr(embedding, "load_encoder", fake_load_encoder)
    embedding.forget_default_encoder()
    try:
        first = embedding.load_default_encoder()
        assert first.model_id == embedding_model.MODEL_ID
        current_cfg["model"] = "multilingual-e5-small"
        second = embedding.load_default_encoder()
        assert second.model_id == "multilingual-e5-small"
        assert loaded_models == [None, "multilingual-e5-small"]
    finally:
        embedding.forget_default_encoder()


# ---------------------------------------------------------------------------
# 3. Citation-Usage Feedback Loop in Nightly Organize, MEMORY.md & core.md
# ---------------------------------------------------------------------------


def _write_files(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


def test_recall_usage_is_privacy_preserving_and_tracks_multi_layer_and_hidden_citations(
    tmp_path, monkeypatch,
):
    from openprogram.state.memory import local_backend, project_layer
    from openprogram.state.memory.retrieval.layers import Layer, LayeredMemory
    from openprogram.state.memory.runtime import recall_usage

    proj_root = tmp_path / "project_mem"
    pers_root = tmp_path / "personal_mem"
    _write_topic(
        proj_root, "api.md",
        "# API\n\nAtlas billing deploys to Frankfurt on Postgres 17. ^proj0001\n",
    )
    _write_topic(
        pers_root, "prefs.md",
        "# Prefs\n\nOwner prefers oolong tea in the morning. ^pers0001\n",
    )
    monkeypatch.setattr(
        project_layer, "read_layers",
        lambda session_id=None, **_: LayeredMemory(
            [Layer("project", proj_root), Layer("personal", pers_root)],
        ),
    )
    from openprogram.state.memory.management.config import MemoryConfig

    monkeypatch.setattr(
        local_backend, "load_memory_config",
        lambda: MemoryConfig(retrieval_method="bm25"),
    )

    backend = local_backend.LocalMemoryBackend()
    secret_query = "SECRET_QUERY_TOKEN_991 Atlas Postgres oolong tea"
    out = backend.search(secret_query, session_id="secret-session-id-xyz")
    assert "Postgres 17" in out and "oolong tea" in out

    # Usage recorded separately per workspace without leaking query, content, or session ID.
    proj_raw = (proj_root / ".scriptorium" / recall_usage.USAGE_FILE).read_text(encoding="utf-8")
    pers_raw = (pers_root / ".scriptorium" / recall_usage.USAGE_FILE).read_text(encoding="utf-8")
    for raw in (proj_raw, pers_raw):
        assert "SECRET_QUERY_TOKEN_991" not in raw
        assert "secret-session-id-xyz" not in raw
        assert "Postgres" not in raw and "oolong" not in raw
    proj_data = json.loads(proj_raw)
    pers_data = json.loads(pers_raw)
    assert proj_data["blocks"]["proj0001"]["hits"] == 1
    assert proj_data["blocks"]["proj0001"]["topic"] == "topics/api.md"
    assert pers_data["blocks"]["pers0001"]["hits"] == 1
    assert pers_data["blocks"]["pers0001"]["topic"] == "topics/prefs.md"

    # Hidden citation extraction strips markers cleanly and weights citations 2x.
    reply = "Use Postgres 17 in Frankfurt. <!-- mem-cite:proj0001, topics/prefs.md#^pers0001 -->"
    cleaned = backend.record_citations(reply, session_id="secret-session-id-xyz")
    assert cleaned == "Use Postgres 17 in Frankfurt."
    assert "mem-cite" not in cleaned
    proj_after = recall_usage.load(proj_root)
    assert proj_after["blocks"]["proj0001"]["citations"] == 1
    # Weighted utility (1 recall + 2*1 citation) > recall-only (1 recall).
    recall_only_u = recall_usage.block_utility({
        "hits": 1, "citations": 0,
        "last_recalled_at": proj_after["blocks"]["proj0001"]["last_recalled_at"],
    })
    cited_u = recall_usage.block_utility(proj_after["blocks"]["proj0001"])
    assert cited_u > recall_only_u

    # Byte-budget fidelity: hits dropped by RECALL_MAX_BYTES are not counted.
    rendered, included = local_backend._render_recall_with_used(
        [
            {"path": "topics/a.md", "event_id": "keep1:1", "content": "fact " * 200},
            {"path": "topics/b.md", "event_id": "drop1:1", "content": "other " * 400},
        ],
        budget=1_200,
    )
    assert "keep1" in rendered and "drop1" not in rendered
    assert [hit["event_id"] for hit in included] == ["keep1:1"]


def test_organize_ranking_guidance_pruning_and_move_carry(tmp_path, monkeypatch):
    from openprogram.state.memory import organizing
    from openprogram.state.memory.management import api
    from openprogram.state.memory.runtime import recall_usage

    root = _write_files(tmp_path / "mem", {
        "topics/core.md": (
            "# Core\n\n"
            "Always reply concisely in Chinese.[^e-1111111111] ^oldcore1\n\n"
            "[^e-1111111111]: Time: `2026-09-01`; Sources: [rule](/s/s1#m1)\n"
        ),
        "topics/legacy.md": (
            "# Legacy\n\n"
            "Legacy printer IP was 10.0.0.5.[^e-4444444444] ^oldnote1\n\n"
            "[^e-4444444444]: Time: `2026-09-01`; Sources: [printer](/s/s1#m4)\n"
        ),
        "topics/alpha.md": (
            "# Alpha\n\n"
            "Unrecalled note created today, edited.[^e-2222222222] ^fresh001\n\n"
            "[^e-2222222222]: Time: `2026-12-28`; Sources: [alpha](/s/s1#m2)\n"
        ),
        "topics/zebra.md": (
            "# Zebra\n\n"
            "Always run ruff before committing; mandatory.[^e-3333333333] ^hotrule1\n\n"
            "[^e-3333333333]: Time: `2026-12-20`; Sources: [ruff](/s/s1#m3)\n"
        ),
    })
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    base_commit = "base-commit-sha"
    # Record frequent recalls on topics/zebra.md#^hotrule1 and an orphaned block.
    for _ in range(4):
        recall_usage.record_recalls(
            root, [("hotrule1", "topics/zebra.md")], now=now - timedelta(days=1),
        )
    recall_usage.record_recalls(root, [("deleted99", "topics/gone.md")], now=now - timedelta(days=40))

    # Simulate alpha, legacy, and zebra changed since base_commit (leaving topics/core.md untouched).
    monkeypatch.setattr(
        organizing, "changed_topics",
        lambda *_a, **_k: {"topics/alpha.md", "topics/legacy.md", "topics/zebra.md"},
    )
    monkeypatch.setattr(organizing, "head", lambda *_a, **_k: "head-commit-sha")
    monkeypatch.setattr(organizing, "git_commit_state", lambda *_a, **_k: None)

    # classify_usage strictly exempts topics/core.md (always-on standing rules must
    # never be flagged stale for 0 BM25 recalls), marks old non-core note stale,
    # protects fresh001 (<30d), and marks hotrule1 as a hot promotion candidate.
    classified = recall_usage.classify_usage(
        root, ["topics/core.md", "topics/legacy.md", "topics/alpha.md", "topics/zebra.md"], now=now,
    )
    assert [b["memory_id"] for b in classified["hot_blocks"]] == ["hotrule1"]
    assert [b["memory_id"] for b in classified["stale_blocks"]] == ["oldnote1"]

    # organize_scope automatically pulls topics/core.md in (because hotrule1 qualifies
    # for promotion) and ranks zebra before alpha!
    scope = organizing.organize_scope(root, base_commit, now=now)
    assert "topics/core.md" in scope
    assert scope.index("topics/zebra.md") < scope.index("topics/alpha.md")

    # organize_topics injects the concise Recall & citation usage section into task prompt.
    captured: dict = {}
    monkeypatch.setattr(api, "_run_agent", lambda *a, **kw: captured.update(kw) or [])
    api.organize_topics(root, agent=object(), touched=set(scope))
    assert "Recall & citation usage" in captured["task"]
    assert "topics/zebra.md#^hotrule1" in captured["task"]
    assert "topics/legacy.md#^oldnote1" in captured["task"]
    assert "topics/core.md#^oldcore1" not in captured["task"]

    # organize_changed prunes orphaned entries from recall-usage.json.
    monkeypatch.setattr(
        organizing, "organize_topics",
        lambda *_a, touched, **_k: [{"tool": "commit", "status": "ok", "topic_paths": sorted(touched)}],
    )
    report = organizing.organize_changed(root, agent=object(), force=True, now=now)
    assert report["status"] == "ok"
    assert report["usage_pruned"] >= 2  # deleted99 block + topics/gone.md topic
    after = recall_usage.load(root)
    assert "deleted99" not in after["blocks"]
    assert "topics/gone.md" not in after["topics"]
    assert "hotrule1" in after["blocks"]

    # Moving a Topic file carries its recall usage to the new path.
    assert recall_usage.carry_moves(root, {"zebra.md": "rules/zebra.md"}) is True
    moved_data = recall_usage.load(root)
    assert moved_data["blocks"]["hotrule1"]["topic"] == "topics/rules/zebra.md"
    assert "topics/rules/zebra.md" in moved_data["topics"]
    assert "topics/zebra.md" not in moved_data["topics"]


def test_memory_map_and_core_overflow_promote_recalled_facts(tmp_path):
    from openprogram.state.memory.runtime import (
        core_pins,
        derived_views,
        memory_guide,
        recall_usage,
    )

    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)

    # 1. MEMORY.md map fitting is KV-cache-pure: live recall_usage mutations never
    #    change fit_map(); committed recent_events.jsonl promotes the active section.
    filler = "x" * 1_600
    text = (
        "# Memory map\n\nOverview.\n\n"
        f"## Devices\n\n- `topics/devices/printer.md` {filler}\n\n"
        f"## Rules\n\n- `topics/rules/style.md` {filler}\n\n"
        f"## Archive\n\n- `topics/archive/old.md` {filler}\n"
    )
    before_recall = memory_guide.fit_map(text, 2_400, tmp_path)
    for _ in range(5):
        recall_usage.record_recalls(
            tmp_path, [("rule001", "topics/rules/style.md")], now=now,
        )
    assert memory_guide.fit_map(text, 2_400, tmp_path) == before_recall

    (tmp_path / "topics" / "rules").mkdir(parents=True, exist_ok=True)
    (tmp_path / "topics" / "rules" / "style.md").write_text(
        "# Style\n\nPrefer ruff. ^rule001\n", encoding="utf-8",
    )
    (tmp_path / "recent_events.jsonl").write_text(
        json.dumps({"memory_id": "rule001", "topic_path": "rules/style.md", "action": "write"}) + "\n",
        encoding="utf-8",
    )
    shown = memory_guide.fit_map(text, 2_400, tmp_path)
    assert "## Rules" in shown
    assert "## Devices" not in shown and "## Archive" not in shown

    # 2. topics/core.md overflow prioritizes explicitly pinned blocks (via core-pins.json)
    #    first while keeping original file order, and measures stripped tokens (not footnotes).
    (tmp_path / "topics").mkdir(parents=True, exist_ok=True)
    paragraphs = []
    for idx in range(10):
        paragraphs.append(
            f"Standing fact number {idx} with details about workflow {idx}.[^e-1f4c7a2b{idx:02d}] ^core{idx:04d}\n\n"
            f"[^e-1f4c7a2b{idx:02d}]: Time: `2026-01-01`; Sources: [chat](/s/s1#m{idx})\n"
        )
    (tmp_path / "topics" / "core.md").write_text(
        "# Core\n\n## Preferences\n\n" + "\n".join(paragraphs), encoding="utf-8",
    )
    # Pin later blocks core0007 and core0009.
    core_pins.set_pinned(tmp_path, "core0009", True)
    core_pins.set_pinned(tmp_path, "core0007", True)

    block = derived_views.render_core_block(tmp_path, budget_tokens=60)
    rendered = memory_guide.split((tmp_path / "MEMORY.md").read_text(encoding="utf-8"))[1]
    assert block.tokens <= 60
    assert block.master_tokens > 60
    assert set(block.pinned) == {"core0007", "core0009"}
    assert "^core0009" in rendered
    assert "^core0007" in rendered
    assert "## Preferences" in rendered
    # Original file order preserved among kept paragraphs.
    assert rendered.index("^core0007") < rendered.index("^core0009")
    # Unpinned blocks dropped instead of pinned ones.
    assert block.dropped
    assert "core0009" not in block.dropped and "core0007" not in block.dropped


def test_cached_embedding_index_switches_models_live_across_dimension_changes(
    tmp_path, monkeypatch,
):
    np = pytest.importorskip("numpy")
    from openprogram.state.memory.retrieval import embedding, inspect

    _write_topic(
        tmp_path, "infra.md",
        "# Infra\n\nRedis runs on port 6379 with TLS enabled. ^emb00001\n",
    )
    inspect._clear_search_index_cache_for_tests()
    embedding.forget_default_encoder()

    current = {"model": "model-a"}
    dims = {"model-a": 4, "model-b": 8}

    class FakeEncoder:
        def __init__(self, model_id: str, dim: int):
            self.model_id = model_id
            self.model_name = model_id
            self.dim = dim

        def encode(self, texts):
            return np.ones((len(texts), self.dim), dtype="<f4")

    monkeypatch.setattr(embedding, "configured_model_id", lambda: current["model"])
    monkeypatch.setattr(
        embedding, "load_encoder",
        lambda *, local_files_only=True, model=None: FakeEncoder(
            model or "model-a", dims[model or "model-a"],
        ),
    )
    monkeypatch.setattr(inspect, "embedding_is_available", lambda: True)

    try:
        # First search populates cached MemoryEmbeddingIndex with model-a (dim 4).
        res_a = inspect.search(tmp_path, "Redis TLS", method="embedding")
        assert res_a["results"][0]["event_id"] == "emb00001"
        cached_idx = inspect._embedding_index(tmp_path)
        assert cached_idx.encoder.model_id == "model-a"
        assert cached_idx._vectors.shape[1] == 4

        # Live switch to model-b (dim 8) through the SAME cached MemoryEmbeddingIndex.
        current["model"] = "model-b"
        res_b = inspect.search(tmp_path, "Redis TLS", method="embedding")
        assert res_b["results"][0]["event_id"] == "emb00001"
        assert cached_idx.encoder.model_id == "model-b"
        assert cached_idx._vectors.shape[1] == 8
    finally:
        embedding.forget_default_encoder()
        inspect._clear_search_index_cache_for_tests()


def test_install_default_model_honors_configured_preset_and_local_dir(tmp_path, monkeypatch):
    from openprogram.state.memory.retrieval import embedding_model

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setattr(embedding_model, "activate_packages", lambda: None)
    monkeypatch.setattr(embedding_model, "configured_model_id", lambda: "multilingual-e5-small")

    seen: list[tuple[str, dict]] = []

    def fake_snapshot_download(model_id, **kwargs):
        seen.append((model_id, kwargs))
        snap = (
            embedding_model.huggingface_model_folder(model_id)
            / "snapshots"
            / "rev-e5"
        )
        (snap / "onnx").mkdir(parents=True, exist_ok=True)
        (snap / "onnx" / "model.onnx").write_bytes(b"fake-e5")
        (snap / "tokenizer.json").write_text("{}", encoding="utf-8")
        return str(snap)

    monkeypatch.setitem(
        sys.modules, "huggingface_hub",
        SimpleNamespace(snapshot_download=fake_snapshot_download),
    )
    monkeypatch.setitem(
        sys.modules, "huggingface_hub.utils",
        SimpleNamespace(disable_progress_bars=lambda: None),
    )

    embedding_model.install_default_model()
    assert seen and seen[0][0] == "intfloat/multilingual-e5-small"
    assert embedding_model.model_is_cached() is True

    # Local directory missing ONNX files fails cleanly instead of downloading wrong model.
    incomplete_local = tmp_path / "all-minilm-local"
    incomplete_local.mkdir()
    local_spec = embedding_model.resolve_model_spec(str(incomplete_local))
    assert local_spec.local_dir == incomplete_local.resolve()
    assert local_spec.multilingual is False
    monkeypatch.setattr(embedding_model, "configured_model_id", lambda: str(incomplete_local))
    with pytest.raises(OSError, match="missing ONNX/tokenizer files"):
        embedding_model.install_default_model()


def test_recall_usage_corrupt_numbers_and_strip_hidden_citations_indentation(tmp_path):
    from openprogram.state.memory.runtime import recall_usage

    # Corrupt numeric fields degrade cleanly to 0 rather than crashing load/utility/record/moves.
    usage_path = tmp_path / ".scriptorium" / recall_usage.USAGE_FILE
    usage_path.parent.mkdir(parents=True, exist_ok=True)
    usage_path.write_text(
        json.dumps({
            "version": 1,
            "blocks": {
                "b1": {
                    "topic": "topics/a.md",
                    "hits": "not-a-number",
                    "citations": True,
                    "last_recalled_at": "2026-12-29T00:00:00+00:00",
                },
            },
            "topics": {
                "topics/a.md": {
                    "hits": -5,
                    "citations": "bad",
                    "last_recalled_at": "2026-12-29T00:00:00+00:00",
                },
            },
        }),
        encoding="utf-8",
    )
    loaded = recall_usage.load(tmp_path)
    assert loaded["blocks"]["b1"]["hits"] == 0
    assert loaded["blocks"]["b1"]["citations"] == 0
    assert loaded["topics"]["topics/a.md"]["hits"] == 0
    assert loaded["topics"]["topics/a.md"]["citations"] == 0
    assert recall_usage.block_utility({"hits": "oops", "citations": True}) == 0.0
    assert recall_usage.record_recalls(tmp_path, [("b1", "topics/a.md")]) == 1
    assert recall_usage.load(tmp_path)["blocks"]["b1"]["hits"] == 1
    assert recall_usage.carry_moves(tmp_path, {"a.md": "b.md"}) is True

    # strip_hidden_citations preserves leading indentation and line structure.
    assert (
        recall_usage.strip_hidden_citations("  Indented\n  <!-- mem-cite:a1 -->")
        == "  Indented"
    )
    assert (
        recall_usage.strip_hidden_citations("  Indented\n  <!-- mem-cite:a1 -->\n")
        == "  Indented\n"
    )
    assert (
        recall_usage.strip_hidden_citations("Hello <!-- mem-cite:a1 --> world")
        == "Hello world"
    )
    assert (
        recall_usage.strip_hidden_citations("Use Postgres 17. <!-- mem-cite:a1 -->")
        == "Use Postgres 17."
    )


def test_live_turn_tracker_stays_armed_bounds_cache_and_bypasses_when_zero(monkeypatch):
    from openprogram.state.memory import local_backend, writing
    from openprogram.state.memory.management.config import MemoryConfig

    tracker = writing._LiveTurnTracker()
    # Cadence 6: turns 1..5 return False; turn 6 returns True and stays armed for turn 7+
    # until reset() is explicitly called after an actual write/compaction.
    assert [tracker.hit("s-arm", 6) for _ in range(5)] == [False] * 5
    assert tracker.hit("s-arm", 6) is True
    assert tracker.hit("s-arm", 6) is True  # still armed after sub-threshold check
    tracker.reset("s-arm")
    assert tracker.hit("s-arm", 6) is False  # fresh cadence after write

    # Bounded session map evicts oldest entries cleanly.
    small = writing._LiveTurnTracker()
    small._MAX_SESSIONS = 4
    for i in range(6):
        small.hit(f"s-{i}", 6)
    assert len(small._counts) <= 4
    assert "s-0" not in small._counts and "s-5" in small._counts

    # auto mode with writer_trigger_turns=0 bypasses live_turn_due on every turn.
    calls: list[dict] = []
    monkeypatch.setattr(
        local_backend, "load_memory_config",
        lambda: MemoryConfig(
            writer_enabled=True, writer_trigger="auto", writer_trigger_turns=0,
        ),
    )
    monkeypatch.setattr(
        writing, "live_turn_due",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must bypass live_turn_due")),
    )
    monkeypatch.setattr(writing, "write_due", lambda _sid: False)
    monkeypatch.setattr(writing, "write", lambda sid, msgs=None, **kw: calls.append(kw) or None)
    local_backend.LocalMemoryBackend().write("s-zero-turns")
    assert len(calls) == 1
    assert "turn_threshold" not in calls[0]
