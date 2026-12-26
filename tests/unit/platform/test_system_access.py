import sys
from types import SimpleNamespace

import pytest

from openprogram.host import system_access


def test_native_executor_prefers_named_runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    helper = tmp_path / 'OpenProgram'
    helper.write_text('runtime')
    monkeypatch.setattr('openprogram.host.worker.process.worker_executable', lambda: str(helper))
    assert system_access._native_executor() == str(helper.resolve())


@pytest.mark.parametrize('capability,style', [
    ('calendar', 'eventkit_events'),
    ('reminders', 'eventkit_reminders'),
    ('microphone', 'avfoundation_audio'),
    ('camera', 'avfoundation_video'),
])
def test_native_request_styles_use_explicit_completion_callbacks(capability, style):
    callbacks = []

    class Store:
        @classmethod
        def authorizationStatusForEntityType_(cls, entity):
            return 0

        def requestFullAccessToEventsWithCompletion_(self, callback):
            callbacks.append(('calendar', callback)); callback(True, None)

        def requestFullAccessToRemindersWithCompletion_(self, callback):
            callbacks.append(('reminders', callback)); callback(True, None)

        def requestAccessToEntityType_completion_(self, entity, callback):
            callbacks.append(('legacy', callback)); callback(True, None)

        @classmethod
        def alloc(cls):
            return cls()

        def init(self):
            return self

    class Device:
        @classmethod
        def authorizationStatusForMediaType_(cls, media):
            return 0

        @classmethod
        def requestAccessForMediaType_completionHandler_(cls, media, callback):
            callbacks.append((media, callback)); callback(True)

    native = SimpleNamespace(
        EKEntityTypeEvent=0, EKEntityTypeReminder=1, EKEventStore=Store,
        AVMediaTypeAudio='audio', AVMediaTypeVideo='video', AVCaptureDevice=Device,
    )
    spec = system_access.capability_spec(capability)
    assert spec.request_style == style
    system_access._native_request(spec, native)
    assert callbacks


def test_macos_checks_both_and_does_not_prompt(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_native_probe', lambda: {
        'identity': {'executable': sys.executable},
        'capabilities': {
            'screen_recording': {'status': 'not_granted', 'detail': 'fresh'},
            'accessibility': {'status': 'granted', 'detail': 'fresh'},
        },
    })
    report = system_access.report()
    rows = {row['id']: row for row in report['capabilities']}
    assert rows['screen_recording']['status'] == 'not_granted'
    assert rows['accessibility']['status'] == 'granted'


def test_granted_request_is_noop(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_open_settings', lambda cap: (_ for _ in ()).throw(AssertionError('must not open settings')))
    monkeypatch.setattr(system_access, '_native_probe', lambda request_capability=None: {
        'identity': {'executable': sys.executable},
        'capabilities': {
            'screen_recording': {'status': 'granted', 'detail': 'fresh'},
            'accessibility': {'status': 'granted', 'detail': 'fresh'},
        },
    })
    assert system_access.request_access('screen_recording')['status'] == 'granted'


def test_linux_is_not_granted_from_display(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Linux')
    monkeypatch.delenv('DISPLAY', raising=False)
    monkeypatch.delenv('WAYLAND_DISPLAY', raising=False)
    assert system_access.report()['capabilities'][0]['status'] == 'unavailable'
    monkeypatch.setenv('DISPLAY', ':0')
    monkeypatch.setattr(system_access.shutil, 'which', lambda name: None)
    monkeypatch.setattr(system_access.importlib.util, 'find_spec', lambda name: None)
    row = system_access.report()['capabilities'][0]
    assert row['status'] == 'unavailable'
    assert 'xdotool' in row['detail']
    monkeypatch.setattr(system_access.shutil, 'which', lambda name: f'/usr/bin/{name}')
    monkeypatch.setattr(system_access.importlib.util, 'find_spec', lambda name: object())
    assert system_access.report()['capabilities'][0]['status'] == 'granted'
    monkeypatch.setenv('WAYLAND_DISPLAY', 'wayland-0')
    assert system_access.report()['capabilities'][0]['status'] == 'unsupported'


def test_probe_failure_is_not_denial(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_native_probe', lambda: None)
    assert system_access.report()['capabilities'][0]['status'] == 'unknown'


def test_optional_access_does_not_block_installation(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Linux')
    monkeypatch.delenv('DISPLAY', raising=False)
    monkeypatch.delenv('WAYLAND_DISPLAY', raising=False)
    assert all(row['ok'] and row['optional'] for row in system_access.doctor_rows())


def test_windows_never_assumes_administrator_means_access(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(system_access, '_windows_desktop_status', lambda: ('unknown', 'The desktop did not answer.', ''))
    row = system_access.report()['capabilities'][0]
    assert row['status'] == 'unknown'
    assert not row['can_request']


def test_explicit_request_only_prompts_missing_capability(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    calls = []
    opened = []
    monkeypatch.setattr(system_access, '_open_settings', lambda cap: opened.append(cap) or True)
    def probe(request_capability=None, **kwargs):
        calls.append(request_capability)
        status = 'not_granted'
        return {
            'identity': {'executable': sys.executable},
            'capabilities': {
                'screen_recording': {'status': status, 'detail': 'fresh'},
                'accessibility': {'status': status, 'detail': 'fresh'},
            },
        }
    monkeypatch.setattr(system_access, '_native_probe', probe)
    row = system_access.request_access('accessibility')
    assert calls == [None, 'accessibility', None]
    assert opened == []
    assert 'settings_opened' not in row
    assert row['status'] == 'not_granted'
    # A list capability's pane opens with the drag guide, which opens it.
    row = system_access.request_access('accessibility', open_settings=True)
    assert opened == []
    assert row['guide_started'] == ['accessibility']
    assert row['settings_opened']


def test_request_timeout_or_failure_is_unknown(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_native_probe', lambda request_capability=None, **kwargs: None)
    row = system_access.request_access('accessibility')
    assert row['status'] == 'unknown'
    assert row['detail']

def test_open_settings_skips_native_request(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    calls = []
    monkeypatch.setattr(system_access, '_open_settings', lambda cap: calls.append(cap) or True)
    monkeypatch.setattr(system_access, '_native_probe', lambda *args, **kwargs: {'identity': {'executable': sys.executable}, 'capabilities': {'screen_recording': {'status': 'granted', 'detail': 'fresh'}, 'accessibility': {'status': 'not_granted', 'detail': 'fresh'}}})
    row = system_access.request_access('accessibility', open_settings=True)
    assert calls == []
    assert row['guide_started'] == ['accessibility']
    assert row['settings_opened'] is True


def test_unified_setup_requests_each_registered_native_capability_once(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    requested = []
    monkeypatch.setattr(system_access, 'request_access', lambda capability: requested.append(capability) or {
        'id': capability, 'status': 'granted', 'detail': 'fresh',
    })
    monkeypatch.setattr(system_access, 'report', lambda: {
        'capabilities': [
            {'id': 'screen_recording', 'status': 'granted'},
            {'id': 'accessibility', 'status': 'granted'},
        ],
    })
    result = system_access.setup_all_access()
    # List capabilities have no dialog; they go to the drag guide instead.
    assert requested == [spec.id for spec in system_access.capability_registry()
                         if spec.request_mode == 'native' and not spec.settings_list]
    assert result['requested_capabilities'] == [
        spec.id for spec in system_access.capability_registry() if spec.request_mode == 'native']
    assert result['guide_started'] == []
    assert result['status'] == 'granted'
    assert result['remaining_capabilities'] == []


@pytest.mark.parametrize('status', ['unknown', 'unavailable'])
def test_explicit_settings_remains_available_when_probe_cannot_request(monkeypatch, status):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    calls = []
    monkeypatch.setattr(system_access, '_mac_status', lambda cap: {
        'id': cap, 'status': status, 'can_request': False,
    })
    monkeypatch.setattr(system_access, '_open_settings', lambda cap: calls.append(cap) or True)
    row = system_access.request_access('accessibility', open_settings=True)
    assert row['settings_opened'] is True
    # Unknown still guides; without the native dependencies only the pane opens.
    assert calls == ([] if status == 'unknown' else ['accessibility'])


@pytest.fixture
def targets(monkeypatch):
    """The targets of computer_use; the runtime tells the host what each call needs of the system."""
    import openprogram.runtime  # noqa: F401 - fills system_access's port
    from tests.support import screen_targets
    return screen_targets.install(monkeypatch, *screen_targets.every_kind())


def test_app_control_manifest_requires_missing_macos_capabilities(monkeypatch, targets):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_native_probe', lambda: {
        'identity': {'executable': sys.executable},
        'capabilities': {
            'screen_recording': {'status': 'not_granted', 'detail': 'fresh'},
            'accessibility': {'status': 'granted', 'detail': 'fresh'},
        },
    })

    manifest = system_access.access_manifest_for_tool(
        'computer_use', {'type': 'window', 'action': 'click', 'args': {'app': 'Notes'}}
    )

    assert manifest is not None
    assert manifest['kind'] == 'system_access'
    assert manifest['required_capabilities'] == ['screen_recording']
    assert manifest['request_metadata']['tool'] == 'computer_use'
    assert manifest['policy_snapshot']['on_grant'] == 'continue'


@pytest.mark.parametrize('status', ['unavailable', 'unsupported'])
def test_unresolvable_app_access_does_not_create_permanent_wait(monkeypatch, targets, status):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_native_probe', lambda: {
        'identity': {'executable': sys.executable},
        'capabilities': {
            'screen_recording': {'status': status, 'detail': 'unavailable'},
            'accessibility': {'status': 'granted', 'detail': 'fresh'},
        },
    })
    call = {'type': 'window', 'action': 'click', 'args': {'app': 'Notes'}}
    state = system_access.required_access_state('computer_use', call)
    assert state['state'] == 'infeasible'
    assert state['reason_code'] == 'system_access_unavailable'
    assert system_access.access_manifest_for_tool('computer_use', call) is None


def test_the_whole_screen_needs_the_desktop_grants(monkeypatch, targets):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_native_probe', lambda: {
        'identity': {'executable': sys.executable},
        'capabilities': {
            'screen_recording': {'status': 'not_granted', 'detail': 'fresh'},
            'accessibility': {'status': 'not_granted', 'detail': 'fresh'},
        },
    })
    manifest = system_access.access_manifest_for_tool(
        'computer_use', {'type': 'screen', 'action': 'click', 'args': {'x': 1, 'y': 2}})
    assert manifest['required_capabilities'] == ['screen_recording', 'accessibility']


def test_without_the_runtime_no_call_needs_a_grant(monkeypatch):
    monkeypatch.setattr(system_access, '_operation_source', None)
    assert system_access._desktop_operation('computer_use', {'type': 'window', 'action': 'click'}) is None


@pytest.mark.parametrize('args', [
    {'type': 'browser', 'action': 'get_state'},
    {'type': 'browser', 'app': 'chrome', 'action': 'click', 'args': {'x': 1, 'y': 2}},
    {'device': 'lab', 'type': 'screen', 'action': 'click', 'args': {'x': 1, 'y': 2}},
    {'type': 'window', 'action': 'list_apps'},
    {'type': 'screen', 'action': 'list_displays'},
])
def test_pages_machines_and_listing_skip_system_access_manifest(monkeypatch, targets, args):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    assert system_access.access_manifest_for_tool('computer_use', args) is None


def test_desktop_grants_found_once_are_not_probed_again_under_the_same_record(monkeypatch, targets):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    probes, accessibility = [], ['not_granted']

    def probe():
        probes.append(accessibility[0])
        return {
            'identity': {'executable': sys.executable},
            'capabilities': {
                'screen_recording': {'status': 'granted', 'detail': 'fresh'},
                'accessibility': {'status': accessibility[0], 'detail': 'fresh'},
            },
        }

    monkeypatch.setattr(system_access, '_native_probe', probe)
    monkeypatch.setattr(system_access, '_in_process_screen_recording_granted', lambda: True)
    call = {'type': 'window', 'action': 'click', 'args': {'app': 'Notes', 'element': 1}}
    found = set()

    # While a grant is missing every call probes, so the grant is seen as soon as it is given.
    assert system_access.access_manifest_for_tool('computer_use', call, found)['kind'] == 'system_access'
    assert system_access.access_manifest_for_tool('computer_use', call, found)['kind'] == 'system_access'
    assert len(probes) == 2 and not found

    accessibility[0] = 'granted'
    assert system_access.access_manifest_for_tool('computer_use', call, found) is None
    assert len(probes) == 3 and found == {'computer_use:desktop'}

    # Found: the later steps under this record start no process.
    for _ in range(3):
        assert system_access.access_manifest_for_tool('computer_use', call, found) is None
        assert system_access.required_access_state('computer_use', call, found)['state'] == 'ready'
    assert len(probes) == 3

    # Another record (the next turn) and a caller that keeps none probe for themselves.
    assert system_access.access_manifest_for_tool('computer_use', call, set()) is None
    assert system_access.access_manifest_for_tool('computer_use', call) is None
    assert len(probes) == 5


def test_required_access_state_waits_when_screen_recording_restart_required(monkeypatch, targets):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_in_process_screen_recording_granted', lambda: False)
    monkeypatch.setattr(system_access, '_native_probe', lambda: {
        'identity': {'executable': sys.executable},
        'capabilities': {
            'screen_recording': {'status': 'granted', 'detail': 'fresh'},
            'accessibility': {'status': 'granted', 'detail': 'fresh'},
        },
    })
    call = {'type': 'window', 'action': 'click', 'args': {'app': 'Notes', 'element': 1}}
    state = system_access.required_access_state('computer_use', call, set())
    assert state['state'] == 'waiting'
    assert state['reason_code'] == 'system_access_required'
    assert state['required_capabilities'] == ['screen_recording']


def test_missing_access_error_reports_restart_required_without_false_ungranted_claim(monkeypatch, targets):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_in_process_screen_recording_granted', lambda: False)
    monkeypatch.setattr(system_access, '_native_probe', lambda: {
        'identity': {'executable': sys.executable},
        'capabilities': {
            'screen_recording': {'status': 'granted', 'detail': 'fresh'},
            'accessibility': {'status': 'granted', 'detail': 'fresh'},
        },
    })
    call = {'type': 'window', 'action': 'click', 'args': {'app': 'Notes', 'element': 1}}
    text = system_access.missing_access_error('computer_use', call, set())
    assert text is not None
    assert text.startswith('PERMISSION_MISSING:')
    assert 'restarting' in text
    assert 'has not granted OpenProgram Screen recording' not in text


def test_windows_privacy_status_and_setup_rows(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(system_access, '_windows_desktop_status', lambda: (
        'granted', 'Interactive Windows desktop and UI Automation are available.', 'Desktop ready.',
    ))
    values = {
        r'Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone': 'Allow',
        r'Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone\NonPackaged': None,
        r'Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam': 'Allow',
        r'Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam\NonPackaged': 'Deny',
    }
    monkeypatch.setitem(sys.modules, 'winreg', SimpleNamespace(HKEY_CURRENT_USER=1))
    monkeypatch.setattr(system_access, '_read_winreg_value', lambda _mod, subkey: values.get(subkey))

    rep = system_access.report()
    rows = {row['id']: row for row in rep['capabilities']}
    assert rows['desktop_session']['status'] == 'granted'
    assert rows['microphone']['status'] == 'granted'
    assert rows['microphone']['request_mode'] == 'settings'
    assert rows['microphone']['settings_url'] == 'ms-settings:privacy-microphone'
    assert rows['camera']['status'] == 'not_granted'
    assert rows['camera']['settings_url'] == 'ms-settings:privacy-webcam'

    opened = []
    monkeypatch.setattr(system_access, '_open_settings', lambda cap, **kw: opened.append((cap, kw)) or True)
    cam_req = system_access.request_access('camera', open_settings=True)
    assert cam_req['settings_opened'] is True
    assert opened == [('camera', {'settings_url': 'ms-settings:privacy-webcam'})]

    setup = system_access.setup_all_access()
    assert setup['status'] == 'partial'
    assert 'camera' in setup['remaining_capabilities']


@pytest.mark.skipif(sys.platform == 'win32', reason='the device files of Linux')
def test_linux_media_status_probes(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Linux')
    monkeypatch.setenv('DISPLAY', ':0')
    monkeypatch.delenv('WAYLAND_DISPLAY', raising=False)
    monkeypatch.setattr(system_access.shutil, 'which', lambda name: None)
    monkeypatch.setattr(system_access.importlib.util, 'find_spec', lambda name: None)

    orig_is_dir = system_access.Path.is_dir
    orig_glob = system_access.Path.glob
    monkeypatch.setattr(system_access.Path, 'is_dir', lambda self: False if str(self) == '/dev/snd' else orig_is_dir(self))
    monkeypatch.setattr(system_access.Path, 'glob', lambda self, pat: [] if str(self) == '/dev' else list(orig_glob(self, pat)))

    rows = {row['id']: row for row in system_access.report()['capabilities']}
    assert rows['microphone']['status'] == 'unavailable'
    assert rows['camera']['status'] == 'unavailable'

    monkeypatch.setattr(system_access.shutil, 'which', lambda name: '/usr/bin/pactl' if name == 'pactl' else None)
    monkeypatch.setattr(system_access.Path, 'glob', lambda self, pat: [system_access.Path('/dev/video0')] if str(self) == '/dev' else [])
    rows = {row['id']: row for row in system_access.report()['capabilities']}
    assert rows['microphone']['status'] == 'granted'
    assert rows['camera']['status'] == 'granted'


def test_request_access_restarts_worker_when_screen_recording_is_granted_but_stale(monkeypatch):
    restarts = []
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_mac_status', lambda cap: {
        'id': cap, 'status': 'granted', 'restart_required': True, 'can_request': False,
    })
    monkeypatch.setattr(system_access, 'schedule_worker_restart_for_permission', lambda: restarts.append(True) or True)
    result = system_access.request_access('screen_recording', open_settings=True)
    assert result['status'] == 'granted'
    assert restarts == [True]


def test_cleanup_retired_runtime_tcc_and_list_registration(monkeypatch):
    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(system_access, '_CLEANED_RETIRED_BUNDLES', set())
    tcc_calls = []
    probe_calls = []
    monkeypatch.setattr(system_access.subprocess, 'run', lambda cmd, **kw: tcc_calls.append(cmd))
    monkeypatch.setattr(system_access, '_native_identity', lambda: {'bundle_id': 'ai.openprogram.desktop'})
    monkeypatch.setattr(system_access, '_native_probe', lambda **kw: probe_calls.append(kw))

    system_access._register_in_settings_list('screen_recording')
    system_access._register_in_settings_list('screen_recording')

    assert tcc_calls == [['/usr/bin/tccutil', 'reset', 'All', 'ai.openprogram.runtime']]
    assert probe_calls == [
        {'request_capability': 'screen_recording', 'timeout': 10.0},
        {'request_capability': 'screen_recording', 'timeout': 10.0},
    ]


def test_windows_does_not_offer_macos_steps_for_unsupported_permissions(monkeypatch):
    from openprogram.host._platform.language import speaking

    monkeypatch.setattr(system_access.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(system_access, '_windows_desktop_status', lambda: ('unknown', 'No answer.', ''))
    rows = {row['id']: row for row in system_access.report()['capabilities']}
    calendar = rows['calendar']
    assert calendar['status'] == 'unsupported'
    assert calendar['instruction'] == calendar['instruction_zh'] == ''
    assert calendar['detail'] == 'Windows has no system permission of this kind.'
    assert calendar['detail_zh'] == 'Windows 没有这项系统权限。'
    with speaking('zh'):
        doctor = next(row for row in system_access.doctor_rows() if row['id'] == 'system_access:calendar')
        assert doctor['label'] == calendar['label_zh']
        assert calendar['detail_zh'] in doctor['detail']
        assert 'Mac' not in doctor['detail']
