"""A Worker asked for a memory sample writes what its memory holds."""
from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest

from openprogram.interfaces.server.server_runtime import memory_sample, thread_sample


def test_a_request_file_is_answered_with_the_memory_sample(tmp_path):
    requests = thread_sample.SampleRequests(
        tmp_path, sample=lambda: "holds that\n",
        request_name=memory_sample.REQUEST_NAME, result_name=memory_sample.RESULT_NAME)
    (tmp_path / memory_sample.REQUEST_NAME).write_text("", encoding="utf-8")
    assert requests.check() is True
    assert (tmp_path / memory_sample.RESULT_NAME).read_text(encoding="utf-8") == "holds that\n"
    assert not (tmp_path / thread_sample.RESULT_NAME).exists()


@pytest.mark.slow
def test_a_sample_names_the_module_level_cache_that_grew_and_no_content():
    # A sample walks the entire heap. Give it its own process so earlier
    # tests' objects and permanent audit hooks don't change the work it does.
    done = subprocess.run(
        [sys.executable, "-m", __name__], cwd=Path(__file__).resolve().parents[4],
        check=True, stdout=subprocess.PIPE, text=True, timeout=60,
    )
    assert done.stdout.strip() == "sample checked"


def _check_sample(monkeypatch):
    module = types.ModuleType("openprogram._memory_sample_probe")
    secret = "s3cret-" * 20_000
    module._cache = {"kept": [secret, {"n": list(range(50_000))}]}
    monkeypatch.setitem(sys.modules, module.__name__, module)
    sample = memory_sample.take_sample()
    assert "openprogram._memory_sample_probe._cache" in sample
    assert "s3cret" not in sample
    assert not sample.startswith("process 0.0 MB")
    # The cache's string is named by the containers that hold it, without its text.
    strings = "\n".join(memory_sample._strings([module._cache, module._cache["kept"]]))
    assert "dict['kept']" in strings and "s3cret" not in strings


def test_a_shared_object_is_counted_for_one_holder_only():
    shared = [str(i) * 1000 for i in range(100)]
    seen: set[int] = set()
    first = memory_sample.deep_size({"a": shared}, seen)
    second = memory_sample.deep_size({"b": shared}, seen)
    assert first > 100_000 > second


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("The memory sample checks require assertions")
    assert Path(memory_sample.__file__).resolve().is_relative_to(Path.cwd())
    with pytest.MonkeyPatch.context() as patch:
        _check_sample(patch)
    print("sample checked")
