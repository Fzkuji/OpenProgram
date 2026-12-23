"""Never publish fixture login entries into the actual user's LaunchAgents, and
leave out how full this machine's disk is."""
import shutil

import pytest


@pytest.fixture(autouse=True)
def fixture_recovery_agents(tmp_path, monkeypatch):
    from openprogram.operations.self_update.delivery import bootstrap
    monkeypatch.setattr(bootstrap, "_agents_directory", lambda: tmp_path / "Library/LaunchAgents")


@pytest.fixture(autouse=True)
def fixture_room_for_an_update(monkeypatch):
    """An update asks for several gigabytes before it builds or downloads anything;
    a test writes megabytes. The tests of that question give their own answer."""
    real = shutil.disk_usage
    room = 1024 ** 4
    monkeypatch.setattr(shutil, "disk_usage", lambda path: real(path)._replace(total=2 * room, free=room))
