"""Loaded by a Python process that a recorded test starts (see ``record_executed.py``).

It takes its own two variables back out of the environment, so that the
program sees the one the test gave it, and records what the process executes.
"""
import os
import sys


def _start() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    folder = os.environ.pop("OPENPROGRAM_TEST_EXECUTED_CHILD", "")
    rest = [part for part in os.environ.get("PYTHONPATH", "").split(os.pathsep) if part and part != here]
    if rest:
        os.environ["PYTHONPATH"] = os.pathsep.join(rest)
    else:
        os.environ.pop("PYTHONPATH", None)
    sys.path[:] = [part for part in sys.path if os.path.abspath(part or ".") != here]
    if folder:
        space = {"__name__": "_openprogram_record_executed", "__file__": os.path.join(os.path.dirname(here), "record_executed.py")}
        with open(space["__file__"], encoding="utf-8") as source:
            exec(compile(source.read(), space["__file__"], "exec"), space)
        space["start_in_child"](folder)


try:
    _start()
except Exception:  # noqa: BLE001 - the program runs all the same; without a sign of life its test counts as unrecorded
    pass


def _go_on() -> None:
    """The one this file stands in front of, where a distribution has it."""
    from _frozen_importlib_external import PathFinder

    if spec := PathFinder.find_spec("sitecustomize", sys.path):
        with open(spec.origin, encoding="utf-8") as source:
            exec(compile(source.read(), spec.origin, "exec"), {"__name__": "sitecustomize", "__file__": spec.origin})


_go_on()
