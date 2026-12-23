"""Private profile-state publication and failure cleanup."""
import os
from pathlib import Path
import stat
import threading
from types import SimpleNamespace

import pytest

from openprogram.state.store.session.files import atomic_file


def test_atomic_state_is_private_before_and_after_publication(tmp_path, monkeypatch):
    target = tmp_path / 'state.json'
    original = atomic_file.os.replace
    modes = []

    def replace(source, destination):
        if Path(destination) == target:
            modes.append(stat.S_IMODE(os.stat(source).st_mode))
        return original(source, destination)

    monkeypatch.setattr(atomic_file.os, 'replace', replace)
    atomic_file.atomic_write_text(target, 'private state')
    assert target.read_text() == 'private state'
    if os.name != 'nt':
        assert modes == [0o600]
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [target]
    # Other stores may flush while this process-global OS hook is installed.
    # Their replacements must not count as publications by this test.
    atomic_file.atomic_write_text(tmp_path / 'other.json', 'unrelated writer')
    assert len(modes) == 1


def test_atomic_state_failure_preserves_old_value_and_cleans_own_temp(tmp_path, monkeypatch):
    target = tmp_path / 'state.json'
    target.write_text('old state')

    original = atomic_file.os.replace

    def fail(source, destination):
        if Path(destination) == target:
            raise OSError('replace failed')
        return original(source, destination)

    monkeypatch.setattr(atomic_file.os, 'replace', fail)
    with pytest.raises(OSError, match='replace failed'):
        atomic_file.atomic_write_text(target, 'new state')
    assert target.read_text() == 'old state'
    assert list(tmp_path.iterdir()) == [target]
    other = tmp_path / 'other.json'
    atomic_file.atomic_write_text(other, 'unrelated writer')
    assert other.read_text() == 'unrelated writer'


def test_atomic_state_does_not_overwrite_or_remove_an_existing_temp(tmp_path, monkeypatch):
    target = tmp_path / 'state.json'
    collision = tmp_path / 'state.json.fixed.tmp'
    collision.write_text('other writer')
    original_uuid4 = atomic_file.uuid.uuid4
    owner = threading.get_ident()
    monkeypatch.setattr(atomic_file, 'uuid', SimpleNamespace(
        uuid4=lambda: SimpleNamespace(hex='fixed') if threading.get_ident() == owner else original_uuid4(),
    ))
    with pytest.raises(FileExistsError):
        atomic_file.atomic_write_text(target, 'new state')
    assert collision.read_text() == 'other writer'
    assert not target.exists()


@pytest.mark.skipif(os.name != 'nt', reason='only Windows refuses to open a file that is being replaced')
def test_a_file_that_is_being_replaced_is_read_and_not_missing(tmp_path, monkeypatch):
    import builtins

    from openprogram.host._platform.filesystem import read_json_or_none, write_json_atomic
    from openprogram.state.store.project import registry

    target = tmp_path / 'p1' / 'project.json'
    write_json_atomic(target, {'name': 'Notes'})
    monkeypatch.setattr(registry, 'folder', lambda: tmp_path)
    refused = []

    def refuse_once(original):
        def call(path, *args, **kwargs):
            if Path(path) == target and original not in refused:
                refused.append(original)
                raise PermissionError(13, 'Access is denied')
            return original(path, *args, **kwargs)
        return call

    monkeypatch.setattr(builtins, 'open', refuse_once(open))
    monkeypatch.setattr(Path, 'read_bytes', refuse_once(Path.read_bytes))
    assert read_json_or_none(target) == {'name': 'Notes'}
    assert registry.row('p1') == {'name': 'Notes', 'id': 'p1'}
    assert len(refused) == 2
    assert read_json_or_none(tmp_path / 'none.json') is None
