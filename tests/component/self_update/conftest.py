"""Leave out how full this machine's disk is."""
import shutil

import pytest


@pytest.fixture(autouse=True)
def fixture_room_for_an_update(monkeypatch):
    """An update asks for several gigabytes before it builds or downloads anything;
    a test writes megabytes. The tests of that question give their own answer."""
    real = shutil.disk_usage
    room = 1024 ** 4
    monkeypatch.setattr(shutil, "disk_usage", lambda path: real(path)._replace(total=2 * room, free=room))
