from __future__ import annotations

import urllib.parse

from scripts.publishing.draft_x_release_post import (
    build_intent_url,
    condense_highlight,
    format_velocity,
    join_highlights,
    parse_release_notes_points,
    render_post,
    validate_post,
)


def test_parse_release_notes_points_reads_only_top_summary() -> None:
    markdown = """# OpenProgram 1.14.0 Release Notes

1. Fixed Windows startup and PTY compatibility.
2. Upgraded zero-server P2P mesh.
3. Added Gemini Live/Veo.

## ✨ New features

1. Should not be parsed from body sections.
"""
    assert parse_release_notes_points(markdown) == [
        "Fixed Windows startup and PTY compatibility.",
        "Upgraded zero-server P2P mesh.",
        "Added Gemini Live/Veo.",
    ]


def test_condense_highlight_and_join_highlights() -> None:
    assert condense_highlight("Fixed Windows startup and PTY compatibility.") == (
        "Windows startup and PTY compatibility"
    )
    assert condense_highlight("Upgraded zero-server P2P mesh.") == "zero-server P2P mesh"
    assert condense_highlight("Added Gemini Live/Veo.") == "Gemini Live/Veo"
    assert condense_highlight("Hardened startup imports and TLS pinning.") == (
        "startup imports and TLS pinning"
    )

    assert join_highlights(["one"]) == "one"
    assert join_highlights(["one", "two"]) == "one and two"
    assert join_highlights(["one", "two", "three"]) == "one, two, and three"


def test_format_velocity_handles_plural_and_contributors() -> None:
    assert format_velocity(1, 1) == "1 commit in 1 day"
    assert format_velocity(42, 2) == "42 commits in 2 days"
    assert format_velocity(38, 2, 28, 10) == (
        "38 commits in 2 days, including 28 from 10 other contributors"
    )
    assert format_velocity(5, 1, 2, 1) == (
        "5 commits in 1 day, including 2 from 1 other contributor"
    )


def test_render_and_validate_post_and_intent_url() -> None:
    text = render_post(
        "v1.14.0",
        "99 commits in 1 day",
        ["Windows startup fixes", "zero-server P2P mesh", "Gemini Live/Veo"],
    )
    assert text == (
        "OpenProgram v1.14.0 is out: 99 commits in 1 day.\n\n"
        "Highlights: Windows startup fixes, zero-server P2P mesh, and Gemini Live/Veo.\n\n"
        "Full changelog and downloads for OpenProgram v1.14.0:\n"
        "https://github.com/Fzkuji/OpenProgram/releases/tag/v1.14.0"
    )
    assert validate_post(text, "v1.14.0") == []

    intent = build_intent_url(text)
    assert intent.startswith("https://x.com/intent/tweet?text=")
    decoded = urllib.parse.unquote(intent.removeprefix("https://x.com/intent/tweet?text="))
    assert decoded == text


def test_validate_post_catches_style_violations() -> None:
    assert validate_post("Only one paragraph.", "v1.14.0")
    assert any("emoji" in err for err in validate_post("🚀\n\nTwo\n\nThree", "v1.14.0"))
    assert any("hashtag" in err for err in validate_post("One #OpenProgram\n\nTwo\n\nThree", "v1.14.0"))
    assert any(
        "bullet" in err
        for err in validate_post(
            "One\n\n- bullet\n\nhttps://github.com/Fzkuji/OpenProgram/releases/tag/v1.14.0",
            "v1.14.0",
        )
    )
    assert any(
        "last line" in err
        for err in validate_post("One\n\nTwo\n\nThree", "v1.14.0")
    )
