"""Terminal prompts and credential summaries for ``openprogram providers``."""
from __future__ import annotations

from openprogram.host._platform.language import tr
from openprogram.models.auth.summary import format_duration as _fmt_duration
from openprogram.models.auth.summary import mask_secret as _mask
from openprogram.models.auth.summary import payload_summary as _payload_summary

__all__ = ["_confirm", "_fmt_duration", "_mask", "_payload_summary", "_popular"]


def _popular() -> list[tuple[str, str]]:
    """``(provider id, name)`` of the providers offered by name; the first five are asked about one by one
    where there is no menu."""
    return [
        ("openai-codex", tr("OpenAI via Codex CLI (ChatGPT account)", "OpenAI（通过 Codex CLI，ChatGPT 账号）")),
        ("anthropic", "Anthropic (Claude)"),
        ("gemini-subscription", tr("Google Gemini via CLI", "Google Gemini（通过 CLI）")),
        ("github-copilot", "GitHub Copilot"),
        ("openai", tr("OpenAI (raw API key)", "OpenAI（API 密钥）")),
        ("openrouter", "OpenRouter"),
        ("google", tr("Google Gemini (direct)", "Google Gemini（直接连接）")),
        ("groq", "Groq"),
        ("xai", "xAI (Grok)"),
        ("mistral", "Mistral"),
    ]


def _confirm(question: str, *, default: bool) -> bool:
    """Prompt for y/n; Enter accepts ``default``. Returns the bool.

    Accepts y/yes/n/no (case-insensitive). Any other input repeats the
    prompt. EOF/^C propagate — the wizard handles them at the top
    level so each sub-step doesn't have to."""
    hint = "[Y/n]" if default else "[y/N]"
    while True:
        raw = input(f"{question} {hint} ").strip().lower()
        if raw == "":
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        print(tr("  (answer y or n)", "  （请输入 y 或 n）"))

