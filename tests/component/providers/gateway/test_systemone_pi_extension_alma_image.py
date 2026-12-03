"""The gateway's decision models and ``/v1/systemone``, Pi's extension, and the
model the gateway draws with, after yetone/magpie's tests of them
(``internal/provider/decide_test.go``, ``decide_ark_test.go``,
``decide_bailian_test.go``, ``decide_google_test.go``,
``decide_openrouter_test.go``, ``ollama_decide_test.go``,
``internal/gateway/decisions_systemone_test.go``,
``internal/agent/pi_extension_test.go``, ``alma_test.go``; MIT License,
Copyright (c) yetone)."""
from __future__ import annotations

import json

import pytest

from .test_gateway_magpie_gaps import Vendor, _app
from .test_pi_agents import MODELS as PI_MODELS
from .test_pi_agents import _json, _write, home  # noqa: F401 - Pi's home fixture

BASES = {"bailian-plan": "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
         "qwen": "https://maas.qianwenaiapi.com/apps/anthropic",
         "ark": "https://ark.cn-beijing.volces.com/api/v3",
         "ark-coding": "https://ark.cn-beijing.volces.com/api/coding/v3",
         "google": "https://generativelanguage.googleapis.com/v1beta",
         "openrouter": "https://openrouter.ai/api/v1",
         "opencode": "https://opencode.ai/zen/v1",
         "opencode-go": "https://opencode.ai/zen/go/v1",
         "ollama": "http://localhost:11434/v1",
         "openai": "https://api.openai.com/v1",
         "deepseek": "https://api.deepseek.com/v1"}
ROWS = {"openai": [{"id": "gpt-5.5"}, {"id": "gpt-image-2", "input_cost": 5, "output_cost": 30,
                                       "input_modalities": ["text", "image"], "release_date": "2026-04-01"},
                   {"id": "gpt-image-1", "input_cost": 5, "output_cost": 40}],
        "openrouter": [{"id": "google/gemini-3-pro-image", "output_modalities": ["image", "text"],
                        "input_cost": 2, "output_cost": 12, "release_date": "2026-02-01"}]}
OPENROUTER_LIST = {"data": [{"id": "liquid/d1", "name": "Liquid: D1", "context_length": 32768,
                             "architecture": {"input_modalities": ["text"]}},
                            {"id": "cloudflare/clef", "name": "Cloudflare: Clef",
                             "architecture": {"input_modalities": ["text", "image"]}}]}
OPENCODE_LIST = {"data": [{"id": "jev-1.14", "name": "Jev 1.14", "type": "decision"},
                          {"id": "gemini-decision-1", "name": "Gemini Decision 1", "type": "decision"},
                          {"id": "glm-5.3", "name": "GLM-5.3"}]}
OLLAMA_TAGS = {"models": [{"name": "clef:latest", "model": "clef:latest", "capabilities": ["decision", "vision"],
                           "details": {"context_length": 65536}},
                          {"name": "qwen3:8b", "model": "qwen3:8b", "capabilities": ["completion", "tools"]}]}


@pytest.fixture
def deciding(monkeypatch, models):
    """OpenProgram's providers at the given addresses, each list a provider
    gives read from the fakes above, every vendor call answered by a fake."""
    from openprogram.models.gateway import media, systemone
    from .conftest import MODELS
    fake = Vendor()
    fake.providers = list(BASES)
    fake.lists = {"https://openrouter.ai/api/v1/models?output_modalities=decisions": OPENROUTER_LIST,
                  "https://opencode.ai/zen/v1/models": OPENCODE_LIST,
                  "https://opencode.ai/zen/go/v1/models": OPENCODE_LIST,
                  "http://localhost:11434/api/tags": OLLAMA_TAGS}
    fake.fetched = []

    def fetch(url, key):
        fake.fetched.append((url, key))
        found = fake.lists.get(url)
        return None if found is None else json.dumps(found).encode()

    monkeypatch.setattr(media, "_providers", lambda: list(fake.providers))
    monkeypatch.setattr(media, "_provider_rows", lambda p: [dict(r) for r in ROWS.get(p, [])])
    monkeypatch.setattr(media, "_provider_label", lambda p: p.title())
    monkeypatch.setattr(media, "_api", lambda p: "google-generative-ai" if p == "google" else "openai-completions")
    monkeypatch.setattr(media, "native_base", lambda p: BASES[p])
    monkeypatch.setattr(media, "_key", lambda p: "" if p == "ollama" else "key-" + p)
    monkeypatch.setattr(media, "_send", fake.send)
    monkeypatch.setattr(media, "_record", lambda *a: fake.recorded.append(a))
    monkeypatch.setattr(systemone, "_fetch", fetch)
    systemone.forget_lists()
    models(MODELS)
    yield fake
    systemone.forget_lists()


# Which providers decide, and which models

def test_each_provider_decides_where_magpies_presets_say(deciding) -> None:
    from openprogram.models.gateway.systemone import decider
    got = {p: (d.base, d.via) if d else None for p in BASES for d in [decider(p)]}
    assert got["bailian-plan"] == ("https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1", "systemone")
    # the Qwen AI platform given its Anthropic base still decides at compatible-mode
    assert got["qwen"] == ("https://maas.qianwenaiapi.com/compatible-mode/v1", "systemone")
    assert got["ark"] == ("https://ark.cn-beijing.volces.com/api/v1", "systemone")
    assert got["ark-coding"] is None  # the plans' paths answer System One nothing
    assert got["google"] == ("https://generativelanguage.googleapis.com/v1beta", "google")
    assert got["openrouter"] == ("https://openrouter.ai/api/v1", "systemone")
    assert got["opencode"] == ("https://opencode.ai/zen/v1", "systemone")
    assert got["opencode-go"] == ("https://opencode.ai/inference/go/systemone/v1", "systemone")
    assert got["ollama"] == ("http://localhost:11434/v1", "systemone")
    assert got["openai"] is None and got["deepseek"] is None


def test_the_decision_models_listed(deciding) -> None:
    from openprogram.models.gateway.systemone import decision_models
    found = {m["id"]: m for m in decision_models()}
    assert list(found) == ["bailian-plan/decision-model-preview", "qwen/decision-model-preview",
                           "ark/doubao-seed-2-1-lite-260915", "google/gemini-decision-1",
                           "openrouter/liquid/d1", "openrouter/cloudflare/clef",
                           "opencode/jev-1.14", "opencode/gemini-decision-1",
                           "opencode-go/jev-1.14", "opencode-go/gemini-decision-1", "ollama/clef:latest"]
    assert found["google/gemini-decision-1"]["images"] is True
    assert found["google/gemini-decision-1"]["context"] == 262_144
    # only Google's is carried a request's images: a Clef elsewhere is asked on System One
    assert found["openrouter/cloudflare/clef"]["images"] is False
    assert found["ollama/clef:latest"]["images"] is False
    assert found["openrouter/liquid/d1"]["context"] == 32768
    assert found["bailian-plan/decision-model-preview"]["label"] == "Decision model (preview) · Bailian-Plan"
    assert ("http://localhost:11434/api/tags", "") in deciding.fetched


def test_lists_are_kept_and_openrouter_is_jev_until_its_list_is_read(deciding, monkeypatch) -> None:
    from openprogram.models.gateway import systemone
    deciding.providers = ["openrouter", "opencode"]
    deciding.lists.clear()
    assert [m["id"] for m in systemone.decision_models()] == ["openrouter/~typesafe/jev-latest"]
    deciding.lists["https://openrouter.ai/api/v1/models?output_modalities=decisions"] = OPENROUTER_LIST
    reads = len(deciding.fetched)
    systemone.decision_models()
    assert len(deciding.fetched) == reads  # a failed read is tried again only later
    systemone.forget_lists()
    assert "openrouter/liquid/d1" in [m["id"] for m in systemone.decision_models()]
    # a read list is kept through one that fails, and read again within the hour no more
    monkeypatch.setattr(systemone, "LIST_SECONDS", 0.0)
    deciding.lists.clear()
    assert "openrouter/liquid/d1" in [m["id"] for m in systemone.decision_models()]


def test_route_takes_a_provider_its_model_or_a_bare_id(deciding) -> None:
    from openprogram.models.gateway.conversion import GatewayError
    from openprogram.models.gateway.systemone import route
    found, model = route("ark/doubao-seed-2-1-lite-260915")
    assert (found.provider, model) == ("ark", "doubao-seed-2-1-lite-260915")
    assert route("openprogram:google")[1] == "gemini-decision-1"
    assert route("liquid/d1")[0].provider == "openrouter"
    assert route("openrouter/liquid/d1:free")[1] == "liquid/d1:free"  # OpenRouter's variant
    for asked, status, said in (("decision-model-preview", 400, "bailian-plan/decision-model-preview or "
                                 "qwen/decision-model-preview"),
                                ("ark/doubao-pro", 400, "is not a decision model of ark"),
                                ("jev-9", 404, "knows no decision model"), ("", 400, "names no model")):
        with pytest.raises(GatewayError) as refused:
            route(asked)
        assert refused.value.status == status and said in refused.value.message, asked


# /v1/systemone

QUESTIONS = {"kind": {"type": "choice", "instructions": "Which kind?", "criteria": {"code": "writing code", "other": None}},
             "hard": {"type": "score", "instructions": "How hard?", "criteria": ["easy", "hard"]},
             "done": {"type": "noul", "instructions": "Is it done?", "criteria": {"true": "yes", "false": "no"}}}


def test_system_one_goes_to_the_vendor_with_openprograms_key(deciding) -> None:
    deciding.replies = [(200, {"model": "doubao-seed-2-1-lite-260915", "answers": {"kind": {"choice": "code"}},
                               "usage": {"input_tokens": 12, "output_tokens": 1}})]
    reply = _app().post("/gateway/openai/v1/systemone", json={"model": "ark/doubao-seed-2-1-lite-260915",
                                                              "state": "fix the bug", "questions": QUESTIONS},
                        headers={"Authorization": "Bearer the-agents-key"})
    assert reply.status_code == 200 and reply.json()["answers"]["kind"]["choice"] == "code"
    call = deciding.calls[0]
    assert call["url"] == "https://ark.cn-beijing.volces.com/api/v1/systemone"
    assert call["headers"]["Authorization"] == "Bearer key-ark" and call["headers"]["ark-beta-systemone-api"] == "true"
    assert call["json"]["model"] == "doubao-seed-2-1-lite-260915" and call["json"]["questions"] == QUESTIONS
    assert deciding.recorded[0][:2] == ("ark", "doubao-seed-2-1-lite-260915")
    assert deciding.recorded[0][4:] == (12, 1)


def test_google_is_asked_in_its_own_shape_and_answers_in_system_ones(deciding) -> None:
    deciding.replies = [(200, {"model": "gemini-decision-1", "answers": {"done": {"type": "noul", "noul": 0.9}},
                               "usage": {"total_input_tokens": 40, "total_output_tokens": 0}}),
                        (200, {"answers": {}, "prompt_feedback": {"block_reason": "SAFETY",
                                                                  "block_reason_message": "unsafe"}})]
    body = {"model": "google/gemini-decision-1", "state": {"messages": [{"role": "user", "content": "hi"}]},
            "questions": QUESTIONS, "images": ["data:image/png;base64,AAAA"],
            "audio": ["https://example.com/a/clip.MP3?x=1"]}
    reply = _app().post("/gateway/openai/v1/systemone", json=body)
    assert reply.json() == {"answers": {"done": {"type": "noul", "noul": 0.9}},
                            "usage": {"input_tokens": 40, "output_tokens": 0}, "model": "gemini-decision-1"}
    call = deciding.calls[0]
    assert call["url"] == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert call["headers"]["x-goog-api-key"] == "key-google" and "Authorization" not in call["headers"]
    sent = call["json"]
    assert sent["input"] == [{"type": "text", "text": '{"messages":[{"role":"user","content":"hi"}]}'},
                             {"type": "image", "data": "AAAA", "mime_type": "image/png"},
                             {"type": "audio", "uri": "https://example.com/a/clip.MP3?x=1", "mime_type": "audio/mp3"}]
    assert "state" not in sent and "images" not in sent and "audio" not in sent
    assert sent["questions"]["kind"]["criteria"] == {"code": "writing code", "other": ""}
    assert sent["questions"]["done"]["criteria"] == {"true_description": "yes", "false_description": "no"}
    blocked = _app().post("/gateway/openai/v1/systemone", json={"model": "google", "state": "x", "questions": QUESTIONS})
    assert blocked.status_code == 400 and "Google blocked the input (SAFETY): unsafe" in blocked.text


def test_audio_goes_only_to_a_model_that_reads_it(deciding) -> None:
    app = _app()
    refused = app.post("/gateway/openai/v1/systemone", json={"model": "bailian-plan", "state": "x",
                                                             "questions": QUESTIONS, "audio": ["data:audio/wav;base64,AA"]})
    assert refused.status_code == 400 and "can't take audio" in refused.text
    bad = app.post("/gateway/openai/v1/systemone", json={"model": "google", "state": "x", "audio": "nope"})
    assert bad.status_code == 400 and '"audio" is a list of audio URLs' in bad.json()["error"]["message"]
    assert app.post("/gateway/openai/v1/systemone", content=b"[1]").status_code == 400
    assert deciding.calls == []


def test_gpt_6_luna_is_asked_on_openais_decisions_api_translated(deciding) -> None:
    deciding.replies = [(200, {"model": "gpt-6-luna", "usage": {"input_tokens": 30, "output_tokens": 0},
                               "answers": [{"type": "choice", "name": "kind", "choice": "code", "confidence": 0.8,
                                            "probabilities": [{"value": "code", "probability": 0.9},
                                                              {"value": "other", "probability": 0.1}]},
                                           {"type": "score", "name": "hard", "score": 1, "confidence": 0.5,
                                            "probabilities": [{"label": "easy", "probability": 0.25},
                                                              {"label": "hard", "probability": 0.75}]},
                                           {"type": "refusal", "name": "done"}]})]
    reply = _app().post("/gateway/openai/v1/systemone", json={"model": "gpt-6-luna", "state": "fix it",
                                                              "questions": QUESTIONS})
    assert reply.status_code == 200
    assert reply.json()["answers"] == {
        "kind": {"type": "choice", "choice": "code", "confidence": 0.8, "probabilities": {"code": 0.9, "other": 0.1}},
        "hard": {"type": "score", "score": 1, "confidence": 0.5, "probabilities": {"easy": 0.25, "hard": 0.75}},
        "done": {"type": "refusal"}}
    call = deciding.calls[0]
    assert call["url"] == "https://api.openai.com/v1/decisions" and call["headers"]["Authorization"] == "Bearer key-openai"
    assert call["json"] == {"model": "gpt-6-luna", "input": "fix it", "questions": [
        {"name": "kind", "instructions": "Which kind?", "type": "choice",
         "choices": [{"value": "code", "description": "writing code"}, {"value": "other"}]},
        {"name": "hard", "instructions": "How hard?", "type": "score", "levels": [{"label": "easy"}, {"label": "hard"}]},
        {"name": "done", "instructions": "Is it done?", "type": "predicate"}]}
    bad = _app().post("/gateway/openai/v1/systemone", json={"model": "gpt-6-luna", "state": "x",
                                                            "questions": QUESTIONS, "assets": []})
    assert bad.status_code == 400 and '"assets" has no counterpart' in bad.json()["error"]["message"]


def test_a_vendors_refusal_is_the_gateways_error(deciding) -> None:
    deciding.replies = [(401, {"error": {"message": "bad key"}}), (404, {"error": {"message": "no route"}})]
    app = _app()
    refused = app.post("/gateway/openai/v1/systemone", json={"model": "qwen", "state": "x", "questions": QUESTIONS})
    assert refused.status_code == 502 and "credential for qwen was refused: bad key" in refused.text
    gone = app.post("/gateway/openai/v1/systemone", json={"model": "jev-1.14", "state": "x", "questions": QUESTIONS})
    assert gone.status_code == 400  # served by both OpenCode Zen and Go
    gone = app.post("/gateway/openai/v1/systemone", json={"model": "opencode/jev-1.14", "state": "x",
                                                          "questions": QUESTIONS})
    assert gone.status_code == 404 and deciding.calls[-1]["url"] == "https://opencode.ai/zen/v1/systemone"
    assert deciding.recorded == []


def test_confidence_is_system_ones() -> None:
    from openprogram.models.gateway.systemone import confidence
    assert confidence({"a": 1.0}) == 1.0
    assert confidence({"a": 0.5, "b": 0.5}) == 0.0
    assert round(confidence({"a": 0.87, "b": 0.1, "c": 0.03}), 3) == 0.805


# The model the gateway draws with

def test_the_drawer_is_the_cheapest_and_never_a_superseded_gpt_image(deciding) -> None:
    from openprogram.models.gateway import image_models
    deciding.providers = ["openai", "openrouter"]
    # gpt-image-1 costs more, and gpt-image-2 supersedes it anyway; Gemini's is cheaper
    assert image_models.drawer() == "openrouter/google/gemini-3-pro-image"
    ROWS["openrouter"][0]["input_cost"] = 40
    try:
        assert image_models.drawer() == "openai/gpt-image-2"
        listed = image_models.image_models()
        assert [m["id"] for m in listed] == ["openai/gpt-image-2", "openai/gpt-image-1",
                                             "openrouter/google/gemini-3-pro-image"]
        assert listed[0] == {"id": "openai/gpt-image-2", "name": "gpt-image-2 · Openai", "images": True}
    finally:
        ROWS["openrouter"][0]["input_cost"] = 2
    assert image_models.gpt_image_gen("openai/gpt-image-2.6-mini") == (2.6, 0)
    assert image_models.gpt_image_gen("dall-e-3") == (0.0, 0) and image_models.gpt_image_gen("flux-2") is None


def test_alma_draws_with_the_gateways_drawer(deciding) -> None:
    from openprogram.models.gateway.agents import alma
    assert alma.drawer() == "openrouter/google/gemini-3-pro-image"
    deciding.providers = ["deepseek"]
    assert alma.drawer() == ""


# Pi's extension

@pytest.fixture
def pi_deciding(home, deciding, monkeypatch):  # noqa: F811
    from openprogram.models.gateway import conversion
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in PI_MODELS])
    deciding.providers = ["google", "openai"]
    return home


def test_pi_gets_the_extension_with_its_provider_and_loses_it_on_disconnect(pi_deciding) -> None:
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.pi_extension import MARK
    path = pi_deciding / ".pi" / "agent" / "extensions" / "openprogram.ts"
    engine.connect("pi", {"model": "deepseek/deepseek-chat"})
    text = path.read_text()
    assert text.startswith(MARK)
    data = json.loads(text.split("const OPENPROGRAM = ", 1)[1].split(";\n", 1)[0])
    assert data["baseUrl"] == "http://127.0.0.1:18100/gateway/openai/v1"
    assert data["apiKey"] == _json(pi_deciding / ".pi" / "agent" / "models.json")["providers"]["openprogram"]["apiKey"]
    assert data["classifiers"] == [{"id": "google/gemini-decision-1", "name": "Gemini Decision 1 · Google",
                                    "input": ["text", "image"]}]
    assert data["images"][0] == {"id": "openai/gpt-image-2", "name": "gpt-image-2 · Openai", "input": ["text", "image"]}
    assert "__OPENPROGRAM__" not in text and 'join("\\n")' in text
    # nothing to list: the file goes on the next sync
    import openprogram.models.gateway.agents.pi_extension as ext
    ext_classifiers, ext_drawers = ext.classifiers, ext.drawers
    try:
        ext.classifiers = ext.drawers = lambda: []
        engine.sync("pi")
        assert not path.exists()
    finally:
        ext.classifiers, ext.drawers = ext_classifiers, ext_drawers
    engine.sync("pi")
    assert path.exists()
    engine.disconnect("pi")
    assert not path.exists()
    models_json = pi_deciding / ".pi" / "agent" / "models.json"
    assert not models_json.exists() or "openprogram" not in _json(models_json).get("providers", {})


def test_a_users_own_extension_there_is_never_written_over(pi_deciding) -> None:
    from openprogram.models.gateway.agents import engine
    path = pi_deciding / ".pi" / "agent" / "extensions" / "openprogram.ts"
    _write(path, "// mine\nexport default function () {}\n")
    engine.connect("pi", {"model": "deepseek/deepseek-chat"})
    engine.sync("pi")
    engine.disconnect("pi")
    assert path.read_text() == "// mine\nexport default function () {}\n"


def test_a_stale_extension_of_openprograms_goes_and_omo_gets_none(pi_deciding) -> None:
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.pi_extension import MARK
    path = pi_deciding / ".pi" / "agent" / "extensions" / "openprogram.ts"
    _write(path, MARK + "\nconst OPENPROGRAM = {};\n")
    engine.connect("pi", {"model": "deepseek/deepseek-chat"})
    assert "gemini-decision-1" in path.read_text()
    engine.disconnect("pi")
    assert not path.exists() and not path.with_name("openprogram.ts.before-openprogram").exists()
    engine.connect("omo", {"model": "deepseek/deepseek-chat"})
    assert not (pi_deciding / ".omo" / "agent" / "extensions").exists()
