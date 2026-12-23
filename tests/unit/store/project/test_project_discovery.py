import os
from pathlib import Path
import shutil

import pytest

from openprogram.state.store.project import project_store as projects
from openprogram.state.store.project.discovery import reconcile_registered_projects


def test_discovers_renamed_folder_preserving_project(tmp_path, monkeypatch):
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    monkeypatch.setattr('openprogram.state.store.session.session_store.default_store', lambda: type('Store', (), {'relocate_project_sessions': lambda *args, **kwargs: 0})())
    old = tmp_path / 'old'; old.mkdir()
    project = projects.resolve_project(old)
    new = tmp_path / 'renamed'; old.rename(new)
    assert reconcile_registered_projects() == [project.id]
    assert projects.get_project(project.id).path == str(new)
    assert projects.resolve_project(new).id == project.id
    old.mkdir()
    replacement = projects.resolve_project(old)
    assert replacement.id != project.id
    assert replacement.path == str(old)
    assert projects.resolve_project(old).id == replacement.id


def test_ambiguous_session_copies_are_not_claimed(tmp_path, monkeypatch):
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    old = tmp_path / 'old'; old.mkdir()
    project = projects.resolve_project(old)
    projects.bind_session('s1', project.id)
    (old / '.openprogram/sessions/s1').mkdir(parents=True)
    shutil.copytree(old, tmp_path / 'copy')
    old.rename(tmp_path / 'moved')
    relocated = reconcile_registered_projects()
    assert relocated == []
    assert Path(projects.get_project(project.id).path) == old
    monkeypatch.setattr('openprogram.state.store.session.session_store.default_store', lambda: type('Store', (), {'relocate_project_sessions': lambda *args, **kwargs: 0})())
    projects.relocate_project(project.id, tmp_path / 'moved', require_identity=True)
    assert Path(projects.get_project(project.id).path) == (tmp_path / 'moved')
    copy = projects.resolve_project(tmp_path / 'copy')
    assert copy.id != project.id


def test_incomplete_search_and_existing_original_do_not_relocate(tmp_path, monkeypatch):
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    old = tmp_path / 'old'; old.mkdir()
    project = projects.resolve_project(old)
    assert reconcile_registered_projects() == []
    old.rename(tmp_path / 'new')
    assert reconcile_registered_projects(max_directories=1) == []
    assert projects.get_project(project.id).path == str(old)


def test_missing_folder_keeps_session_evidence_during_list_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    old = tmp_path / 'old'; old.mkdir()
    project = projects.resolve_project(old)
    projects.bind_session('s1', project.id)
    old.rename(tmp_path / 'new')
    assert projects.prune_sessions(set()) == 0
    assert projects.get_project(project.id).session_ids == ['s1']


def test_a_removed_project_made_again_takes_the_new_name(tmp_path, monkeypatch):
    """Making a removed project again under a new name showed the old one."""
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    folder = tmp_path / 'work'; folder.mkdir()
    first = projects.resolve_project(folder, name='First')
    projects.set_project_hidden(first.id, True)
    again = projects.resolve_project(folder, name='Second')
    assert (again.id, again.name, again.hidden) == (first.id, 'Second', False)
    assert projects.get_project(first.id).name == 'Second'
    # Opening a project that is shown keeps the name it has.
    assert projects.resolve_project(folder, name='Third').name == 'Second'


def test_many_missing_projects_share_one_walk(tmp_path, monkeypatch):
    """A registry full of deleted folders walked their parents once per
    missing project on every pass; the walk is the same for all of them."""
    from openprogram.state.store.project import discovery
    from openprogram.state.store.project.location import reconcile_registered_projects
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    monkeypatch.setattr('openprogram.state.store.session.session_store.default_store', lambda: type('Store', (), {'relocate_project_sessions': lambda *args, **kwargs: 0})())
    work = tmp_path / 'work'; work.mkdir()
    made = []
    for index in range(6):
        folder = work / f'p{index}'; folder.mkdir()
        made.append(projects.resolve_project(folder))
    for project in made[:4]:
        shutil.rmtree(project.path)
    Path(made[4].path).rename(work / 'renamed')

    walks = []
    walk = discovery.MarkerScan._walk
    monkeypatch.setattr(discovery.MarkerScan, '_walk', lambda self: walks.append(1) or walk(self))
    assert reconcile_registered_projects() == [made[4].id]
    assert len(walks) == 1
    assert [projects.get_project(p.id).location_state for p in made] == ['missing'] * 4 + ['available'] * 2

    # Nothing is missing any more than it was recorded, and nothing moved:
    # the pass still shares one walk, and a pass with no missing project
    # walks nothing.
    for project in made[:4]:
        projects.set_project_hidden(project.id, True)
        Path(project.path).mkdir()
    walks.clear()
    reconcile_registered_projects()
    assert len(walks) <= 1


def test_no_walk_when_every_folder_is_where_it_was(tmp_path, monkeypatch):
    from openprogram.state.store.project import discovery
    from openprogram.state.store.project.location import reconcile_registered_projects
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    for index in range(3):
        folder = tmp_path / f'p{index}'; folder.mkdir()
        projects.resolve_project(folder)
    monkeypatch.setattr(discovery.MarkerScan, '_walk', lambda self: (_ for _ in ()).throw(AssertionError('walked')))
    assert reconcile_registered_projects() == []


def test_pruning_with_nothing_to_remove_never_takes_the_registry(tmp_path, monkeypatch):
    """The pass behind every listing held the registry lock, which a turn
    binding its conversation waits on, while it checked every folder."""
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    here = tmp_path / 'here'; here.mkdir()
    gone = tmp_path / 'gone'; gone.mkdir()
    kept = projects.resolve_project(here)
    lost = projects.resolve_project(gone)
    projects.bind_session('s1', kept.id)
    projects.bind_session('s2', lost.id)
    shutil.rmtree(gone)

    def refuse():
        raise AssertionError('registry lock taken')

    with monkeypatch.context() as patch:
        patch.setattr(projects, '_registry_transaction', refuse)
        # s2 is unknown, but its project's folder is gone: no evidence.
        assert projects.prune_sessions({'s1'}) == 0
    assert projects.prune_sessions(set()) == 1
    assert projects.get_project(kept.id).session_ids == []
    assert projects.get_project(lost.id).session_ids == ['s2']


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """A registry of its own; ``walks`` counts the searches of the disk."""
    from openprogram.state.store.project import discovery
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    monkeypatch.setattr('openprogram.state.store.session.session_store.default_store', lambda: type('Store', (), {'relocate_project_sessions': lambda *args, **kwargs: 0})())
    monkeypatch.setattr(discovery, '_last_walk', None)
    walks = []
    walk = discovery.walk_markers
    monkeypatch.setattr(discovery, 'walk_markers', lambda *args: walks.append(args) or walk(*args))

    def make(name):
        folder = tmp_path / name; folder.mkdir(parents=True)
        return projects.resolve_project(folder)

    make.walks, make.discovery = walks, discovery
    return make


def test_one_large_folder_does_not_hide_a_move_elsewhere(registry, tmp_path, monkeypatch):
    """One limit was shared by every parent, so a large folder beside one project
    kept every other moved project missing."""
    monkeypatch.setattr(registry.discovery, 'MAX_ENTRIES', 50)
    registry('crowded/one')
    crowd = tmp_path / 'crowded/files'; crowd.mkdir()
    for index in range(60):
        (crowd / str(index)).touch()
    moved = registry('quiet/before')
    (tmp_path / 'quiet/before').rename(tmp_path / 'quiet/after')
    assert reconcile_registered_projects() == [moved.id]
    # The limit still holds for a project of the large folder's own parent.
    stays = registry('crowded/two')
    (tmp_path / 'crowded/two').rename(tmp_path / 'crowded/three')
    assert reconcile_registered_projects() == []
    assert projects.get_project(stays.id).location_state == 'missing'


def test_a_move_beside_a_folder_of_ten_thousand_entries_is_found(registry, tmp_path):
    crowd = tmp_path / 'work/files'; crowd.mkdir(parents=True)
    for index in range(10_000):
        (crowd / str(index)).touch()
    moved = registry('work/before')
    (tmp_path / 'work/before').rename(tmp_path / 'work/after')
    assert reconcile_registered_projects() == [moved.id]


def test_a_project_not_found_is_not_searched_for_again_until_its_parent_changes(registry, tmp_path, monkeypatch):
    from openprogram.state.store.project.location import refresh_project_location
    gone = registry('work/gone')
    aside = tmp_path / 'aside'; aside.mkdir()
    (tmp_path / 'work/gone').rename(aside / 'kept')
    for _ in range(5):
        assert refresh_project_location(gone.id) == 'missing'
    reconcile_registered_projects()
    assert len(registry.walks) == 1
    # A second missing project is searched for once, with the first.
    registry('work/other')
    shutil.rmtree(tmp_path / 'work/other')
    for _ in range(3):
        reconcile_registered_projects()
    assert len(registry.walks) == 2
    # Back in a place that is searched, under another name.
    (aside / 'kept').rename(tmp_path / 'work/back')
    assert reconcile_registered_projects() == [gone.id]
    assert len(registry.walks) == 3
    # An hour later the search is repeated for the one still missing.
    reconcile_registered_projects()
    searched = len(registry.walks)
    monkeypatch.setattr(registry.discovery, 'MISS_SECONDS', 0)
    reconcile_registered_projects()
    assert len(registry.walks) == searched + 1


def test_a_search_that_failed_leaves_projects_missing_and_is_repeated_sooner(registry, tmp_path, monkeypatch):
    project = registry('work/before')
    (tmp_path / 'work/before').rename(tmp_path / 'work/after')

    def fails(*_args):
        raise RuntimeError('no answer')

    monkeypatch.setattr(registry.discovery, '_walk_elsewhere', fails)
    assert reconcile_registered_projects() == []
    assert projects.get_project(project.id).location_state == 'missing'
    monkeypatch.setattr(registry.discovery, '_walk_elsewhere', None)
    assert reconcile_registered_projects() == []
    monkeypatch.setattr(registry.discovery, 'FAILED_SECONDS', 0)
    assert reconcile_registered_projects() == [project.id]


def test_a_search_whose_time_is_over_moves_nothing(registry, tmp_path, monkeypatch):
    project = registry('work/before')
    (tmp_path / 'work/before').rename(tmp_path / 'work/after')
    monkeypatch.setattr(registry.discovery, 'WALK_SECONDS', 0)
    assert reconcile_registered_projects() == []
    assert projects.get_project(project.id).location_state == 'missing'


def test_a_parent_inside_another_is_searched_to_its_own_depth(tmp_path):
    from openprogram.state.store.project import identity
    from openprogram.state.store.project.discovery import walk_markers
    deep = tmp_path / 'a/b/c/d/e'; deep.mkdir(parents=True)
    marker = identity.capture_directory_identity(deep)['directory_identity']
    outer, inner = str(tmp_path), str(tmp_path / 'a/b')
    assert walk_markers([outer])['found'] == {}
    assert walk_markers([outer, inner])['found'] == {marker: [str(deep.resolve())]}


def test_windows_own_folders_do_not_leave_a_drive_unsearched(tmp_path, monkeypatch):
    """Users may not read the first on any drive; a project in the recycle bin is deleted, not moved."""
    from openprogram.state.store.project import discovery, identity
    read = discovery._read_folder
    monkeypatch.setattr(discovery, '_read_folder', lambda folder, most: (
        None if folder.name == 'System Volume Information' else read(folder, most)))
    (tmp_path / 'System Volume Information').mkdir()
    deleted = tmp_path / '$Recycle.Bin/S-1-5-21/$R4K2ABC'; deleted.mkdir(parents=True)
    marker = identity.capture_directory_identity(deleted)['directory_identity']
    scan = discovery.MarkerScan([tmp_path])
    assert scan.folder_for(marker, tmp_path) is None
    renamed = tmp_path / 'app-renamed'
    shutil.copytree(deleted, renamed)
    assert discovery.MarkerScan([tmp_path]).folder_for(marker, tmp_path) == renamed.resolve()


@pytest.mark.skipif(os.name != 'nt', reason='Windows file attributes')
@pytest.mark.parametrize(('attributes', 'entered'), [(0x2 | 0x4, False), (0x2, True)])
def test_a_hidden_system_folder_is_not_entered(tmp_path, attributes, entered):
    import ctypes
    from openprogram.state.store.project import discovery, identity
    folder = tmp_path / 'found.000/app'; folder.mkdir(parents=True)
    marker = identity.capture_directory_identity(folder)['directory_identity']
    assert ctypes.windll.kernel32.SetFileAttributesW(str(folder.parent), attributes)
    assert (marker in discovery.walk_markers([str(tmp_path)])['found']) == entered
