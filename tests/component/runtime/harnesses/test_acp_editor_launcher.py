"""The ``copilot`` an editor puts beside its own command starts the editor, not Copilot CLI."""
from __future__ import annotations

from openprogram.runtime.harnesses.acp.client import editor_launcher


def test_an_editors_launcher_is_not_the_cli(tmp_path) -> None:
    install = tmp_path / "Code" / "bin"
    install.mkdir(parents=True)
    (tmp_path / "Code" / "product.json").write_text("{}")
    (install / "copilot").write_text("")
    assert editor_launcher(str(install / "copilot"))
    (tmp_path / "cli").mkdir()
    (tmp_path / "cli" / "copilot").write_text("")
    assert not editor_launcher(str(tmp_path / "cli" / "copilot"))
