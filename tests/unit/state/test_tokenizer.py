"""The tokenizer's vocabulary is the package's own; nothing is fetched."""
import hashlib

import pytest

tiktoken = pytest.importorskip("tiktoken")

from openprogram.state import tokenizer  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a vocabulary was fetched")

    monkeypatch.setattr("tiktoken.load.read_file", refuse)
    tokenizer.o200k.cache_clear()
    yield
    tokenizer.o200k.cache_clear()


def test_the_vocabulary_is_the_published_one():
    import inspect

    from tiktoken_ext import openai_public

    digest = hashlib.sha256(tokenizer.VOCABULARY.read_bytes()).hexdigest()
    source = inspect.getsource(openai_public.o200k_base)
    assert digest in source
    # The pattern too: a new tiktoken that splits text differently shows here.
    assert all(part in source for part in tokenizer._PATTERN.split("|") if len(part) > 12)


def test_text_is_counted_without_a_network():
    encoding = tokenizer.encoding("o200k_base")
    text = "Hello, world! 你好，世界。 def f(x): return x ** 2\n\n\t1234567"
    assert encoding is tokenizer.o200k()
    assert encoding.decode(encoding.encode(text)) == text
    assert encoding.encode("hello world") == [24912, 2375]
    assert encoding.encode("<|endoftext|>", allowed_special="all") == [199999]
    assert len(encoding.encode("<|endoftext|>", disallowed_special=())) > 1


def test_the_context_counter_uses_it():
    from openprogram.runtime.context.token_accounting import tokens

    assert tokens._tiktoken_count("hello world") == 2


def test_failed_first_build_is_not_cached_and_retries_cleanly(monkeypatch):
    real_build = tokenizer._build_o200k
    attempts = 0

    def flaky_build():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient read error")
        return real_build()

    monkeypatch.setattr(tokenizer, "_build_o200k", flaky_build)
    with pytest.raises(RuntimeError, match="transient read error"):
        tokenizer.o200k()
    enc = tokenizer.o200k()
    assert attempts == 2
    assert enc is tokenizer.o200k()
    assert enc.encode("hello world") == [24912, 2375]
