"""Text from a Python this program starts arrives whole under a code page that is not UTF-8."""
from __future__ import annotations

import pytest

TEXT = "café 中文"


@pytest.fixture(autouse=True)
def _utf8_mode_is_not_inherited(monkeypatch):
    # The command-line option that gives the parent UTF-8 mode reaches no child.
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)


def test_a_failing_tests_report_is_readable(tmp_path):
    from openprogram.runtime.verification.gates import targeted_pytest_verifier

    test = tmp_path / "test_words.py"
    test.write_text(f"import warnings\ndef test_words():\n    warnings.warn('{'long ' * 100}')\n"
                    f"    print('{TEXT}')\n    assert False\n", encoding="utf-8")
    report = targeted_pytest_verifier([str(test)], timeout_s=120)
    assert not report.passed
    assert TEXT in "\n".join(issue.message for issue in report.issues)


def test_the_reason_a_pointer_was_not_rebuilt_is_readable(tmp_path):
    from openprogram.host._platform.runtime_layout import Layout
    from openprogram.operations.self_update.versions import pointer

    tool = tmp_path / "bootstrap" / "versions.py"
    tool.parent.mkdir()
    tool.write_text(f"import sys\nprint('{TEXT}', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")
    with pytest.raises(pointer.PointerError, match=TEXT):
        pointer._rebuild(Layout(tmp_path))


def test_an_update_step_that_fails_says_why(tmp_path):
    import sys

    from openprogram.interfaces.cli.commands.updates import upgrade

    script = f"import sys; sys.stderr.buffer.write({TEXT.encode()!r}); sys.exit(1)"
    with pytest.raises(upgrade.UpgradeError) as failed:
        upgrade._run_or_fail([sys.executable, "-c", script], tmp_path, "deps-failed")
    assert failed.value.detail.endswith(TEXT)
