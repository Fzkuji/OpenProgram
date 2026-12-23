"""A test's change to the shared ``config.json`` or default project ends with the test (``tests/conftest.py``)."""
import re
from pathlib import Path

import pytest

from openprogram.state.store.project import project_store
from openprogram.state.user import config

TESTS = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("value", ["one", "two"])
def test_what_a_test_configured_is_not_handed_to_the_next(value):
    assert "kept_by_a_test" not in config.read_config()
    config.update_config(lambda cfg: cfg.update(kept_by_a_test=value))
    assert config.read_config()["kept_by_a_test"] == value


@pytest.fixture(scope="module")
def _configured_for_the_file():
    config.update_config(lambda cfg: cfg.update(kept_by_a_file=True))


@pytest.mark.parametrize("turn", [1, 2])
def test_what_a_file_configured_holds_for_all_its_tests(_configured_for_the_file, turn):
    assert config.read_config()["kept_by_a_file"] is True


@pytest.mark.parametrize("mode", ["bypass", "plan"])
def test_what_a_test_set_for_the_default_project_is_not_handed_to_the_next(mode):
    project = project_store.get_default_project()
    assert "permission_mode" not in project_store.load_project_settings(project.id)
    project_store.save_project_settings(project.id, {"permission_mode": mode})
    assert project_store.load_project_settings(project.id)["permission_mode"] == mode


def test_a_test_moves_the_state_with_the_variable_that_moves_it():
    """``OPENPROGRAM_STATE_DIR`` is the installer's root and moves nothing in a running
    process (``openprogram.state.paths``): a test that sets it for its own process writes
    into the home all tests share. Only a service definition written for the installer names it."""
    sets = re.compile(r"""(?:setenv\(|environ\[|setitem\(os\.environ, )\s*["']OPENPROGRAM_STATE_DIR["']""")
    found = {path.name for path in TESTS.rglob("*.py") if sets.search(path.read_text(encoding="utf-8"))}
    assert found == {"test_linux_worker_service.py", "test_windows_worker_service.py"}
