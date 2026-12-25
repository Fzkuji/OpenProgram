"""The Programs' shared layer of third-party Python packages.

pip is replaced by a stand-in that writes what a wheel install leaves: a
module and its dist-info. Design: docs/reference/design/runtime/programs/program-dependencies.html.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from openprogram.programs._host import dependencies

PINS = ["httpx==0.28.1", "numpy==2.4.6"]


@pytest.fixture
def layer(tmp_path, monkeypatch):
    monkeypatch.setattr(dependencies, "layer_root", lambda: tmp_path / "layer")
    monkeypatch.setattr(dependencies, "_runtime_pins", lambda: list(PINS))
    monkeypatch.setattr(dependencies, "_active", None)
    monkeypatch.setattr(dependencies, "_waiting", [])
    calls = []

    def pip(command, **kwargs):
        assert command[1:4] == ["-I", "-m", "pip"], command
        calls.append(command)
        target = command[command.index("--target") + 1]
        for requirement in command[command.index("--constraint") + 2:]:
            if requirement.startswith("conflicting"):
                return types.SimpleNamespace(returncode=1, stdout="", stderr="ERROR: ResolutionImpossible: conflicting pins")
            name, _, version = requirement.replace(">=", "==").partition("==")
            module = name.replace("-", "_")
            (Path(target) / module).mkdir()
            (Path(target) / module / "__init__.py").write_text(f"VERSION = {version!r}\n")
            info = Path(target) / f"{module}-{version}.dist-info"
            info.mkdir()
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
            (info / "top_level.txt").write_text(module + "\n")
            (info / "RECORD").write_text(f"{module}/__init__.py,,\n")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dependencies.subprocess, "run", pip)
    saved = list(sys.path)
    yield types.SimpleNamespace(root=tmp_path / "layer", calls=calls)
    sys.path[:] = saved
    for name in [name for name in sys.modules if name.startswith("dep_probe")]:
        del sys.modules[name]


def test_the_declaration_is_read_from_pyproject_then_requirements_txt():
    pyproject = '[project]\nname = "x"\ndependencies = ["pandas>=2.2", " openpyxl==3.1.5 "]\n'
    assert dependencies.parse_declaration(pyproject) == ["pandas>=2.2", "openpyxl==3.1.5"]
    assert dependencies.parse_declaration('[project]\nname = "x"\n') == []
    assert dependencies.parse_declaration(None, "# a comment\nrequests==2.32.0  # pinned\n\n") == ["requests==2.32.0"]
    with pytest.raises(dependencies.DependencyError):
        dependencies.parse_declaration("[project\n")
    with pytest.raises(dependencies.DependencyError):
        dependencies.parse_declaration('[project]\ndependencies = "pandas"\n')


def test_only_pypi_packages_are_accepted():
    assert dependencies.problems(["pandas>=2.2", "rich[jupyter]==13.9.4; python_version >= '3.11'"]) == []
    found = dependencies.problems(["pkg @ https://example.com/pkg.whl", "-r other.txt", "OpenProgram", "not valid ="])
    assert len(found) == 4


def test_a_generation_installs_once_wheels_only_with_the_runtime_versions_fixed(layer):
    generation = dependencies.build({"b_prog": ["dep-probe-b==2.0"], "a_prog": ["dep-probe-a==1.0"]})
    command = layer.calls[0]
    assert "--only-binary=:all:" in command and "--no-input" in command
    constraints = command[command.index("--constraint") + 1]
    assert command[-2:] == ["dep-probe-a==1.0", "dep-probe-b==2.0"]
    assert generation.parent == layer.root and not list(layer.root.glob(".*.installing"))
    assert dependencies.installed_versions(generation) == {"dep-probe-a": "1.0", "dep-probe-b": "2.0"}
    assert not (layer.root / constraints).exists()
    # The same requirements on the same runtime are the same generation.
    assert dependencies.build({"a_prog": ["dep-probe-a==1.0"], "b_prog": ["dep-probe-b==2.0"]}) == generation
    assert len(layer.calls) == 1
    assert dependencies.build({}) is None


def test_requirements_that_cannot_resolve_together_name_their_programs(layer):
    with pytest.raises(dependencies.DependencyError) as failed:
        dependencies.build({"a_prog": ["dep-probe-a==1.0"], "b_prog": ["conflicting==9"]})
    assert "a_prog" in str(failed.value) and "b_prog" in str(failed.value) and "ResolutionImpossible" in str(failed.value)
    assert dependencies.current() is None and not [p for p in layer.root.iterdir() if p.is_dir()]


def test_the_worker_serves_the_published_generation_after_the_runtime(layer):
    sys.path.append("runtime-site")
    generation = dependencies.build({"a_prog": ["dep-probe-a==1.0"]})
    dependencies.activate()
    assert str(generation) not in sys.path, "nothing is served before a check publishes it"
    dependencies.publish(generation)
    dependencies.activate()
    assert sys.path[-1] == str(generation) and sys.path[-2] == "runtime-site"
    import dep_probe_a
    assert dep_probe_a.VERSION == "1.0"

    # A package new to the worker loads at once ...
    wider = dependencies.build({"a_prog": ["dep-probe-a==1.0"], "b_prog": ["dep-probe-b==2.0"]})
    dependencies.publish(wider)
    dependencies.activate()
    assert sys.path[-1] == str(wider) and str(generation) not in sys.path
    assert dependencies.waiting() == []

    # ... a new version of one it imported waits for the next start.
    import dep_probe_a as again  # noqa: F401 - imported from the wider generation now
    del sys.modules["dep_probe_a"]
    import dep_probe_a  # noqa: F811
    newer = dependencies.build({"a_prog": ["dep-probe-a==1.1"], "b_prog": ["dep-probe-b==2.0"]})
    dependencies.publish(newer)
    dependencies.activate()
    assert sys.path[-1] == str(wider)
    assert dependencies.waiting() == ["dep-probe-a 1.1"]


def test_nothing_declared_serves_nothing(layer):
    dependencies.publish(dependencies.build({"a_prog": ["dep-probe-a==1.0"]}))
    dependencies.publish(None)
    assert dependencies.current() is None


def test_a_runtime_update_makes_the_generation_outdated(layer, monkeypatch):
    dependencies.publish(dependencies.build({"a_prog": ["dep-probe-a==1.0"]}))
    assert not dependencies.outdated()
    monkeypatch.setattr(dependencies, "_runtime_pins", lambda: ["httpx==0.29.0", "numpy==2.4.6"])
    assert dependencies.outdated()


def test_a_version_the_runtime_ships_differently_is_refused_before_pip(layer):
    with pytest.raises(dependencies.DependencyError) as failed:
        dependencies.build({"a_prog": ["httpx<0.25"]})
    assert "OpenProgram ships httpx 0.28.1" in str(failed.value) and not layer.calls
    assert dependencies.build({"a_prog": ["httpx>=0.27", "dep-probe-a==1.0"]}) is not None


def test_a_generation_deleted_in_part_is_built_again(layer):
    generation = dependencies.build({"a_prog": ["dep-probe-a==1.0"]})
    (generation / dependencies.RECEIPT_FILE).unlink()
    (generation / "left.py").write_text("", encoding="utf-8")
    assert dependencies.build({"a_prog": ["dep-probe-a==1.0"]}) == generation
    assert dependencies.installed_versions(generation) == {"dep-probe-a": "1.0"}
    assert not (generation / "left.py").exists() and not (layer.root / ".removed").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows does not move a folder with an open file")
def test_a_generation_in_use_is_kept_whole(layer, monkeypatch):
    monkeypatch.setattr(dependencies, "_KEEP", 0)
    generation = dependencies.build({"a_prog": ["dep-probe-a==1.0"]})
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))
    with open(generation / "dep_probe_a" / "__init__.py", encoding="utf-8"):
        dependencies.publish(None)
        assert (generation / dependencies.RECEIPT_FILE).is_file()
    dependencies.publish(None)
    assert not generation.exists() and not (layer.root / ".removed").exists()
