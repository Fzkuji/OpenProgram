"""Live execution-host access diagnostics. Reading status never requests access.

OS access is independent of tool approval. Optional capabilities are advisory;
absence must not make a headless installation unhealthy.
"""
from __future__ import annotations

import ctypes
import importlib
import importlib.util
import json
import logging
import os
import platform
import shutil
import socket
from pathlib import Path
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Iterable

from openprogram.host._platform.language import Both, chinese_of, read, tr

_REQUEST_LOCK = threading.Lock()
_RESTART_LOCK = threading.Lock()
_PROCESS_PERMISSION_RESTART_NEEDED = False
_WORKER_RESTART_SCHEDULED = False
_CLEANED_RETIRED_BUNDLES: set[str] = set()
_RETIRED_RUNTIME_BUNDLES = {
    'ai.openprogram.desktop': 'ai.openprogram.runtime',
    'ai.openprogram.desktop.dev': 'ai.openprogram.runtime.dev',
}
_log = logging.getLogger(__name__)
_NATIVE_PROBE_SCHEMA = 1
SYSTEM_ACCESS_SCHEMA = 2
SYSTEM_ACCESS_VERSION = 2
_NATIVE_PROBE_TIMEOUT = 5.0
_NATIVE_REQUEST_TIMEOUT = 120.0
_NATIVE_PROBE_MAX_OUTPUT = 16 * 1024
_NATIVE_PROBE_SCRIPT = (
    'from openprogram.host.system_access import _native_probe_entry; '
    '_native_probe_entry()'
)
# Dialogs first, non-restart lists next, Screen Recording last (may ask to Quit & Reopen).
_SETUP_PRIORITY = {
    'calendar': 10,
    'reminders': 11,
    'microphone': 12,
    'camera': 13,
    'accessibility': 20,
    'screen_recording': 90,
}
@dataclass(frozen=True)
class CapabilitySpec:
    """The single protocol definition for a host capability.

    A spec is deliberately declarative.  A missing implementation is reported
    as ``unknown``/``unsupported`` and is never interpreted as a grant.
    """

    id: str
    label: str
    label_zh: str
    category: str
    subject: str
    request_mode: str
    platforms: tuple[str, ...] = ('Darwin',)
    optional: bool = True
    operations: tuple[str, ...] = ()
    module: str | None = None
    check_method: str | None = None
    request_method: str | None = None
    request_style: str = 'none'
    settings_pane: str | None = None
    settings_label: str = 'Privacy & Security'
    # The pane's name in a Chinese System Settings.
    settings_label_zh: str = '隐私与安全性'
    # macOS grants it by a switch in a System Settings list of applications,
    # not by a dialog: the explicit flows open the pane with the drag guide.
    settings_list: bool = False
    usage_key: str | None = None
    entitlement: str | None = None
    identity_role: str | None = None
    identity_application: str | None = None
    identity_bundle_id: str | None = None
    tcc_service: str | None = None
    package_declarations: tuple[str, ...] = ()
    usage_descriptions: tuple[tuple[str, str], ...] = ()


# Keep the two legacy rows first: old clients display the first row and their
# wire shape remains unchanged.  All other host capabilities are represented
# here even when the current platform backend is declaration-only.
_CAPABILITY_SPECS = (
    CapabilitySpec(
        'screen_recording', 'Screen recording', '屏幕录制', 'desktop', 'containing_app',
        'native', operations=('computer_use:desktop',), module='Quartz',
        check_method='CGPreflightScreenCaptureAccess',
        request_method='CGRequestScreenCaptureAccess',
        settings_pane='Privacy_ScreenCapture',
        settings_label='Screen & System Audio Recording', settings_label_zh='录屏与系统录音', settings_list=True,
        # Applications record the computer's sound through the same grant
        # (``audio.record``): the worker's ScreenCaptureKit audio stream
        # needs no other declaration.
        identity_role='containing_app',
        identity_application='/Applications/OpenProgram.app',
        identity_bundle_id='ai.openprogram.desktop', tcc_service='ScreenCapture',
    ),
    CapabilitySpec(
        'accessibility', 'Desktop control', '桌面控制', 'desktop', 'containing_app', 'native',
        operations=('computer_use:desktop',), module='ApplicationServices',
        check_method='AXIsProcessTrusted',
        request_method='AXIsProcessTrustedWithOptions',
        request_style='accessibility_prompt',
        settings_pane='Privacy_Accessibility', settings_label='Accessibility', settings_label_zh='辅助功能',
        settings_list=True,
        identity_role='containing_app',
        identity_application='/Applications/OpenProgram.app',
        identity_bundle_id='ai.openprogram.desktop', tcc_service='Accessibility',
    ),
    CapabilitySpec(
        'apple_events', 'Automation', '自动化', 'integrations', 'target_app', 'targeted',
        operations=('apple_events:*',), settings_pane='Privacy_Automation',
        settings_label='Automation', settings_label_zh='自动化', usage_key='NSAppleEventsUsageDescription',
        entitlement='com.apple.security.automation.apple-events',
        package_declarations=('NSAppleEventsUsageDescription', 'com.apple.security.automation.apple-events'),
        usage_descriptions=(('NSAppleEventsUsageDescription', 'OpenProgram controls applications on your Mac to carry out tasks you request.'),),
        identity_role='containing_app',
        identity_application='/Applications/OpenProgram.app',
        identity_bundle_id='ai.openprogram.desktop',
    ),
    CapabilitySpec(
        'calendar', 'Calendar', '日历', 'integrations', 'containing_app', 'native',
        operations=('calendar:*',), module='EventKit',
        check_method='authorizationStatusForEntityType_',
        request_method='requestFullAccessToEventsWithCompletion_',
        request_style='eventkit_events', settings_pane='Privacy_Calendars',
        settings_label='Calendars', settings_label_zh='日历', usage_key='NSCalendarsUsageDescription',
        tcc_service='Calendar',
        package_declarations=(
            'NSCalendarsUsageDescription', 'NSCalendarsFullAccessUsageDescription',
            'com.apple.security.personal-information.calendars',
        ),
        usage_descriptions=(
            ('NSCalendarsUsageDescription', 'OpenProgram accesses your calendars to carry out tasks you request.'),
            ('NSCalendarsFullAccessUsageDescription', 'OpenProgram reads and updates calendar events when you request it.'),
        ),
        identity_role='containing_app',
        identity_application='/Applications/OpenProgram.app',
        identity_bundle_id='ai.openprogram.desktop',
    ),
    CapabilitySpec(
        'reminders', 'Reminders', '提醒事项', 'integrations', 'containing_app', 'native',
        operations=('reminders:*',), module='EventKit',
        check_method='authorizationStatusForEntityType_',
        request_method='requestFullAccessToRemindersWithCompletion_',
        request_style='eventkit_reminders', settings_pane='Privacy_Reminders',
        settings_label='Reminders', settings_label_zh='提醒事项', usage_key='NSRemindersUsageDescription',
        tcc_service='Reminders',
        package_declarations=('NSRemindersUsageDescription', 'NSRemindersFullAccessUsageDescription'),
        usage_descriptions=(
            ('NSRemindersUsageDescription', 'OpenProgram accesses reminders to carry out tasks you request.'),
            ('NSRemindersFullAccessUsageDescription', 'OpenProgram reads and updates reminders when you request it.'),
        ),
        identity_role='containing_app',
        identity_application='/Applications/OpenProgram.app',
        identity_bundle_id='ai.openprogram.desktop',
    ),
    CapabilitySpec(
        'file_read', 'File read', '文件读取', 'storage', 'user_selected_path', 'operation',
        platforms=('Darwin', 'Linux', 'Windows'), operations=('file:read',),
        settings_label='Files and Folders', settings_label_zh='文件与文件夹',
    ),
    CapabilitySpec(
        'file_write', 'File write', '文件写入', 'storage', 'user_selected_path', 'operation',
        platforms=('Darwin', 'Linux', 'Windows'), operations=('file:write',),
        settings_label='Files and Folders', settings_label_zh='文件与文件夹',
    ),
    CapabilitySpec(
        'microphone', 'Microphone', '麦克风', 'media', 'containing_app', 'native',
        platforms=('Darwin', 'Linux', 'Windows'),
        operations=('microphone:*',), module='AVFoundation',
        check_method='authorizationStatusForMediaType_',
        request_method='requestAccessForMediaType_completionHandler_',
        request_style='avfoundation_audio', settings_pane='Privacy_Microphone',
        settings_label='Microphone', settings_label_zh='麦克风', tcc_service='Microphone',
        package_declarations=('NSMicrophoneUsageDescription',),
        usage_descriptions=(('NSMicrophoneUsageDescription', 'OpenProgram accesses the microphone when you request audio tasks.'),),
        identity_role='containing_app',
        identity_application='/Applications/OpenProgram.app',
        identity_bundle_id='ai.openprogram.desktop',
    ),
    CapabilitySpec(
        'camera', 'Camera', '摄像头', 'media', 'containing_app', 'native',
        platforms=('Darwin', 'Linux', 'Windows'),
        operations=('camera:*',), module='AVFoundation',
        check_method='authorizationStatusForMediaType_',
        request_method='requestAccessForMediaType_completionHandler_',
        request_style='avfoundation_video', settings_pane='Privacy_Camera',
        settings_label='Camera', settings_label_zh='摄像头', tcc_service='Camera',
        package_declarations=('NSCameraUsageDescription', 'com.apple.security.device.camera'),
        usage_descriptions=(('NSCameraUsageDescription', 'OpenProgram accesses the camera when you request camera tasks.'),),
        identity_role='containing_app',
        identity_application='/Applications/OpenProgram.app',
        identity_bundle_id='ai.openprogram.desktop',
    ),
)

CAPABILITY_REGISTRY = MappingProxyType({spec.id: spec for spec in _CAPABILITY_SPECS})


def capability_registry() -> tuple[CapabilitySpec, ...]:
    """Return the immutable registry in protocol order."""
    return _CAPABILITY_SPECS


def capability_spec(capability: str) -> CapabilitySpec:
    try:
        return CAPABILITY_REGISTRY[str(capability)]
    except (KeyError, TypeError) as exc:
        raise ValueError(f'Unknown system capability: {capability}') from exc


def package_usage_declarations() -> dict[str, str]:
    """Return the usage strings required by the registry for macOS bundles."""
    declarations: dict[str, str] = {}
    expected_keys = {
        key for spec in capability_registry() for key in spec.package_declarations
        if key.startswith('NS')
    }
    for spec in capability_registry():
        for key, text in spec.usage_descriptions:
            if key in declarations and declarations[key] != text:
                raise RuntimeError(f'Conflicting usage description for registry key: {key}')
            declarations[key] = text
    if set(declarations) != expected_keys:
        raise RuntimeError(
            f'Registry package usage metadata is incomplete: '
            f'expected={sorted(expected_keys)}, declared={sorted(declarations)}'
        )
    return {key: declarations[key] for key in sorted(declarations)}


def package_entitlements() -> frozenset[str]:
    """Return registry-declared entitlements expected in the signed bundle."""
    return frozenset(
        key for spec in capability_registry() for key in spec.package_declarations
        if key.startswith('com.apple.')
    )


def validate_package_consistency(
    actual_usage: dict[str, str], actual_entitlements: set[str] | frozenset[str],
) -> None:
    """Fail on drift between registry declarations and a built macOS bundle."""
    expected_usage = package_usage_declarations()
    expected_entitlements = package_entitlements()
    if dict(actual_usage) != expected_usage:
        raise RuntimeError(
            f'Package usage declarations drift from registry: '
            f'expected={sorted(expected_usage)}, actual={sorted(actual_usage)}'
        )
    missing_entitlements = set(expected_entitlements) - set(actual_entitlements)
    if missing_entitlements:
        raise RuntimeError(
            f'Package entitlements drift from registry: '
            f'missing={sorted(missing_entitlements)}, actual={sorted(actual_entitlements)}'
        )


def validate_capability_registry() -> None:
    ids = [spec.id for spec in _CAPABILITY_SPECS]
    if len(ids) != len(set(ids)) or any(not item for item in ids):
        raise RuntimeError('System access capability ids must be unique and non-empty.')
    for spec in _CAPABILITY_SPECS:
        if spec.request_mode not in {'native', 'settings', 'targeted', 'operation', 'none'}:
            raise RuntimeError(f'Unknown request mode for {spec.id}.')
        if spec.subject not in {'containing_app', 'runtime', 'target_app', 'user_selected_path', 'provider_session'}:
            raise RuntimeError(f'Unknown identity subject for {spec.id}.')
        if spec.request_mode == 'native' and not (spec.module and spec.check_method):
            raise RuntimeError(f'Native capability {spec.id} has no nonprompting check.')
        if spec.request_mode == 'native' and not spec.request_method:
            raise RuntimeError(f'Native capability {spec.id} has no request method.')
        if spec.request_style not in {
            'none', 'accessibility_prompt', 'eventkit_events',
            'eventkit_reminders', 'avfoundation_audio', 'avfoundation_video',
        }:
            raise RuntimeError(f'Unknown native request style for {spec.id}.')
        if spec.settings_list and not (spec.request_mode == 'native' and spec.settings_pane):
            raise RuntimeError(f'List capability {spec.id} needs a native check and a pane.')
        if spec.request_mode in {'native', 'settings', 'targeted'} and not spec.settings_pane:
            raise RuntimeError(f'Capability {spec.id} has no settings destination.')
        if spec.identity_role and spec.identity_role not in {'containing_app', 'runtime'}:
            raise RuntimeError(f'Unknown identity role for {spec.id}.')
        if not spec.label or not spec.label_zh:
            raise RuntimeError(f'Capability {spec.id} must have English and Chinese labels.')
        declarations = set(spec.package_declarations)
        if spec.usage_key and spec.usage_key not in declarations:
            raise RuntimeError(f'Capability {spec.id} usage_key is missing from package declarations.')
        if spec.entitlement and spec.entitlement not in declarations:
            raise RuntimeError(f'Capability {spec.id} entitlement is missing from package declarations.')
        for operation in spec.operations:
            prefix, separator, action = operation.partition(':')
            if (not operation or not separator or not prefix or not action or
                    prefix not in {'computer_use', 'apple_events', 'calendar',
                                   'reminders', 'file', 'microphone', 'camera'}):
                raise RuntimeError(f'Invalid operation mapping for {spec.id}.')
    package_usage_declarations()


validate_capability_registry()

# Compatibility view used by the existing native probe tests and old callers.
_MAC = {
    spec.id: (spec.label, spec.module, spec.check_method, spec.settings_label)
    for spec in _CAPABILITY_SPECS if spec.request_mode == 'native'
}


def capability_identity_targets() -> dict[str, dict[str, str]]:
    """Return registry identity metadata without exposing mutable specs."""
    return {
        spec.id: {
            'application': spec.identity_application,
            'bundle_id': spec.identity_bundle_id,
            'role': spec.identity_role,
            'tcc_service': spec.tcc_service,
        }
        for spec in capability_registry()
        if spec.identity_application and spec.identity_bundle_id
    }


def say(row: dict, **sentences: str) -> dict:
    """Write ``detail`` or ``instruction`` into a row, each with its Chinese beside it (``detail_zh``)."""
    for key, sentence in sentences.items():
        row[key], row[f'{key}_zh'] = sentence, chinese_of(sentence)
    return row


def _capability_row(
    spec: CapabilitySpec,
    *,
    status: str,
    detail: str,
    macos_identity: dict[str, str] | None = None,
) -> dict:
    """Build the stable row shape plus registry metadata."""
    settings = (f'Privacy & Security > {spec.settings_label}'
                if spec.settings_pane else 'Use the operation-specific access flow.')
    settings_url = (
        'x-apple.systempreferences:com.apple.preference.security?' + spec.settings_pane
        if spec.settings_pane else None
    )
    identity_bundle_id = spec.identity_bundle_id
    identity_application = spec.identity_application
    if macos_identity and spec.identity_bundle_id:
        identity_bundle_id = macos_identity.get('bundle_id') or identity_bundle_id
        identity_application = macos_identity.get('bundle_path') or identity_application
    app_name = (macos_identity.get('application') if macos_identity else None) or 'OpenProgram'
    if status == 'unsupported':
        instruction = ''  # nothing on this system turns it on
    elif spec.settings_pane:
        instruction = Both(
            f'Open System Settings > {settings} on this Mac and turn on {app_name}. '
            'This page updates when you come back.',
            f'请在这台 Mac 上打开“系统设置 > 隐私与安全性 > {spec.settings_label_zh}”，然后开启 {app_name}。返回后，此页面会自动更新。',
        )
    else:
        instruction = Both('Access is checked when the operation runs. Select the path or target application explicitly.',
                           '执行操作时会检查权限。请明确选择路径或目标应用。')
    row = {
        'id': spec.id,
        'label': spec.label,
        'label_zh': spec.label_zh,
        'status': status,
        'optional': spec.optional,
        'category': spec.category,
        'setup_group': spec.category,
        'subject': spec.subject,
        'identity_role': spec.identity_role or spec.subject,
        'identity_scope': spec.subject,
        'identity_bundle_id': identity_bundle_id,
        'identity_application': identity_application,
        'identity': {
            'role': spec.identity_role or spec.subject,
            'scope': spec.subject,
            'bundle_id': identity_bundle_id,
            'application': identity_application,
        },
        'request_mode': spec.request_mode,
        'settings_available': bool(spec.settings_pane),
        'settings_pane': spec.settings_pane,
        'settings_url': settings_url,
        'settings_guide': spec.settings_list,
        # The pane as System Settings names it, which is what the user looks for.
        'settings_label': spec.settings_label,
        'settings_label_zh': spec.settings_label_zh,
        'operations': list(spec.operations),
        'required_operations': list(spec.operations),
        'can_request': status == 'not_granted' and spec.request_mode == 'native',
    }
    say(row, detail=detail, instruction=instruction)
    if spec.usage_key:
        row['usage_key'] = spec.usage_key
    if spec.entitlement:
        row['entitlement'] = spec.entitlement
    if spec.subject == 'target_app':
        row['target_identity'] = {'status': 'required', 'bundle_id': None}
    elif spec.subject == 'user_selected_path':
        row['target_identity'] = {'status': 'required', 'path': None}
    row['package_declarations'] = list(spec.package_declarations)
    return row


def _mac_row(
    capability: str,
    *,
    status: str,
    detail: str,
    macos_identity: dict[str, str] | None = None,
) -> dict:
    """Legacy helper retained for callers that only know the two old ids."""
    return _capability_row(
        capability_spec(capability),
        status=status,
        detail=detail,
        macos_identity=macos_identity,
    )


def _declaration_row(
    spec: CapabilitySpec,
    system: str,
    *,
    macos_identity: dict[str, str] | None = None,
) -> dict:
    if system not in spec.platforms:
        return _capability_row(
            spec, status='unsupported',
            detail=Both(f'The {spec.label.lower()} backend is not supported on {system}.', f'{system} 不支持{spec.label_zh}。'),
            macos_identity=macos_identity,
        )
    if spec.request_mode == 'targeted':
        return _capability_row(
            spec, status='unknown',
            detail=Both('Authorization is target-specific; provide the target application to check it.', '权限按目标应用分别授予；指定目标应用后才能检查。'),
            macos_identity=macos_identity,
        )
    if spec.request_mode == 'operation':
        return _capability_row(
            spec, status='unknown',
            detail=Both('Authorization is scoped to the selected path and is checked by the real operation.', '权限只针对所选路径，执行实际操作时才会检查。'),
            macos_identity=macos_identity,
        )
    return _capability_row(
        spec, status='unknown',
        detail=Both('This capability is declared but no nonprompting backend is available in this runtime.', '已声明这项权限，但当前运行环境无法在不弹出请求的情况下检查它。'),
        macos_identity=macos_identity,
    )


def _native_identity() -> dict[str, str]:
    identity = {'executable': str(Path(sys.executable).resolve())}
    if platform.system() == 'Darwin':
        try:
            from openprogram.host.system_access.macos_identity import effective_macos_identity
            macos = effective_macos_identity()
            for key in ('application', 'bundle_id', 'bundle_path'):
                if macos.get(key):
                    identity[key] = macos[key]
            if identity.get('bundle_path'):
                return identity
        except Exception:
            _log.debug('effective macOS identity unavailable', exc_info=True)
    try:
        bundle = importlib.import_module('Foundation').NSBundle.mainBundle()
        identity['application'] = str(bundle.objectForInfoDictionaryKey_('CFBundleName') or '')
        identity['bundle_id'] = str(bundle.bundleIdentifier() or '')
        identity['bundle_path'] = str(bundle.bundlePath() or '')
    except Exception:
        _log.debug('native application identity unavailable', exc_info=True)
    return identity


def ordered_setup_capabilities(capabilities: Iterable[str]) -> list[str]:
    """Order capabilities so dialogs run first, non-restart lists next, and Screen Recording last."""
    unique: list[str] = []
    for item in capabilities:
        value = str(item)
        if value not in unique:
            unique.append(value)
    return sorted(unique, key=lambda cap: (_SETUP_PRIORITY.get(cap, 50), unique.index(cap)))


def _in_process_screen_recording_granted() -> bool | None:
    if platform.system() != 'Darwin':
        return None
    try:
        quartz = importlib.import_module('Quartz')
        preflight = getattr(quartz, 'CGPreflightScreenCaptureAccess', None)
        if preflight is None:
            return None
        return bool(preflight())
    except Exception:
        return None


def screen_recording_restart_required(fresh_status: str) -> bool:
    """True when Screen Recording was newly granted in TCC but this process has a stale cache."""
    global _PROCESS_PERMISSION_RESTART_NEEDED
    if platform.system() != 'Darwin' or fresh_status != 'granted':
        with _RESTART_LOCK:
            _PROCESS_PERMISSION_RESTART_NEEDED = False
        return False
    in_process = _in_process_screen_recording_granted()
    needed = in_process is False
    with _RESTART_LOCK:
        _PROCESS_PERMISSION_RESTART_NEEDED = needed
    return needed


def needs_permission_restart() -> bool:
    """Cached boolean for /healthz: True once a stale Screen Recording grant was seen."""
    with _RESTART_LOCK:
        return _PROCESS_PERMISSION_RESTART_NEEDED


def _is_live_worker_process() -> bool:
    try:
        from openprogram.host.worker.process import current_worker_pid
        return current_worker_pid() == os.getpid()
    except Exception:
        return False


def schedule_worker_restart_for_permission() -> bool:
    """Restart the live worker once in a detached helper so fresh TCC tokens take effect."""
    global _WORKER_RESTART_SCHEDULED
    if platform.system() != 'Darwin' or not _is_live_worker_process():
        return False
    with _RESTART_LOCK:
        if _WORKER_RESTART_SCHEDULED:
            return False
        _WORKER_RESTART_SCHEDULED = True
    helper = (
        'import time; '
        'from openprogram.operations.worker.lifecycle import restart_worker; '
        'time.sleep(0.25); '
        'restart_worker()'
    )
    try:
        subprocess.Popen(
            [sys.executable, '-I', '-B', '-c', helper],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        _log.warning('could not schedule worker restart for permission', exc_info=True)
        with _RESTART_LOCK:
            _WORKER_RESTART_SCHEDULED = False
        return False


def _native_executor() -> str:
    """Return the one signed executor used for every macOS native check.

    A packaged worker is launched through the embedded, signed runtime app.
    Falling back to the current interpreter is limited to source/check-out
    installs where no named runtime exists; a bare ``python3`` can therefore
    never become a second identity in an installed OpenProgram run.
    """
    if platform.system() != 'Darwin':
        return os.path.abspath(sys.executable)
    try:
        from openprogram.host.worker.process import worker_executable
        candidate = Path(worker_executable()).resolve()
        if candidate.is_file() and candidate.name in {'OpenProgram', 'OpenProgram Dev'}:
            return str(candidate)
    except (OSError, RuntimeError, ImportError):
        _log.debug('named runtime executor unavailable', exc_info=True)
    return os.path.abspath(sys.executable)


def _native_media_type(spec: CapabilitySpec, native):
    return getattr(
        native,
        'AVMediaTypeAudio' if spec.request_style == 'avfoundation_audio' else 'AVMediaTypeVideo',
    )


def _native_event_type(spec: CapabilitySpec, native):
    return getattr(
        native,
        'EKEntityTypeEvent' if spec.request_style == 'eventkit_events' else 'EKEntityTypeReminder',
    )


def _native_check(spec: CapabilitySpec, native) -> bool:
    """Perform a non-prompting check for one registry entry."""
    if spec.request_style.startswith('eventkit_'):
        status = native.EKEventStore.authorizationStatusForEntityType_(_native_event_type(spec, native))
        return int(status) in {3, 4}
    if spec.request_style.startswith('avfoundation_'):
        status = native.AVCaptureDevice.authorizationStatusForMediaType_(_native_media_type(spec, native))
        return int(status) == 3
    return bool(getattr(native, spec.check_method)())


def _native_wait_for_callback(invoke) -> None:
    """Wait for an EventKit/AVFoundation completion callback in the child."""
    completed = threading.Event()

    def completion(*_args):
        completed.set()

    invoke(completion)
    if not completed.wait(_NATIVE_REQUEST_TIMEOUT - 1):
        raise TimeoutError('native authorization callback timed out')


def _native_request(spec: CapabilitySpec, native) -> None:
    """Request one capability after an explicit local-owner action."""
    if spec.request_style == 'accessibility_prompt':
        method = getattr(native, spec.request_method)
        method({native.kAXTrustedCheckOptionPrompt: True})
        return
    if spec.request_style.startswith('eventkit_'):
        store = native.EKEventStore.alloc().init()
        method = getattr(store, spec.request_method, None)
        if method is not None:
            _native_wait_for_callback(method)
            return
        legacy = getattr(store, 'requestAccessToEntityType_completion_', None)
        if legacy is None:
            raise AttributeError(f'EventKit request method is unavailable for {spec.id}')
        _native_wait_for_callback(lambda done: legacy(_native_event_type(spec, native), done))
        return
    if spec.request_style.startswith('avfoundation_'):
        method = getattr(native.AVCaptureDevice, spec.request_method)
        _native_wait_for_callback(
            lambda done: method(_native_media_type(spec, native), done)
        )
        return
    getattr(native, spec.request_method)()


def _native_probe_entry() -> None:
    """Private child entry for nonprompting native checks and explicit requests."""
    request = None
    if len(sys.argv) == 3 and sys.argv[1] == '--request':
        request = sys.argv[2]
        if request not in _MAC:
            raise ValueError('unsupported native capability request')
    elif len(sys.argv) != 1:
        raise ValueError('invalid native probe arguments')

    rows = []
    for capability, (_, module, method, _) in _MAC.items():
        try:
            spec = capability_spec(capability)
            native = importlib.import_module(module)
            if request == capability:
                _native_request(spec, native)
            granted = _native_check(spec, native)
            rows.append({
                'id': capability,
                'status': 'granted' if granted else 'not_granted',
                'detail': Both('Authorized in the fresh named executor.', '在新启动的进程中检查：已授权。') if granted
                else Both('Not authorized in the fresh named executor.', '在新启动的进程中检查：未授权。'),
            })
        except ImportError as exc:
            rows.append({
                'id': capability,
                'status': 'unavailable',
                'detail': Both(f'Native permission dependencies are missing ({type(exc).__name__}).', f'缺少检查系统权限所需的依赖（{type(exc).__name__}）。'),
            })
        except Exception as exc:
            rows.append({
                'id': capability,
                'status': 'unknown',
                'detail': Both(f'Fresh native check failed ({type(exc).__name__}).', f'在新启动的进程中检查失败（{type(exc).__name__}）。'),
            })
    print(json.dumps({  # noqa: T201 - JSON output
        'schema': _NATIVE_PROBE_SCHEMA,
        'identity': _native_identity(),
        'capabilities': [{**row, 'detail_zh': chinese_of(row['detail'])} for row in rows],
    }, sort_keys=True), flush=True)


def _native_probe(request_capability: str | None = None, *, timeout: float = _NATIVE_PROBE_TIMEOUT) -> dict | None:
    executable = _native_executor()
    identity_executable = str(Path(executable).resolve())
    command = [executable, '-I', '-B', '-c', _NATIVE_PROBE_SCRIPT]
    if request_capability is not None:
        if request_capability not in _MAC:
            raise ValueError('unsupported native capability request')
        command.extend(['--request', request_capability])
    run_kwargs: dict[str, object] = {
        'capture_output': True, 'text': True, 'encoding': 'utf-8', 'errors': 'replace', 'timeout': timeout,
    }
    if platform.system() == 'Darwin':
        try:
            from openprogram.host.system_access import macos_identity
            if macos_identity.responsible_app_bundle() is None:
                wrapped, extra_env = macos_identity.wrap_with_desktop_app_host(command)
                if extra_env:
                    command = wrapped
                    run_kwargs['env'] = {**os.environ, **extra_env}
        except Exception:
            _log.debug('desktop app host wrapper unavailable for native probe', exc_info=True)
    try:
        result = subprocess.run(command, **run_kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        _log.debug('fresh native access probe failed to start: %s', exc)
        return None
    stdout = result.stdout if isinstance(result.stdout, str) else ''
    if result.returncode != 0 or len(stdout.encode('utf-8', 'replace')) > _NATIVE_PROBE_MAX_OUTPUT:
        _log.debug('fresh native access probe exited unsuccessfully: %s', result.returncode)
        return None
    try:
        payload = json.loads(stdout)
    except (TypeError, ValueError, RecursionError):
        _log.debug('fresh native access probe returned malformed JSON')
        return None
    if not isinstance(payload, dict) or payload.get('schema') != _NATIVE_PROBE_SCHEMA:
        return None
    identity = payload.get('identity')
    if not isinstance(identity, dict) or identity.get('executable') != identity_executable:
        _log.debug('fresh native access probe identity did not match the executor')
        return None
    capabilities = payload.get('capabilities')
    if not isinstance(capabilities, list):
        return None
    parsed = {}
    for row in capabilities:
        if not isinstance(row, dict) or row.get('id') not in _MAC or row.get('id') in parsed:
            return None
        if row.get('status') not in {'granted', 'not_granted', 'unknown', 'unavailable'}:
            return None
        parsed[row['id']] = {
            'status': row['status'],
            'detail': Both(str(row['detail']), str(row.get('detail_zh') or '')) if row.get('detail')
            else Both('Fresh native check returned no detail.', '在新启动的进程中检查，但没有返回说明。'),
        }
    if set(parsed) != set(_MAC):
        return None
    return {'identity': identity, 'capabilities': parsed}


def _windows_desktop_status() -> tuple[str, str, str]:
    default_instruction = Both(
        'Run in the intended signed-in desktop session. Locked screens, UAC secure desktop '
        'and higher-privilege applications may be inaccessible. Do not run the whole application as administrator.',
        '请在已登录的桌面会话中运行。锁定的屏幕、UAC 安全桌面和权限更高的应用可能无法访问。不要以管理员身份运行整个应用。',
    )
    unverified = Both('Desktop access is verified when the target is opened.', '打开目标时才会确认桌面访问权限。')
    if not hasattr(ctypes, 'windll'):
        return 'unknown', unverified, default_instruction
    try:
        user32 = ctypes.windll.user32
        desktop = user32.OpenInputDesktop(0, False, 0x0001)
        if not desktop:
            return (
                'unavailable',
                Both('No interactive input desktop is attached to this session (locked screen, UAC secure desktop, or non-interactive service).',
                     '当前会话没有可交互的桌面（屏幕已锁定、处于 UAC 安全桌面，或以非交互服务运行）。'),
                Both('Run OpenProgram in your signed-in interactive Windows desktop session.', '请在已登录的 Windows 桌面会话中运行 OpenProgram。'),
            )
        user32.CloseDesktop(desktop)
    except Exception:
        return 'unknown', unverified, default_instruction
    if importlib.util.find_spec('comtypes') is None:
        return (
            'unavailable',
            Both('Windows UI Automation dependency (comtypes) is missing.', '缺少 Windows UI Automation 的依赖（comtypes）。'),
            Both('Install or repair the OpenProgram Windows runtime.', '请安装或修复 OpenProgram 的 Windows 运行时。'),
        )
    return 'granted', Both('Interactive Windows desktop and UI Automation are available.', '可以访问 Windows 桌面和 UI Automation。'), default_instruction


_WINDOWS_CONSENT_KEYS = {
    'microphone': ('microphone', 'ms-settings:privacy-microphone'),
    'camera': ('webcam', 'ms-settings:privacy-webcam'),
}


def _read_winreg_value(winreg, subkey_path: str) -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey_path) as handle:
            value, _ = winreg.QueryValueEx(handle, 'Value')
            return str(value)
    except OSError:
        return None


def _windows_privacy_status(capability: str) -> tuple[str, str, str | None]:
    name_zh = capability_spec(capability).label_zh
    subkey, settings_url = _WINDOWS_CONSENT_KEYS.get(capability, ('', None))
    if not subkey:
        return 'unknown', Both('Authorization is checked when the operation runs.', '执行操作时会检查权限。'), None
    try:
        winreg = importlib.import_module('winreg')
    except ImportError:
        return 'unknown', Both('Windows privacy registry is unavailable on this host.', '无法读取这台电脑的 Windows 隐私设置。'), settings_url
    base = rf'Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\{subkey}'
    main_val = _read_winreg_value(winreg, base)
    non_packaged = _read_winreg_value(winreg, rf'{base}\NonPackaged')
    if main_val == 'Deny' or non_packaged == 'Deny':
        return (
            'not_granted',
            Both(f'Windows privacy access for {capability} is turned off in Windows Settings.', f'Windows 设置中已关闭{name_zh}权限。'),
            settings_url,
        )
    if main_val == 'Allow' and (non_packaged in (None, 'Allow')):
        return 'granted', Both(f'Windows privacy access for {capability} is allowed.', f'Windows 已允许访问{name_zh}。'), settings_url
    return 'unknown', Both(f'Windows privacy status for {capability} could not be determined.', f'无法确定 Windows 的{name_zh}权限状态。'), settings_url


def _linux_desktop_status() -> tuple[str, str, str]:
    wayland = bool(os.environ.get('WAYLAND_DISPLAY'))
    display = bool(os.environ.get('DISPLAY'))
    if wayland:
        return (
            'unsupported',
            Both('The current desktop input backend does not provide Wayland portal authorization.', '当前的桌面输入后端不支持 Wayland portal 授权。'),
            Both('Use a supported X11 desktop session or a browser/VM backend. Do not disable desktop security.', '请使用受支持的 X11 桌面会话，或使用浏览器、虚拟机后端。不要关闭桌面的安全机制。'),
        )
    if not display:
        return (
            'unavailable',
            Both('No graphical desktop is configured for this process.', '这个进程没有可用的图形桌面。'),
            Both('Run the desktop worker in the intended signed-in graphical session; browser and ordinary CLI tasks do not require desktop access.', '请在已登录的图形会话中运行 Worker；浏览器任务和普通命令行任务不需要桌面访问权限。'),
        )
    missing = []
    if shutil.which('xdotool') is None:
        missing.append('xdotool')
    if importlib.util.find_spec('gi') is None:
        missing.append('python3-gi / gir1.2-atspi-2.0')
    if missing:
        return (
            'unavailable',
            Both(f'Missing X11 automation dependencies: {", ".join(missing)}.', f'缺少 X11 自动化依赖：{"、".join(missing)}。'),
            Both('Install the missing packages on Debian/Ubuntu: sudo apt install xdotool python3-gi gir1.2-atspi-2.0', '在 Debian/Ubuntu 上安装缺少的软件包：sudo apt install xdotool python3-gi gir1.2-atspi-2.0'),
        )
    return (
        'granted',
        Both('X11 display, xdotool, and AT-SPI bindings are available.', 'X11 显示、xdotool 和 AT-SPI 绑定均可用。'),
        Both('X11 desktop control is ready for this session.', '当前会话可以使用 X11 桌面控制。'),
    )


def _linux_media_status(capability: str) -> tuple[str, str]:
    if capability == 'microphone':
        if shutil.which('pactl') or shutil.which('pw-cli') or Path('/dev/snd').is_dir():
            return 'granted', Both('Linux audio input backend is available.', 'Linux 音频输入可用。')
        return 'unavailable', Both('No Linux audio server or /dev/snd device was detected.', '没有检测到 Linux 音频服务或 /dev/snd 设备。')
    if capability == 'camera':
        try:
            if any(Path('/dev').glob('video*')):
                return 'granted', Both('Linux video capture device is available.', 'Linux 摄像头设备可用。')
        except OSError:
            pass
        return 'unavailable', Both('No /dev/video* camera device was detected.', '没有检测到 /dev/video* 摄像头设备。')
    return 'unknown', Both('Media device status is checked when the operation runs.', '执行操作时会检查设备状态。')


def _non_darwin_capability_row(spec: CapabilitySpec, system: str) -> dict:
    if system == 'Windows' and spec.id in _WINDOWS_CONSENT_KEYS:
        status, detail, settings_url = _windows_privacy_status(spec.id)
        row = _capability_row(spec, status=status, detail=detail)
        row['request_mode'] = 'settings'
        row['settings_available'] = bool(settings_url)
        row['settings_url'] = settings_url
        row['settings_guide'] = False
        row['can_request'] = False
        row['identity_role'] = 'host_session'
        row['identity_scope'] = 'host_session'
        row['identity_bundle_id'] = None
        row['identity_application'] = None
        row['identity'] = {'role': 'host_session', 'scope': 'host_session', 'bundle_id': None, 'application': None}
        say(row, instruction=(
            Both(f'Open Windows Settings > Privacy & security > {spec.label} and turn on access for desktop apps.',
                 f'请打开“Windows 设置 > 隐私和安全性 > {spec.label_zh}”，允许桌面应用访问。')
            if status != 'granted' else Both(f'Windows {spec.label.lower()} access is enabled.', f'Windows 已开启{spec.label_zh}权限。')
        ))
        return row
    if system == 'Linux' and spec.id in {'microphone', 'camera'}:
        status, detail = _linux_media_status(spec.id)
        row = _capability_row(spec, status=status, detail=detail)
        row['request_mode'] = 'none'
        row['settings_available'] = False
        row['settings_url'] = None
        row['settings_guide'] = False
        row['can_request'] = False
        row['identity_role'] = 'host_session'
        row['identity_scope'] = 'host_session'
        row['identity_bundle_id'] = None
        row['identity_application'] = None
        row['identity'] = {'role': 'host_session', 'scope': 'host_session', 'bundle_id': None, 'application': None}
        say(row, instruction=detail)
        return row
    return _declaration_row(spec, system)


def _mac_status(capability: str) -> dict:
    spec = capability_spec(capability)
    macos_identity = _native_identity()
    if spec.request_mode != 'native':
        return _declaration_row(spec, 'Darwin', macos_identity=macos_identity)
    probe = _native_probe()
    if probe is None:
        return _mac_row(
            capability, status='unknown',
            detail=Both('The fresh native permission check failed; authorization is unknown.', '重新检查系统权限失败，无法确定是否已授权。'),
            macos_identity=macos_identity,
        )
    if isinstance(probe.get('identity'), dict):
        macos_identity = dict(probe['identity'])
    current = probe['capabilities'].get(capability)
    if current is None:
        return _mac_row(
            capability, status='unknown', detail=Both('Native authorization is unknown.', '无法确定是否已授权。'),
            macos_identity=macos_identity,
        )
    row = _mac_row(capability, macos_identity=macos_identity, **current)
    if capability == 'screen_recording' and screen_recording_restart_required(row['status']):
        row['restart_required'] = True
        say(row, detail=Both('Screen Recording is enabled in macOS, and OpenProgram is restarting its background capture session to apply it.', 'macOS 已开启屏幕录制权限，OpenProgram 正在重启后台录制会话以使其生效。'))
    from openprogram.host.system_access.identity import observe
    return observe(row)


def _desktop_row(status: str, detail: str, instruction: str) -> dict:
    return say({
        'id': 'desktop_session', 'kind': 'host_session', 'label': 'Desktop access',
        'label_zh': '桌面访问', 'optional': True, 'category': 'desktop',
        'setup_group': 'desktop', 'subject': 'desktop_session',
        'request_mode': 'none', 'settings_available': False,
        'operations': ['desktop_session:*'], 'required_operations': ['desktop_session:*'],
        'identity_scope': 'host_session', 'identity_role': None,
        'identity_bundle_id': None, 'identity_application': None,
        'status': status, 'can_request': False,
    }, detail=detail, instruction=instruction)


def report() -> dict:
    """Return fresh advisory status for this process, not the connecting client."""
    system = platform.system()
    execution_identity = _native_identity()
    process_restart_required = False
    if system == 'Darwin':
        probe = _native_probe()
        if probe is not None and isinstance(probe.get('identity'), dict):
            execution_identity = dict(probe['identity'])
        rows = []
        for spec in capability_registry():
            current = probe['capabilities'].get(spec.id) if (
                probe is not None and spec.id in _MAC) else None
            if current is not None:
                row = _capability_row(spec, macos_identity=execution_identity, **current)
            elif spec.id in _MAC:
                row = _capability_row(
                    spec, status='unknown',
                    detail=Both('The fresh native permission check failed; authorization is unknown.', '重新检查系统权限失败，无法确定是否已授权。'),
                    macos_identity=execution_identity,
                )
            else:
                row = _declaration_row(spec, system, macos_identity=execution_identity)
            if spec.id == 'screen_recording' and screen_recording_restart_required(row['status']):
                row['restart_required'] = True
                say(row, detail=Both('Screen Recording is enabled in macOS, and OpenProgram is restarting its background capture session to apply it.', 'macOS 已开启屏幕录制权限，OpenProgram 正在重启后台录制会话以使其生效。'))
                process_restart_required = True
            if spec.id in _MAC:
                from openprogram.host.system_access.identity import observe
                row = observe(row)
            rows.append(row)
    elif system == 'Linux':
        desktop = _linux_desktop_status()
        rows = [_desktop_row(*desktop)] + [_non_darwin_capability_row(spec, system) for spec in capability_registry()]
    elif system == 'Windows':
        # Session names and administrator membership do not prove desktop access.
        desktop = _windows_desktop_status()
        rows = [_desktop_row(*desktop)] + [_non_darwin_capability_row(spec, system) for spec in capability_registry()]
    else:
        desktop = ('unsupported', Both('No desktop permission backend for this platform.', '当前系统没有桌面权限的检查方式。'),
                   Both('Use a supported browser or remote VM backend.', '请使用受支持的浏览器或远程虚拟机后端。'))
        rows = [_desktop_row(*desktop)] + [_declaration_row(spec, system) for spec in capability_registry()]
    application = ''
    if system == 'Darwin':
        if execution_identity.get('application'):
            application = str(execution_identity['application'])
        else:
            try:
                bundle = importlib.import_module('Foundation').NSBundle.mainBundle()
                application = str(bundle.objectForInfoDictionaryKey_('CFBundleName') or '')
            except Exception:
                _log.debug("bundle name lookup unavailable", exc_info=True)
    return {
        'schema': SYSTEM_ACCESS_SCHEMA,
        'version': SYSTEM_ACCESS_VERSION,
        'platform': system,
        'application': application,
        'host': socket.gethostname(),
        'executable': sys.executable,
        'pid': os.getpid(),
        'identity': execution_identity,
        'process_restart_required': process_restart_required,
        'checked_at': time.time(),
        'capabilities': rows,
    }


# What a tool call needs of this computer's operating system. The tool that
# knows its targets sits above the host, so the runtime installs the answer
# here when it loads (``openprogram.runtime.lower_layers``): a function of the
# tool's name and arguments that returns an operation of the registry above
# (``computer_use:desktop``) or None. Without it no call needs a grant.
_operation_source: Callable[[str, dict], str | None] | None = None


def register_operation_source(source: Callable[[str, dict], str | None] | None) -> None:
    """Install what tells the operating-system access a tool call needs."""
    global _operation_source
    _operation_source = source


def _desktop_operation(tool_name: str, args: dict | None) -> str | None:
    """The registry operation a host-bound tool call needs, or None when it needs no grant."""
    if not isinstance(args, dict) or _operation_source is None:
        return None
    try:
        return _operation_source(str(tool_name), args)
    except Exception:
        # The call itself then says what is wrong with it; no wait is opened for it.
        _log.debug("system access of %s could not be told", tool_name, exc_info=True)
        return None


def required_access_state(tool_name: str, args: dict | None, found: set[str] | None = None) -> dict | None:
    """Return one registry-derived preflight result for a host-bound tool.

    ``waiting`` is recoverable by the durable system-access wait. Native
    dependency and platform failures are terminal for this operation, so they
    do not create a wait that can never become granted. Direct function calls
    and the canonical safe point consume this same result.

    ``found`` is the caller's record of the operations whose grants a probe
    has already found. A probe starts a fresh process (about 0.4 s), so a
    turn keeps one record and probes before its first desktop step only,
    not before each. A grant goes away only when the user withdraws it in
    System Settings; the desktop backend then fails the step and names the
    setting, and the next turn probes again.
    """
    operation = _desktop_operation(tool_name, args)
    if operation is None:
        return None
    if found is not None and operation in found:
        return {'state': 'ready', 'capabilities': [], 'required_capabilities': []}
    snapshot = report()
    if snapshot.get('platform') != 'Darwin':
        return None
    required_ids = {
        spec.id for spec in capability_registry()
        if operation in spec.operations
    }
    capabilities = [dict(row) for row in snapshot.get('capabilities', ())
                    if isinstance(row, dict) and row.get('id') in required_ids]
    if not capabilities or all(
        row.get('status') == 'granted' and not row.get('restart_required')
        for row in capabilities
    ):
        if found is not None:
            found.add(operation)
        return {'state': 'ready', 'capabilities': capabilities, 'required_capabilities': []}
    terminal = [row for row in capabilities
                if row.get('status') in {'unsupported', 'unavailable'}]
    if terminal:
        return {
            'state': 'infeasible',
            'reason_code': 'system_access_unavailable',
            'capabilities': capabilities,
            'required_capabilities': [str(row['id']) for row in terminal],
            'detail': 'The desktop access backend is unavailable on this execution host.',
        }
    return {
        'state': 'waiting',
        'reason_code': 'system_access_required',
        'capabilities': capabilities,
        'required_capabilities': [
            str(row['id']) for row in capabilities
            if row.get('status') != 'granted' or row.get('restart_required')
        ],
    }


def access_manifest_for_tool(tool_name: str, args: dict | None, found: set[str] | None = None) -> dict | None:
    """Return a pre-effect durable wait manifest for local desktop GUI use.

    Default tasks select their capability before requesting desktop access.
    Explicit macOS desktop entries retain their pre-effect access boundary.
    ``found`` is a turn's record of grants already found (see
    :func:`required_access_state`).
    """
    if _desktop_operation(tool_name, args) is None:
        return None
    state = required_access_state(tool_name, args, found)
    if not state or state.get('state') != 'waiting':
        return None
    capabilities = list(state['capabilities'])
    required = list(state['required_capabilities'])
    return _desktop_access_manifest(tool_name, args, capabilities, required)


def missing_access_error(tool_name: str, args: dict | None, found: set[str] | None = None) -> str | None:
    """The tool error for a missing macOS grant in a turn nobody can answer a card in.

    It is coded as every computer-use failure is, so the model can tell the
    user which permission is missing and where to grant it.
    """
    if _desktop_operation(tool_name, args) is None:
        return None
    state = required_access_state(tool_name, args, found)
    if not state or state.get('state') != 'waiting':
        return None
    required = set(state['required_capabilities'])
    rows = [row for row in state['capabilities'] if row.get('id') in required]
    ungranted = [row for row in rows if row.get('status') != 'granted']
    restart_only = [
        row for row in rows
        if row.get('status') == 'granted' and row.get('restart_required')
    ]
    parts: list[str] = []
    if ungranted:
        parts.append(
            'macOS has not granted OpenProgram '
            + ', '.join(str(row['label']) for row in ungranted) + '. '
            + ' '.join(str(row['instruction']) for row in ungranted)
        )
    if restart_only:
        parts.append(' '.join(
            str(row.get('detail') or f"Restart OpenProgram to apply {row['label']} permission.")
            for row in restart_only
        ))
    return 'PERMISSION_MISSING: ' + ' '.join(parts)


def _desktop_access_manifest(tool_name, args, capabilities, required):
    return {
        'kind': 'system_access',
        'required_capabilities': required,
        'capabilities': capabilities,
        'prompt': 'Desktop access is required before this step can run.',
        'options': [], 'multi': False, 'allow_custom': False,
        'detail': 'Authorize the required capabilities on the execution computer, then return to OpenProgram.',
        'schema': {}, 'questions': [], 'timeout': None,
        'request_metadata': {
            'tool': str(tool_name), 'args': dict(args),
            'required_capabilities': required,
            'capabilities': capabilities,
            'source': 'system_access',
        },
        'policy_snapshot': {
            'version': 1, 'kind': 'system_access', 'on_grant': 'continue',
        },
    }


def _cleanup_retired_runtime_tcc(bundle_id: str) -> None:
    """Clear duplicate pre-1.9 runtime-helper TCC entries on macOS once per process."""
    if platform.system() != 'Darwin':
        return
    retired = _RETIRED_RUNTIME_BUNDLES.get(bundle_id)
    if not retired or bundle_id in _CLEANED_RETIRED_BUNDLES:
        return
    _CLEANED_RETIRED_BUNDLES.add(bundle_id)
    try:
        subprocess.run(
            ['/usr/bin/tccutil', 'reset', 'All', retired],
            capture_output=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        _log.debug('retired runtime TCC cleanup failed for %s', retired, exc_info=True)


def _register_in_settings_list(capability: str) -> None:
    """Register the desktop app in a macOS System Settings privacy list before opening it."""
    if platform.system() != 'Darwin':
        return
    spec = capability_spec(capability)
    if not spec.settings_list:
        return
    try:
        bundle_id = str(_native_identity().get('bundle_id') or '')
    except Exception:
        bundle_id = ''
    if bundle_id:
        _cleanup_retired_runtime_tcc(bundle_id)
    try:
        _native_probe(request_capability=capability, timeout=10.0)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        _log.debug('native list registration failed for %s', capability, exc_info=True)


def _open_settings(capability: str, *, settings_url: str | None = None) -> bool:
    """Open only the fixed native page after an explicit user setup action."""
    spec = capability_spec(capability)
    system = platform.system()
    if system == 'Windows':
        url = settings_url or _WINDOWS_CONSENT_KEYS.get(spec.id, ('', None))[1]
        if url and url.startswith('ms-settings:') and hasattr(os, 'startfile'):
            try:
                os.startfile(url)  # type: ignore[attr-defined]
                return True
            except OSError:
                return False
        return False
    if system != 'Darwin' or not spec.settings_pane:
        return False
    try:
        appkit = importlib.import_module('AppKit')
        foundation = importlib.import_module('Foundation')
        url = foundation.NSURL.URLWithString_('x-apple.systempreferences:com.apple.preference.security?' + spec.settings_pane)
        return bool(appkit.NSWorkspace.sharedWorkspace().openURL_(url))
    except Exception:
        return False


def request_access(capability: str, *, open_settings: bool = False) -> dict:
    """Explicit local-user setup only; never call from a probe or a model tool."""
    spec = capability_spec(capability)
    system = platform.system()
    if system == 'Windows' and open_settings:
        row = _non_darwin_capability_row(spec, system)
        url = row.get('settings_url')
        if url:
            row['settings_opened'] = _open_settings(capability, settings_url=url)
        else:
            row['settings_opened'] = False
        return row
    if system != 'Darwin':
        raise ValueError(Both('No native permission request for this capability on this platform.', '当前系统不支持请求这项权限。'))
    if spec.request_mode != 'native':
        result = _declaration_row(spec, 'Darwin', macos_identity=_native_identity())
        if open_settings and spec.settings_pane:
            result['settings_opened'] = _open_settings(capability)
        return result
    if not _REQUEST_LOCK.acquire(blocking=False):
        raise RuntimeError(Both('A system permission request is already in progress.', '正在进行另一个系统权限请求。'))
    try:
        before = _mac_status(capability)
        if before['status'] == 'granted':
            if capability == 'screen_recording' and before.get('restart_required'):
                schedule_worker_restart_for_permission()
            return before
        if open_settings:
            result = _mac_status(capability)
            if spec.settings_list and result.get('status') in {'not_granted', 'unknown'}:
                # The pane opens with the drag guide pinned to it (guide.py).
                from openprogram.host.system_access import guide
                result['guide_started'] = guide.start_after_check([capability])
                result['settings_opened'] = bool(result['guide_started'])
                if not result['guide_started']:
                    _register_in_settings_list(capability)
                    result['settings_opened'] = _open_settings(capability)
                return result
            result['settings_opened'] = _open_settings(capability)
            return result
        if not before['can_request']:
            return before
        from openprogram.host.system_access.identity import prepare_request
        prepare_request(before)
        requested = _native_probe(request_capability=capability, timeout=_NATIVE_REQUEST_TIMEOUT)
        if requested is None:
            return _mac_row(capability, status='unknown', detail=Both('Native authorization request did not complete; authorization was not confirmed.', '系统授权请求没有完成，未确认授权。'))
        after = _mac_status(capability)
        return after
    finally:
        _REQUEST_LOCK.release()


def setup_all_access() -> dict:
    """Run the explicit first-run setup for every native runtime capability.

    The caller must be the local owner and must have initiated the action from
    the visible settings UI.  macOS still owns the final decision for each
    privacy category; this function only requests the registered capabilities
    through the one desktop App identity and returns one consolidated report.
    A capability granted by a switch in a System Settings list has no dialog:
    its pane opens with the drag guide, Accessibility before Screen Recording,
    so any Quit & Reopen prompt happens at the very end.
    """
    system = platform.system()
    if system != 'Darwin':
        snapshot = report()
        if system == 'Windows':
            opened = []
            for row in snapshot['capabilities']:
                if row.get('status') == 'not_granted' and row.get('settings_url'):
                    if _open_settings(str(row['id']), settings_url=str(row['settings_url'])):
                        opened.append(row['id'])
                    break
            remaining = [row['id'] for row in snapshot['capabilities']
                         if row.get('status') in {'not_granted', 'unavailable'}]
            return {
                'status': 'granted' if not remaining else 'partial',
                'requested_capabilities': opened,
                'remaining_capabilities': remaining,
                'capabilities': snapshot['capabilities'],
            }
        return {
            'status': 'unsupported', 'requested_capabilities': [],
            'remaining_capabilities': [row['id'] for row in snapshot['capabilities']
                                       if row.get('status') != 'granted'],
            'capabilities': snapshot['capabilities'],
        }
    requested = []
    guided = []
    errors = []
    for spec in capability_registry():
        if spec.request_mode != 'native':
            continue
        requested.append(spec.id)
        if spec.settings_list:
            guided.append(spec.id)
            continue
        try:
            request_access(spec.id)
        except (RuntimeError, ValueError) as exc:
            errors.append({'id': spec.id, 'error': str(exc)})
    snapshot = report()
    remaining = [row['id'] for row in snapshot['capabilities']
                 if row.get('id') in requested and row.get('status') != 'granted']
    from openprogram.host.system_access import guide
    missing = {row['id'] for row in snapshot['capabilities']
               if row.get('status') in {'not_granted', 'unknown'}}
    ordered_guided = ordered_setup_capabilities(
        capability for capability in guided if capability in missing
    )
    guide_started = guide.start_after_check(ordered_guided)
    return {
        'status': 'granted' if not remaining and not errors else 'partial',
        'requested_capabilities': requested,
        'remaining_capabilities': remaining,
        'guide_started': guide_started,
        'errors': errors,
        'capabilities': snapshot['capabilities'],
    }


_STATUS_ZH = {'granted': '已授权', 'not_granted': '未授权', 'unknown': '未知', 'unavailable': '不可用', 'unsupported': '不支持'}


def doctor_rows() -> list[dict]:
    """Optional capability advice never blocks installation or upgrades."""
    snapshot = report()
    return [{'id': 'system_access:' + row['id'], 'ok': True,
             'label': tr(row['label'], row['label_zh']), 'status': row['status'], 'optional': True,
             'detail': tr(f"{row['status']}: ", f"{_STATUS_ZH.get(row['status'], row['status'])}：") + read(row, 'detail') +
                       ('' if row['status'] == 'granted' or not row['instruction'] else ' ' + read(row, 'instruction'))}
            for row in snapshot['capabilities']]
