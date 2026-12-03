import json
from pathlib import Path
import subprocess
import time


def test_trusted_icon_probe_uses_fixed_sources_and_records_hashes(tmp_path, monkeypatch):
    from openprogram.operations.self_update.control import supervisor

    candidate = tmp_path / "candidate"
    assets = candidate / "apps/desktop/build/AppIcon.icon/Assets"
    assets.mkdir(parents=True)
    names = (
        "01-cell.svg",
        "02-disc-indigo.svg",
        "03-disc-violet.svg",
        "04-disc-sky.svg",
    )
    for name in names:
        (assets / name).write_text(f"<svg>{name}</svg>")
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if "--out" in argv:
            Path(argv[-1]).write_bytes(b"png")
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(
            argv,
            0,
            "pixelWidth: 1024\npixelHeight: 1024\nhasAlpha: yes\n",
            "",
        )

    monkeypatch.setattr(supervisor.subprocess, "run", run)
    supervisor._complete_icon_probe(
        candidate, tmp_path, deadline=time.time() + 10
    )
    receipt = json.loads((tmp_path / "icon-probe.json").read_text())
    assert set(receipt["sources"]) == set(names)
    assert len(calls) == 8
    assert all(call[0][0] == "/usr/bin/sips" for call in calls)
    assert all(set(call[1]["env"]) == {"PATH", "HOME", "TMPDIR"} for call in calls)
