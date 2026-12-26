"""The language a person reads: English or Chinese.

Every text for a person is written where it is used, in both languages, as in
the web page and the terminal interface: ``tr("Stopped.", "已停止。")``. Which
one comes out depends on who asked:

* a request or a command to the Worker carries the language of the client that
  sent it (``interfaces/server/client_language.py``), and a chat message its own
  (``interfaces/channels/inbound/_language.py``); both hold for the work done
  for it, on the thread it runs on too (:func:`speaking`);
* the command line reads its language once, when it starts
  (``interfaces/cli/language.py``, :func:`use_for_process`);
* anything else, such as a log line or a text for a model, is English.

A text that is kept, compared or sent to a model is not written with
:func:`tr`: it would depend on who caused it. It is English and carries its
Chinese: a field beside it (:func:`read`), the attribute ``zh`` of an error,
or :class:`Both` where a function returns the sentence or raises an error that
has no ``zh`` of its own. :func:`said` reads the last two.
"""
from __future__ import annotations

import os
import re
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Mapping, TypeVar

LANGUAGES = ("en", "zh")

#: For one start of the command line or the terminal interface. The first one set counts.
ENVIRONMENT = ("OPENPROGRAM_LANG", "OPENPROGRAM_LANGUAGE")

_asked: ContextVar[str] = ContextVar("reader_language", default="")
_process = ""

_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_KANA_OR_HANGUL = re.compile(r"[\u3040-\u30ff\uac00-\ud7af]")
_WORD = re.compile(r"[A-Za-z]{2,}")


def current() -> str:
    """``"en"`` or ``"zh"``: the language of whoever the running work is for."""
    return told() or "en"


def told() -> str:
    """The reader's language where one was named, ``""`` when nobody has said it."""
    return _asked.get() or _process


def tr(en: str, zh: str) -> str:
    """The text in the reader's language."""
    return zh if current() == "zh" else en


def read(data: Mapping[str, Any], key: str) -> Any:
    """What a frame carries as ``key`` and, in Chinese, as ``key_zh``, in the reader's language."""
    return tr(data.get(key), data.get(f"{key}_zh") or data.get(key))


class Both(str):
    """An English sentence that carries its Chinese as ``zh``.

    It is kept, compared and sent as the English one. An error raised with it,
    ``ValueError(Both(en, zh))``, carries the Chinese as well.
    """

    zh: str

    def __new__(cls, en: str, zh: str = "") -> Both:
        text = super().__new__(cls, en)
        text.zh = zh
        return text

    @classmethod
    def of(cls, error: BaseException) -> Both:
        """What ``error`` says, for a sentence that is kept instead of the error."""
        return cls(str(error), chinese_of(error))


def chinese_of(text: str | BaseException) -> str:
    """The Chinese a sentence or an error carries, ``""`` for none."""
    own = getattr(text, "zh", "")
    if not own and isinstance(text, BaseException) and text.args:
        own = getattr(text.args[0], "zh", "")
    return own or ""


def said(text: str | BaseException) -> str:
    """What a sentence or an error says, in the reader's language where it carries a Chinese text."""
    return tr(str(text), chinese_of(text) or str(text))


@contextmanager
def speaking(language: str | None) -> Iterator[None]:
    """The work inside answers in ``language``; one that is not known changes nothing."""
    if language not in LANGUAGES:
        yield
        return
    token = _asked.set(language)
    try:
        yield
    finally:
        _asked.reset(token)


def use_for_process(language: str) -> None:
    """The language of a process that serves one person, on every thread of it; ``""`` for none."""
    global _process
    _process = language if language in LANGUAGES else ""


def code_of(value: object) -> str:
    """``"zh"`` for ``zh``, ``zh-CN``, ``zh_TW.UTF-8`` or ``Chinese (Simplified)_China``, likewise
    ``"en"``; ``""`` for anything else."""
    name = re.split(r"[-_.@ ]", str(value or "").strip().lower(), maxsplit=1)[0]
    return {"zh": "zh", "chinese": "zh", "en": "en", "english": "en"}.get(name, "")


def of_text(text: str) -> str:
    """The language a person wrote ``text`` in, ``""`` when it does not tell."""
    if _KANA_OR_HANGUL.search(text):
        return "en"  # Japanese or Korean: neither is offered, English is.
    if _HAN.search(text):
        return "zh"
    return "en" if _WORD.search(text) else ""


@lru_cache(maxsize=1)
def _system_setting() -> str:
    """The language set in the system itself, where no environment variable tells it."""
    try:
        if sys.platform == "win32":
            import ctypes

            name = ctypes.create_unicode_buffer(85)
            return name.value if ctypes.windll.kernel32.GetUserDefaultLocaleName(name, 85) else ""
        if sys.platform == "darwin":
            import plistlib

            with open(Path.home() / "Library" / "Preferences" / ".GlobalPreferences.plist", "rb") as file:
                chosen = plistlib.load(file).get("AppleLanguages") or []
            return str(chosen[0]) if chosen else ""
    except Exception:  # noqa: BLE001 - a system that does not say its language is read in English
        return ""
    return ""


def system_language() -> str:
    """The language the computer is set to, English when it is another one."""
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name, "")
        if value and not re.match(r"(C|POSIX)(\.|$)", value, re.IGNORECASE):
            return code_of(value) or "en"
    return code_of(_system_setting()) or "en"


def from_environment() -> str:
    """The language ``OPENPROGRAM_LANG`` names for this start, ``""`` for none."""
    return next((code for name in ENVIRONMENT if (code := code_of(os.environ.get(name)))), "")


def chosen(setting: object = "auto") -> str:
    """The language of this computer's user: ``setting`` (``interface.language``), or the system's."""
    return code_of(setting) or system_language()


__all__ = ["Both", "ENVIRONMENT", "LANGUAGES", "chinese_of", "chosen", "code_of", "current", "from_environment", "of_text",
           "read", "said", "speaking", "system_language", "told", "tr", "use_for_process"]
