"""Which way this installation activates a self-update.

``select`` is the one place that decides. The ``self_update`` tool asks it and
then calls the matching backend through this module, so the tool does not know
what a packaged App is.

| Backend        | When                                                    |
| -------------- | ------------------------------------------------------- |
| ``checkout``   | ``<state>/runtime/developer.json`` exists               |
| ``versions``   | this interpreter is inside ``<state>/runtime/versions`` |
| ``packaged``   | a packaged runtime otherwise                            |
| ``checkout``   | a source checkout otherwise                             |

A packaged runtime outside the version store cannot activate a change, and
``require_host`` refuses it: its own updater installs releases.
"""
from __future__ import annotations

from pathlib import Path
import sys

CHECKOUT = "checkout"
VERSIONS = "versions"
PACKAGED = "packaged"
# Building a new base and running the trial can each take most of an hour.
VERSIONS_TIMEOUT_SECONDS = 6 * 3600


def packaged_runtime() -> bool:
    """Whether this worker runs from a packaged App or a release install."""
    from openprogram.operations.self_update.github_release.detect import managed_runtime_root

    return managed_runtime_root() is not None


class BackendUnavailable(RuntimeError):
    """This installation cannot activate a self-update; the message says why."""


def runtime_root() -> Path:
    from openprogram.state.paths import get_state_dir

    return Path(get_state_dir()) / "runtime"


def select() -> str:
    """The backend of this installation."""
    root = runtime_root()
    if (root / "developer.json").exists():
        return CHECKOUT
    if Path(sys.prefix).resolve().is_relative_to((root / "versions").resolve()):
        return VERSIONS
    if packaged_runtime():
        return PACKAGED
    return CHECKOUT


def checkout_result() -> dict:
    """The tool's answer in a developer checkout: nothing is activated."""
    return {
        "backend": CHECKOUT,
        "activated": False,
        "message": (
            "This OpenProgram runs from a developer checkout, so self_update activates nothing. "
            "Commit the change in the checkout and restart the worker to run it."
        ),
    }


def require_host(backend: str) -> None:
    """Refuse an installation that cannot activate a change."""
    if backend == PACKAGED:
        raise BackendUnavailable(
            "This OpenProgram does not run from the version store, so the Agent cannot install a change to it. "
            "No update request was created. For a published version, use "
            "`openprogram upgrade` for the CLI, or open Settings in the App and use Check for updates. "
            "Existing self-update status and cancellation remain available."
        )


def launch(store, update_id: str) -> None:
    """Start the out-of-process controller for a saved request."""
    from .switch import launch as launch_version_controller

    launch_version_controller(update_id, store=store)


__all__ = [
    "BackendUnavailable", "CHECKOUT", "PACKAGED", "VERSIONS", "VERSIONS_TIMEOUT_SECONDS",
    "checkout_result", "launch", "packaged_runtime", "require_host",
    "runtime_root", "select",
]
