"""Unit tests for lightweight stdlib Office/ODF fallback preview extraction."""
from pathlib import Path

import pytest

from openprogram.interfaces.server.routes.files.office_fallback import (
    OfficeFallbackError,
    extract_office_preview,
)

FIXTURES = Path(__file__).resolve().parents[3] / "e2e" / "web" / "files" / "fixtures"


@pytest.mark.parametrize("ext,expected_kind", [
    ("docx", "docx"),
    ("xlsx", "xlsx"),
    ("pptx", "pptx"),
    ("odt", "docx"),
    ("ods", "xlsx"),
    ("odp", "pptx"),
])
def test_extract_office_preview_from_baseline_fixtures(ext, expected_kind):
    target = FIXTURES / f"office-baseline.{ext}"
    assert target.is_file()
    result = extract_office_preview(target)
    assert result["kind"] == expected_kind
    if expected_kind == "docx":
        assert isinstance(result["blocks"], list) and len(result["blocks"]) > 0
    elif expected_kind == "xlsx":
        assert isinstance(result["sheets"], list) and len(result["sheets"]) > 0
    elif expected_kind == "pptx":
        assert isinstance(result["slides"], list) and len(result["slides"]) > 0


def test_extract_office_preview_rejects_invalid_archive(tmp_path):
    bad = tmp_path / "broken.docx"
    bad.write_bytes(b"not a zip archive")
    with pytest.raises(OfficeFallbackError) as exc:
        extract_office_preview(bad)
    assert exc.value.status_code == 422


def test_extract_office_preview_looks_in_process_and_caches_by_version(tmp_path):
    import shutil
    import sys

    from openprogram.interfaces.server.routes.files import office_fallback

    target = tmp_path / "deck.pptx"
    shutil.copy2(FIXTURES / "office-baseline.pptx", target)

    first = extract_office_preview(target, looks=True)
    assert first["kind"] == "pptx"
    assert isinstance(first.get("looks"), dict) and len(first["looks"]) > 0
    assert office_fallback._places_module is not None
    assert "places" not in sys.modules and "markup" not in sys.modules

    second = extract_office_preview(target, looks=True)
    assert second is first

    # Rewriting the file with different size/mtime invalidates the LRU cache entry.
    shutil.copy2(FIXTURES / "office-baseline.docx", tmp_path / "doc.docx")
    doc_first = extract_office_preview(tmp_path / "doc.docx", looks=True)
    assert doc_first["kind"] == "docx" and len(doc_first.get("looks", {})) > 0
    raw_bytes = target.read_bytes()
    from_bytes = extract_office_preview(raw_bytes, "deck.pptx", looks=True)
    assert from_bytes["looks"] == first["looks"]
