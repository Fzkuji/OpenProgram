"""Shared pytest configuration, fixtures, and markers for the test suite."""

from _thread import allocate_lock as _allocate_lock
from contextlib import contextmanager, redirect_stderr
from functools import cache
import os
from pathlib import Path
import sys
import threading
import time

import pytest

# Ensure the project root is on sys.path for local development
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Limits and measured times in the tests count the time in which the tests could
# run, so that a busy machine makes them slower and not wrong. Before anything
# else from tests/ is imported: tests/support/patient_tests.py compiles it. All
# three files are named, so that a change to one of them selects every test
# (scripts/testing/affected_tests.py looks at what a conftest.py imports).
from tests.support import patient_calls as _patient_calls  # noqa: E402,F401
from tests.support import patient_tests as _patient_tests  # noqa: E402
from tests.support import working_time as _working_time  # noqa: E402,F401

_patient_tests.install()
from tests.support.patient_tests import pytest_timeout_cancel_timer, pytest_timeout_set_timer  # noqa: E402,F401
from tests.support import disk_space as _disk_space  # noqa: E402
from tests.support.disk_space import (  # noqa: E402,F401
    pytest_runtest_logfinish, pytest_runtest_setup, pytest_runtest_teardown, pytest_sessionfinish,
)

# Tests that write memory cite chats from an in-memory session store.
pytest_plugins = ["tests.support.memory_chats"]

_HOST_HOME = Path.home()

# A run started from a git hook, or a shell that exported them, carries
# GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE for the real checkout; every ``git``
# a test runs in its own temporary repository would then act on the checkout
# instead (``git init`` there rewrites its config). Cleared before anything
# runs; tests/support/host_guard.py explains the rest of the guard.
from tests.support import host_guard as _host_guard  # noqa: E402

for _var in _host_guard.GIT_LOCATION_VARIABLES:
    os.environ.pop(_var, None)

# Tests that replace what the sandbox reports about WSL2 mean the only sandbox
# there is; the one that limits writing would run in its place on Windows.
# tests/component/security/test_windows_write_limit.py turns it on.
os.environ["OPENPROGRAM_WINDOWS_SANDBOX"] = "off"
# No test starts Microsoft Office: Windows starts it outside the test, and it goes on with the user's licence and settings.
os.environ["OPENPROGRAM_OFFICE_PROGRAMS"] = "off"

# Git looks for work to tidy up after every commit and fetch, in processes of its own.
os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="maintenance.auto", GIT_CONFIG_VALUE_0="false")

# shutdown() of a test's HTTP server waits until the server looks: every 0.5 s unless told otherwise.
import socketserver as _socketserver  # noqa: E402

_socketserver.BaseServer.serve_forever.__defaults__ = (0.02,)

from tests.support import executables as _executables  # noqa: E402

_executables.install()

from tests.support import patched_imports as _patched_imports  # noqa: E402

_patched_imports.install()

from tests.support import around_tests as _around_tests  # noqa: E402

_around_tests.install()

# Each process of a run imports only the test files it runs.
from tests.support import files_on_demand as _files_on_demand  # noqa: E402

# The tests start commands the way the Worker and the CLI do.
from openprogram.host._platform import process_launcher as _process_launcher  # noqa: E402

_process_launcher.install()

from tests.support import command_path as _command_path  # noqa: E402

_command_path.install()


@pytest.fixture(autouse=True)
def _real_repository_and_state_untouched(request):
    """Fail the test that changed the checkout or the person's real state.

    First autouse fixture, so its teardown runs after every other fixture's
    and also catches what they do. The audit hook already refused the
    operation; this names the test even when the code under test swallowed
    the refusal."""
    guard = _HOST_GUARD
    if guard is None:
        yield
        return
    leftover = guard.take()
    guard.current_test = request.node.nodeid
    yield
    found = leftover + guard.take()
    guard.current_test = "<between tests>"
    if found:
        pytest.fail("test isolation broken — reached the real repository or state:\n  "
                    + "\n  ".join(found), pytrace=False)


@pytest.fixture(scope="session", autouse=True)
def _real_repository_unchanged_by_this_run():
    """Backstop for child processes the audit hook cannot see: the checkout's
    config, and worktrees registered into it from this run's test home."""
    if _HOST_GUARD is None:
        yield
        return
    before = _host_guard.snapshot(_GIT_COMMON_DIR, Path(_TEST_HOME))
    yield
    problems = _host_guard.compare(before, _host_guard.snapshot(_GIT_COMMON_DIR, Path(_TEST_HOME)))
    problems += _HOST_GUARD.take()
    if problems:
        pytest.fail("test isolation broken during this run:\n  " + "\n  ".join(problems), pytrace=False)


@pytest.fixture(autouse=True)
def _scripts_of_ended_tests_are_used_again(request, tmp_path_factory):
    """Early, so that it ends after what a test started has ended."""
    yield from _executables.of_one_test(request, tmp_path_factory)


_other_computers_paths = None


@pytest.fixture(autouse=True)
def _other_computers_stay_in_their_test():
    """The computers and conversations a test adds to the shared home are in no later test's lists.

    Before every fixture that uses ``monkeypatch``, so that it ends after the
    attributes are back: one can put a store of the ended test back."""
    global _other_computers_paths
    if _other_computers_paths is None:
        from openprogram.state import paths as _other_computers_paths

    database = _other_computers_paths.get_state_dir() / "agents" / "mesh_federation.db"
    before = database.exists()
    yield
    mesh = sys.modules.get("openprogram.state.mesh_state")
    if mesh is not None and not before and database.exists():
        mesh.reset_mesh_state_store()
        for name in ("", "-wal", "-shm"):
            database.with_name(database.name + name).unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _no_language_of_an_earlier_command():
    """A command run in this process chooses the process's language; the next test begins without one."""
    yield
    language = sys.modules.get("openprogram.host._platform.language")
    if language is not None:
        language.use_for_process("")


_notification_deps = None


@pytest.fixture(autouse=True)
def _no_system_notifications(monkeypatch):
    """No test pops a real notification or leaves a report's waiting thread;
    yields the real functions for the tests of them."""
    global _notification_deps
    if _notification_deps is None:
        from types import SimpleNamespace

        from openprogram.runtime.conversation.always_on import runtime
        from openprogram.runtime.scheduler import reminders

        _notification_deps = (runtime, reminders, SimpleNamespace)

    runtime, reminders, SimpleNamespace = _notification_deps
    real = SimpleNamespace(system_notify=reminders.system_notify,
                           report_fallback=runtime._system_notification_fallback)
    monkeypatch.setattr(reminders, "system_notify", lambda *_args: True)
    monkeypatch.setattr(runtime, "_system_notification_fallback", lambda *_args: None)
    yield real


_self_update_backend = None


@pytest.fixture(autouse=True)
def _no_installed_app_of_this_machine(monkeypatch):
    """No test sees the OpenProgram App installed on the machine running it.

    A runtime outside an App bundle checks the App where it normally is
    (``/Applications/OpenProgram.app``) before a conversational update; on a
    machine with the published, Developer ID signed App there, every update
    test would be refused for the machine rather than for what it tests.
    Tests get an App path that does not exist; the tests of that check set
    their own."""
    global _self_update_backend
    if _self_update_backend is None:
        from openprogram.operations.self_update.control import backend as _self_update_backend

    monkeypatch.setattr(_self_update_backend, "_installed_app", lambda: Path(_TEST_HOME) / "Applications" / "OpenProgram.app")
    yield


_front_module = None


@pytest.fixture(autouse=True)
def _tests_leave_the_front_application_alone(monkeypatch):
    """No test reads or changes which application is in front of the person running it."""
    global _front_module
    if _front_module is None:
        from openprogram.host._platform import front as _front_module

    monkeypatch.setattr(_front_module, "desktop", lambda: None)
    yield


_system_access_guide = None


@pytest.fixture(autouse=True)
def _no_system_settings_guide(monkeypatch):
    """No test opens System Settings or the permission drag guide; a test sees
    what would have started, and gets the real starter for the tests of it."""
    global _system_access_guide
    if _system_access_guide is None:
        from openprogram.host.system_access import guide as _system_access_guide

    real = _system_access_guide._begin
    monkeypatch.setattr(_system_access_guide, "_begin", lambda capabilities: list(capabilities))
    yield real


_system_access_mod = None


@pytest.fixture(autouse=True)
def _no_host_tcc_screen_recording_leak(monkeypatch):
    """No test inherits the host terminal's macOS Screen Recording TCC token
    or leaks process-global permission restart flags into later tests."""
    global _system_access_mod
    if _system_access_mod is None:
        from openprogram.host import system_access as _system_access_mod

    real = _system_access_mod._in_process_screen_recording_granted
    monkeypatch.setattr(_system_access_mod, "_in_process_screen_recording_granted", lambda: None)
    monkeypatch.setattr(_system_access_mod, "_PROCESS_PERMISSION_RESTART_NEEDED", False)
    monkeypatch.setattr(_system_access_mod, "_WORKER_RESTART_SCHEDULED", False)
    yield real


_background_browser = None


@pytest.fixture(autouse=True)
def _no_browser_of_its_own(monkeypatch):
    """A test's turn has the browser only when the test gives it an App window, on a
    machine with a browser installed as on one without; yields the real check."""
    global _background_browser
    if _background_browser is None:
        from openprogram.host.resources import background_browser as _background_browser

    real = _background_browser.available
    monkeypatch.setattr(_background_browser, "available", lambda: False)
    yield real


@cache
def _provider_key_variables() -> frozenset[str]:
    from openprogram.models.auth.login.login_method_registry import listed_providers, provider_auth
    from openprogram.models.auth.services import SERVICES

    names = {n for p in listed_providers() for n in (provider_auth(p).env_vars or ())}
    names.update(name for service in SERVICES for name in service.env_vars)
    return frozenset(names)


@pytest.fixture(autouse=True)
def _no_provider_keys_from_the_shell(monkeypatch):
    """Keep the first-run import from copying developer keys into test profiles."""
    if os.environ.get("OPENPROGRAM_TEST_LIVE") == "1":
        yield
        return
    names = _provider_key_variables()
    for name in list(os.environ):
        if name in names or name.endswith("_API_KEY"):
            monkeypatch.delenv(name, raising=False)
    yield


_config_kept_deps = None
_CONFIG_FILE_CACHE: dict[Path, tuple[tuple[int, int, int, int] | None, bytes | None]] = {}


def _file_stat_sig(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


@contextmanager
def _configuration_kept():
    """Every test of a process reads one ``config.json`` and one default
    project unless it points the state elsewhere. What a test leaves there
    (the model used last, the default permission) would decide what a later
    test's new conversation starts with."""
    global _config_kept_deps
    if _config_kept_deps is None:
        from openprogram.host._platform.filesystem import retry_sharing_violation
        from openprogram.state.paths import get_state_dir
        from openprogram.state.store.project import project_store
        from openprogram.state.user import config

        _config_kept_deps = (retry_sharing_violation, get_state_dir, project_store, config)

    retry_sharing_violation, get_state_dir, project_store, config = _config_kept_deps
    cache = _CONFIG_FILE_CACHE

    def snapshot(path: Path) -> tuple[tuple[int, int, int, int] | None, bytes | None]:
        sig = _file_stat_sig(path)
        if sig is None:
            cache[path] = (None, None)
            return None, None
        cached = cache.get(path)
        if cached is not None and cached[0] == sig:
            return sig, cached[1]
        data = retry_sharing_violation(path.read_bytes)
        cache[path] = (sig, data)
        return sig, data

    project = get_state_dir() / "projects" / project_store.DEFAULT_PROJECT_ID / "settings.json"
    before = {path: snapshot(path) for path in (config.get_config_path(), project)}
    yield
    left = []
    for path, (before_sig, before_bytes) in before.items():
        after_sig = _file_stat_sig(path)
        if after_sig == before_sig:
            continue
        after_bytes = None if after_sig is None else retry_sharing_violation(path.read_bytes)
        if after_bytes != before_bytes:
            left.append((path, before_bytes))
        else:
            cache[path] = (after_sig, after_bytes)
    for path, before_bytes in left:
        # Windows refuses both while another thread, or a scanner, has the file open for a moment.
        if before_bytes is None:
            retry_sharing_violation(lambda path=path: path.unlink(missing_ok=True))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            retry_sharing_violation(lambda path=path, data=before_bytes: path.write_bytes(data))
        cache[path] = (_file_stat_sig(path), before_bytes)
    if left:
        config.clear_config_cache()
        project_store.clear_project_settings_cache()


@pytest.fixture(scope="module", autouse=True)
def _the_shared_configuration_ends_with_the_file():
    """What a fixture of a whole file wrote goes with that file."""
    with _configuration_kept():
        yield


@pytest.fixture(autouse=True)
def _the_shared_configuration_ends_with_the_test():
    with _configuration_kept():
        yield


@pytest.fixture(autouse=True)
def _port_and_profile_variables_end_as_they_began():
    """``openprogram web --web-port`` and ``--profile`` set ``OPENPROGRAM_WEB_PORT``
    and ``OPENPROGRAM_PROFILE`` for their own process; a test that runs them
    would hand the port or the profile to every test after it in the same
    process: a worker started there finds the port taken, and a script it
    starts reads another profile's files."""
    import os as _os

    names = ("OPENPROGRAM_WEB_PORT", "OPENPROGRAM_PROFILE")
    before = {name: _os.environ.get(name) for name in names}
    yield
    for name, value in before.items():
        if value is None:
            _os.environ.pop(name, None)
        else:
            _os.environ[name] = value


@pytest.fixture(autouse=True)
def _no_conversation_file_stays_open():
    yield
    unit_runtime = sys.modules.get("tests.support.unit_runtime")
    if unit_runtime is not None:
        unit_runtime.close_conversation_files()


_worker_lock = None


@pytest.fixture(autouse=True)
def _this_process_is_the_worker(monkeypatch):
    """Tests stand where the worker stands."""
    global _worker_lock
    if _worker_lock is None:
        from openprogram.host.worker import lock as _worker_lock

    monkeypatch.setattr(_worker_lock, "this_process_is_the_worker", lambda: True)

# ---------------------------------------------------------------------------
# Network isolation: the suite must not depend on the host's proxy setup.
# A developer shell with HTTP(S)_PROXY / a socks ALL_PROXY / a macOS
# system-level proxy would otherwise route the integration tests' localhost
# requests through the proxy (hanging them) and flip httpx's proxy-mount
# construction. Applied at import time so it precedes every client built
# during collection. Tests that exercise proxy resolution itself
# (tests/component/security/test_http_proxy.py) set their own env via monkeypatch.
#
# Live smoke tests DO need the host's real network, proxy included — run those
# as ``OPENPROGRAM_TEST_LIVE=1 pytest -m live tests/live`` to
# keep the proxy environment intact.
# ---------------------------------------------------------------------------
if os.environ.get("OPENPROGRAM_TEST_LIVE") != "1":
    for _var in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "OPENPROGRAM_PROXY_URL",
    ):
        os.environ.pop(_var, None)

    # The Utility host's jobs run in the test's own process, where what a test
    # replaced is seen; tests of the process itself start their own host
    # (tests/component/worker/test_utility_host.py).
    os.environ["OPENPROGRAM_UTILITY_HOST"] = "off"

    # Projects are made of the test's own folders, whose files take effect at
    # once. The question about a new folder's files has tests of its own
    # (tests/unit/state/test_folder_trust.py), which take this away.
    os.environ["OPENPROGRAM_TRUST_FOLDERS"] = "1"

    # The Codex adapter speaks the ChatGPT backend's WebSocket before HTTP;
    # the tests' fakes of the backend speak HTTP, and a test never reaches
    # the network. The socket's own tests turn it back on.
    os.environ["OPENPROGRAM_CODEX_WEBSOCKET"] = "0"

    # models.dev is not asked for its catalogue of models, here and in every
    # process a test starts: a new state folder has no copy of it, so the first
    # turn of each process waited up to 3 s for the network, and what a test saw
    # depended on the answer. The tests of the fetch turn it back on.
    os.environ["OPENPROGRAM_NO_CATALOGUE_FETCH"] = "1"

    # What a request keeps of the one before it (message counts, wire items,
    # digests) is worked out again and compared: a message altered in place,
    # or a wire item that is not what a fresh conversion gives, fails the test
    # that caused it (models/providers/shared/list_values.py). A test of cost
    # turns it off for itself.
    os.environ["OPENPROGRAM_CHECK_KEPT_REQUESTS"] = "1"

    # Pin urllib's OS-settings fallback (macOS System Preferences / Windows
    # registry) to env-only, both for httpx's already-imported copy and for
    # late imports.
    import urllib.request  # noqa: E402

    urllib.request.getproxies = urllib.request.getproxies_environment
    # The managed proxy resolver also reads system routes when the process
    # has only NO_PROXY; keep those platform readers isolated too.
    for _reader in ("getproxies_macosx_sysconf", "getproxies_registry"):
        if hasattr(urllib.request, _reader):
            setattr(urllib.request, _reader, dict)
    try:
        import httpx._utils as _httpx_utils  # noqa: E402

        _httpx_utils.getproxies = urllib.request.getproxies_environment
    except Exception:  # pragma: no cover - httpx always present in practice
        pass

    # A fake-IP proxy (Clash, Surge in TUN mode) answers every DNS query from
    # 198.18.0.0/15 and recovers the name when a connection reaches it. With
    # the proxy left out above, such an answer makes every public name look
    # private to the URL policy and the egress checks, and makes names that
    # exist nowhere resolve. A test never reaches the network, so a name
    # answered only from that range resolves as on a machine without such a
    # proxy: a public stand-in address, or no address for the reserved test
    # names (RFC 2606, RFC 6761). Each fake address has its own stand-in, at
    # the same offset in 93.184.0.0/15, so two names never share an address
    # (a machine named like this computer would otherwise be this computer).
    import ipaddress as _ipaddress  # noqa: E402
    import socket as _socket  # noqa: E402

    _FAKE_IP_NETWORK = _ipaddress.ip_network("198.18.0.0/15")
    _PUBLIC_STAND_INS = _ipaddress.ip_network("93.184.0.0/15")
    _RESERVED_NAMES = ("example", "invalid", "test")

    def _stand_in(address: str) -> str:
        offset = int(_ipaddress.ip_address(address)) - int(_FAKE_IP_NETWORK.network_address)
        return str(_PUBLIC_STAND_INS.network_address + offset)

    _system_getaddrinfo = _socket.getaddrinfo

    def _only_fake_ips(answers) -> bool:
        try:
            return bool(answers) and all(
                _ipaddress.ip_address(answer[4][0]) in _FAKE_IP_NETWORK for answer in answers
            )
        except ValueError:
            return False

    def _getaddrinfo_without_fake_ips(host, port, family=0, type=0, proto=0, flags=0):
        answers = _system_getaddrinfo(host, port, family, type, proto, flags)
        if not _only_fake_ips(answers):
            return answers
        name = (host.decode("idna") if isinstance(host, bytes) else str(host)).lower().rstrip(".")
        if name.rsplit(".", 1)[-1] in _RESERVED_NAMES:
            raise _socket.gaierror(_socket.EAI_NONAME, "nodename nor servname provided, or not known")
        return [
            (answer_family, answer_type, answer_proto, canonname, (_stand_in(sockaddr[0]), sockaddr[1]))
            for answer_family, answer_type, answer_proto, canonname, sockaddr in answers
        ]

    _socket.getaddrinfo = _getaddrinfo_without_fake_ips


# ---------------------------------------------------------------------------
# State isolation: the suite must never touch the developer's real
# ``~/.openprogram``.
#
# ``get_state_dir()`` resolves off ``Path.home()``, so a test that builds a
# SessionStore, writes config, or starts a worker lands in the live data
# directory. That is not merely untidy: ``SessionStore._startup_cleanup``
# runs on every index load, rewrites ``index.json`` and moves directories it
# judges shells into ``.quarantine``, so an unisolated run alters real
# conversations.
#
# Redirecting HOME here — at import time, before any test module resolves a
# path — puts every default-profile lookup under a per-run temp dir.
# Individual tests that want their own scratch state still pass ``tmp_path``;
# this is the floor, not a replacement.
#
# Opt out with OPENPROGRAM_TEST_REAL_HOME=1 when a test genuinely needs the
# developer's own state (nothing in-tree does today).
# ---------------------------------------------------------------------------
if os.environ.get("OPENPROGRAM_TEST_REAL_HOME") != "1":
    import tempfile  # noqa: E402

    # The home is removed when this process exits normally. One that ends
    # without running its exit handlers (a hung test's os._exit, a killed
    # xdist worker) cannot, so the name carries the pid and the next run
    # removes every home whose process is gone.
    import shutil  # noqa: E402

    def _process_alive(pid: int) -> bool:
        # openprogram is not imported before HOME moves. Windows has no
        # signal-free probe without it, so its homes are left alone.
        if sys.platform == "win32":
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    _TEST_HOME_PREFIX = "openprogram-test-home-"
    if "PYTEST_XDIST_WORKER" not in os.environ:
        with os.scandir(tempfile.gettempdir()) as _entries:
            for _entry in _entries:
                if _entry.name.startswith(_TEST_HOME_PREFIX):
                    _owner = _entry.name[len(_TEST_HOME_PREFIX):].split("-", 1)[0]
                    if _owner.isdigit() and int(_owner) != os.getpid() and not _process_alive(int(_owner)):
                        shutil.rmtree(_entry.path, ignore_errors=True)
    if sys.platform != "win32" and "PYTEST_XDIST_WORKER" not in os.environ:
        _disk_space.remove_folders_of_ended_runs(
            Path(os.environ.get("PYTEST_DEBUG_TEMPROOT") or tempfile.gettempdir()))
    _TEST_HOME_MANAGER = tempfile.TemporaryDirectory(
        prefix=f"{_TEST_HOME_PREFIX}{os.getpid()}-", ignore_cleanup_errors=True,
    )
    _TEST_HOME = _TEST_HOME_MANAGER.name
    os.environ["HOME"] = _TEST_HOME
    os.environ["USERPROFILE"] = _TEST_HOME
    Path(_TEST_HOME).mkdir(parents=True, exist_ok=True)
    # A new repository gets the folders of Git's own template and not its fourteen sample hooks.
    for _folder in ("hooks", "info"):
        Path(_TEST_HOME, "git-template", _folder).mkdir(parents=True)
    os.environ["GIT_TEMPLATE_DIR"] = os.path.join(_TEST_HOME, "git-template")
    # Claude Code's and Codex's homes follow HOME too, so a Worker started in
    # a test reads no real sessions (models/usage/harnesses).
    os.environ.pop("CLAUDE_CONFIG_DIR", None)
    os.environ.pop("CODEX_HOME", None)
    # Other programs' settings, sign-ins and caches follow HOME where these
    # are unset, as on most machines.
    for _name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        os.environ.pop(_name, None)

    _PERSONS_FOLDERS = [_HOST_HOME]
    if sys.platform == "win32":
        # The settings and sign-ins of other programs live in the folders
        # these name. uv, pip and npm keep their downloads there too: a test
        # that installs offline or starts uv's Python reads those, so each
        # keeps the folder it uses on this machine.
        _roaming, _local = (Path(os.environ.get(_name) or _HOST_HOME / "AppData" / _kind)
                            for _name, _kind in (("APPDATA", "Roaming"), ("LOCALAPPDATA", "Local")))
        _PERSONS_FOLDERS += [_roaming, _local]
        # Windows PowerShell reads its home from these two.
        os.environ["HOMEDRIVE"], os.environ["HOMEPATH"] = os.path.splitdrive(_TEST_HOME)
        for _name, _folder in (
            ("UV_CACHE_DIR", _local / "uv" / "cache"),
            ("UV_PYTHON_INSTALL_DIR", _roaming / "uv" / "python"),
            ("PIP_CACHE_DIR", _local / "pip" / "cache"),
            ("npm_config_cache", _local / "npm-cache"),
            ("PLAYWRIGHT_BROWSERS_PATH", _local / "ms-playwright"),
        ):
            if _name not in os.environ and _folder.is_dir():
                os.environ[_name] = str(_folder)
        for _name, _kind in (("APPDATA", "Roaming"), ("LOCALAPPDATA", "Local")):
            _folder = Path(_TEST_HOME, "AppData", _kind)
            _folder.mkdir(parents=True)
            os.environ[_name] = str(_folder)
    else:
        for _name in ("APPDATA", "LOCALAPPDATA"):
            os.environ.pop(_name, None)

    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        cache_root = None
        if sys.platform == "darwin":
            cache_root = _HOST_HOME / "Library/Caches/ms-playwright"
        elif sys.platform.startswith("linux"):
            cache_root = _HOST_HOME / ".cache/ms-playwright"
        if cache_root is not None and cache_root.is_dir():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cache_root)
else:
    _TEST_HOME = str(_HOST_HOME)
    _PERSONS_FOLDERS = None

# Every process of the run (each xdist worker imports this file) and every
# Python process it starts refuses changes to the checkout's .git and, unless
# the run opted into the real home, below the person's folders. These stay
# writable there: the temporary folder, the checkout, and the caches a package
# manager or a browser download shares with the machine.
# See tests/support/host_guard.py.
_REPO_TOPS, _GIT_COMMON_DIR = _host_guard.repository_of(ROOT)
if _PERSONS_FOLDERS is None:
    _HOST_GUARD = _host_guard.Guard(
        _REPO_TOPS, _GIT_COMMON_DIR, _host_guard.Folders([_GIT_COMMON_DIR]), real_home=True)
else:
    _HOST_GUARD = _host_guard.Guard(_REPO_TOPS, _GIT_COMMON_DIR, _host_guard.persons_folders(
        [_GIT_COMMON_DIR, *_PERSONS_FOLDERS],
        allowed=[tempfile.gettempdir(), _TEST_HOME, ROOT, *_REPO_TOPS, sys.pycache_prefix,
                 *(os.environ.get(_name) for _name in (
                     "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "PIP_CACHE_DIR", "npm_config_cache",
                     "PLAYWRIGHT_BROWSERS_PATH",
                     "OPENPROGRAM_TEST_RECORD"))]))  # the results the gate reads, beside its worktree
    _HOST_GUARD.hand_down(Path(_TEST_HOME, ".real-folders"))
_host_guard.install(_HOST_GUARD)


def pytest_configure(config):
    """The folders the person named for this run on its command line are its own."""
    _files_on_demand.pytest_configure(config)
    if getattr(config.option, "capture", None) in ("sys", "tee-sys"):
        # Global Python-only capture is in effect even during collection.
        with redirect_stderr(sys.__stderr__):
            import mcp.client.stdio  # noqa: F401
    for _option in ("basetemp", "xmlpath"):
        if _path := getattr(config.option, _option, None):
            _HOST_GUARD.allow(_path)


@pytest.hookimpl(tryfirst=True)
def pytest_fixture_setup(fixturedef):
    # The MCP SDK binds stderr as the default for every child it starts.
    # Import it before a capture fixture replaces stderr with a buffer or a
    # file that will close at teardown. Other workers need no extra imports.
    if fixturedef.argname in ("capsys", "capteesys", "capsysbinary", "capfd", "capfdbinary") and "mcp.client.stdio" not in sys.modules:
        import mcp.client.stdio  # noqa: F401


@pytest.fixture
def allow_writes_below():
    """Let the run write below a folder the test itself made, which it names.

    Only for a folder another program places, such as one ``mktemp`` makes in
    Git Bash: its ``/tmp`` is the account's temporary folder even in a run
    whose ``TEMP`` names another one.
    """
    return _HOST_GUARD.allow


# ---------------------------------------------------------------------------
# Shipped-tool registry safety net
# ---------------------------------------------------------------------------
#
# The tool registry is process-global and populated once, at import, by the
# @function side-effect imports in openprogram.programs.tools. Several tests
# legitimately clear / rebuild / channel-filter the registry to exercise it in
# isolation; if any of them leaks (restores an incomplete snapshot, drops a
# tool, or leaves a channel blacklist behind), every *later* test sees a
# registry that's missing shipped tools. Because pytest's file collection order
# is alphabetical and platform-stable, such a leak can bite on CI (Linux) while
# staying dormant locally (macOS) — e.g. the send_message tool going missing
# from test_session_config_tools_intent only under the CI ordering.
#
# This autouse fixture snapshots the fully-loaded shipped registry ONCE at
# session start and, before every test, re-inserts any shipped tool a previous
# test leaked away — without touching ad-hoc tools a test adds on purpose. It's
# a belt-and-suspenders guard: individual tests should still clean up after
# themselves, but no single leak can cascade into unrelated failures.


# Capture the pristine shipped registry at conftest import time — i.e. before
# any test (and any test's registry-clearing fixture) has run — so the snapshot
# is guaranteed complete. A lazily-built session fixture could otherwise be
# instantiated inside a test that had already cleared the registry.
def _capture_shipped_registry():
    import openprogram.programs  # noqa: F401  (import side-effect: registers tools)
    from openprogram.programs._host.runtime import snapshot_registry

    return snapshot_registry()


_SHIPPED_REGISTRY = _capture_shipped_registry()


_ON_WINDOWS = sys.platform == "win32"  # before a test gives itself another platform


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    """Treat WinError 1314 as a missing test-host capability.

    File symlinks require Developer Mode or a privileged account on Windows.
    Product tests that exercise symlink handling should still run whenever the
    host permits creation, without making that OS setting a suite prerequisite.
    Patch only during the test call: pytest itself creates best-effort temp-dir
    symlinks while setting up ``tmp_path`` and already handles that failure.
    """
    if not _ON_WINDOWS:
        yield
        return

    original = Path.symlink_to

    def symlink_to(self, target, target_is_directory=False):
        try:
            return original(
                self,
                target,
                target_is_directory=target_is_directory,
            )
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows account cannot create symbolic links")
            raise

    Path.symlink_to = symlink_to
    try:
        yield
    finally:
        Path.symlink_to = original


_programs_runtime = None


@pytest.fixture(autouse=True)
def _restore_shipped_tools():
    global _programs_runtime
    if _programs_runtime is None:
        from openprogram.programs._host import runtime as _programs_runtime

    _R = _programs_runtime
    # A look at all tools in one step each; one by one only when something differs.
    snap = _SHIPPED_REGISTRY
    shipped = snap["registry"]
    # Re-insert any shipped tool that's gone missing, and re-establish its
    # toolset membership / exposure. Leave everything else (ad-hoc tools a
    # test added, unrelated state) untouched so we don't fight intentional
    # per-test setups.
    if not shipped.keys() <= _R._registry.keys():
        for name in shipped.keys() - _R._registry.keys():
            _R._registry[name] = shipped[name]
    if not snap["toolset_membership"].items() <= _R._toolset_membership.items():
        for name, sets in snap["toolset_membership"].items():
            _R._toolset_membership.setdefault(name, set()).update(sets)
    # Exposure: a shipped tool must not be left flagged internal-only by a
    # leak. Clear the opt-out for shipped tools that shipped as exposed.
    if _R._unexposed:
        _R._unexposed.difference_update(shipped.keys() - snap["unexposed"])
    # Channel blacklist: a leaked unsafe_in entry would hide a shipped tool
    # from a whole transport. Reset shipped tools' channel sets to what they
    # shipped with.
    shipped_channels, channels = snap["unsafe_in_channel"], _R._unsafe_in_channel
    if not shipped_channels.items() <= channels.items():
        channels.update((name, set(sets)) for name, sets in shipped_channels.items())
    if channels and len(channels) > len(shipped_channels):
        for name in (channels.keys() - shipped_channels.keys()) & shipped.keys():
            del channels[name]
    yield
    # REPL commands can shadow the callable handlers used by the Web and SDK
    # in the same worker. Let the next host load its own command registry.
    if commands := sys.modules.get("openprogram.runtime.commands.registry"):
        commands.clear_all()


@pytest.fixture(autouse=True)
def _keep_builtin_provider_flag_honest():
    """Register the built-in providers again when a test lost them.

    ``register_builtins`` records that it ran in a module flag. A test that
    swaps ``api_registry._registry`` for an empty dict and then (directly or
    through a lazy import) triggers the built-in registration fills the
    swapped dict and sets the flag; once monkeypatch restores the real
    registry, the flag still says "registered" and every later caller in
    that worker process sees no built-in providers. Runs after monkeypatch
    teardown, so it sees the real registry.
    """
    yield
    initialization = sys.modules.get("openprogram.models.providers.catalog.initialization")
    if initialization is None or initialization._state != "READY":
        return
    api_registry = sys.modules.get("openprogram.models.providers.catalog.api_registry")
    register = sys.modules.get("openprogram.models.providers.catalog.register")
    if api_registry is None or register is None:
        return
    builtin = {"anthropic-messages", "openai-responses", "openai-completions", "openai-codex"}
    if not builtin <= api_registry._registry.keys():
        # Provider runtime initialization runs once per process, so nothing
        # else would register them again: do it here.
        register._registered = False
        register.register_builtins()


@pytest.fixture(autouse=True)
def _reset_process_sandbox_policy():
    """Un-pin a process-wide sandbox policy a test left installed.

    ``install_policy_snapshot`` writes a module global on purpose: a cron
    worker and an ``Agent method`` subprocess each run one job and
    must not be widened afterwards. Under pytest every test shares that
    one process, so a test that runs the real ``_run_prompt_job`` pins a
    workspace-write policy for the whole rest of the session. Later tests
    then run their commands under a real bwrap/Seatbelt sandbox they never
    asked for — which is how CI failed on Linux while macOS stayed green.
    """
    yield
    sandbox = sys.modules.get("openprogram.host.sandbox")
    if sandbox is not None:
        sandbox._process_policy_override = sandbox._NO_PROCESS_POLICY


@pytest.fixture(autouse=True)
def _reset_browser_operation_forwarding():
    """Stop handing browser operations to a parent a test's in-process child body installed.

    An agentic subprocess routes its Page operations to the worker; under
    pytest that child body runs in the shared process, and later tests would
    see their reports vanish into the dead sink.
    """
    yield
    pages = sys.modules.get("openprogram.programs.applications.browser.pages")
    if pages is not None:
        pages.forward_operations_to_parent(None)


@pytest.fixture(autouse=True)
def _forget_learned_provider_limits():
    """Clear what the process learned about providers and conversations.

    A provider's byte cap (body_limit), a model's prefill refusal (prefill),
    the prefix Mantle serves a model at (bedrock_auth), a conversation's
    compaction failures
    (compaction.hold) and a conversation's credential (its binding) are
    kept for the process's life on purpose. Under pytest every test shares
    that process, so one test's refusals would hold another's compaction
    or fit its requests.
    """
    yield
    modules = sys.modules
    if body_limit := modules.get("openprogram.models.providers.failures.body_limit"):
        body_limit.forget()
    if prefill := modules.get("openprogram.models.providers.failures.prefill"):
        prefill.forget()
    if bedrock_auth := modules.get("openprogram.models.providers.shared.bedrock_auth"):
        bedrock_auth.forget_mantle_routes()
    if hold := modules.get("openprogram.runtime.context.compaction.hold"):
        hold.default_hold.clear()
    if compaction_fork := modules.get("openprogram.runtime.context.compaction.fork"):
        compaction_fork.forget()
    if selection := modules.get("openprogram.models.auth.selection"):
        selection.forget_bindings()
    # Agent loops without a session share "_default" within a process.
    # Keep read reuse inside a test, never across independent conversations.
    if tool_cache := modules.get("openprogram.runtime.agent.loop.tool_cache"):
        tool_cache.reset_session_tool_cache()
    _forget_request_placeholders()


def _forget_request_placeholders() -> None:
    """Previously hidden values change how a later stream restores serialized events.

    One test can use the whole lifetime of a conversation. The next test
    must not inherit its placeholders or allowances, even in the same worker.
    """
    if redaction := sys.modules.get("openprogram.models.providers.request_hygiene.redaction"):
        with redaction._lock:
            for cache in (redaction._seen, redaction._found, redaction._messages,
                          redaction._unknown, redaction._literal, redaction._recalled):
                cache.clear()
    if hidden := sys.modules.get("openprogram.state.secrets.hidden"):
        with hidden._lock:
            for cache in (hidden._private, hidden._once, hidden._missed):
                cache.clear()


_quota_deps = None


@pytest.fixture(autouse=True)
def _quota_reads_stay_in_their_test(monkeypatch):
    """No test reads a provider's quota endpoint on a background thread, and
    the quota one test observed is not held for the next."""
    global _quota_deps
    if _quota_deps is None:
        from openprogram.models.usage import quota, quota_fetchers

        _quota_deps = (quota, quota_fetchers)

    quota, quota_fetchers = _quota_deps
    monkeypatch.setattr(quota_fetchers, "_spawn", lambda work: None)
    yield
    quota.default_store.reset()
    quota.default_store.set_listener(None)
    quota.forget_accounts()
    quota_fetchers.reset_policy()


_mac_frameworks = None


@pytest.fixture(autouse=True)
def _screen_reads_as_unlocked(monkeypatch):
    """Keep the machine's lock state out of tests of the macOS desktop backend.

    The backend stops application reads and steps while the Mac's screen is
    locked. A run started before a break, or over SSH on a locked Mac,
    would otherwise fail every test that steps through the real backend.
    """
    global _mac_frameworks
    if _mac_frameworks is None:
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks as _mac_frameworks

    monkeypatch.setattr(_mac_frameworks, "_screen_locked", lambda: False)


_spawn_fanout_used = None


@pytest.fixture(autouse=True)
def _reset_spawn_fanout():
    """Clear the per-turn spawn fan-out counter between tests.

    It is keyed (session_id, turn_id), which is unique per turn in a
    real run but reused by tests that all spawn from "p1"/"a1" — without
    this, the ninth such test in a session would be refused by a counter
    the previous eight filled.
    """
    global _spawn_fanout_used
    if _spawn_fanout_used is None:
        from openprogram.programs.tools.agents.agent.agent.agent import _fanout_used as _spawn_fanout_used

    if _spawn_fanout_used:
        _spawn_fanout_used.clear()
    yield
    if _spawn_fanout_used:
        _spawn_fanout_used.clear()


@pytest.fixture(autouse=True)
def _worker_drain_latch_stays_in_its_test():
    """A test that drains or stops the Worker leaves the next one admitting turns.

    The drain and shutdown latches are process-wide; a drain test that ends
    without clearing them would make every later test in the same process
    refuse new turns (``worker_draining``) or HTTP requests (``server_draining``).
    """
    def reset() -> None:
        # Only a module a test already loaded can hold a set latch; importing
        # one here would pull the Server into every unit test.
        run_control = sys.modules.get("openprogram.runtime.conversation.run_control")
        if run_control is not None:
            run_control.reset_worker_shutdown()
        system_routes = sys.modules.get("openprogram.interfaces.server.routes.settings.system")
        if system_routes is not None:
            system_routes.reset_drain_state()

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _connected_clients_stay_in_their_test():
    """A fake client a test adds to the server's list is not counted, or sent to, by the next one."""
    yield
    server = sys.modules.get("openprogram.interfaces.server.server")
    if server is not None:
        with server._ws_lock:
            server._ws_connections.clear()


@pytest.fixture(autouse=True)
def _subprocess_entry_stays_in_its_test():
    """Tests call a function subprocess's entry point in this process."""
    yield
    worker_calls = sys.modules.get("openprogram.runtime.execution.worker_calls")
    if worker_calls is not None:
        worker_calls.use_worker_calls(None)
    questions = sys.modules.get("openprogram.runtime.agent.questions")
    if questions is not None:
        questions.send_live_questions_to_parent(None)


@pytest.fixture(autouse=True)
def _drop_tmp_rooted_session_store():
    """Forget a process-wide SessionStore a test rooted under its tmp_path.

    ``default_store()`` caches one instance for the process. A test that
    redirects ``get_state_dir`` and then reaches any code calling
    ``default_db()`` leaves that cached store pointing at a tmp directory
    which pytest deletes, so every later test in the same worker shares a
    store rooted outside the test home. Dropping it here rebuilds it from
    whatever the next test's state dir is.
    """
    yield
    session_store = sys.modules.get("openprogram.state.store.session.session_store")
    if session_store is None:
        return
    cached = session_store.shared._default_store
    if cached is None:
        return
    if "openprogram-test-home" not in str(getattr(cached, "root_path", "")):
        session_store.shared._default_store = None


@pytest.fixture(autouse=True)
def _shared_conversations_end_with_their_test():
    """Once asked for, the store of shared conversations is asked about every
    conversation: in the tests after it too."""
    yield
    collab = sys.modules.get("openprogram.state.session_collab")
    if collab is not None:
        collab.reset_session_collab_store()


@pytest.fixture(autouse=True)
def _forget_worktree_binding():
    """A tool that switches the turn to a worktree leaves the binding set on
    purpose, for the rest of that turn. A test calling such a tool directly
    has no turn to end it, so it would reach whatever test runs next here."""
    yield
    worktree_ctx = sys.modules.get("openprogram.state.worktree.context")
    if worktree_ctx is not None:
        worktree_ctx.clear_worktree()


# The home every test in this worker shares unless it points its state
# elsewhere (resolved after the redirect above).
_SHARED_HOME = Path.home().resolve()
_execution_paths = None


@pytest.fixture(autouse=True)
def _own_execution_store(tmp_path_factory, monkeypatch):
    """Each test records executions in its own database.

    The execution store otherwise lives in the worker's shared test home, so
    an execution one test leaves unfinished for session "p1" makes a later
    test on the same worker see "p1" as busy: its spawn is not admitted and
    its idle notice never goes out. Which tests share a worker depends on
    xdist's scheduling, so such a failure shows up on one platform only.

    A test that already points the state directory at its own folder keeps
    its database there; only the shared home is replaced. The replacement
    sits outside ``tmp_path`` so tests that list their own temporary
    directory do not see it. Most tests record nothing: the folder is made
    when the path is first asked for.

    The thread of an Agent turn still releases its attempt after the
    execution is recorded as over. It finds the store by the state directory
    of that moment, so in the next test it would read the previous test's
    session "p1" into the next test's tables. The test ends after it.
    """
    global _execution_paths
    if _execution_paths is None:
        from openprogram.state import paths as _execution_paths

    paths = _execution_paths
    folders: list[Path] = []
    one_at_a_time = _allocate_lock()

    def execution_db_path() -> Path:
        state = paths.get_state_dir()
        if Path(state).resolve().is_relative_to(_SHARED_HOME):
            with one_at_a_time:
                if not folders:
                    folders.append(tmp_path_factory.mktemp("executions"))
            return folders[0] / "executions.db"
        return Path(state) / "executions.db"

    monkeypatch.setattr(paths, "get_run_state_path", execution_db_path)
    yield
    _agent_threads_end()


def _agent_threads_end(wait: float = 10.0) -> None:
    """Wait for the threads of Agent turns (named in ``production_driver/activation.py``).

    One that a test left blocked is given up after ``wait`` seconds in all.
    """
    end = time.monotonic() + wait
    for thread in threading.enumerate():
        if thread.name.startswith("openprogram-agent-"):
            thread.join(max(0.0, end - time.monotonic()))


_runs_deps = None


@pytest.fixture(autouse=True)
def _runs_beside_their_messages(monkeypatch):
    """Rows of runs are written into the conversations of the test's own session store.

    A Worker has one session store, and what ends a turn changes its reply and
    its run in one transaction. A test that makes a store of each kind at two
    paths gets the same.
    """
    global _runs_deps
    if _runs_deps is None:
        from openprogram.runtime.context import session_database
        from openprogram.runtime.execution.store import run_tables
        from openprogram.runtime.execution.store.run_records import RunRecords
        from openprogram.state.store.session.session_store import SessionStore

        _runs_deps = (session_database, run_tables, RunRecords, SessionStore, RunRecords.sessions.fget)

    session_database, run_tables, RunRecords, SessionStore, own = _runs_deps

    def sessions(records):
        store = session_database.default_db()
        shared = isinstance(store, SessionStore) and store._explicit_root
        chosen = store if shared else own(records)
        before = getattr(records, "_chosen_by_test", chosen)
        records._chosen_by_test = chosen    # first: making the tables asks for the sessions as well
        if chosen is not before:
            # The test named its session store after the first run. What was read stays known: the other
            # folder is no backup put back in the place of the first (run_tables._follow).
            for held in run_tables.tables_for(records)._held.values():
                held.file = None
        return chosen

    monkeypatch.setattr(RunRecords, "sessions", property(sessions))


@pytest.fixture()
def as_owner():
    """Makes a client that reaches ``app`` as the installation's owner.

    The session routes answer only an authenticated caller, so a bare app gets
    401: the app is put behind the owner middleware, as the server does, and
    the client sends the owner's token. Helpers that are not fixtures call
    ``tests.support.owner_client.owner_client`` directly.
    """
    from tests.support.owner_client import owner_client

    return owner_client


@pytest.fixture()
def auto_reviews_by_model(monkeypatch):
    """Auto with ``tools.auto_mode_review`` = ``model``: the calls its rules do not
    settle go to a model review. The default (``rules``) makes no model call."""
    from openprogram.runtime.permissions import modes, policy

    monkeypatch.setattr(modes, "auto_review_by_model", lambda: True)
    monkeypatch.setattr(policy, "auto_review_by_model", lambda: True)
