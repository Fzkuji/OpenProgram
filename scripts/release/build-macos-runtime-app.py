#!/usr/bin/env python3
"""Package the managed interpreter with a stable, visible macOS identity."""
from __future__ import annotations
import argparse
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile

from openprogram.host.system_access import package_usage_declarations

NAME = 'OpenProgram'
BUNDLE = 'OpenProgram.app'
IDENTIFIER = 'ai.openprogram.runtime'
RELATIVE = f'{BUNDLE}/Contents/MacOS/{NAME}'
# The unlock plug-in for working while the screen is locked ships inside the runtime, so a release signs it with it.
UNLOCK_PLUGIN = (Path(__file__).resolve().parents[2] / 'openprogram/programs/tools/computer_use/computer_use'
                 / 'desktop/macos/locked_use/plugin.py')


def build_unlock_plugin(resources: Path) -> Path:
    """Build the unlock plug-in's bundle into ``resources``, loading only its own module."""
    spec = importlib.util.spec_from_file_location('openprogram_unlock_plugin', UNLOCK_PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build(resources / module.BUNDLE)


# The capability registry is the source of truth for usage descriptions. This
# prevents the runtime bundle and the outer app from silently drifting when a
# new privacy category is introduced.
PRIVACY_USAGE = package_usage_declarations()

def update_privacy_plist(path: Path) -> None:
    """Keep native consent declarations on the actual responsible application."""
    with path.open('rb') as stream:
        data = plistlib.load(stream)
    data.update(PRIVACY_USAGE)
    with path.open('wb') as stream:
        plistlib.dump(data, stream, sort_keys=True)


def build(root: Path, python: Path, icon: Path, *, name: str = NAME,
          identifier: str = IDENTIFIER, follow: Path | None = None) -> Path:
    """``name``/``identifier`` give a second instance (the development
    runtime) its own macOS identity, so its permissions are its own.
    ``follow`` is a link to an interpreter whose prefix is the Python home
    each time the application starts; ``python`` then only lends the library."""
    root, python = root.resolve(), python.resolve()
    python.relative_to(root)
    prefix = python.parent.parent
    version = subprocess.check_output([str(python), '-I', '-c',
        'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")'], text=True).strip()
    library = prefix / 'lib' / f'libpython{version}.dylib'
    old_id = subprocess.check_output(['otool', '-D', str(library)], text=True).splitlines()[1].strip()
    target = root / f'{name}.app'
    stage = Path(tempfile.mkdtemp(prefix='.openprogram-runtime-', suffix='.app', dir=root))
    try:
        contents = stage / 'Contents'
        executable = contents / 'MacOS' / name
        executable.parent.mkdir(parents=True)
        resources = contents / 'Resources'
        resources.mkdir()
        shutil.copyfile(icon, resources / 'icon.icns')
        build_unlock_plugin(resources)
        with (contents / 'Info.plist').open('wb') as stream:
            plistlib.dump({'CFBundleIdentifier': identifier, 'CFBundleName': name,
                'CFBundleDisplayName': name, 'CFBundleExecutable': name,
                'CFBundlePackageType': 'APPL', 'CFBundleVersion': '1',
                'CFBundleIconFile': 'icon.icns', 'LSUIElement': True,
                'NSHighResolutionCapable': True, **PRIVACY_USAGE}, stream, sort_keys=True)
        if follow is None:
            location = '-DPYTHON_HOME_RELATIVE=' + json.dumps(os.path.relpath(prefix, executable.parent))
            expected_home = prefix
        else:
            location = '-DPYTHON_PROGRAM_RELATIVE=' + json.dumps(os.path.relpath(follow.parent.resolve() / follow.name, executable.parent))
            expected_home = follow.resolve().parent.parent
        subprocess.run(['clang', str(Path(__file__).with_name('mac-runtime-main.c')),
            '-I' + str(prefix / 'include' / f'python{version}'), '-L' + str(prefix / 'lib'),
            '-mmacosx-version-min=11.0', '-lpython' + version, location,
            '-o', str(executable)], check=True)
        subprocess.run(['install_name_tool', '-change', old_id,
            '@loader_path/' + os.path.relpath(library, executable.parent), str(executable)], check=True)
        subprocess.run(['codesign', '--force', '--sign', '-', '--identifier', identifier,
            '--timestamp=none', str(stage)], check=True)
        subprocess.run(['codesign', '--verify', '--strict', str(stage)], check=True)
        # Exercise the real embedding and bundle discovery without requesting OS access.
        output = subprocess.check_output([str(executable), '-I', '-B', '-c',
            'import Foundation,sys,json; print(json.dumps([Foundation.NSBundle.mainBundle().bundleIdentifier(),sys.prefix]))'], text=True)
        identity, home = json.loads(output)
        if identity != identifier or Path(home).resolve() != expected_home:
            raise RuntimeError('Named runtime identity or Python home does not match')
        # Preserve existing executable inode and signature when nothing changed.
        if target.exists():
            files = [p.relative_to(stage) for p in stage.rglob('*') if p.is_file()]
            target_files = {p.relative_to(target) for p in target.rglob('*') if p.is_file()}
            if target_files == set(files) and all((target / p).is_file() and (target / p).read_bytes() == (stage / p).read_bytes() for p in files):
                return target / 'Contents' / 'MacOS' / name
            backup = stage.with_name(stage.name + '.previous')
            target.rename(backup)
            try:
                stage.rename(target)
            except BaseException:
                backup.rename(target)
                raise
            shutil.rmtree(backup)
        else:
            stage.rename(target)
        return target / 'Contents' / 'MacOS' / name
    finally:
        if stage.exists():
            shutil.rmtree(stage)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime_root', type=Path)
    parser.add_argument('--python', type=Path, required=True)
    parser.add_argument('--icon', type=Path, required=True)
    parser.add_argument('--outer-app', type=Path)
    parser.add_argument('--name', default=NAME)
    parser.add_argument('--identifier', default=IDENTIFIER)
    parser.add_argument('--follow', type=Path, help='link to the interpreter whose prefix is the Python home')
    args = parser.parse_args()
    if args.outer_app is not None:
        update_privacy_plist(args.outer_app / 'Contents/Info.plist')
    print(build(args.runtime_root, args.python, args.icon, name=args.name, identifier=args.identifier,
                follow=args.follow))
