"""Running a Program entry on the Worker and reading its output, which the
run's code node id (``node_id`` from ``POST /api/function``) addresses."""
from __future__ import annotations

import pytest

from openprogram.interfaces.sdk import OpenProgram, ProgramNotFound

_ECHO = 'def sdk_echo(text: str, runtime=None):\n    """Echo."""\n    return "echo " + text\n'


def test_a_program_runs_and_returns_its_output(worker):
    worker.install_program("sdk_echo", _ECHO)
    with OpenProgram(url=worker.url, token=worker.token) as op:
        session = op.session()
        session.set_model("live-worker/scripted-model")
        result = session.run_program("sdk_echo", text="hi").result()

    assert result.output == "echo hi"
    assert result.status == "completed"
    assert result.name == "sdk_echo"
    assert result.node_id and result.session_id == session.id


def test_an_unknown_program_is_program_not_found(worker):
    with OpenProgram(url=worker.url, token=worker.token) as op:
        with pytest.raises(ProgramNotFound):
            op.run_program("no_such_program")
