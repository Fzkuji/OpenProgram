"""A private folder is its owner's alone on POSIX. On Windows it has the
access of the folder it is made in, so that what a program run as
administrator writes stays readable to the same user without."""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from openprogram.host._platform import filesystem
from tests.support.windows_acl import access_list, set_access_list, trustees

windows = pytest.mark.skipif(os.name != "nt", reason="access control lists of Windows")


@pytest.fixture
def shared(tmp_path) -> Path:
    """A folder whose content Users may read. pytest makes ``tmp_path`` with mode
    0700, so what is in it has the list these tests look for in any case."""
    folder = tmp_path / "shared"
    folder.mkdir()
    set_access_list(folder, "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)(A;OICI;FR;;;BU)")
    return folder


def _ordinary(folder: Path) -> tuple[str, str]:
    """The lists a plain folder and a plain file made in ``folder`` get."""
    (folder / "plain").mkdir()
    (folder / "plain.txt").touch()
    lists = access_list(folder / "plain"), access_list(folder / "plain.txt")
    assert all(";BU)" in one for one in lists), "Users must be named, or the comparison shows nothing"
    return lists


def test_a_staging_folder_is_new_private_and_in_its_parent(tmp_path):
    first = filesystem.make_staging_directory(tmp_path, ".new-")
    second = filesystem.make_staging_directory(tmp_path, ".new-")
    assert first != second and first.parent == second.parent == tmp_path
    assert first.is_dir() and first.name.startswith(".new-")
    if os.name != "nt":
        assert stat.S_IMODE(first.stat().st_mode) == 0o700


@windows
def test_what_leaves_a_staging_folder_has_the_access_of_its_new_place(shared):
    folder, file = _ordinary(shared)
    stage = filesystem.make_staging_directory(shared)
    assert access_list(stage) == folder
    (stage / "made.txt").touch()
    os.replace(stage / "made.txt", shared / "made.txt")
    assert access_list(shared / "made.txt") == file
    os.replace(stage, shared / "made")
    assert access_list(shared / "made") == folder


@windows
def test_a_downloaded_image_has_the_access_of_the_folder_it_is_saved_in(shared, monkeypatch):
    from openprogram.host.security import safe_http
    from openprogram.programs.tools.web.image_generate import image_generate
    from openprogram.programs.tools.web.image_generate.registry import GeneratedImage

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_failure):
            return None

        def download(self, _url, target):
            Path(target).write_bytes(b"\x89PNG\r\n\x1a\nrest")

    monkeypatch.setattr(safe_http, "safe_client", lambda *_arguments, **_options: Client())
    _, file = _ordinary(shared)
    saved = image_generate._save(GeneratedImage(url="https://images.test/one"), shared, "image", 1)
    assert saved == shared / "image_1.png"
    assert access_list(saved) == file
    assert not list(shared.glob(".image_1.*"))


@windows
def test_codex_settings_for_the_terminal_have_the_access_of_the_folder_above(shared, monkeypatch):
    from openprogram.models.gateway.agents import codex_cli

    monkeypatch.setenv("CODEX_HOME", str(shared))
    folder, _ = _ordinary(shared)
    codex_cli._seed()
    assert codex_cli.config_path().is_file()
    assert access_list(codex_cli.home()) == folder
    assert not list(shared.glob(".openprogram-cli-*"))


def _pip_through_a_temporary_folder(command, **_options):
    """What ``pip install --target`` does: it builds in ``tempfile.mkdtemp`` and moves the result."""
    import tempfile
    import types

    target = Path(command[command.index("--target") + 1])
    built = Path(tempfile.mkdtemp(dir=target.parent))
    (built / "alpha" / "deep").mkdir(parents=True)
    (built / "alpha" / "deep" / "code.py").touch()
    (built / "single.py").touch()
    for made in list(built.iterdir()):
        os.replace(made, target / made.name)
    built.rmdir()
    return types.SimpleNamespace(args=command, returncode=0, stdout="", stderr="")


def _entries(path: Path) -> str:
    """The entries of a list without the marks that say they came from the folder above."""
    return access_list(path).replace("D:AI", "D:").replace("ID;", ";")


@windows
@pytest.mark.parametrize("layer", ["extra packages", "Program packages"])
def test_packages_pip_moved_have_the_access_of_the_folder_they_are_in(shared, monkeypatch, layer):
    from openprogram.programs._host import dependencies
    from openprogram.state import extra_packages, paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: shared / "state")
    if layer == "extra packages":
        monkeypatch.setattr(extra_packages.subprocess, "run", _pip_through_a_temporary_folder)
        group = extra_packages.ExtraPackages("group", ("alpha==1.0",), ("alpha",))
        group._install(group.folder())
        packages = group.folder()
    else:
        monkeypatch.setattr(dependencies.subprocess, "run", _pip_through_a_temporary_folder)
        packages = dependencies.build({"a_prog": ["alpha==1.0"]})
    folder, file = _ordinary(shared)
    for made in (packages, packages / "alpha", packages / "alpha" / "deep"):
        assert _entries(made) == folder
    for made in (packages / "single.py", packages / "alpha" / "deep" / "code.py"):
        assert _entries(made) == file


@windows
def test_the_access_of_files_past_the_path_limit_is_reset(shared):
    from openprogram.host._platform.filesystem import deep_directory, inherit_access

    folder, _ = _ordinary(shared)
    inner = deep_directory(shared / "packages")
    for _ in range(6):
        inner = inner / ("d" * 50)
    inner.mkdir(parents=True)
    set_access_list(inner, "D:P(A;OICI;FA;;;OW)")
    inherit_access(shared / "packages")
    assert _entries(inner) == folder


@windows
def test_a_replaced_file_keeps_the_access_set_on_it_and_no_other(shared):
    from openprogram.models.gateway.agents.fasttools.edits import write_file
    from openprogram.models.gateway.edit import write_atomic

    _, file = _ordinary(shared)
    for write in (write_atomic, lambda path, text: write_file(str(path), text, 0o600)):
        narrowed, widened, plain = (shared / name for name in ("narrowed.json", "widened.json", "plain.json"))
        for path in (narrowed, widened, plain):
            path.write_text("old")
        set_access_list(narrowed, "D:P(A;;FA;;;OW)(A;;FA;;;SY)")
        set_access_list(widened, "D:(A;;FR;;;AU)" + access_list(widened).removeprefix("D:").removeprefix("AI"))
        before = {path: access_list(path) for path in (narrowed, widened)}
        assert before[narrowed].startswith("D:P") and ";AU)" in before[widened]
        for path in (narrowed, widened, plain):
            write(path, "new")
            assert path.read_text() == "new"
        assert trustees(access_list(narrowed)) == {"OW", "SY"} and access_list(narrowed).startswith("D:P")
        assert trustees(access_list(widened)) == trustees(before[widened])
        assert access_list(plain) == file


@windows
def test_a_private_file_is_one_that_names_nobody_its_folder_does_not(shared, tmp_path):
    from tests.support.private_files import assert_owner_only

    secret = tmp_path / "secret"
    secret.write_text("k")
    assert_owner_only(secret)
    set_access_list(secret, "D:(A;;FR;;;BU)(A;;FA;;;OW)")
    with pytest.raises(AssertionError, match="BU"):
        assert_owner_only(secret)
