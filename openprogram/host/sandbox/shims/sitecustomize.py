"""Installed through PYTHONPATH for agent child interpreters.

On this computer (``OPENPROGRAM_DELETE_PYTHON`` set) deletions go through
``openprogram.host.sandbox.recoverable_delete`` in process. On a machine
reached over SSH or in a Docker container, where OpenProgram is not
installed, the same file is copied there and hands each deletion to the
shell shim (``remote_delete.sh``) in ``OPENPROGRAM_DELETE_SHIMS``.
Convenience interception only: ``python -S``, ``-I`` or direct syscalls
bypass it.
"""
import os

if (
    os.environ.get("OPENPROGRAM_RECOVERABLE_TRASH")
    and os.environ.get("OPENPROGRAM_DELETE_HELPER") != "1"
):
    if os.environ.get("OPENPROGRAM_DELETE_SHIMS") and not os.environ.get("OPENPROGRAM_DELETE_PYTHON"):
        import errno
        import pathlib
        import shutil
        import subprocess
        import sys

        _shims = os.environ["OPENPROGRAM_DELETE_SHIMS"]

        def _delete(path, expect, missing_ok=False):
            path = os.fsdecode(path)
            if not os.path.lexists(path):
                if missing_ok:
                    return
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
            is_dir = os.path.isdir(path) and not os.path.islink(path)
            if expect == "file" and is_dir:
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
            if expect in ("empty_directory", "tree") and not is_dir:
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), path)
            if expect == "empty_directory":
                argv = [os.path.join(_shims, "rmdir"), "--", path]
            else:
                argv = [os.path.join(_shims, "rm"), "-r" if expect == "tree" else "-f", "--", path]
            done = subprocess.run(argv, capture_output=True, text=True)
            if done.returncode != 0:
                message = done.stderr.strip() or "recoverable deletion failed"
                code = errno.ENOTEMPTY if "not empty" in message else errno.EIO
                raise OSError(code, message, path)

        def _no_dir_fd(dir_fd):
            if dir_fd is not None:
                raise NotImplementedError("recoverable deletion does not support dir_fd")

        def _unlink(path, *, dir_fd=None):
            _no_dir_fd(dir_fd)
            _delete(path, "file")

        def _rmdir(path, *, dir_fd=None):
            _no_dir_fd(dir_fd)
            _delete(path, "empty_directory")

        def _rmtree(path, ignore_errors=False, onerror=None, *, onexc=None, dir_fd=None):
            try:
                _no_dir_fd(dir_fd)
                _delete(path, "tree")
            except Exception as exc:
                if ignore_errors:
                    return
                handler = onexc or onerror
                if handler is None:
                    raise
                handler(_rmtree, path, exc if onexc else sys.exc_info())

        def _path_unlink(self, missing_ok=False):
            _delete(self, "file", missing_ok)

        def _path_rmdir(self):
            _delete(self, "empty_directory")

        _rmtree.avoids_symlink_attacks = getattr(shutil.rmtree, "avoids_symlink_attacks", False)
        os.unlink = os.remove = _unlink
        os.rmdir = _rmdir
        shutil.rmtree = _rmtree
        pathlib.Path.unlink = _path_unlink
        pathlib.Path.rmdir = _path_rmdir
    else:
        from openprogram.host.sandbox.recoverable_delete import install_python_shims

        install_python_shims()
