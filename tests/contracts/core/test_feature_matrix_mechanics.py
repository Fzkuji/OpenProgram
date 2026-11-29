from __future__ import annotations

import ast
import html
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable

import pytest

from scripts.checks.check_feature_matrix import MatrixError, check_matrix


ROOT = Path(__file__).resolve().parents[3]
MATRIX = ROOT / "docs/reference/design/framework-comparison/feature-matrix.html"
FRAMEWORK_COMPARISON = ROOT / "docs/reference/design/framework-comparison/overview.html"


@pytest.fixture(params=["", ".zh"])
def matrix_path(request) -> Path:
    return MATRIX.with_name(f"feature-matrix{request.param}.html")


def _english(text: str) -> bool:
    return "<title>Feature matrix</title>" in text


def _label(text: str, chinese: str, english: str) -> str:
    return english if _english(text) else chinese


def _replace_number(text: str, chinese: str, english: str, number: str) -> str:
    label = _label(text, chinese, english)
    assert label in text, label
    return text.replace(label, label.replace(number, "999"), 1)


def _replace_in_section(text: str, start_marker: str, end_marker: str, old: str, new: str) -> str:
    start = text.index(start_marker)
    end = text.index(end_marker, start + 1)
    section = text[start:end]
    changed = section.replace(old, new, 1)
    assert changed != section, old
    return text[:start] + changed + text[end:]


def _replace_in_row(text: str, chinese: str, english: str, *pairs: tuple[str, str]) -> str:
    start = text.index(f'<tr><th scope="row">{_label(text, chinese, english)} <details>')
    end = text.index("</tr>", start)
    row = text[start:end]
    for old, new in pairs:
        assert old in row, old
        row = row.replace(old, new, 1)
    return text[:start] + row + text[end:]


def _demote_json_schema_row(text: str) -> str:
    return _replace_in_row(
        text,
        "按 JSON schema 约束输出",
        "JSON-schema-constrained output",
        ("<b>OpenProgram</b> ●", "<b>OpenProgram</b> ◐"),
        ("</details></th><td>●</td>", "</details></th><td>◐</td>"),
    )


# The last matrix row, "Submit feedback and logs": its marks cell closes the
# evidence, so the first match is the canonical table, not the gap list.
FEEDBACK_MARKS = "</details></th><td>·</td><td>● CX PI OMP ZC KC MM DS HA GB GH CC AG<br>◐ AL</td></tr>"


def _feedback_marks(new: str) -> Callable[[str], str]:
    return lambda text: text.replace(
        FEEDBACK_MARKS, f"</details></th><td>·</td><td>{new}</td></tr>", 1
    )


def _promote_alma_feedback(text: str) -> str:
    """Change one harness mark consistently in its cell and evidence."""
    text = _feedback_marks("● CX PI OMP ZC KC MM DS HA GB AL GH CC AG")(text)
    return _replace_in_row(
        text,
        "提交反馈与日志",
        "Submit feedback and logs",
        ("<b>AL</b> ◐", "<b>AL</b> ●"),
    )


def test_feature_matrix_published_values_match_canonical_table(matrix_path: Path) -> None:
    result = check_matrix(matrix_path)

    assert result.feature_count == 160
    assert result.harness_count == 18
    assert result.openprogram_score == 110.0
    assert result.openprogram_gaps == 38
    assert result.openprogram_only == 0
    assert result.openprogram_only_full == 7
    assert result.json_schema_status == "●"
    assert result.ssrf_status == "◐"


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (
            lambda text: _replace_number(
                text,
                '<th scope="row"><b>OpenProgram</b></th><td>110.0</td>',
                '<th scope="row"><b>OpenProgram</b></th><td>110.0</td>',
                "110",
            ),
            "score",
        ),
        (
            lambda text: _replace_number(
                text,
                '<th scope="row">Pi</th><td>47.5</td>',
                '<th scope="row">Pi</th><td>47.5</td>',
                "47",
            ),
            "score",
        ),
        (_promote_alma_feedback, "published score for Alma"),
        (
            lambda text: _replace_number(
                text, "OpenProgram 未确认的 38 项", "38 features unconfirmed in OpenProgram", "38"
            ),
            "published gaps",
        ),
        (
            lambda text: _replace_number(
                text,
                "只在 OpenProgram 确认的 0 项",
                "0 features confirmed only in OpenProgram",
                "0",
            ),
            "OpenProgram-only count",
        ),
        (
            lambda text: _replace_number(
                text,
                "只有 OpenProgram 完整确认（●）的有 7 项",
                "7 are fully confirmed (●) only in OpenProgram",
                "7",
            ),
            "OpenProgram-only (●) count",
        ),
        (
            lambda text: _replace_number(
                text,
                '<th scope="row">编辑器集成</th><td>50%</td>',
                '<th scope="row">Editor integration</th><td>50%</td>',
                "50",
            ),
            "category point",
        ),
        (
            lambda text: text.replace("<td>0%–61%, 31%</td>", "<td>0%–61%, 999%</td>", 1),
            "category point",
        ),
        (
            lambda text: text.replace("<td>CC 61%</td>", "<td>CX 61%</td>", 1),
            "category point",
        ),
        (
            lambda text: _replace_number(text, "01 编辑器集成 9 项", "01 Editor integration 9 features", "9"),
            "category heading count",
        ),
        (_feedback_marks("● CX PI OMP ZC KC MM DS HA GB GH CC AG<br>◐ nobody"), "invalid status"),
        (_feedback_marks("● CX CX PI OMP ZC KC MM DS HA GB GH CC AG<br>◐ AL"), "twice"),
        (_feedback_marks("● PI CX OMP ZC KC MM DS HA GB GH CC AG<br>◐ AL"), "out of order"),
        (_feedback_marks("◐ AL<br>● CX PI OMP ZC KC MM DS HA GB GH CC AG"), "out of order"),
        (_feedback_marks("● CX PI OMP ZC KC MM DS HA GB GH CC AG"), "disagrees with its marks"),
        (
            lambda text: text.replace("<details>\n<summary>01 ", "<details hidden>\n<summary>01 ", 1),
            "visible",
        ),
        (
            lambda text: _replace_in_section(
                text,
                '<h2 id="gaps"',
                '<h2 id="ours"',
                _label(text, "终端快捷键自动配置", "Automatic terminal-shortcut configuration"),
                "伪造的明细项",
            ),
            "gap detail",
        ),
        (
            lambda text: _replace_in_section(
                text, '<h2 id="gaps"', '<h2 id="ours"', "<td>● GH CC<br>◐ PI GB</td>", "<td>● GH CC</td>"
            ),
            "gap detail",
        ),
        (
            lambda text: _replace_number(
                text, "待进一步评估，17", "For further assessment, 17", "17"
            ),
            "gap detail group count",
        ),
        (
            lambda text: _replace_in_section(
                text,
                '<h2 id="ours"',
                '<h2 id="plan"',
                _label(text, "语义或向量代码检索", "Semantic or vector code search"),
                "伪造的明细项",
            ),
            "OpenProgram-only detail",
        ),
        (_demote_json_schema_row, "JSON Schema status"),
        (
            lambda text: _replace_in_row(
                text,
                "按 JSON schema 约束输出",
                "JSON-schema-constrained output",
                ("models/providers/structured_output.py", "models/providers/structured.py"),
            ),
            "JSON Schema evidence",
        ),
        (
            lambda text: text.replace(
                "runtime/conversation/peer_agents/inbox.py",
                "runtime/conversation/peer_agents/mailbox.py",
                1,
            ),
            "cites a missing path",
        ),
        (lambda text: text.replace("Version 1.6.2", "Version 1.0.0", 1), "recheck baseline"),
        (
            lambda text: re.sub(
                r"integrated candidate@[0-9a-f]{8}", "integrated candidate@cafebabe", text
            ),
            "integration snapshot",
        ),
        (
            lambda text: _replace_number(text, "160 个用户可调用", "160 user-callable", "160"),
            "feature count",
        ),
        (
            lambda text: _replace_number(text, "18 个框架", "18 harnesses", "18"),
            "harness count",
        ),
        (
            lambda text: text.replace(
                '<tr><th scope="row">CX</th><td>Codex CLI ', '<tr><th scope="row">CX</th><td>Codex ', 1
            ),
            "harness table",
        ),
        (
            lambda text: _replace_in_section(
                text,
                '<h3 id="current-evidence"',
                '<h3 id="implementation-status"',
                '<tr><th scope="row">AG</th>',
                '<tr><th scope="row">XX</th>',
            ),
            "versions examined",
        ),
    ],
)
def test_feature_matrix_checker_rejects_published_drift(
    tmp_path: Path,
    matrix_path: Path,
    mutation,
    message: str,
) -> None:
    original = matrix_path.read_text(encoding="utf-8")
    changed = mutation(original)
    assert changed != original
    candidate = tmp_path / "feature-matrix.html"
    candidate.write_text(changed, encoding="utf-8")

    with pytest.raises(MatrixError, match=re.escape(message)):
        check_matrix(candidate)

    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts/checks/check_feature_matrix.py"), str(candidate)],
        cwd=ROOT,
        capture_output=True,
        check=False,
        text=True,
    )
    assert completed.returncode == 1
    assert message in completed.stderr


def _eval_table_versions(path: Path) -> dict[str, tuple[set[str], set[int]]]:
    """Versions and ranks per harness from the Framework comparison eval table."""
    text = path.read_text(encoding="utf-8")
    start = text.index('<th scope="col">Cost per pass</th>' if path.suffixes == [".html"] else '<th scope="col">每次通过成本</th>')
    body = text[start : text.index("</table>", start)]
    found: dict[str, tuple[set[str], set[int]]] = {}
    for rank, harness, version in re.findall(
        r'<tr><th scope="row">(\d+)</th><td>([^<]+)</td><td>(.*?)</td>', body
    ):
        name = re.sub(r"(?: v\d+|: \w+)$", "", harness)
        versions, ranks = found.setdefault(name, (set(), set()))
        versions.add(re.sub(r"<[^>]+>", "", version))
        ranks.add(int(rank))
    return found


def test_framework_documents_pin_the_same_eval_versions() -> None:
    """The matrix harness table and the Framework comparison eval table name the same runs."""
    for suffix in ("", ".zh"):
        matrix = check_matrix(MATRIX.with_name(f"feature-matrix{suffix}.html"))
        published = {
            harness.name: (set(harness.versions), set(harness.ranks)) for harness in matrix.harnesses
        }
        assert published == _eval_table_versions(FRAMEWORK_COMPARISON.with_name(f"overview{suffix}.html"))
    assert check_matrix(MATRIX).harnesses == check_matrix(MATRIX.with_name("feature-matrix.zh.html")).harnesses


def test_framework_documents_publish_the_current_event_count() -> None:
    module = ast.parse(
        (ROOT / "openprogram/runtime/events/registry.py").read_text(encoding="utf-8")
    )
    event_dict = next(
        node.value
        for node in module.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "EVENTS"
    )
    assert isinstance(event_dict, ast.Dict)
    count = len(event_dict.keys)

    matrix = MATRIX.read_text(encoding="utf-8")
    chinese_matrix = MATRIX.with_name("feature-matrix.zh.html").read_text(encoding="utf-8")
    assert re.findall(r"<b>OpenProgram</b> [●◐○·] (\d+) hook events", matrix) == [str(count)]
    assert re.findall(r"<b>OpenProgram</b> [●◐○·] (\d+) 个 hook 事件", chinese_matrix) == [str(count)]
    comparison = FRAMEWORK_COMPARISON.read_text(encoding="utf-8")
    chinese_comparison = FRAMEWORK_COMPARISON.with_name("overview.zh.html").read_text(encoding="utf-8")
    assert set(re.findall(r"(\d+) events", comparison)) == {str(count)}
    assert set(re.findall(r"(\d+) ?个?事件", chinese_comparison)) == {str(count)}


def test_runtime_docs_publish_structured_return_and_error_contracts() -> None:
    english = html.unescape((ROOT / "docs/reference/api/runtime.html").read_text(encoding="utf-8"))
    chinese = html.unescape((ROOT / "docs/reference/api/runtime.zh.html").read_text(encoding="utf-8"))

    for text in (english, chinese):
        assert "StructuredOutputSchemaError" in text
        assert "StructuredOutputValidationError" in text
        assert "StructuredOutputGenerationError" in text
        assert "StructuredOutputUnsupportedError" in text
        assert "invalid_schema" in text
        assert "invalid_json" in text
        assert "validation_failed" in text
        assert "missing_submission" in text
        assert "mixed_submission" in text
        assert "incomplete" in text
        assert "refusal" in text
        assert "unsupported" in text
        assert "response_format=None" in text
        assert "Python JSON" in text

    for text in (english, chinese):
        assert 'execution_kind="agent") -> Any' in text
        assert "timeout_s=None, on_retry=None," in text
        assert "stream_fn=None) -> str" not in text
        assert "timeout_s=None, on_retry=None) -> str" not in text
        assert '_call(content, model="default", response_format=None)' in text
        assert "_async_call(...)" in text
        assert 'response_format=None) -> str' not in text
    assert '<code translate="no">response_format=None</code></th><td>Reply' in english
    assert '<code translate="no">response_format=None</code></th><td>回复' in chinese
