#!/usr/bin/env python3
"""Pack a built base and sealed version into the seed a release carries.

    build-seed.py --root R --version V --repository REPO \\
        --launcher BIN [--helper APP] --compat apps/desktop/shell/compat.json \\
        --output DIR [--compression zst|gz]

The App's shell reads ``.tar.zst``; the command-line installers read ``.tar.gz``
because a stock ``tar`` everywhere can.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace

BOOTSTRAP = ("install_seed.py", "versions.py", "restore_version.py", "bin-openprogram.sh", "bin-openprogram.cmd")
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
signing_keychain = SimpleNamespace(**runpy.run_path(str(
    REPOSITORY_ROOT / "openprogram/operations/self_update/delivery/signing_keychain.py")))
MACH_O = (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca")


# macOS tar otherwise adds a ``._name`` entry beside every file with extended
# attributes, and those would count as edits to a sealed version.
TAR_ENVIRONMENT = {**os.environ, "COPYFILE_DISABLE": "1"}


def _tar_program() -> str:
    # Git Bash puts GNU tar first on PATH, and GNU tar reads C:\... as a remote
    # host. Windows' own tar understands the paths and matches what installs it.
    if os.name == "nt":
        return str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe")
    return "tar"


def _tar(arguments: list[str], root: Path) -> None:
    subprocess.run([_tar_program(), "-C", str(root), *arguments], check=True, env=TAR_ENVIRONMENT)


def _pack(archive: Path, root: Path, members: list[str], compression: str, exclude: tuple[str, ...] = ()) -> None:
    excluded = [option for pattern in exclude for option in ("--exclude", pattern)]
    if compression == "gz":
        _tar(["-czf", str(archive), *excluded, *members], root)
        return
    environment = {**os.environ, "ZSTD_CLEVEL": "19"}
    tar = subprocess.Popen([_tar_program(), "-C", str(root), "-cf", "-", *excluded, *members],
                           stdout=subprocess.PIPE, env=TAR_ENVIRONMENT)
    with open(archive, "wb") as output:
        compressor = subprocess.run(["zstd", "-q", "-T0", "-"], stdin=tar.stdout, stdout=output, env=environment)
    tar.stdout.close()
    if tar.wait() != 0 or compressor.returncode != 0:
        raise SystemExit(f"could not pack {archive.name}")


def _bundle_tip(repository: Path, ref: str, bundle: Path) -> None:
    """Bundle the one commit ``ref`` names, with its whole tree and no history.

    Updates, builds and undo only ever need the installed commit as the
    ancestor every later commit shares; the history before it was most of the
    bundle (203 MB against 87 MB in 1.7.0). ``install_seed.create_repository``
    marks that commit shallow, so Git never looks for its parents.
    """
    def git(*arguments: str, cwd: Path) -> str:
        return subprocess.run(["git", "-C", str(cwd), *arguments], check=True, capture_output=True, text=True).stdout

    commit = git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=repository).strip()
    with tempfile.TemporaryDirectory(prefix="openprogram-seed-repo-") as temporary:
        tip = Path(temporary) / "tip.git"
        git("init", "--quiet", "--bare", str(tip), cwd=repository)
        # A commit is asked for by its id, which a local repository answers only when told to.
        git("-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "--quiet", "--depth", "1", "--no-tags",
            repository.resolve().as_uri(), f"{commit}:refs/heads/release", cwd=tip)
        git("bundle", "create", str(bundle), "refs/heads/release", cwd=tip)


def _macho(path: Path) -> bool:
    with path.open("rb") as stream:
        return stream.read(4) in MACH_O


def _sign_base(base: Path, identity: str) -> None:
    """Binaries in a base are only ever signed here, before it is packed."""
    entitlements = REPOSITORY_ROOT / "apps/desktop/build/entitlements.mac.inherit.plist"
    binaries = [item for item in base.rglob("*") if item.is_file() and not item.is_symlink() and _macho(item)]
    keychain = signing_keychain.release_keychain(os.environ.get("OPENPROGRAM_NOTARY_KEYCHAIN"))
    source = ["--keychain", str(keychain)] if keychain else []
    with signing_keychain.release_signing(keychain):
        for binary in sorted(binaries, key=lambda item: len(item.parts), reverse=True):
            subprocess.run(
                ["codesign", "--force", "--sign", identity, *source, "--timestamp", "--options", "runtime",
                 "--entitlements", str(entitlements), str(binary)],
                check=True, capture_output=True,
            )


def build(arguments: argparse.Namespace) -> Path:
    root = arguments.root.resolve()
    version_dir = root / "versions" / arguments.version
    manifest = json.loads((version_dir / "version.json").read_text(encoding="utf-8"))
    base = manifest["base"]
    if arguments.sign_identity:
        _sign_base(root / "bases" / base, arguments.sign_identity)
    output = arguments.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    extension = "tar.zst" if arguments.compression == "zst" else "tar.gz"
    _pack(output / f"base.{extension}", root, [f"bases/{base}"], arguments.compression)
    # The sealed copies a direct edit is restored from (pristine.zip and the
    # web app's zip) stay out: they are the version's files compressed again,
    # about 65 MB that zstd cannot shrink, and install_seed.write_pristine
    # makes them from the unpacked files in a few seconds.
    _pack(output / f"version.{extension}", root, [f"versions/{arguments.version}"], arguments.compression,
          exclude=(f"versions/{arguments.version}/pristine.zip",))

    _bundle_tip(arguments.repository, arguments.ref, output / "repo.bundle")
    if arguments.launcher.suffix == ".exe":
        shutil.copy2(arguments.launcher, output / "openprogram-launcher.exe")
    elif arguments.helper is None:
        shutil.copy2(arguments.launcher, output / "openprogram-launcher")
    if arguments.helper is not None:
        helper = output / "helper" / "OpenProgram.app"
        shutil.rmtree(helper, ignore_errors=True)
        shutil.copytree(arguments.helper, helper, symlinks=True)

    compat = json.loads(arguments.compat.read_text(encoding="utf-8"))
    (output / "shell-compat.json").write_text(
        json.dumps({"min": compat["min"], "max": compat["max"]}) + "\n", encoding="utf-8",
    )
    bootstrap = output / "bootstrap"
    bootstrap.mkdir(exist_ok=True)
    source = REPOSITORY_ROOT / "scripts/release/bootstrap"
    for name in BOOTSTRAP:
        shutil.copy2(source / name, bootstrap / name)
    (output / "seed.json").write_text(json.dumps({
        "schema": 1,
        "version": arguments.version,
        "base": base,
        "commit": manifest["commit"],
        "built_root": str(root),
        "shell_compat": manifest.get("shell_compat"),
    }, indent=2) + "\n", encoding="utf-8")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--ref", default="HEAD", help="The commit the bundle carries, without its history.")
    parser.add_argument("--launcher", type=Path, required=True)
    parser.add_argument("--helper", type=Path, help="The signed macOS helper bundle.")
    parser.add_argument("--compat", type=Path, default=REPOSITORY_ROOT / "apps/desktop/shell/compat.json")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compression", choices=("zst", "gz"), default="zst")
    parser.add_argument("--sign-identity", help="Developer ID that signs the base's macOS binaries.")
    print(build(parser.parse_args(argv)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
