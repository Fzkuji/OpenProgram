"""Track verified native executor identities and recover stale grants explicitly."""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import json
import logging
import os
from copy import deepcopy
from pathlib import Path
import re
import subprocess
import sys

from openprogram.host._platform.language import Both

_log = logging.getLogger(__name__)

_APP = Path('/Applications/OpenProgram.app')
_RUNTIME_APP = _APP / 'Contents/Resources/runtime/OpenProgram.app'
_BUNDLE_ID = 'ai.openprogram.desktop'
_RUNTIME_BUNDLE_ID = 'ai.openprogram.runtime'
_VALID_OPENPROGRAM_BUNDLES = frozenset({
    'ai.openprogram.desktop',
    'ai.openprogram.desktop.dev',
    'ai.openprogram.runtime',
    'ai.openprogram.runtime.dev',
})
def _registry_targets() -> dict[str, tuple[Path, str]]:
    """Resolve identity targets from the system-access capability registry."""
    try:
        from openprogram.host.system_access import capability_identity_targets
        return {
            capability: (Path(metadata['application']), metadata['bundle_id'])
            for capability, metadata in capability_identity_targets().items()
        }
    except Exception:
        # Import-time fallback keeps legacy CLI imports usable during package
        # bootstrap; the normal worker always resolves the registry above.
        return {
            'screen_recording': (_APP, _BUNDLE_ID),
            'accessibility': (_APP, _BUNDLE_ID),
        }


_CAPABILITY_TARGETS = _registry_targets()


def _managed_worker() -> bool:
    if sys.argv[-2:] != ['worker', 'run']:
        return False
    try:
        from openprogram.host._platform.runtime_layout import current_runtime
        if current_runtime() is not None:
            return True
    except Exception:
        _log.debug('runtime_layout unavailable while checking managed worker', exc_info=True)
    exe = Path(sys.executable).absolute()
    dev_runtime = (
        Path.home()
        / '.openprogram-dev/runtime/OpenProgram Dev.app/Contents/MacOS/OpenProgram Dev'
    )
    expected = {
        _APP / 'Contents/Resources/runtime/OpenProgram.app/Contents/MacOS/OpenProgram',
        dev_runtime,
    }
    resolved_expected = expected | {p.resolve() for p in expected if p.exists()}
    return exe in resolved_expected or exe.resolve() in resolved_expected


@lru_cache(maxsize=4)
def _verified_identity(stamp: tuple, app: Path = _APP, bundle_id: str = _BUNDLE_ID) -> dict | None:
    try:
        check = subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(app)],
                               capture_output=True, timeout=5)
        if check.returncode:
            return None
        result = subprocess.run(['/usr/bin/codesign', '-dvvv', str(app)],
                                capture_output=True, text=True, timeout=5)
        fields = dict(line.split('=', 1) for line in result.stderr.splitlines() if '=' in line)
        requirement = ''
        req = subprocess.run(['/usr/bin/codesign', '-d', '-r-', str(app)],
                             capture_output=True, text=True, timeout=5)
        for line in req.stderr.splitlines():
            if line.startswith('designated => '):
                requirement = line.removeprefix('designated => ').strip()
                break
        digest = fields.get('CDHash', '')
        if (result.returncode or req.returncode or fields.get('Identifier') != bundle_id or
                not requirement or not re.fullmatch(r'[a-f0-9]{40,64}', digest)):
            return None
        return {'bundle_id': bundle_id, 'requirement': requirement, 'hash': digest}
    except (OSError, subprocess.SubprocessError):
        return None


def _identity_for(app: Path, bundle_id: str) -> dict | None:
    try:
        if app.is_symlink():
            return None
        macos_dir = app / 'Contents/MacOS'
        exe = macos_dir / 'OpenProgram'
        if not exe.is_file():
            exe = macos_dir / app.stem
        paths = [exe, app / 'Contents/_CodeSignature/CodeResources']
        stamp = tuple((s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                      for s in (p.stat() for p in paths))
        return _verified_identity(stamp, app, bundle_id)
    except OSError:
        return None


def _app_identity() -> dict | None:
    try:
        from openprogram.host.system_access.macos_identity import effective_macos_identity
        macos = effective_macos_identity()
        bundle_path = macos.get('bundle_path')
        bundle_id = macos.get('bundle_id')
        if bundle_path and bundle_id and bundle_path.endswith('.app'):
            resolved = _identity_for(Path(bundle_path), bundle_id)
            if resolved is not None:
                return resolved
    except Exception:
        _log.debug('effective macOS identity lookup failed', exc_info=True)
    return _identity_for(_APP, _BUNDLE_ID)


def _runtime_identity() -> dict | None:
    app = _app_identity()
    if app is not None:
        return app
    return _identity_for(_RUNTIME_APP, _RUNTIME_BUNDLE_ID)


def _state_path() -> Path:
    # OS grants are per-user, not per CLI profile.
    return Path.home() / '.openprogram' / 'system-access-grant.json'


@contextmanager
def _receipt():
    import fcntl
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.fstat(fd).st_uid != os.getuid() or os.fstat(fd).st_size > 4096:
            raise OSError('Invalid system access receipt')
        raw = os.read(fd, 4096)
        state = json.loads(raw) if raw else {}
        if not isinstance(state, dict):
            raise ValueError('Invalid system access receipt')
        # Nested capability receipts and reset markers must be compared by
        # value, otherwise in-place updates are invisible to the commit step.
        original = deepcopy(state)
        yield state
        if state != original:
            payload = json.dumps(state, sort_keys=True).encode()
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            os.ftruncate(fd, len(payload))
            os.fsync(fd)
    finally:
        os.close(fd)


def _valid_grant(value: object, *, capability: str, legacy: bool = False) -> bool:
    expected = _CAPABILITY_TARGETS.get(capability, (None, None))[1]
    allowed = {expected} | _VALID_OPENPROGRAM_BUNDLES if expected in _VALID_OPENPROGRAM_BUNDLES else {expected}
    return (isinstance(value, dict) and value.get('bundle_id') in allowed and
            ((isinstance(value.get('requirement'), str) and bool(value['requirement'])) or
             (legacy and isinstance(value.get('hash'), str))) and
            (not value.get('hash') or
             (isinstance(value.get('hash'), str) and
              re.fullmatch(r'[a-f0-9]{40,64}', value['hash']) is not None)))


def _identity_for_capability(capability: str) -> dict | None:
    target = _CAPABILITY_TARGETS.get(capability)
    if target is None:
        return None
    role = None
    try:
        from openprogram.host.system_access import capability_identity_targets
        role = capability_identity_targets().get(capability, {}).get('role')
    except Exception:
        return None
    if role == 'runtime':
        return _runtime_identity()
    if role == 'containing_app':
        return _app_identity()
    return None


_LEGACY_RUNTIME_BUNDLES = frozenset({'ai.openprogram.runtime', 'ai.openprogram.runtime.dev'})


def _prior_grant(state: dict, capability: str, bundle_id: str) -> object:
    """Resolve the prior receipt for ``(bundle_id, capability)`` without mixing Stable and Dev."""
    by_bundle = state.get('granted_by_bundle')
    if isinstance(by_bundle, dict) and bundle_id:
        bundle_grants = by_bundle.get(bundle_id)
        if isinstance(bundle_grants, dict) and capability in bundle_grants:
            return bundle_grants[capability]
    grants = state.get('granted_by_capability')
    old = grants.get(capability) if isinstance(grants, dict) else None
    if isinstance(old, dict):
        old_bundle = old.get('bundle_id')
        if old_bundle == bundle_id or old_bundle in _LEGACY_RUNTIME_BUNDLES:
            return old
        old = None
    if old is None and capability == 'screen_recording':
        legacy = state.get('granted')
        if isinstance(legacy, dict):
            legacy_bundle = legacy.get('bundle_id')
            if legacy_bundle == bundle_id or legacy_bundle in _LEGACY_RUNTIME_BUNDLES or not bundle_id:
                return legacy
    return old


def observe(row: dict) -> dict:
    """Attach recovery advice, recording only the actual worker's successful check."""
    capability = row.get('id')
    if capability not in _CAPABILITY_TARGETS or not _managed_worker():
        return row
    identity = _identity_for_capability(capability)
    if identity is None:
        return row
    bundle_id = str(identity.get('bundle_id') or '')
    try:
        with _receipt() as state:
            if row['status'] == 'granted':
                if bundle_id:
                    by_bundle = state.setdefault('granted_by_bundle', {})
                    if not isinstance(by_bundle, dict):
                        by_bundle = {}
                        state['granted_by_bundle'] = by_bundle
                    bundle_grants = by_bundle.setdefault(bundle_id, {})
                    if not isinstance(bundle_grants, dict):
                        bundle_grants = {}
                        by_bundle[bundle_id] = bundle_grants
                    bundle_grants[capability] = identity
                grants = state.setdefault('granted_by_capability', {})
                if not isinstance(grants, dict):
                    grants = {}
                    state['granted_by_capability'] = grants
                existing = grants.get(capability)
                if not isinstance(existing, dict) or existing.get('bundle_id') in (None, '', bundle_id) or bundle_id == _BUNDLE_ID:
                    grants[capability] = identity
            elif row['status'] == 'not_granted':
                old = _prior_grant(state, capability, bundle_id)
                if (_valid_grant(old, capability=capability, legacy=capability == 'screen_recording') and
                        ((old.get('requirement') and old.get('requirement') != identity.get('requirement')) or
                         (not old.get('requirement') and old.get('hash') != identity.get('hash')))):
                    from openprogram.host.system_access import say
                    return say(
                        {**row, 'recovery': 'reauthorize_after_update'},
                        detail=Both('The signed OpenProgram executor changed after authorization was granted. Renew system authorization.',
                                    '授权之后，已签名的 OpenProgram 程序发生了变化。请重新授权。'),
                        instruction=Both('Open system authorization to renew access for the updated OpenProgram application.',
                                         '请打开系统授权，为更新后的 OpenProgram 重新授权。'))
    except (OSError, ValueError):
        pass  # Missing/unwritable evidence cannot justify resetting a grant.
    return row


def _reset_screen_grant() -> None:
    _reset_capability('screen_recording')


def _reset_capability(capability: str) -> None:
    target = _CAPABILITY_TARGETS.get(capability)
    if target is None:
        raise ValueError(f'Unknown system capability: {capability}')
    try:
        from openprogram.host.system_access import capability_identity_targets
        service = capability_identity_targets()[capability]['tcc_service']
    except Exception as exc:
        raise ValueError(f'Unknown system capability: {capability}') from exc
    identity = _identity_for_capability(capability)
    bundle_id = (identity or {}).get('bundle_id') or target[1]
    result = subprocess.run(['/usr/bin/tccutil', 'reset', service, bundle_id],
                            capture_output=True, timeout=5)
    if result.returncode:
        raise RuntimeError(Both('Could not renew OpenProgram system authorization. Open System Settings to remove and add OpenProgram.', '无法更新 OpenProgram 的系统授权。请打开系统设置，移除 OpenProgram 后重新添加。'))


def prepare_request(row: dict) -> None:
    """Consume a verified stale receipt once, before the existing native request."""
    capability = row.get('id')
    if (capability not in _CAPABILITY_TARGETS or row.get('status') != 'not_granted' or
            row.get('recovery') != 'reauthorize_after_update' or not _managed_worker()):
        return
    identity = _identity_for_capability(capability)
    if identity is None:
        return
    bundle_id = str(identity.get('bundle_id') or '')
    try:
        with _receipt() as state:
            old = _prior_grant(state, capability, bundle_id)
            marker = state.setdefault('reset_for', {})
            if not isinstance(marker, dict):
                marker = {}
                state['reset_for'] = marker
            by_bundle_reset = state.setdefault('reset_for_bundle', {})
            if not isinstance(by_bundle_reset, dict):
                by_bundle_reset = {}
                state['reset_for_bundle'] = by_bundle_reset
            bundle_marker = by_bundle_reset.setdefault(bundle_id, {}) if bundle_id else {}
            if not isinstance(bundle_marker, dict):
                bundle_marker = {}
                if bundle_id:
                    by_bundle_reset[bundle_id] = bundle_marker
            already_reset_bundle = (
                isinstance(bundle_marker.get(capability), dict)
                and bundle_marker[capability].get('bundle_id') == bundle_id
                and (
                    (identity.get('requirement') and bundle_marker[capability].get('requirement') == identity.get('requirement'))
                    or (not identity.get('requirement') and bundle_marker[capability].get('hash') == identity.get('hash'))
                )
            )
            if (not _valid_grant(old, capability=capability, legacy=capability == 'screen_recording') or
                    (old.get('requirement') and old.get('requirement') == identity.get('requirement')) or
                    (not old.get('requirement') and old.get('hash') == identity.get('hash')) or
                    already_reset_bundle or
                    (isinstance(marker.get(capability), dict) and
                     marker[capability].get('bundle_id') == identity.get('bundle_id') and
                     marker[capability].get('requirement') == identity.get('requirement') and
                     (identity.get('requirement') or marker[capability].get('hash') == identity.get('hash'))) or
                    (capability == 'screen_recording' and
                     marker.get('bundle_id') == identity.get('bundle_id') and
                     not marker.get('requirement') and marker.get('hash') == identity.get('hash'))):
                return
            if bundle_id:
                bundle_marker[capability] = identity
            marker[capability] = identity
            # Preserve the original screen receipt shape for older readers.
            if capability == 'screen_recording':
                marker.update(identity)
        # Persist before the OS call: failure or a crash must not cause a reset loop.
    except (OSError, ValueError) as exc:
        raise RuntimeError(Both('Could not save authorization recovery. Open System Settings to renew OpenProgram access.', '无法保存授权恢复信息。请打开系统设置，重新授权 OpenProgram。')) from exc
    try:
        # Keep the legacy screen hook as the compatibility seam for existing
        # callers and tests; accessibility always uses its fixed target.
        if capability == 'screen_recording':
            _reset_screen_grant()
        else:
            _reset_capability(capability)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(Both('Could not renew OpenProgram system authorization. Open System Settings to remove and add OpenProgram.', '无法更新 OpenProgram 的系统授权。请打开系统设置，移除 OpenProgram 后重新添加。')) from exc
