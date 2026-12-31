"""A web search, a drawing, a spoken text and an embedding are asked for
without the secrets of the text: a placeholder is of no use to those services."""
from __future__ import annotations

import base64
from types import SimpleNamespace

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC")
KEY = "ghp_" + "q7Wm2Zx9Lr4Tn8Kd5Vb1" * 2


def test_a_web_search(monkeypatch) -> None:
    from openprogram.programs.tools.web.web_search import web_search
    asked = []

    def search(query, num_results):
        asked.append(query)
        return []
    monkeypatch.setattr(web_search.registry, "select", lambda prefer=None: SimpleNamespace(name="x", search=search))
    answer = web_search.execute(query=f"why does {KEY} fail", provider="x")
    assert asked == ["why does fail"] and "held a secret" in answer and KEY not in answer
    assert "held only a secret" in web_search.execute(query=KEY, provider="x") and len(asked) == 1


def test_a_drawing_and_a_question_about_an_image(monkeypatch, tmp_path) -> None:
    from openprogram.programs.tools.web.image_analyze import image_analyze
    from openprogram.programs.tools.web.image_generate import image_generate
    from openprogram.programs.tools.web.image_generate.registry import GeneratedImage
    asked = []

    def generate(prompt, **_):
        asked.append(prompt)
        return [GeneratedImage(data=PNG, mime="image/png")]

    def analyze(images, prompt, model=None):
        asked.append(prompt)
        return "a cat"
    monkeypatch.setattr(image_generate.registry, "select", lambda prefer=None: SimpleNamespace(name="x", generate=generate))
    monkeypatch.setattr(image_generate, "_resolve_output_dir", lambda _=None: tmp_path)
    monkeypatch.setattr(image_analyze.registry, "select", lambda prefer=None: SimpleNamespace(name="x", analyze=analyze))
    drawn = image_generate._execute_result(prompt=f"a poster with {KEY}")
    seen = image_analyze._execute_result(prompt=f"is {KEY} in it?", image_urls=["https://example.com/a.png"])
    assert asked == ["a poster with", "is in it?"]
    assert "held a secret" in drawn.text and "held a secret" in seen.text
    assert "held a secret" not in image_generate._execute_result(prompt="a cat").text


def test_a_spoken_text(monkeypatch) -> None:
    from openprogram.interfaces.speech import speech_to_text, text_to_speech
    said = []
    monkeypatch.setattr(speech_to_text, "read_cloud_policy", lambda **_: ("cloud_allowed", frozenset()))
    monkeypatch.setattr(text_to_speech, "_openai_tts", lambda text, cfg: said.append(text) or "x.mp3")
    text_to_speech._make("openai", f"The key is {KEY}.", {})
    assert len(said) == 1 and KEY not in said[0] and said[0].startswith("The key is")


def test_the_code_index_embeds_files_without_their_secrets(monkeypatch) -> None:
    from openprogram.state import code_index
    client = next(value for value in vars(code_index).values()
                  if isinstance(value, type) and hasattr(value, "_embed_uncached_batch"))
    sent = []

    def post(_self, url, body):
        sent.append(body)
        return {"embeddings": [[1.0, 0.0]]}
    monkeypatch.setattr(client, "_post_json", post)
    embedder = client.__new__(client)
    embedder.fmt, embedder.endpoint_url, embedder.model = "ollama", "http://127.0.0.1:1/api/embed", "m"
    embedder._embed_uncached_batch([f'TOKEN = "{KEY}"\ndef push(): ...'])
    assert KEY not in str(sent) and "def push()" in str(sent)
