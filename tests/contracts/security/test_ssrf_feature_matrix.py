from __future__ import annotations

from pathlib import Path

import pytest

from scripts.checks.check_feature_matrix import MatrixError, check_matrix


ROOT = Path(__file__).resolve().parents[3]
MATRIX = ROOT / "docs/reference/design/framework-comparison/feature-matrix.html"


@pytest.fixture(params=["", ".zh"])
def matrix_path(request) -> Path:
    return MATRIX.with_name(f"feature-matrix{request.param}.html")


def test_ssrf_matrix_row_cites_current_policy_code(matrix_path: Path) -> None:
    result = check_matrix(matrix_path)

    assert result.ssrf_status == "◐"
    text = matrix_path.read_text(encoding="utf-8")
    row = _ssrf_row(text)
    for path in ("host/security/url_policy.py", "host/security/safe_http.py"):
        assert f'<code translate="no">{path}</code>' in row
        assert (ROOT / "openprogram" / path).is_file()


def _ssrf_row(text: str) -> str:
    name = "Private-network access and SSRF protection" if "<title>Feature matrix</title>" in text else "私网访问与 SSRF 防护"
    start = text.index(f'<tr><th scope="row">{name} <details>')
    return text[start : text.index("</tr>", start)]


def _replace_in_ssrf_row(text: str, *pairs: tuple[str, str]) -> str:
    row = _ssrf_row(text)
    start = text.index(row)
    changed = row
    for old, new in pairs:
        assert old in changed, old
        changed = changed.replace(old, new, 1)
    return text[:start] + changed + text[start + len(row) :]


@pytest.mark.parametrize(
    ("pairs", "message"),
    [
        ((("host/security/url_policy.py", "host/security/url_rules.py"),), "SSRF evidence"),
        ((("host/security/safe_http.py", "host/security/http.py"),), "SSRF evidence"),
        (
            (
                ("<b>OpenProgram</b> ◐", "<b>OpenProgram</b> ●"),
                ('</details></th><td class="part" title="OpenProgram">◐</td>', '</details></th><td class="full" title="OpenProgram">●</td>'),
            ),
            "SSRF status",
        ),
        (
            (('</details></th><td class="part" title="OpenProgram">◐</td>', '</details></th><td class="full" title="OpenProgram">●</td>'),),
            "disagrees with the OpenProgram mark",
        ),
    ],
)
def test_ssrf_matrix_checker_rejects_stale_evidence(
    tmp_path: Path,
    matrix_path: Path,
    pairs: tuple[tuple[str, str], ...],
    message: str,
) -> None:
    original = matrix_path.read_text(encoding="utf-8")
    changed = _replace_in_ssrf_row(original, *pairs)
    assert changed != original
    candidate = tmp_path / "feature-matrix.html"
    candidate.write_text(changed, encoding="utf-8")

    with pytest.raises(MatrixError, match=message):
        check_matrix(candidate)
