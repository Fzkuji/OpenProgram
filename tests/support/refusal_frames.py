"""``tests/fixtures/sending/refusal_frames.json`` with the identifiers of the send under test."""
from __future__ import annotations

import json
from pathlib import Path

DOCUMENT = json.loads((Path(__file__).parents[1] / "fixtures/sending/refusal_frames.json").read_text(encoding="utf-8"))
CASES = DOCUMENT["cases"]
#: Answers to a repeat of the send.
REPEAT_CASES = DOCUMENT["cases_after_repeat"]


def frames_of(case: dict, *, session: str, logical: str, transport: str,
              earlier: str = "earlier-transmission") -> list[dict]:
    """The frames of ``case``, answering the transmission ``transport`` of the send ``logical``."""
    values = {"$session": session, "$logical": logical, "$transport": transport,
              "$earlier": earlier, "$other_session": "other-session", "$other_logical": "other-send"}

    def filled(value):
        if isinstance(value, dict):
            return {key: filled(item) for key, item in value.items()}
        return values.get(value, value) if isinstance(value, str) else value

    return [filled(frame) for frame in case["frames"]]
