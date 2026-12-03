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
    ("odp", "docx"),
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
