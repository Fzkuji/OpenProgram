"""A module first loaded while a test has patched a function does not keep the stand-in."""
import sys

import pytest


@pytest.mark.parametrize("patches", [1, 2])
def test_a_module_loaded_during_a_patch_gets_the_original_back(tmp_path, monkeypatch, patches) -> None:
    (tmp_path / "openprogram_patched_source.py").write_text("def store():\n    return 'real'\n", encoding="utf-8")
    (tmp_path / "openprogram_patched_user.py").write_text(
        "from openprogram_patched_source import store\nlimit = 3\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        import openprogram_patched_source as source

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(source, "store", lambda: "a test's")
            if patches == 2:
                patch.setattr("openprogram_patched_source.store", lambda: "another")
            import openprogram_patched_user as user

            assert user.store() != "real"
        assert (source.store(), user.store(), user.limit) == ("real", "real", 3)
    finally:
        for name in ("openprogram_patched_source", "openprogram_patched_user"):
            sys.modules.pop(name, None)


def test_a_package_that_looks_a_name_up_during_a_patch_gets_the_original_back() -> None:
    import openprogram.models.listing as listing
    from openprogram.models.listing import credentials

    vars(listing).pop("validate_credential", None)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(credentials, "validate_credential", lambda *_: "a test's")
        assert listing.validate_credential() == "a test's"
    assert listing.validate_credential is credentials.validate_credential


def test_a_value_the_code_sets_after_a_patch_is_no_stand_in(tmp_path, monkeypatch) -> None:
    """A fixture saves a hook with its own value; the test's code then fills
    the hook from a module it loads. Undoing the save restores the hook, and
    the loaded module keeps its own function."""
    (tmp_path / "openprogram_patched_hook.py").write_text("taker = None\n", encoding="utf-8")
    (tmp_path / "openprogram_patched_filler.py").write_text(
        "import openprogram_patched_hook as hook\n"
        "def take():\n    return 'taken'\n"
        "def install():\n    hook.taker = take\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        import openprogram_patched_hook as hook

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(hook, "taker", hook.taker)  # given back after the test
            patch.delattr(hook, "missing", raising=False)
            import openprogram_patched_filler as filler

            filler.install()
            assert hook.taker is filler.take
        assert hook.taker is None
        assert filler.take() == "taken"
    finally:
        for name in ("openprogram_patched_hook", "openprogram_patched_filler"):
            sys.modules.pop(name, None)
