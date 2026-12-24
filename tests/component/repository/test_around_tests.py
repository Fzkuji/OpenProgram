"""What pytest does around each test costs a test that needs none of it nothing (``tests/support/around_tests.py``)."""
from __future__ import annotations

import os
import subprocess
import sys
from types import ModuleType

from _pytest import capture
import pytest

from openprogram.state import paths


def test_temporary_folders_are_numbered_as_before_without_a_look_at_the_earlier_ones(tmp_path_factory, monkeypatch):
    base = tmp_path_factory.getbasetemp()
    (base / "numbered-1").mkdir()  # somebody else's, also when the disk does not tell the letters' cases apart
    monkeypatch.setattr(os, "scandir", lambda *_args: pytest.fail("the folder was listed"))
    made = [tmp_path_factory.mktemp(name) for name in ("numbered-", "numbered-", "Numbered-", "numbered-")]
    assert [path.name for path in made] == ["numbered-0", "numbered-2", "Numbered-3", "numbered-4"]
    assert all(path.is_dir() and path.stat().st_mode & 0o777 == 0o700 for path in made)
    assert not (base / "numbered-current").is_symlink()
    assert tmp_path_factory.mktemp("numbered-once", numbered=False).name == "numbered-once"
    with pytest.raises(ValueError, match="not a normalized and relative path"):
        tmp_path_factory.mktemp("../outside")


@pytest.mark.parametrize("kind, text", [(capture.FDCapture, str), (capture.FDCaptureBinary, os.fsencode)])
def test_output_is_captured_once_and_an_empty_file_is_not_cut(kind, text):
    end, write = os.pipe()
    caught = kind(write)
    cut = []
    try:
        caught.start()
        whole = caught.tmpfile.truncate
        caught.tmpfile.truncate = lambda *size: cut.append(size) or whole(*size)
        assert caught.snap() == text("") and not cut
        subprocess.run([sys.executable, "-c", f"import os; os.write({write}, b'from a child')"], check=True, pass_fds=[write])
        assert caught.snap() == text("from a child") and len(cut) == 1
        assert caught.snap() == text("") and len(cut) == 1
        os.write(write, b"again")
        assert caught.snap() == text("again")
    finally:
        caught.done()
        os.close(end)
        os.close(write)


def test_a_test_has_one_folder_for_its_executions_and_only_when_it_asks(tmp_path_factory):
    def made() -> int:
        return sum(path.name.startswith("executions") for path in tmp_path_factory.getbasetemp().iterdir())

    before = made()
    first = paths.get_run_state_path()
    assert made() == before + 1 and first.parent.is_dir()
    assert paths.get_run_state_path() == first and made() == before + 1


def test_a_module_first_loaded_under_a_patch_gets_the_original_back():
    """``tests/support/patched_imports.py``; it looks at all loaded modules around every patch."""
    source, name = ModuleType("source"), "openprogram_loaded_under_a_patch"
    source.value = original = object()
    try:
        for _again in range(2):  # the second time its name is known and it is loaded anew
            patch = pytest.MonkeyPatch()
            patch.setattr(source, "value", object())
            sys.modules[name] = loaded = ModuleType(name)
            loaded.value = source.value
            patch.undo()
            assert source.value is original and loaded.value is original
            del sys.modules[name]
    finally:
        sys.modules.pop(name, None)


def test_a_test_loses_shipped_tools():
    """Leaves them broken on purpose for the test below."""
    from openprogram.programs._host import runtime

    del runtime._registry["read"]
    runtime._toolset_membership["bash"] = {"mine"}
    runtime._unexposed.add("bash")
    runtime._unsafe_in_channel["bash"] = {"telegram"}
    runtime._unsafe_in_channel["read"] = {"telegram"}
    runtime._registry["of_a_test"] = None
    runtime._unexposed.add("of_a_test")


def test_the_next_one_has_them_again():
    from openprogram.programs._host import runtime
    from tests.conftest import _SHIPPED_REGISTRY as shipped

    assert runtime._registry["read"] is shipped["registry"]["read"]
    assert runtime._toolset_membership["bash"] >= shipped["toolset_membership"]["bash"] > set()
    assert "bash" not in runtime._unexposed and "read" not in runtime._unsafe_in_channel
    assert runtime._unsafe_in_channel["bash"] == shipped["unsafe_in_channel"]["bash"] != {"telegram"}
    # What a test added on purpose is its own to take away.
    assert runtime._registry.pop("of_a_test", None) is None
    runtime._unexposed.discard("of_a_test")
    runtime._toolset_membership["bash"].discard("mine")
