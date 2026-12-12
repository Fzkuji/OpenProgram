"""Unit tests for fast literal-guarded secret removal."""
from __future__ import annotations

import pytest

from openprogram.state.secrets.removal import (
    PLACEHOLDER,
    SECRET_ASSIGNMENT_PATTERNS,
    SECRET_PATTERNS,
    _replace_group,
    remove_secrets,
)
from openprogram.state.store.session.external_import.model import (
    ExternalSession,
    ToolBlock,
    Turn,
)
from openprogram.state.store.session.external_import.sanitize import (
    ENVELOPE_TITLE,
    remove_secrets as redact_session,
)
from pathlib import Path


def _direct_regex_remove_secrets(text: str, replacement: str = PLACEHOLDER) -> str:
    """Reference implementation running every regex unconditionally."""
    if not text:
        return text
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    for pattern in SECRET_ASSIGNMENT_PATTERNS:
        text = pattern.sub(lambda m: _replace_group(m, replacement), text)
    return text


_SECRET_SAMPLES = [
    "",
    "short",
    "pwd=1234567",  # 11 chars, value < 8 chars
    "pwd=12345678",  # 12 chars minimum assignment match
    "PWD=12345678",
    "passſword=supersecretvalue",  # non-match (extra char)
    "ſecret=supersecret123",  # Unicode Latin small letter long s (casefolds to s)
    "api_\u212aey=my_secret_value_123",  # Unicode Kelvin sign (casefolds to k)
    "client-secret: 'my-secret-value-xyz'",
    "access_token=\"tok_1234567890\"",
    "auth-token=abcdef1234567890",
    "BEARER abcdefghijklmnopqrstuvwxyz1234==",
    "Bearer 12345678901234567890",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
    "key " + "sk-ant-api03-" + "1234567890abcdefghij_klm",
    "openai " + "sk-proj-" + "1234567890abcdefghijklm",
    "openai sk-1234567890abcdefghijklm",
    "gh token " + "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyzABCD",
    "gh pat " + "github_pat_" + "1234567890abcdefghijklm",
    "aws " + "AKIA" + "1234567890ABCDEF and " + "ASIA" + "0987654321FEDCBA",
    "google " + "AIza" + "SyA-1234567890_abcdefghijklmnopqrstuvwxyz",
    "slack " + "xoxb-" + "1234567890123-abcdef and " + "xoxp-" + "1234567890123",
    "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.sig1234567890",
    "clean code def handler(api_client, user_id=None):\n    return api_client.get(user_id)\n",
    "这是一段包含普通中文和标点符号：测试=没有秘密的文本。",
    "mixed: api_key=abc12345678 and Bearer abcdefghijklmnopqrstuvwxyz1234 and sk-ant-12345678901234567890",
]


@pytest.mark.parametrize("sample", _SECRET_SAMPLES)
def test_remove_secrets_matches_unfiltered_regexes(sample: str) -> None:
    assert remove_secrets(sample) == _direct_regex_remove_secrets(sample)


def test_incremental_session_redaction_preserves_earlier_turns_and_unwraps_envelope_title() -> None:
    turns = [
        Turn(
            user_text="already clean sk-ant-12345678901234567890",
            timestamp=10.0,
            blocks=[{"type": "text", "text": "reply sk-ant-12345678901234567890"}],
        ),
        Turn(
            user_text="check pwd=supersecret123",
            timestamp=20.0,
            blocks=[
                ToolBlock(
                    call_id="c1",
                    name="run",
                    arguments={"api_key": "raw-secret", "cmd": "Bearer abcdefghijklmnopqrstuvwxyz1234"},
                    result="access_token=verysecretvalue99",
                ),
                {"type": "text", "text": "done " + "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz"},
            ],
        ),
    ]
    sess = ExternalSession(
        agent="claude_code",
        source_id="s1",
        path=Path("/tmp/s1.jsonl"),
        title=f'{ENVELOPE_TITLE}: "owner", "text": "Bearer abcdefghijklmnopqrstuvwxyz1234"}}',
        turns=turns,
    )

    redact_session(sess, start=1)

    # Turn 0 was skipped because start=1.
    assert "sk-ant-" in sess.turns[0].user_text
    assert sess.turns[0].source_fingerprint is None
    # Turn 1 was redacted and given source_fingerprint.
    assert PLACEHOLDER in sess.turns[1].user_text
    assert sess.turns[1].blocks[0].arguments["api_key"] == PLACEHOLDER
    assert PLACEHOLDER in sess.turns[1].blocks[0].arguments["cmd"]
    assert PLACEHOLDER in sess.turns[1].blocks[0].result
    assert PLACEHOLDER in sess.turns[1].blocks[1]["text"]
    assert sess.turns[1].source_fingerprint is not None
    # Envelope title fell back cleanly and redacted turn 0 fallback text.
    assert "sk-ant-" not in sess.title
