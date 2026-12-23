"""The read-only deletion retry must not alter other permission failures."""
import errno
import os
from types import SimpleNamespace

import pytest

from openprogram.host._platform import filesystem


@pytest.mark.parametrize('attributes', [0, 0x401])
def test_remove_tree_preserves_other_permission_failures(tmp_path, monkeypatch, attributes):
    root = tmp_path / 'owned'
    root.mkdir()
    file = root / 'blocked'
    file.write_bytes(b'keep')
    original_unlink = os.unlink
    original_lstat = os.lstat

    def denied_unlink(path, *, dir_fd=None):
        if os.path.basename(path) == file.name:
            raise PermissionError(errno.EACCES, 'denied', path)
        return original_unlink(path, dir_fd=dir_fd)

    def metadata(path, *args, **kwargs):
        info = original_lstat(path, *args, **kwargs)
        if os.path.basename(path) == file.name:
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=attributes)
        return info

    monkeypatch.setattr(os, 'unlink', denied_unlink)
    monkeypatch.setattr(os, 'lstat', metadata)
    original_chmod = os.chmod

    def chmod(path, *args, **kwargs):
        # Only this tree is under test: another test's background writer
        # may still restrict its own files while this one runs.
        if os.fspath(path).startswith(os.fspath(root)):
            pytest.fail('unexpected chmod')
        return original_chmod(path, *args, **kwargs)

    monkeypatch.setattr(os, 'chmod', chmod)
    with pytest.raises(PermissionError, match='denied'):
        filesystem.remove_tree(root)
    filesystem.remove_tree(root, ignore_errors=True)
    assert file.read_bytes() == b'keep'


@pytest.mark.skipif(os.name == 'nt', reason='Windows keeps no such permission on folders')
@pytest.mark.parametrize('ignore_errors', [False, True])
def test_remove_tree_takes_folders_nobody_may_write_to_or_list(tmp_path, ignore_errors):
    root, outside = tmp_path / 'owned', tmp_path / 'outside'
    (root / 'modules/inner').mkdir(parents=True)
    outside.mkdir()
    (root / 'modules/inner/code.py').write_bytes(b'x')
    (root / 'modules/link').symlink_to(outside)
    outside.chmod(0o500)
    (root / 'modules/inner').chmod(0o000)
    (root / 'modules').chmod(0o500)
    filesystem.remove_tree(root, ignore_errors=ignore_errors)
    assert not root.exists() and outside.stat().st_mode & 0o777 == 0o500    # what a link leads to is somebody else's
