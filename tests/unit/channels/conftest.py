"""Chats of a person who writes Chinese, where a message does not tell another language."""
from __future__ import annotations

import pytest

from openprogram.host._platform import language


@pytest.fixture(autouse=True)
def chinese_chat(monkeypatch):
    from openprogram.interfaces.channels.inbound import _language

    monkeypatch.setenv("OPENPROGRAM_LANG", "zh")
    _language._known.clear()
    language.use_for_process("zh")
    yield
    language.use_for_process("")
