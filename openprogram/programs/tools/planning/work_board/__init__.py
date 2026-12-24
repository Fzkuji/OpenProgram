"""The project's board: its tasks, the work on them, and the tools of the agents that use it.

``tasks`` holds what a task says, ``runs`` starts and follows the work,
``service`` is the board as the clients show and change it, ``work_board``
the two tools. The end of a run reaches the board through the runtime's
``execution_terminal`` moment.
"""
from typing import Any

from openprogram.runtime.conversation import turn_hooks

from .work_board import team_coordinate, work_board_manage


def _execution_ended(executions: Any, execution: Any) -> None:
    from openprogram.programs.tools.planning.work_board import runs

    runs.execution_ended(executions, execution)


turn_hooks.register("execution_terminal", "work_board", _execution_ended)

__all__ = ["team_coordinate", "work_board_manage"]
