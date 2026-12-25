"""Centralized filesystem paths for OpenProgram state.

Single source of truth so ``--profile <name>`` / ``OPENPROGRAM_PROFILE``
reroute every config / sessions / logs read to an isolated dir.

Profile resolution order (checked lazily on each call, so CLI argparse
can set the env var before any getter runs):

    1. ``OPENPROGRAM_PROFILE`` env var — wins.
    2. Default profile = writes to ``~/.openprogram/``.

Usage:

    from openprogram.state.paths import get_config_path
    cfg = json.loads(get_config_path().read_text())

Do NOT cache the returned paths in module-level constants — tests
switch profiles via env var and the ``--profile`` flag changes the
active profile after import.
"""

from __future__ import annotations

import logging
import os
import stat
import sys
from functools import lru_cache
from pathlib import Path
from typing import Optional

_log = logging.getLogger(__name__)

_ENV_PROFILE = "OPENPROGRAM_PROFILE"
# An exported application (interfaces/standalone) keeps all of its state
# in one folder of its own, named by its launcher; it wins over a profile.
# Not OPENPROGRAM_STATE_DIR: that is the installer's root, which every
# installed CLI launcher exports, so reading it here moved an installed
# CLI's data and overrode --profile.
_ENV_STATE_DIR = "OPENPROGRAM_DATA_DIR"

# pytest sets this in its own process for the length of each test, and every
# child that process starts inherits it.
_ENV_UNDER_TEST = "PYTEST_CURRENT_TEST"
# A run that means to use the person's own state says so.
_ENV_TEST_REAL_HOME = "OPENPROGRAM_TEST_REAL_HOME"


class RealStateUnderTest(PermissionError):
    """A test resolved the state folder of the person's own account."""

# Canonical state dir basename: everything lives under ``~/.openprogram/``.
_CANONICAL_BASENAME = ".openprogram"


def get_active_profile() -> str | None:
    """Return the current profile name, or None for default.

    Only reads env for now; the config.json ``profile`` field is used
    as a display hint but doesn't reroute paths (you'd need the env
    var to influence imports consistently).
    """
    name = os.environ.get(_ENV_PROFILE)
    return name.strip() or None if name else None


def set_active_profile(name: str | None) -> None:
    """Pin the active profile via env var so subsequent getters see it.

    CLI entry points call this as soon as argparse resolves ``--profile``
    so every later import sees the right dir.
    """
    if not name:
        os.environ.pop(_ENV_PROFILE, None)
    else:
        os.environ[_ENV_PROFILE] = name


#: Everything of the environment the state folder depends on: ``Path.home`` reads the last ones.
_ENV_READ = (_ENV_UNDER_TEST, _ENV_STATE_DIR, _ENV_PROFILE,
             *(("USERPROFILE", "HOMEDRIVE", "HOMEPATH") if sys.platform == "win32" else ("HOME",)))
_state_dir_known: tuple[list[str | None], Path] | None = None


def get_state_dir() -> Path:
    """Root dir for all per-profile state (config + sessions + logs + ...).

    Canonical location is ``~/.openprogram/`` (or
    ``~/.openprogram-<profile>/`` under a named profile). A turn asks several
    hundred times, so the folder is worked out once for what the environment
    says; under a test every time, since tests replace more than that.
    """
    global _state_dir_known
    environment = [os.environ.get(name) for name in _ENV_READ]
    known = _state_dir_known
    if known is not None and known[0] == environment:
        return known[1]
    canonical = _state_dir()
    if not environment[0] and canonical in _root_mode_checked:
        _state_dir_known = environment, canonical
    return canonical


def _state_dir() -> Path:
    explicit = os.environ.get(_ENV_STATE_DIR)
    if explicit:
        canonical = Path(explicit).expanduser()
        _refuse_real_state_under_test(canonical)
        _restrict_profile_root_once(canonical)
        return canonical
    profile = get_active_profile()
    if profile:
        canonical = Path.home() / f"{_CANONICAL_BASENAME}-{profile}"
    else:
        canonical = Path.home() / _CANONICAL_BASENAME
    _refuse_real_state_under_test(canonical)
    # Every path in this module funnels through here, so this is the one
    # place that can promise the profile root is owner-only however it
    # came to exist — including the directories created before the
    # promise existed. Guarded by a process-level flag so the common
    # case is a single boolean test, not a stat per path lookup.
    _restrict_profile_root_once(canonical)
    return canonical


_account_home_cache: list[Optional[str]] = []


def _account_home() -> Optional[str]:
    """The home folder of the account, whatever ``HOME`` says now."""
    if _account_home_cache:
        return _account_home_cache[0]
    home: Optional[str] = None
    try:
        if sys.platform == "win32":
            import ctypes

            buffer = ctypes.create_unicode_buffer(260)
            # CSIDL_PROFILE; read from the account, not from USERPROFILE.
            if ctypes.windll.shell32.SHGetFolderPathW(None, 40, None, 0, buffer) == 0:
                home = buffer.value or None
        else:
            import pwd

            home = pwd.getpwuid(os.getuid()).pw_dir or None
    except Exception:
        home = None
    if home:
        home = os.path.realpath(home)
        # Only an answer is kept. A lookup that failed once (the account
        # database unreadable for a moment) is asked again; kept, it left
        # the process without its account home for good, and with it the
        # check that keeps a test out of the real state folder.
        _account_home_cache.append(home)
    return home


def _is_openprogram_repo_test() -> bool:
    """Return True when ``PYTEST_CURRENT_TEST`` belongs to OpenProgram's own ``tests/`` tree."""
    current = os.environ.get(_ENV_UNDER_TEST, "").strip()
    if not current:
        return False
    node_file = current.split("::", 1)[0].strip()
    if not node_file:
        return False
    try:
        return _in_repo_tests(node_file, os.getcwd())
    except OSError:
        return False


@lru_cache(maxsize=8)
def _in_repo_tests(node_file: str, cwd: str) -> bool:
    """Whether the test file ``node_file``, named from ``cwd``, is one of ``tests/``.

    Kept per file and folder: under a test every path getter asks, and
    resolving the paths each time takes most of what the getter costs on
    Windows.
    """
    repo_root = Path(__file__).resolve().parents[2]
    repo_tests = (repo_root / "tests").resolve()
    if not (repo_tests / "conftest.py").is_file():
        return False
    raw_path = Path(node_file)
    resolved = (Path(cwd) / raw_path).resolve()
    if resolved.exists():
        return resolved.is_relative_to(repo_tests)
    if not raw_path.is_absolute():
        repo_candidate = (repo_root / raw_path).resolve()
        return repo_candidate.exists() and repo_candidate.is_relative_to(repo_tests)
    return False


def _refuse_real_state_under_test(canonical: Path) -> None:
    """Refuse the account's own state folder while an OpenProgram repo test runs.

    The suite's ``tests/conftest.py`` points ``HOME`` at a throwaway folder,
    but an OpenProgram repo test run without it (a scratch copy inside
    ``tests/``, ``pytest --noconftest``, a child process handed the real
    ``HOME``) would resolve ``~/.openprogram`` itself and register fake projects
    and conversations there, or use the instance running from it. External
    SDK projects running ``pytest`` on their own tests are not blocked.
    """
    if not os.environ.get(_ENV_UNDER_TEST) or os.environ.get(_ENV_TEST_REAL_HOME) == "1":
        return
    home = _account_home()
    if home is None:
        return
    if os.path.realpath(str(canonical.parent)) != home:
        return
    # Last, because it looks at several files and nearly every test has a home of its own.
    if not _is_openprogram_repo_test():
        return
    raise RealStateUnderTest(
        f"a test resolved the real state folder {canonical}: run it from the repository's "
        "tests/ tree, where conftest.py gives the run its own home, or point HOME at a "
        f"temporary folder ({_ENV_TEST_REAL_HOME}=1 allows the real one)")


_root_mode_checked: set[Path] = set()


def _restrict_profile_root_once(canonical: Path) -> None:
    if canonical in _root_mode_checked:
        return
    if canonical.is_dir() and _restrict_to_owner(canonical, 0o700):
        _root_mode_checked.add(canonical)


def in_state_dir(path) -> bool:
    """Whether ``path``, resolved through links, lies in the state folder."""
    return Path(path).resolve().is_relative_to(get_state_dir().resolve())


def get_config_path() -> Path:
    return get_state_dir() / "config.json"


def program_sources_path() -> Path:
    """The owner's record of installed Program directories."""
    return get_state_dir() / "program-sources.json"


def get_logs_dir() -> Path:
    return get_state_dir() / "logs"


def get_recordings_dir() -> Path:
    """Owner-private directory for managed provider recordings."""
    directory = get_state_dir() / "recordings"
    if directory.is_symlink():
        raise PermissionError(
            f"recordings directory must not be a symlink: {directory}"
        )
    from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE

    directory.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    _restrict_to_owner(directory, 0o700)
    if sys.platform != "win32" and stat.S_IMODE(directory.stat().st_mode) != 0o700:
        raise PermissionError(f"recordings directory must have mode 0700: {directory}")
    return directory


def get_usage_db_path() -> Path:
    """SQLite ledger of LLM token usage (see metering/ledger.py).

    Profile-aware like every other state path, so ``--profile`` keeps a
    separate usage history. Lives at the state-dir root rather than under
    a subdir — it's a single global file, not a per-entity tree.
    """
    return get_state_dir() / "usage.db"


def get_run_state_path() -> Path:
    """Where a profile's run state is rooted; its rows live in session logs."""
    return get_state_dir() / "run-state"


def get_user_errors_path() -> Path:
    """Bounded operational error records for the active profile."""
    return get_state_dir() / "user_errors.jsonl"


def ensure_state_dir() -> Path:
    """Create the profile root and keep it readable only by its owner.

    Everything a session ever produced lives under here — transcripts,
    memory, credentials — and the default 0755 a ``mkdir`` inherits from
    the umask hands all of it to every other account on the machine. On a
    shared host that is the whole conversation history readable by anyone
    in the ``staff`` group.

    Applied on every call rather than only at creation, because the
    directory this protects mostly already exists: an installation that
    predates this line is exactly the one that needs the mode fixed, and
    it would never be created again. ``chmod`` on the resolved directory
    only, so a symlink planted at the profile path cannot redirect the
    mode change onto something else.
    """
    d = get_state_dir()
    d.mkdir(parents=True, exist_ok=True)
    _restrict_to_owner(d, 0o700)
    return d


def _restrict_to_owner(path: Path, mode: int) -> bool:
    """Best-effort ``chmod``, skipping symlinks and foreign filesystems.

    Never raises: a state directory whose mode cannot be tightened —
    a mounted share, a read-only parent, Windows — is still a usable
    state directory, and refusing to start over it would trade a
    privacy weakness for an outage.
    """
    try:
        if path.is_symlink():
            return False
        if sys.platform != "win32" and (path.stat().st_mode & 0o777) != mode:
            os.chmod(path, mode)
        return True
    except OSError:
        return False


def get_default_workdir() -> str:
    """Project / working-directory the agent should treat as "where the
    user is right now".

    Resolution order:
      1. ``OPENPROGRAM_WORKDIR`` env var.
      2. ``default_workdir`` key in ``~/.openprogram/config.json``.
      3. ``os.getcwd()`` — the worker process's launch cwd.

    Why a separate concept from ``os.getcwd()``: the worker is a
    long-running daemon usually started from ``$HOME``. If the agent's
    system prompt simply tells the LLM "cwd is /Users/<user>" the
    model will happily run ``glob '**/*.py'`` over the entire home
    directory, which takes minutes and yields garbage. Claude Code
    works because its cwd is whichever terminal directory the user
    launched it from; our worker can't replicate that automatically,
    so we expose a config switch the user (or per-session UI) can
    point at the real project root.
    """
    return configured_workdir() or os.getcwd()


def configured_workdir() -> Optional[str]:
    """The working folder the person configured (``OPENPROGRAM_WORKDIR``,
    then ``default_workdir`` in the config), or ``None``.

    Unlike :func:`get_default_workdir` this never answers with the
    process's own working directory, so code that acts on a repository —
    creating worktrees and branches in it — uses it: a worker started from
    a checkout (or a test run from one) must not treat that checkout as
    the person's project, and an installed app has no checkout at all."""
    import json

    env_v = os.environ.get("OPENPROGRAM_WORKDIR")
    if env_v and env_v.strip() and os.path.isdir(env_v):
        return env_v
    from openprogram.state.standalone import is_standalone_run
    if is_standalone_run():
        # A script works where it was started, not in the folder the
        # profile's owner picked for their chats.
        return None
    try:
        cfg = json.loads(get_config_path().read_bytes())
        wd = cfg.get("default_workdir")
        if isinstance(wd, str) and wd.strip() and os.path.isdir(wd):
            return wd
    except Exception:
        # Missing or malformed config: nothing configured.
        _log.debug("default_workdir from config unreadable", exc_info=True)
    return None
