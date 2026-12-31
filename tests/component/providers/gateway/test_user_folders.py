"""The user's folders under the names the system gives them (magpie
``appdir/userdirs_test.go``)."""
from __future__ import annotations

import sys
from pathlib import Path


def test_user_folders(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway.agents import user_folders as uf
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert uf.xdg_value(home, '"$HOME/Téléchargements"') == str(home / "Téléchargements")
    assert uf.xdg_value(home, '"/data/dl"') == str(Path("/data/dl"))
    assert uf.xdg_value(home, '"$HOME"') == str(home)
    assert uf.xdg_value(home, '"/a\\"b"') == str(Path('/a"b'))
    for bad in ("$HOME/x", '"x/y"', '"$XDG/x"', '"'):
        assert uf.xdg_value(home, bad) == ""
    monkeypatch.setattr(sys, "platform", "linux")
    assert uf.user_folder(uf.DOWNLOADS, home) == home / "Downloads"
    cfg = home / "cfg"
    cfg.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    (cfg / "user-dirs.dirs").write_text('# x\nXDG_DOWNLOAD_DIR="$HOME/a"\nXDG_DOWNLOAD_DIR="$HOME/b"\n')
    assert uf.user_folder(uf.DOWNLOADS, home) == home / "b"  # the last one wins
    monkeypatch.setattr(sys, "platform", "darwin")
    assert uf.user_folder(uf.DOWNLOADS, home) == home / "Downloads"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(uf, "known_folder", lambda kind: (r"D:\Downloads", str(home)))
    assert uf.user_folder(uf.DOWNLOADS, home) == Path(r"D:\Downloads")
    monkeypatch.setattr(uf, "known_folder", lambda kind: (r"D:\Downloads", r"C:\Users\other"))
    assert uf.user_folder(uf.DOWNLOADS, home) == home / "Downloads"  # another profile's
