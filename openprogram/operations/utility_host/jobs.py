"""The jobs the Utility host runs, and what its two sides must agree on.

A job is a function that takes and returns plain JSON values. Its module is
imported when the job first runs, in the child, or in the Worker when
``OPENPROGRAM_UTILITY_HOST=off``.
"""
from __future__ import annotations

import hashlib
import importlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

#: Raised when a message changes its meaning.
PROTOCOL = 1


@dataclass(frozen=True)
class Limits:
    """How large one of the processes may be, and how long it lives."""
    resident: int
    """Bytes in memory after a run, above which the process is ended: Python gives little back."""
    hard: int
    """Bytes above which it ends itself, in the middle of a run, so that no job can exhaust the
    computer."""
    idle: float | None
    """Seconds without a run after which it is ended; None: it lives until the Worker ends it."""
    least: float = 0.0
    """One younger than this is not ended for its size: what it starts with may be what makes it
    large, and the next one would be ended for the same."""


_MB = 1024 ** 2
PROCESSES = {
    # Asked again as soon as it answered, for as long as other apps' conversations are followed.
    "follow": Limits(resident=512 * _MB, hard=800 * _MB, idle=None, least=120.0),
    "bulk": Limits(resident=300 * _MB, hard=2048 * _MB, idle=60.0),
    # Lives while conversations of the old form wait: somebody may open one at any moment, and starting the
    # process would be half of the time that takes. Two convert in the background, and up to three more what is opened.
    "convert": Limits(resident=300 * _MB, hard=2048 * _MB, idle=600.0),
    # Lives for one documentation build of a source checkout.
    "docs": Limits(resident=300 * _MB, hard=2048 * _MB, idle=60.0),
    # Lives for one backup.
    "backup": Limits(resident=300 * _MB, hard=2048 * _MB, idle=60.0),
    # Lives until the knowledge collections that wait are updated.
    "knowledge": Limits(resident=600 * _MB, hard=2048 * _MB, idle=60.0),
    # Lives for one measurement of the disk use.
    "storage": Limits(resident=300 * _MB, hard=2048 * _MB, idle=60.0),
}


@dataclass(frozen=True)
class Job:
    target: str
    """``module:function``."""
    limit: float
    """Seconds one call may take before the child is ended; with ``reports``, from one report to the next."""
    process: str = "bulk"
    reads_files: bool = False
    """The function takes ``starting``: it calls ``starting(path)`` before it
    reads each file and leaves the file out when the answer is False, and
    ``starting(None)`` when what follows reads none of them. That names the
    file a crash happened in."""
    here: str = ""
    """What runs instead of ``target`` in the Worker, for a job whose child may not
    do all the Worker may."""
    child_only: bool = False
    """It is never done in the Worker instead: while the child cannot be started it waits, and
    where there is none it fails as ``unavailable``."""
    here_when_off: bool = False
    """A ``child_only`` job that the Worker does all the same with ``OPENPROGRAM_UTILITY_HOST=off``: there
    is no child to wait for, and nothing else would do it."""
    reports: bool = False
    """The function takes ``report``: it calls ``report(value)`` with how far it is, a plain JSON
    value the Worker reads with ``UtilityHost.progress``. In the Worker the call raises once the
    host stops, which ends the run."""
    told: str = ""
    """``module:function`` for what the Worker says to the child in the middle of a run."""

    def function(self, *, in_worker: bool = False) -> Callable[..., Any]:
        return _named(in_worker and self.here or self.target)

    def tell(self, args: dict[str, Any]) -> None:
        _named(self.told)(**args)


def _named(target: str) -> Callable[..., Any]:
    module, _, name = target.partition(":")
    return getattr(importlib.import_module(module), name)


JOBS: dict[str, Job] = {
    # What other apps wrote: waits until there is something, for half a minute at most. The
    # limit leaves room for the first look at every app.
    "follow.next": Job("openprogram.state.store.session.external_import.feed:follow_next", 600,
                       process="follow", reads_files=True, child_only=True,
                       told="openprogram.state.store.session.external_import.feed:follow_tell"),
    # The Third-Party Harnesses page: reads what changed, then the totals and
    # the files of each session listed.
    "harness.report": Job("openprogram.models.usage.harnesses.report:report", 120, reads_files=True),
    # The same reading ahead of the page, a few seconds at a time.
    "harness.scan": Job("openprogram.models.usage.harnesses:scan_step", 120, reads_files=True),
    # Settings > Import: every transcript of one agent, without its state here.
    "import.summaries": Job("openprogram.state.store.session.external_import.service:summaries", 300,
                            reads_files=True),
    # One transcript of those, for the import of it: what is new in it, its secrets removed.
    "import.transcript": Job("openprogram.state.store.session.external_import.service:transcript", 300,
                             reads_files=True),
    # Search rows and facts of changed conversations. The limit leaves room for the first
    # look at a conversation of hundreds of megabytes; the Worker asks for steps of 2 s.
    "index.refresh": Job("openprogram.state.store.session.reading.index_refresh:refresh_in_child", 600,
                         reads_files=True,
                         here="openprogram.state.store.session.reading.index_refresh:refresh_here"),
    # Conversations of the old form become records. The Worker does this itself only without child processes,
    # because a log of gigabytes takes as much of its memory. The limit leaves room for a log of gigabytes. In processes of their own: in ``bulk`` one
    # that somebody opened waited 19 s behind other jobs.
    "conversations.convert": Job("openprogram.operations.utility_host.upkeep:convert", 900, process="convert",
                                 reads_files=True, child_only=True, here_when_off=True),
    # Ends deletions and purges, checks files, and compares the list with the records.
    "conversations.keep": Job("openprogram.operations.utility_host.upkeep:keep", 600),
    # The documentation site of a source checkout whose pages changed. In a process of
    # its own: in ``bulk`` the search index and the import list waited 15 s behind it.
    "docs.build": Job("openprogram.interfaces.server.routes.docs:build_site", 300, process="docs"),
    # One archive of the whole profile, made and read back. In a process of its own: it takes minutes.
    # The limit leaves room for one database or file of many gigabytes, which is one step.
    "backup.make": Job("openprogram.operations.backup_requests:make", 3600, process="backup", reports=True),
    # What each kind of data takes on the disk. In a process of its own: with hundreds of thousands of files
    # it takes minutes. The limit is from one report to the next.
    "storage.measure": Job("openprogram.operations.storage.measure:measure", 600, process="storage", reports=True),
    # The documents of one knowledge collection that are new or changed. In a process of its own: a first
    # reading takes minutes, and a document that ends it is left out. The limit is for one part of one document.
    "knowledge.update": Job("openprogram.programs.tools.knowledge.collections.updating:update", 180,
                            process="knowledge", reads_files=True, reports=True),
    # Where the project markers under the registered projects' parents are.
    "project.markers": Job("openprogram.state.store.project.discovery:walk_markers", 30),
}


#: What ``follow`` says in its answers is defined here too, and a Worker reads them all day.
_IMPORT = Path(__file__).resolve().parents[2] / "state" / "store" / "session" / "external_import"
_ALSO = {"follow": tuple(_IMPORT / name for name in ("feed.py", "live.py", "model.py", "reading.py", "shown.py"))}


def version(process: str) -> str:
    """What the child says in ``hello``: the package it runs from and the source of what both
    sides must agree on.

    A checkout updated under a running Worker, or another version at the same
    interpreter, answers something else than the Worker expects.
    """
    here = Path(__file__).resolve().parent
    digest = hashlib.sha256(str(here).encode("utf-8", "surrogatepass"))
    for path in (here / "jobs.py", here / "__main__.py", *_ALSO.get(process, ())):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


__all__ = ["JOBS", "Job", "Limits", "PROCESSES", "PROTOCOL", "version"]
