"""Approved local-file payloads for an exact, freshly observed file input."""
from __future__ import annotations

import contextlib
import mimetypes
from pathlib import Path

from openprogram.host._platform.filesystem import drive_path

MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def session_working_dir(session: str | None = None) -> Path | None:
    """Resolve the active worktree or session working directory for relative file upload paths."""
    with contextlib.suppress(Exception):
        from openprogram.state.worktree.context import current_worktree_path

        wt = current_worktree_path()
        if wt:
            return Path(wt).expanduser()
    from openprogram.host import runtime_facts

    sid = session
    if not sid:
        with contextlib.suppress(Exception):
            sid = runtime_facts.current_session_id()
    if sid:
        with contextlib.suppress(Exception):
            wd = runtime_facts.session_workdir(sid)
            if wd:
                return Path(wd).expanduser()
        with contextlib.suppress(Exception):
            from openprogram.runtime.conversation.session_settings.workdir import (
                project_workdir_for,
                session_workdir_for,
            )

            for lookup in (project_workdir_for, session_workdir_for):
                found = lookup(sid)
                if found is not None:
                    return Path(found).expanduser()
    return None


def resolve_upload_path(path: str, *, session: str | None = None) -> Path:
    target = Path(drive_path(path)).expanduser()
    if not target.is_absolute():
        base = session_working_dir(session)
        if base is not None:
            target = base / target
    return target.resolve()


def file_payload(path, *, session: str | None = None):
    from openprogram.host.sandbox import validate_read_path
    if not isinstance(path, str) or not path.strip():
        return None, {'ok': False, 'reason_code': 'file_path_required',
                      'message': 'upload requires path to the user-approved local file.'}
    target = resolve_upload_path(path, session=session)
    violation = validate_read_path(target)
    if violation:
        return None, {'ok': False, 'reason_code': 'file_read_denied', 'message': str(violation)}
    if not target.is_file():
        return None, {'ok': False, 'reason_code': 'file_not_found', 'message': 'The selected local file is unavailable.'}
    if target.stat().st_size > MAX_UPLOAD_BYTES:
        return None, {'ok': False, 'reason_code': 'file_too_large', 'message': 'File selection supports files up to 50 MiB.'}
    with target.open('rb') as stream:
        data = stream.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        return None, {'ok': False, 'reason_code': 'file_too_large', 'message': 'File selection supports files up to 50 MiB.'}
    return {'name': target.name, 'mimeType': mimetypes.guess_type(target.name)[0] or 'application/octet-stream',
            'buffer': data}, None
