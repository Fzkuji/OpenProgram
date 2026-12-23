"""A published version installs itself, with its own updater.

Everything else that updates this installation is code of the version being
replaced. When that code is what is broken, no later version can arrive
through it. So the new version's ``openprogram`` package is written to
``<runtime>/updater/<layer>/source`` and run from there by the Python of a
version already here: the installed updater is not used, only the interpreter
and the third-party packages beside it.

Two things write that folder and start it: the App shell
(``apps/desktop/shell/code-update.js``), which ships in the App and needs no
version to work, and ``openprogram upgrade`` after its own attempt failed
(:func:`run_new_code`). Run as a script, this file is the new version's side:

* ``--can-run`` succeeds when the Python it is run by has everything the other
  actions import. Whoever picks a Python asks this, so no list of packages is
  kept anywhere else.
* ``--prepare`` downloads what is still missing, builds, tries and holds the
  update. The trial only reports here: what it would refuse is recorded
  (``untested``), the data is copied before the switch, and the switch, which
  goes back by itself, decides.
* ``--apply`` switches to what ``--prepare`` held.
* ``--install`` does both.

It prints the one JSON line ``openprogram upgrade --json`` prints. With
``--root`` it runs on a base's own Python, for an installation none of whose
versions has a Python that starts.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

SOURCE = "source"
PACKAGE = "source/openprogram/"
DIRECTORY = "updater"


def _use_this_code() -> None:
    """Import ``openprogram`` from beside this file, ahead of the installed version's."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))


def _stand_in_for_a_version(root: Path) -> None:
    """Be the version ``current`` names, though its own Python does not start."""
    version = next((line.partition("=")[2].strip() for line in (root / "current").read_text("ascii").splitlines()
                    if line.startswith("version=")), "")
    sys.prefix = sys.exec_prefix = str(root / "versions" / version / "venv")


def _use_running_base() -> None:
    """The Git of the Python this runs on; the base the running version names may be the damaged one."""
    from openprogram.host._platform import runtime_layout as paths

    paths.apply_base_environment()
    base = paths.running_base()
    git = paths.git_directory(base) if base is not None else None
    if git is None:
        return
    command = str(git / ("cmd" if os.name == "nt" else "bin"))
    os.environ["PATH"] = os.pathsep.join([command, os.environ.get("PATH", "")])
    if os.name != "nt":
        os.environ["GIT_EXEC_PATH"] = str(git / "libexec" / "git-core")
        os.environ["GIT_TEMPLATE_DIR"] = str(git / "share" / "git-core" / "templates")


def ready_history(layout) -> None:
    """Make the local line say what runs here, whatever state the failed updates left it in."""
    from openprogram.operations.self_update.control import undo
    from openprogram.operations.self_update.versions import pointer as pointers
    from openprogram.operations.self_update.versions import store

    from . import repository

    manifests = store.list_versions(layout)
    made_from = [str((manifest.get("official") or {}).get("commit") or manifest.get("commit")) for manifest in manifests]
    done = repository.rebuild_if_damaged(layout, made_from)
    if done is not None:
        _note(layout, f"the code repository was damaged; {done}")
    present = pointers.read_or_recover(layout)
    commit = str(store.read_manifest(layout, present.version)["commit"])
    commit = repository.local_official(layout, commit) or commit
    tip = repository.git_output(layout.repo, "rev-parse", "--verify", f"{repository.LOCAL_REF}^{{commit}}")
    if tip != commit and repository.git(layout.repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0:
        # A switch that went back without its worker starting again left the line on the version it went back from.
        undo.commit_going_back(layout, f"rescue-{present.generation}", commit, expected_tip=tip)


def _note(layout, line: str) -> None:
    import time

    with open(layout.recovery_log, "a", encoding="utf-8") as stream:
        stream.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n")


def stage(layout, published, transport) -> Path:
    """Write the new version's package to ``updater/<layer>/source``; that folder."""
    from openprogram.host._platform.filesystem import move_folder
    from openprogram.operations.self_update.versions.removal import remove_tree

    from . import assemble, objects

    code = assemble.load_layer(layout, transport, "code", published.layers["code"])
    store = assemble.object_store(layout)
    files = [entry for entry in code.under(PACKAGE) if entry.symlink is None]
    wanted = {digest: where for entry in files for digest, where in code.wanted(entry, store.has).items()}
    assemble._fetch_objects(layout, transport, wanted, sizes=code.sizes())
    home = layout.root / DIRECTORY
    target = home / published.layers["code"].manifest[:16]
    home.mkdir(parents=True, exist_ok=True)
    for other in home.iterdir():
        remove_tree(other)
    staging = home / f".staging-{os.getpid()}"
    for entry in files:
        if entry.chunks:
            store.join(entry)
        objects.place(store.path(entry.sha256), (staging / SOURCE).joinpath(*entry.path.split("/")[1:]), entry.mode)
    move_folder(staging, target)
    return target / SOURCE


def command(source: Path, *arguments: str) -> list[str]:
    script = source / "openprogram" / "operations" / "self_update" / "official" / "rescue.py"
    return [sys.executable, "-I", "-B", "-X", "utf8", str(script), *arguments]


def run_new_code(layout, published, transport, *, as_json: bool, directory: str | None = None) -> int:
    """Have the published version install itself, after the installed updater could not."""
    source = stage(layout, published, transport)
    arguments = ["--install", *(["--json"] if as_json else []), *(["--from", directory] if directory else [])]
    environment = {name: value for name, value in os.environ.items() if not name.startswith("PYTHON")}
    return subprocess.run(command(source, *arguments), env=environment).returncode


def _import_everything() -> None:
    """Every module the other actions reach, so that a missing package shows before anything is changed."""
    import importlib

    for name in ("operations.self_update.official.command", "operations.self_update.control.official_update",
                 "operations.self_update.official.fetch", "operations.self_update.official.assemble",
                 "operations.self_update.official.repository", "operations.self_update.trial.engine",
                 "operations.self_update.versions.build", "operations.self_update.verification.system_probe"):
        importlib.import_module(f"openprogram.{name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="openprogram-rescue")
    action = parser.add_mutually_exclusive_group(required=True)
    for name in ("--can-run", "--prepare", "--apply", "--install"):
        action.add_argument(name, action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--from", dest="directory")
    parser.add_argument("--root", type=Path)
    options = parser.parse_args(argv)
    _use_this_code()
    if options.can_run:
        _import_everything()
        return 0
    if options.root is not None:
        _stand_in_for_a_version(options.root)
    from openprogram.operations.self_update.official.command import run

    _use_running_base()
    if not options.apply:
        code = run(options.directory, as_json=options.json, prepare=True, rescue=True, quiet=options.install)
        if code != 0 or options.prepare:
            return code
    return run(options.directory, as_json=options.json, apply_held=True, rescue=True)


if __name__ == "__main__":
    raise SystemExit(main())
