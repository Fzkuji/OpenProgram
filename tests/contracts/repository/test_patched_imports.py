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
