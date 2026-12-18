"""A test's change to the shared ``config.json`` ends with the test (``tests/conftest.py``)."""
import pytest

from openprogram.state.user import config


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
