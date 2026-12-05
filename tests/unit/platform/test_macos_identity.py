"""Tests for single macOS desktop App TCC identity resolution and setup ordering."""
from __future__ import annotations

import plistlib
from pathlib import Path
from types import SimpleNamespace

from openprogram.host import system_access
from openprogram.host.system_access import macos_identity


def _make_fake_app(root: Path, name: str = 'OpenProgram.app', bundle_id: str = 'ai.openprogram.desktop') -> Path:
    bundle = root / name
    (bundle / 'Contents' / 'MacOS').mkdir(parents=True)
    (bundle / 'Contents' / 'MacOS' / 'OpenProgram').write_text('')
    (bundle / 'Contents' / 'Info.plist').write_bytes(
        plistlib.dumps({'CFBundleIdentifier': bundle_id, 'CFBundleName': name[:-4]})
    )
    return bundle


def test_bundle_info_and_desktop_app_lookup(monkeypatch, tmp_path):
    monkeypatch.setattr(macos_identity.sys, 'platform', 'darwin')
    app = _make_fake_app(tmp_path, 'OpenProgram Dev.app', 'ai.openprogram.desktop.dev')
    info = macos_identity.bundle_info(app)
    assert info['bundle_id'] == 'ai.openprogram.desktop.dev'
    assert info['bundle_path'] == str(app)
    assert info['executable'] == str(app / 'Contents' / 'MacOS' / 'OpenProgram')

    resolved = macos_identity.desktop_app_bundle(environ={
        'OPENPROGRAM_RESPONSIBLE_APP': str(app),
    })
    assert resolved == app

    # Rejects non-OpenProgram bundles.
    other = _make_fake_app(tmp_path, 'Other.app', 'com.example.other')
    assert macos_identity.desktop_app_bundle(
        profile='custom', environ={'OPENPROGRAM_RESPONSIBLE_APP': str(other)}
    ) is None


def test_wrap_with_desktop_app_host_preserves_command_and_sets_node_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(macos_identity.sys, 'platform', 'darwin')
    app = _make_fake_app(tmp_path, 'OpenProgram.app', 'ai.openprogram.desktop')
    monkeypatch.setattr(macos_identity, 'desktop_app_bundle', lambda *a, **kw: app)

    inner = ['/runtime/python', '-I', '-B', '-u', '-m', 'openprogram', 'worker', 'run']
    cmd, env = macos_identity.wrap_with_desktop_app_host(inner)
    assert cmd[0] == str(app / 'Contents' / 'MacOS' / 'OpenProgram')
    assert cmd[1] == '-e'
    assert cmd[3] == '--'
    assert cmd[4:] == inner
    assert env['ELECTRON_RUN_AS_NODE'] == '1'
    assert env['OPENPROGRAM_RESPONSIBLE_APP'] == str(app)

    # Off Darwin or without a .app bundle, leaves command untouched.
    monkeypatch.setattr(macos_identity.sys, 'platform', 'linux')
    plain_cmd, plain_env = macos_identity.wrap_with_desktop_app_host(inner)
    assert plain_cmd == inner
    assert 'ELECTRON_RUN_AS_NODE' not in plain_env


def test_effective_macos_identity_prefers_responsible_bundle(monkeypatch, tmp_path):
    monkeypatch.setattr(macos_identity.sys, 'platform', 'darwin')
    app = _make_fake_app(tmp_path, 'OpenProgram Dev.app', 'ai.openprogram.desktop.dev')
    monkeypatch.setattr(macos_identity, 'responsible_app_bundle', lambda pid=None: app)
    ident = macos_identity.effective_macos_identity()
    assert ident['bundle_id'] == 'ai.openprogram.desktop.dev'
    assert ident['bundle_path'] == str(app)


def test_ordered_setup_puts_dialogs_first_and_screen_recording_last():
    ordered = system_access.ordered_setup_capabilities(
        ['screen_recording', 'accessibility', 'camera', 'calendar', 'microphone', 'screen_recording']
    )
    assert ordered == ['calendar', 'microphone', 'camera', 'accessibility', 'screen_recording']


def test_screen_recording_restart_required_tracks_in_process_token(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_in_process_screen_recording_granted', lambda: False)
    assert system_access.screen_recording_restart_required('granted') is True
    assert system_access.needs_permission_restart() is True

    monkeypatch.setattr(system_access, '_in_process_screen_recording_granted', lambda: True)
    assert system_access.screen_recording_restart_required('granted') is False
    assert system_access.needs_permission_restart() is False
