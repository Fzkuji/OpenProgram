"""How a Windows path names a file: spellings, links past MAX_PATH, and names Windows changes."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from openprogram.host._platform import filesystem

windows = pytest.mark.skipif(os.name != "nt", reason="Windows path rules")
posix = pytest.mark.skipif(os.name == "nt", reason="POSIX path rules")


@windows
def test_every_spelling_of_a_file_gives_the_name_on_disk(tmp_path):
    folder = tmp_path / "Folder With A Long Name"
    folder.mkdir()
    target = folder / "ReadMe.TXT"
    target.write_text("x")
    real = filesystem.on_disk_path(tmp_path)
    expected = os.path.join(real, "Folder With A Long Name", "ReadMe.TXT")
    for spelled in (str(target), str(target).upper(), str(target).lower().replace("\\", "/"),
                    "\\\\?\\" + str(target), str(folder / ".." / folder.name / "readme.txt")):
        assert filesystem.on_disk_path(spelled) == expected
    assert filesystem.on_disk_path(str(folder).lower() + "/New/Name.md") == os.path.join(
        os.path.dirname(expected), "New", "Name.md")


@windows
def test_a_drive_a_share_and_a_stream_keep_their_form():
    assert filesystem.on_disk_path("c:/") == "C:\\"
    assert filesystem.on_disk_path(r"\\server.invalid\share") == "\\\\server.invalid\\share\\"
    assert filesystem.on_disk_path("c:\\no such folder\\a:b") == "C:\\no such folder\\a:b"
    assert filesystem.plain_path("\\\\?\\UNC\\server\\share\\a") == "\\\\server\\share\\a"


@windows
def test_a_link_past_the_path_limit_is_followed(tmp_path):
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x")
    deep = tmp_path / "root"
    while len(str(deep)) < 280:
        deep = deep / "a-folder-name"
    native = filesystem.deep_directory(deep)
    native.mkdir(parents=True)
    _winapi.CreateJunction(str(outside), str(native / "link"))
    resolved = filesystem.resolved_path(deep / "link" / "secret.txt")
    assert os.path.samefile(resolved, outside / "secret.txt")
    assert not resolved.startswith("\\\\?\\") and "a-folder-name" not in resolved


@windows
@pytest.mark.parametrize("name", ["note:1.md", "c:note.md", "trail.", "trail ", "folder./a.md", "ab:c/d.md", "NUL"])
def test_a_name_windows_would_change_is_named(name):
    assert filesystem.renamed_by_windows(name)
    assert filesystem.renamed_by_windows(f"C:\\work\\{name}")


@windows
@pytest.mark.parametrize("name", ["aux", "con", "com1", "sub/con"])
def test_a_relative_device_name_is_judged_as_in_a_folder(name):
    """Windows 11 opens the device for the bare name alone, Windows 10 in every folder."""
    in_a_folder = filesystem.renamed_by_windows(f"C:\\work\\{name}")
    assert bool(filesystem.renamed_by_windows(name)) == bool(in_a_folder)


@pytest.mark.parametrize("name", ["note.md", ".env", "a b.txt", "../up/./a.md", "C:\\work\\a.md", "C:/work/..", ""])
def test_an_ordinary_name_is_kept(name):
    assert filesystem.renamed_by_windows(name) is None


@pytest.mark.parametrize("name, kept", [
    ("note.md", "note.md"), (".env", ".env"), ("v1.", "v1"), ("v1. .", "v1"), ("..", None), ("", None),
    ("a:b", None), ("C:\\x", None), ("..\\x", None), ("a/b", None), ("why?", None), ("a\nb", None),
])
def test_the_name_windows_gives_a_file_of_another_system(name, kept):
    assert filesystem.name_kept_by_windows(name, windows=True) == kept
    assert filesystem.name_kept_by_windows(name, windows=False) == name


@posix
def test_posix_paths_are_as_given():
    for path in ("/work/A.py", "relative/a", "/work/note:1.md", "/work/trail."):
        assert filesystem.on_disk_path(path) == filesystem.plain_path(path) == path
        assert filesystem.past_max_path(path) == path
        assert filesystem.renamed_by_windows(path) is None
    assert filesystem.PRIVATE_DIRECTORY_MODE == 0o700


@windows
def test_a_git_bash_path_names_the_drive(monkeypatch):
    import ctypes

    monkeypatch.setattr(ctypes.windll.kernel32, "GetLogicalDrives", lambda: 0b1100)
    assert filesystem.drive_path("/c/Users/me/a b.txt") == "C:\\Users\\me\\a b.txt"
    assert filesystem.drive_path("/D/x") == "D:\\x"
    assert filesystem.drive_path("/c") == filesystem.drive_path("/c/") == "C:\\"
    for other in ("/z/x", "/tmpx", "/tmp/../x", "\\tmp\\x", "\\\\fileserver\\C$\\x", "\\\\1234\\C$\\x", "\\\\192.0.2.7\\C$\\x", "\\\\localhost",
                  "\\\\localhost\\no share of this name\\x", "\\\\?\\C:\\x", "\\\\.\\pipe\\x", "\\\\wsl$\\Ubuntu\\x", "//c/share", "c/x", "C:\\c\\x", "\\c\\x", "/cc/x", "", None):
        assert filesystem.drive_path(other) == other


@windows
def test_tmp_is_the_folder_git_bash_mounts_there(monkeypatch):
    from openprogram.host._platform import host_facts

    monkeypatch.setattr(host_facts, "git_bash_temp_folder", lambda: "C:\\Users\\me\\Temp")
    for path, native in (("/tmp", ""), ("/tmp/", "\\"), ("/tmp/a b/x.txt", "\\a b\\x.txt"), ("/tmp/**", "\\**")):
        assert filesystem.drive_path(path) == "C:\\Users\\me\\Temp" + native
    for path in ("/tmpx", "/tmp/../x", "/tmp/a/../../x", "\\tmp\\x", "C:\\tmp\\x", "/var/tmp/x"):
        assert filesystem.drive_path(path) == path
    # PowerShell reads ``/tmp`` as Windows does.
    monkeypatch.setattr(host_facts, "git_bash_temp_folder", lambda: None)
    assert filesystem.drive_path("/tmp/x") == "/tmp/x"


@windows
def test_a_share_of_this_computer_is_read_as_its_local_path(monkeypatch):
    import platform
    import winreg

    for host in ("localhost", "LocalHost", "127.0.0.1", "127.0.0.9", "--1.ipv6-literal.net", platform.node()):
        assert filesystem.drive_path(f"\\\\{host}\\c$\\a b\\x.txt") == "C:\\a b\\x.txt"
    assert filesystem.drive_path("//localhost/C$") == filesystem.drive_path("\\\\?\\UNC\\localhost\\C$\\") == "C:\\"
    assert filesystem.drive_path("\\\\localhost\\ADMIN$\\x") == os.path.join(os.environ["SystemRoot"], "x")
    monkeypatch.setattr(winreg, "QueryValueEx", lambda key, name: (["Path=D:\\Team", "Type=0"], 7))
    assert filesystem.drive_path("\\\\localhost\\Team files\\x") == "D:\\Team\\x"


@posix
def test_a_one_letter_folder_is_an_ordinary_folder_on_posix():
    assert filesystem.drive_path("/c/Users/me") == "/c/Users/me"


@pytest.fixture
def no_hard_links(monkeypatch):
    """A drive formatted exFAT or FAT32."""
    import errno

    def refuse(*args, **kwargs):
        raise OSError(errno.EPERM, "the file system has no hard links")

    monkeypatch.setattr(os, "link", refuse)


def test_a_new_file_is_published_where_there_are_no_hard_links(tmp_path, no_hard_links):
    source, target = tmp_path / "staged", tmp_path / "file.md"
    source.write_text("new")
    filesystem.publish_new_file(source, target)
    assert target.read_text() == "new" and not source.exists()


def test_publishing_never_replaces_a_file_where_there_are_no_hard_links(tmp_path, no_hard_links):
    source, target = tmp_path / "staged", tmp_path / "file.md"
    source.write_text("new")
    target.write_text("kept")
    with pytest.raises(FileExistsError):
        filesystem.publish_new_file(source, target)
    assert target.read_text() == "kept" and source.read_text() == "new"


def test_a_failed_publication_leaves_no_empty_file(tmp_path, no_hard_links):
    with pytest.raises(FileNotFoundError):
        filesystem.publish_new_file(tmp_path / "missing", tmp_path / "file.md")
    assert not (tmp_path / "file.md").exists()
