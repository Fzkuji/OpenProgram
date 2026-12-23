"""The Windows folder dialog's answer, and a folder pasted by hand."""
from __future__ import annotations

import base64
import os
import re
import subprocess

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.server.routes.files import workdir


@pytest.mark.skipif(os.name != "nt", reason="the Windows folder dialog")
@pytest.mark.parametrize("folder", ["C:\\work", "C:\\Users\\René\\proj", "C:\\项目\\资料 Ω", "C:\\it's\\a “b” ‘c’"])
def test_the_chosen_folder_arrives_whole(monkeypatch, folder):
    """The real script in Windows PowerShell, where the dialog answers with the folder it was to start in."""
    run = subprocess.run

    def without_the_dialog(command, **options):
        script = base64.b64decode(command[-1]).decode("utf-16-le")
        script = re.sub(r"(?s)Add-Type.*?(?=\$t = )", "", script)
        script = re.sub(r"(?m)^\$t\b.*$", "", script)
        script, replaced = re.subn(r"\[OPFolder\.Picker\]::Pick\((.+), \$t\.Handle\)", r"\1", script)
        assert replaced == 1 and "Form" not in script
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return run([*command[:-1], encoded], **options)

    monkeypatch.setattr(subprocess, "run", without_the_dialog)
    assert workdir._pick_folder_native(folder) == (folder, False)


def test_a_folder_pasted_in_quotation_marks_is_accepted(tmp_path):
    chosen = tmp_path / "我的 项目"
    chosen.mkdir()
    app = FastAPI()
    workdir.register(app)
    with TestClient(app) as client:
        for text in (f'"{chosen}"', f'  "{chosen}" ', str(chosen)):
            answer = client.post("/api/pick-folder", json={"manual_path": text})
            assert (answer.status_code, answer.json()["path"]) == (200, str(chosen))
        for text in ('"', '""', '"relative"'):
            assert client.post("/api/pick-folder", json={"manual_path": text}).status_code == 400
