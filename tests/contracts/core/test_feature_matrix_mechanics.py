from __future__ import annotations

import ast
import html
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable

import pytest

from scripts.checks import check_feature_matrix as checker
from scripts.checks.check_feature_matrix import MatrixError, check_matrix, main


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
    """Change the canonical grid row of one feature."""
    start = text.index(f'<tr><th scope="row">{_label(text, chinese, english)} <details>')
    end = text.index("</tr>", start)
    row = text[start:end]
    for old, new in pairs:
        assert old in row, old
        row = row.replace(old, new, 1)
    return text[:start] + row + text[end:]


def _cell(mark: str, subject: str) -> str:
    kind = {"●": "full", "◐": "part", "○": "gated", "·": "none"}[mark]
    return f'<td class="{kind}" title="{subject}">{mark}</td>'


def _demote_json_schema_row(text: str) -> str:
    return _replace_in_row(
        text,
        "按 JSON schema 约束输出",
        "JSON-schema-constrained output",
        ("<b>OpenProgram</b> ●", "<b>OpenProgram</b> ◐"),
        (_cell("●", "OpenProgram"), _cell("◐", "OpenProgram")),
    )


FEEDBACK = ("提交反馈与日志", "Submit feedback and logs")


def _feedback_cell(old: str, new: str) -> Callable[[str], str]:
    """Replace one cell of the "Submit feedback and logs" grid row."""
    return lambda text: _replace_in_row(text, *FEEDBACK, (old, new))


def _cloud_who(old_en: str, new_en: str, old_zh: str, new_zh: str) -> Callable[[str], str]:
    """Edit the harness list of the "Execute tasks in the cloud" gap row."""
    def mutate(text: str) -> str:
        old, new = (old_en, new_en) if _english(text) else (old_zh, new_zh)
        return _replace_in_section(text, '<h2 id="gaps"', '<h2 id="bycat"', old, new)
    return mutate


def _promote_alma_feedback(text: str) -> str:
    """Change one harness mark consistently in its cell and evidence."""
    return _replace_in_row(
        text,
        *FEEDBACK,
        (_cell("◐", "Alma"), _cell("●", "Alma")),
        ("<b>Alma</b> ◐", "<b>Alma</b> ●"),
    )


def _pi_score(text: str) -> str:
    """Pi's coverage score, its number and its bar moved together."""
    return _replace_in_section(
        text,
        '<h3 id="cover"',
        '<h2 id="ours"',
        'width="47.5" height="1"/></svg>47.5</td>',
        'width="48.5" height="1"/></svg>48.5</td>',
    )


def _swap_first_gap_rows(text: str) -> str:
    # The first gap group with more than one row.
    start = text.index("<details>", text.index('<h3 id="gaps-assess"'))
    body = text.index("<tbody>\n", start) + len("<tbody>\n")
    first_end = text.index("</tr>\n", body) + len("</tr>\n")
    second_end = text.index("</tr>\n", first_end) + len("</tr>\n")
    return text[:body] + text[first_end:second_end] + text[body:first_end] + text[second_end:]


def test_feature_matrix_published_values_match_canonical_table(matrix_path: Path) -> None:
    result = check_matrix(matrix_path)

    assert result.feature_count == 160
    assert result.harness_count == 18
    assert result.openprogram_score == 128.5
    assert result.openprogram_full == 122
    assert result.openprogram_partial == 13
    assert result.openprogram_gaps == 21
    assert result.openprogram_evaluate == 1
    assert result.openprogram_only == 0
    assert result.openprogram_only_full == 9
    assert result.json_schema_status == "●"
    assert result.ssrf_status == "◐"


def test_repeated_checks_reuse_only_the_grid_of_identical_html(tmp_path: Path, monkeypatch) -> None:
    page = tmp_path / "feature-matrix.html"
    source = MATRIX.read_text(encoding="utf-8")
    page.write_text(source, encoding="utf-8")
    check_matrix(page)
    before = checker._read_grid.cache_info()
    missing = checker.JSON_SCHEMA_EVIDENCE[0]
    exists = checker._code_path_exists
    with monkeypatch.context() as patch:
        patch.setattr(checker, "_code_path_exists", lambda code: False if code == missing else exists(code))
        with pytest.raises(MatrixError, match="cites a missing path"):
            check_matrix(page)
    assert checker._read_grid.cache_info().hits == before.hits + 1

    # A same-length edit to the same file must be parsed again.
    page.write_text(source.replace('id="matrix"', 'id="broken"', 1), encoding="utf-8")
    with pytest.raises(MatrixError, match="outside the canonical|expected one canonical"):
        check_matrix(page)


def test_summary_changes_reuse_rows_but_still_check_both_sides_of_the_heading() -> None:
    source = MATRIX.read_text(encoding="utf-8")
    original, _, _ = checker._read_grid(source)
    changed, _, _ = checker._read_grid("<!-- updated summary -->\n" + source)
    assert changed is original

    with pytest.raises(MatrixError, match="outside the canonical"):
        checker._read_grid('<th scope="row"><details>extra</details></th>\n' + source)
    duplicate = source + '\n<h2 id="matrix">'
    for _ in range(2):
        with pytest.raises(MatrixError, match="duplicate canonical"):
            checker._read_grid(duplicate)
    assert checker._read_grid(source)[0] == original
    hidden = source.replace('\n<h2 id="matrix">', '<!--\n<h2 id="matrix">-->', 1)
    with pytest.raises(MatrixError, match="outside the canonical|expected one canonical"):
        checker._read_grid(hidden)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda text: text.replace("</svg>128.5</td>", "</svg>999.0</td>", 1), "score"),
        (_pi_score, "published score for Pi"),
        (_promote_alma_feedback, "published score for Alma"),
        (
            lambda text: _replace_number(
                text, "OpenProgram 未确认的 21 项", "21 features unconfirmed in OpenProgram", "21"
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
                "只有 OpenProgram 完整确认（●）的有 9 项",
                "9 are fully confirmed (●) only in OpenProgram",
                "9",
            ),
            "OpenProgram-only (●) count",
        ),
        (
            lambda text: _replace_in_section(
                text, '<h2 id="bycat"', '<h3 id="cover"', "</svg>61%</td>", "</svg>999%</td>"
            ),
            "category point",
        ),
        (
            lambda text: text.replace("<td>0%–61%, 31%</td>", "<td>0%–61%, 999%</td>", 1),
            "category point",
        ),
        (
            lambda text: text.replace("<td>Claude Code 61%</td>", "<td>Codex CLI 61%</td>", 1),
            "category point",
        ),
        (
            lambda text: _replace_in_section(
                text, '<h2 id="bycat"', '<h3 id="cover"', 'class="s-full" x="0" width="5"', 'class="s-full" x="0" width="6"'
            ),
            "bar",
        ),
        (
            lambda text: _replace_number(text, "01 编辑器集成 9 项", "01 Editor integration 9 features", "9"),
            "category heading count",
        ),
        (_feedback_cell(_cell("●", "Pi"), '<td class="full" title="Pi">x</td>'), "invalid status"),
        (_feedback_cell(_cell("●", "Pi"), '<td class="part" title="Pi">●</td>'), "drawn as"),
        (_feedback_cell(_cell("●", "Pi"), '<td class="full" title="Codex CLI">●</td>'), "titled"),
        (_feedback_cell(_cell("●", "Pi"), _cell("◐", "Pi")), "disagrees with its marks"),
        (_feedback_cell(_cell("●", "Pi"), ""), "framework cells"),
        (
            _cloud_who("Full: Codex CLI, Hermes Agent,", "Full: Codex CLI, Nobody,", "完整：Codex CLI、Hermes Agent、", "完整：Codex CLI、Nobody、"),
            "invalid status",
        ),
        (
            _cloud_who("Full: Codex CLI, Hermes Agent,", "Full: Codex CLI, Codex CLI,", "完整：Codex CLI、Hermes Agent、", "完整：Codex CLI、Codex CLI、"),
            "twice",
        ),
        (
            _cloud_who("Full: Codex CLI, Hermes Agent,", "Full: Hermes Agent, Codex CLI,", "完整：Codex CLI、Hermes Agent、", "完整：Hermes Agent、Codex CLI、"),
            "out of order",
        ),
        (
            _cloud_who("Antigravity CLI<br>Partial: Pi, OpenCode,", "Antigravity CLI<br>Full: Pi, OpenCode,", "Antigravity CLI<br>部分：Pi、OpenCode、", "Antigravity CLI<br>完整：Pi、OpenCode、"),
            "out of order",
        ),
        (
            lambda text: text.replace("<details>\n<summary>01 ", "<details hidden>\n<summary>01 ", 1),
            "visible",
        ),
        (
            lambda text: text.replace('<div class="heat-scroll">', '<div class="heat-scroll" hidden>', 1),
            "visible",
        ),
        (
            lambda text: _replace_in_section(
                text,
                '<h2 id="gaps"',
                '<h2 id="bycat"',
                _label(text, "外部依赖与文档研究 agent", "External dependency/documentation research agent"),
                "伪造的明细项",
            ),
            "gap detail",
        ),
        (
            lambda text: _replace_in_section(
                text,
                '<h2 id="gaps"',
                '<h2 id="bycat"',
                _label(text, "<td>完整：GitHub Copilot CLI<br>部分：OpenCode、Maka、DeepSeek Harness、Grok Build、Alma、Claude Code</td>",
                       "<td>Full: GitHub Copilot CLI<br>Partial: OpenCode, Maka, DeepSeek Harness, Grok Build, Alma, Claude Code</td>"),
                _label(text, "<td>完整：GitHub Copilot CLI</td>",
                       "<td>Full: GitHub Copilot CLI</td>"),
            ),
            "gap detail",
        ),
        (
            lambda text: _replace_in_section(text, '<h2 id="gaps"', '<h2 id="bycat"', "</svg>14 / 18</td>", "</svg>13 / 18</td>"),
            "gap detail count",
        ),
        (_swap_first_gap_rows, "not sorted"),
        (
            lambda text: _replace_number(text, "值得评估，1", "Worth evaluating, 1", "1"),
            "gap detail group count",
        ),
        (
            lambda text: text.replace('<li data-count="full"><b>122</b>', '<li data-count="full"><b>123</b>', 1),
            "summary tiles",
        ),
        (
            lambda text: text.replace('<li data-count="evaluate"><b>1</b>', '<li data-count="evaluate"><b>3</b>', 1),
            "summary tiles",
        ),
        (
            lambda text: _replace_in_section(
                text, '<h2 id="summary"', '<h2 id="gaps"', 'class="s-part" x="122" width="13"', 'class="s-part" x="122" width="14"'
            ),
            "summary bar",
        ),
        (
            lambda text: _replace_in_section(
                text, '<h2 id="summary"', '<h2 id="gaps"', '<span class="sw s-nobody"></span>', '<span class="sw s-out"></span>'
            ),
            "summary legend",
        ),
        (
            lambda text: _replace_in_section(
                text,
                '<h2 id="ours"',
                '<h2 id="matrix"',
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
            lambda text: _replace_in_section(
                text,
                '<h2 id="matrix"',
                '<h2 id="plan"',
                "runtime/conversation/peer_agents/inbox.py",
                "runtime/conversation/peer_agents/mailbox.py",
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
            lambda text: text.replace('<th scope="col"><span>Pi</span></th>', '<th scope="col"><span>Py</span></th>'),
            "framework headers",
        ),
        (
            lambda text: text.replace(
                '<tr><th scope="row">Codex CLI</th><td><span class="nb">0.164.0</span>',
                '<tr><th scope="row">Codex CLI</th><td><span class="nb">latest</span>',
                1,
            ),
            "harness version for Codex CLI",
        ),
        (
            lambda text: _replace_in_section(
                text,
                '<h3 id="current-evidence"',
                '<h3 id="implementation-status"',
                '<tr><th scope="row">Antigravity CLI</th>',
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
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = matrix_path.read_text(encoding="utf-8")
    changed = mutation(original)
    assert changed != original
    candidate = tmp_path / "feature-matrix.html"
    candidate.write_text(changed, encoding="utf-8")

    with pytest.raises(MatrixError, match=re.escape(message)):
        check_matrix(candidate)

    with pytest.raises(SystemExit) as ended:
        main([str(candidate)])
    assert ended.value.code == 1
    assert message in capsys.readouterr().err


def test_the_checker_run_as_a_script_reports_through_its_exit_status(tmp_path: Path, matrix_path: Path) -> None:
    broken = tmp_path / "feature-matrix.html"
    broken.write_text("", encoding="utf-8")
    script = ROOT / "scripts/checks/check_feature_matrix.py"
    failed, passed = (
        subprocess.run([sys.executable, str(script), str(path)], cwd=ROOT, capture_output=True, check=False, text=True)
        for path in (broken, matrix_path)
    )
    assert failed.returncode == 1
    assert failed.stderr.startswith("feature-matrix: ")
    assert passed.returncode == 0, passed.stderr
    assert passed.stdout.startswith("feature-matrix: features=")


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
