"""The worker remembers the latest release; the version route reads the memory."""
import time

import pytest

from openprogram.operations.self_update.github_release import availability, detect, github


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(availability, "_record_path", lambda: tmp_path / "latest-release.json")
    return tmp_path


def _release(version):
    return {"tag_name": f"v{version}"}


def test_nothing_is_claimed_before_a_check_has_passed(state):
    assert availability.view("1.0.0") == {"latestVersion": None, "updateAvailable": False, "latestCheckedAt": None}


def test_a_newer_release_is_reported(state, monkeypatch):
    monkeypatch.setattr(github, "latest_release", lambda: _release("1.2.0"))
    assert availability.refresh()
    view = availability.view("1.0.0")
    assert view["latestVersion"] == "1.2.0" and view["updateAvailable"] and view["latestCheckedAt"] > 0
    assert not availability.view("1.2.0")["updateAvailable"]


def test_a_failed_check_keeps_the_last_answer(state, monkeypatch):
    monkeypatch.setattr(github, "latest_release", lambda: _release("1.2.0"))
    availability.refresh()
    monkeypatch.setattr(github, "latest_release", lambda: None)
    assert not availability.refresh()
    assert availability.view("1.0.0")["latestVersion"] == "1.2.0"


def test_a_recent_check_is_not_repeated(state, monkeypatch):
    monkeypatch.setattr(github, "latest_release", lambda: _release("1.2.0"))
    assert availability._seconds_until_due() == 0
    availability.refresh()
    assert availability._seconds_until_due() > availability.CHECK_INTERVAL_SECONDS - 60
    monkeypatch.setattr(availability, "_read", lambda: {"checked_at": time.time() - availability.CHECK_INTERVAL_SECONDS - 1})
    assert availability._seconds_until_due() == 0


def test_a_source_checkout_starts_no_check(monkeypatch):
    monkeypatch.setattr(availability, "detect_install_method", lambda: detect.InstallMethod.SOURCE_CHECKOUT)
    monkeypatch.setattr(availability.threading, "Thread", lambda **_: pytest.fail("no thread for a checkout"))
    availability.start()


def test_a_harness_installs_its_declared_packages_into_the_programs_layer(monkeypatch, tmp_path, capsys):
    """Never into the runtime, which a managed install must keep as built."""
    from openprogram.interfaces.cli.commands.capabilities import programs
    from openprogram.programs._host import dependencies

    clone = tmp_path / "Some-Harness"
    clone.mkdir()
    (clone / "requirements.txt").write_text("example==1.0\n")
    built, published = [], []
    monkeypatch.setattr(dependencies, "program_declarations", lambda exclude="": {"other": ["dep==2.0"]})
    monkeypatch.setattr(dependencies, "build", lambda by_owner: built.append(by_owner) or tmp_path / "generation")
    monkeypatch.setattr(dependencies, "publish", published.append)
    monkeypatch.setattr("subprocess.call", lambda *_a, **_k: pytest.fail("no pip into the runtime"))
    programs._install_dependencies(str(clone), "harness")
    assert built == [{"other": ["dep==2.0"], "Some-Harness": ["example==1.0"]}]
    assert published == [tmp_path / "generation"]

    def refuse(by_owner):
        raise dependencies.DependencyError("cannot resolve")
    monkeypatch.setattr(dependencies, "build", refuse)
    programs._install_dependencies(str(clone), "harness")
    assert "cannot resolve" in capsys.readouterr().out
