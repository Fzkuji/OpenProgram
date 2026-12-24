#!/usr/bin/env python3
"""The Apple silicon command-line package, from the release it was put on.

build-mac-package.sh makes it on the maintainer's Mac beside the Release
workflow and uploads the archive, then its checksum, to the tag's release.

    take-mac-package.py take vX.Y.Z ARTIFACT_ROOT [--wait SECONDS]
        In the publish job: put the package among the built artifacts, where
        release-matrix.py assemble reads it. It counts only with a checksum
        that fits and the tag's own commit in it, so half an upload and what
        an earlier build of the tag left are not taken; until the wait is over
        it is looked for again, and then they are taken off the draft. Without
        it the other platforms still ship: this says so and succeeds, and
        assemble names what is missing.

    take-mac-package.py late vX.Y.Z RUN
        On the maintainer's Mac, once run RUN ended without success: when the
        package arrived after its publish job stopped waiting, run that job
        again. Exits 0 when it did, 1 when there is nothing to do.

Only the standard library is used: both run before any package is installed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "Fzkuji/OpenProgram"
KEY = "macos-arm64"
REVISION = "/site-packages/openprogram/_build_revision.txt"
WAIT = 900
PAUSE = 30


def package_name(tag: str) -> str:
    return f"OpenProgram-{tag.removeprefix('v')}-runtime-{KEY}.tar.gz"


def _gh(*arguments: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    command = ["gh", *arguments, "-R", REPOSITORY]
    try:
        return subprocess.run(command, capture_output=True, text=True, env=env, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(command, 1, "", str(error))


def _download(tag: str, name: str, folder: Path) -> Path | None:
    done = _gh("release", "download", tag, "--pattern", name, "--dir", str(folder), "--clobber")
    path = folder / name
    return path if done.returncode == 0 and path.is_file() else None


def built_commit(archive: Path) -> str:
    """The commit the package says it was built from, or nothing."""
    try:
        with tarfile.open(archive, "r|gz") as bundle:
            for member in bundle:
                if member.name.endswith(REVISION) and member.isfile():
                    return bundle.extractfile(member).read(80).decode("ascii", "replace").strip()
    except (tarfile.TarError, OSError, EOFError):
        pass
    return ""


def _uploaded(release: dict) -> set[str]:
    """The files that are whole; an upload that broke off leaves one in another state."""
    return {asset["name"] for asset in release["assets"] if asset["state"] == "uploaded"}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def take(tag: str, commit: str, root: Path, wait: float, pause: float = PAUSE) -> str | None:
    """Put the package under ROOT, or say why not once WAIT seconds are over."""
    name = package_name(tag)
    refused = ""  # The checksum of a complete package of another commit.
    misfit = False  # The archive and the checksum that were read do not belong together.
    until = time.monotonic() + wait
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as temporary:
        folder = Path(temporary)
        while True:
            # The checksum is small and uploaded last, so it is looked for first.
            checksum = _download(tag, f"{name}.sha256", folder)
            expected = (checksum.read_text(encoding="utf-8").split() or [""])[0] if checksum else ""
            misfit = False
            if not expected:
                refused = ""
                problem = "the package is not on the release"
            elif expected != refused:
                archive = _download(tag, name, folder)
                if archive is None or _sha256(archive) != expected:
                    refused = ""
                    misfit = archive is not None
                    problem = "the package is not complete on the release"
                elif (built := built_commit(archive)) != commit:
                    refused = expected
                    problem = f"the package is of commit {built or 'unknown'}, not of {commit}"
                else:
                    target = root / f"product-runtime-{KEY}"
                    shutil.rmtree(target, ignore_errors=True)
                    target.mkdir(parents=True)
                    shutil.move(str(archive), target / name)
                    shutil.move(str(checksum), target / f"{name}.sha256")
                    # It was installed and tried before it was uploaded.
                    (root / f"cli-verified-{KEY}").mkdir(exist_ok=True)
                    return None
            if time.monotonic() >= until:
                break
            print(f"{problem}; looking again in {pause:.0f} seconds", flush=True)
            time.sleep(pause)
        _clear_draft(tag, name, unusable=bool(refused) or misfit)
    return problem


def _clear_draft(tag: str, name: str, unusable: bool) -> None:
    """Half a package, or one that is UNUSABLE, must not become public with this release.

    A whole one that only could not be read stays: `late` has it listed. When
    build-mac-package.sh is still uploading, it sees the gap and uploads again.
    """
    view = _gh("release", "view", tag, "--json", "isDraft,assets")
    release = json.loads(view.stdout) if view.returncode == 0 else {"isDraft": False}
    files = {name, f"{name}.sha256"}
    if not release["isDraft"] or (files <= _uploaded(release) and not unusable):
        return
    for file in sorted(files & {asset["name"] for asset in release["assets"]}):
        if _gh("release", "delete-asset", tag, file, "--yes").returncode != 0:
            print(f"::warning::{file} is not usable and could not be taken off the draft")


def _gh_env() -> dict[str, str]:
    """This Mac's proxy as it is now, not as it was when the waiting began."""
    try:
        sys.path.insert(0, str(ROOT))
        from openprogram.host.security import http_proxy

        return http_proxy.subprocess_proxy_env()
    except Exception:
        return dict(os.environ)


def late(tag: str, run: str) -> str | None:
    """Run the publish job of RUN again for a package it did not wait for, or say why not."""
    env = _gh_env()
    name = package_name(tag)
    view = _gh("release", "view", tag, "--json", "isDraft,assets", env=env)
    if view.returncode != 0:
        return "the release cannot be read"
    release = json.loads(view.stdout)
    if release["isDraft"] or not {name, f"{name}.sha256", "release-manifest.json"} <= _uploaded(release):
        return "the release has no package that came late"
    manifest = _gh("release", "download", tag, "--pattern", "release-manifest.json", "--output", "-", env=env)
    if manifest.returncode != 0:
        return "the release's manifest cannot be read"
    if any(Path(entry["path"]).name == name for entry in json.loads(manifest.stdout)["files"]):
        return "the release already lists its package"
    job = _gh("run", "view", run, "--json", "jobs",
              "--jq", '.jobs[] | select(.name == "publish") | .databaseId', env=env)
    if job.returncode != 0 or not job.stdout.strip().isdigit():
        return f"run {run} has no publish job"
    again = _gh("run", "rerun", "--job", job.stdout.strip(), env=env)
    return None if again.returncode == 0 else f"the publish job was not started again: {again.stderr.strip()}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    taking = commands.add_parser("take")
    taking.add_argument("tag")
    taking.add_argument("artifact_root", type=Path)
    taking.add_argument("--wait", type=float, default=WAIT)
    arrived = commands.add_parser("late")
    arrived.add_argument("tag")
    arrived.add_argument("run")
    options = parser.parse_args()
    if options.command == "late":
        problem = late(options.tag, options.run)
        print(problem or f"the Apple silicon package of {options.tag} came late; the publish job runs again")
        return 0 if problem is None else 1
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
                            capture_output=True, text=True).stdout.strip()
    problem = take(options.tag, commit, options.artifact_root, options.wait)
    if problem:
        print(f"::warning::{problem}. On the maintainer's Mac run "
              f"scripts/release/build-mac-package.sh {options.tag}, then run this job again.")
    else:
        print(f"took {package_name(options.tag)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
