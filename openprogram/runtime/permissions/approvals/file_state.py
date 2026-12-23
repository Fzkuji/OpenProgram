"""Persist file preconditions with an approval, and check before mutation."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import stat
import tempfile

from openprogram.host._platform.locking import flock, LOCK_EX
from openprogram.host._platform.filesystem import (
    deep_directory, filesystem_path, is_link_metadata, publish_new_file, replace_file,
    resolved_path,
)

_active_files: ContextVar[dict | None] = ContextVar("approval_files", default=None)


def fingerprint(path: str) -> dict:
    resolved = resolved_path(path)
    try:
        with open(filesystem_path(path), 'rb') as stream:
            before = os.fstat(stream.fileno())
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            after = os.fstat(stream.fileno())
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            raise ValueError('File changed while checking it')
        return {'resolved': resolved, 'sha256': digest, 'device': after.st_dev, 'inode': after.st_ino}
    except FileNotFoundError:
        return {'resolved': resolved, 'missing': True}


def capture(tool: str, args: dict) -> dict[str, dict]:
    from openprogram.state.worktree.path_resolve import resolve_path
    if tool in {'edit', 'write'}:
        paths = [resolve_path(str(args['file_path']))[0]]
        if tool == 'write' and args.get('source_path'):
            paths.append(resolve_path(str(args['source_path']))[0])
    else:
        # A tool that writes files its arguments name in its own way (a
        # patch) lists them in its profile.
        from openprogram.runtime.permissions import tool_profiles
        found = tool_profiles.profile(tool)
        if found is None or found.written_paths is None:
            return {}
        paths = found.written_paths(args)
    return {os.path.abspath(path): fingerprint(path) for path in paths}


def validate(files: dict[str, dict]) -> None:
    for path, expected in files.items():
        actual = fingerprint(path)
        if actual != expected:
            if actual.get('missing') and not expected.get('missing'):
                raise ValueError(f'File no longer exists: {path}. Nothing was changed. Do not recreate it using this approval.')
            raise ValueError(f'File state changed: {path}. Nothing was changed. Read its current contents and request fresh approval for any new operation.')


@contextmanager
def file_scope():
    token = _active_files.set(current_files())
    try:
        yield
    finally:
        _active_files.reset(token)


def current_files() -> dict[str, dict]:
    active = _active_files.get()
    if active is not None:
        return active
    from openprogram.runtime.permissions.session_facts import facts
    wait_id = facts().preapproved_wait_id()
    if not wait_id:
        return {}
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.waits import DurableWaitStore
    wait = DurableWaitStore(default_store()).get_wait(wait_id)
    if wait is None:
        raise ValueError('Approval is unavailable')
    return dict(wait.request.get('file_preconditions') or {})


def check_current(path: str | None = None) -> None:
    files = current_files()
    if path is not None:
        key = os.path.abspath(path)
        files = {key: files[key]} if key in files else {}
    validate(files)


def write_checked(path: str, content: str | bytes) -> None:
    """Do not truncate a changed file or recreate a deleted approved target.

    A ``str`` is written as UTF-8; ``bytes`` are a text its caller encoded.
    """
    from openprogram.state.files.text_encoding import for_powershell
    payload = for_powershell(path, content).encode('utf-8') if isinstance(content, str) else content
    files = current_files()
    expected = files.get(os.path.abspath(path))
    if expected is None:
        Path(filesystem_path(path)).write_bytes(payload)
        return
    validate({path: expected})
    native = filesystem_path(path)
    if not expected.get('missing'):
        info = os.lstat(native)
        if not stat.S_ISREG(info.st_mode) or is_link_metadata(info):
            raise ValueError('Approved target must be a regular file')
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    flags |= os.O_CREAT | os.O_EXCL if expected.get('missing') else 0
    fd = os.open(native, flags, 0o666)
    with os.fdopen(fd, 'r+b') as stream:
        # Serialize approved writers before checking the opened file again.
        flock(stream.fileno(), LOCK_EX)
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Approved target must be a regular file')
        if not expected.get('missing'):
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if (digest, st.st_dev, st.st_ino) != (expected['sha256'], expected['device'], expected['inode']):
                raise ValueError('File changed before writing; operation was not applied')
        elif st.st_size:
            raise ValueError('File changed before writing; operation was not applied')
        current = os.lstat(native)
        if (not stat.S_ISREG(st.st_mode) or is_link_metadata(current)
                or (current.st_dev, current.st_ino) != (st.st_dev, st.st_ino)):
            raise ValueError('Approved target must remain a regular file')
        if resolved_path(path) != expected['resolved']:
            raise ValueError('File path changed before writing; operation was not applied')
        stream.seek(0)
        stream.write(payload)
        stream.truncate()
        stream.flush()
    files[os.path.abspath(path)] = fingerprint(path)

def write_checked_atomic(path: str, content: bytes, *, expected_state: dict,
                         source_state: dict[str, dict]) -> None:
    """Publish a staged file without exposing a partially written target."""
    files = current_files()
    checks = {**files, **source_state}
    # Never replace the approval's precondition with a later observation.
    validate(files)
    checks[os.path.abspath(path)] = expected_state
    validate(checks)
    native = filesystem_path(path)
    mode = None
    if not expected_state.get('missing'):
        info = os.lstat(native)
        if not stat.S_ISREG(info.st_mode) or is_link_metadata(info) or info.st_nlink != 1:
            raise ValueError('Target must be an ordinary non-linked file')
        mode = stat.S_IMODE(info.st_mode)
    fd, temporary = tempfile.mkstemp(prefix='.openprogram-write-', dir=deep_directory(os.path.dirname(path)))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        with ExitStack() as locks:
            if not expected_state.get('missing'):
                flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
                descriptor = os.open(native, flags)
                target = locks.enter_context(os.fdopen(descriptor, 'r+b'))
                flock(target.fileno(), LOCK_EX)
                info = os.fstat(target.fileno())
                digest = hashlib.file_digest(target, 'sha256').hexdigest()
                current = os.lstat(native)
                if (digest, info.st_dev, info.st_ino) != (
                    expected_state['sha256'], expected_state['device'], expected_state['inode'],
                ) or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino) \
                        or is_link_metadata(current) or info.st_nlink != 1 \
                        or resolved_path(path) != expected_state['resolved']:
                    raise ValueError('File state changed before publication')
                # Avoid reopening a file whose advisory lock denies another
                # handle on Windows. The descriptor above verifies the target.
                target_key = os.path.abspath(path)
                validate({key: value for key, value in checks.items() if key != target_key})
                if os.name == 'nt':
                    # Windows CRT handles do not share delete access. Release
                    # before rename; this is not an OS-level compare-and-swap.
                    locks.close()
                    validate({path: expected_state})
                replace_file(temporary, path)
            else:
                validate(files)
                validate(checks)
                # Unlike replace_file, this cannot overwrite a concurrently created file.
                publish_new_file(temporary, native)
            temporary = ''
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    files[os.path.abspath(path)] = fingerprint(path)
