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


def test_the_second_run_begins_in_the_process_kept_after_the_first(worker):
    """Through the whole Worker: nothing of an ordinary run makes the prepared process out of date."""
    from openprogram.runtime.conversation import prepared_process
    from tests.support.waiting import wait_until

    worker.install_program("sdk_where", (
        'def sdk_where():\n    """Its process."""\n    import os\n    return str(os.getpid())\n'))

    kept, ran_in = [], []
    with OpenProgram(url=worker.url, token=worker.token) as op:
        session = op.session()
        session.set_model("live-worker/scripted-model")
        for number in range(3):
            if number:
                worker.wait_idle(session.id)
                assert wait_until(lambda: prepared_process._waiting is not None, timeout=30)
                kept.append(prepared_process._waiting.process.pid)
            else:
                assert prepared_process._waiting is None
            ran_in.append(int(session.run_program("sdk_where").result().output))

    assert ran_in[1:] == kept
    assert len(set(ran_in)) == 3
