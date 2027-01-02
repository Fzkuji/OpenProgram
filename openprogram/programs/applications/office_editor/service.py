"""The ``office_editor`` service: everything of the Office editor the server reaches.

The application's ``setup`` provides one :class:`OfficeEditorService` as the
service ``office_editor``. The server never imports the application; it
looks the service up (``openprogram.programs._host.services.lookup("office_editor")``)
and, when the lookup returns ``None``, answers that the Office editor is
turned off: the document window then offers only the original-file download.

Members:

- ``load()`` / ``pack``: the installed, verified Office pack, read once and
  kept; ``pack`` can be replaced (an installation does that).
- ``is_office_host(scope, port)`` / ``serve_asset(...)``: the isolated
  ``host-<session>.office.localhost`` origin and its manifest-bound files.
- ``availability(request)``: what ``GET /api/documents/office-host`` answers.
- ``install_rejection(request)``: why an installation request is refused,
  or ``None``.
- ``remove()``: delete every downloaded pack; the editor is then unavailable
  until the next ``install()``.
- ``install()``: download, verify and select the pinned pack (blocking);
  ``INSTALL_ERRORS`` are the failures a caller reports as retryable;
  ``UNPUBLISHED_ERRORS`` means no release this version reads carries the
  archive, which a retry cannot fix.
- ``module_version`` / ``module_response(port)``: the parent module the
  document window imports from the main origin.
"""
from __future__ import annotations

import threading
import zipfile
from typing import Optional


from . import host
from .assets import OFFICE_PATCH_SHA256, OfficeAssetPack
from .install import OfficeArchiveUnpublished
from .live_bridge import OfficeLiveBridge


class _InstallErrors:
    """The retryable failures, with the HTTP client's own imported when first asked for:
    the Programs load this module in every process, and few of them install anything."""

    def __get__(self, instance, owner) -> tuple[type[BaseException], ...]:
        import httpx

        return (OSError, ValueError, RuntimeError, httpx.HTTPError, zipfile.BadZipFile)


class OfficeEditorService:
    """The OnlyOffice editor, as the server reaches it."""

    #: Failures of ``install()`` that leave the previous state and can be retried.
    INSTALL_ERRORS = _InstallErrors()
    #: The archive is not published for this version; checked before ``INSTALL_ERRORS``.
    UNPUBLISHED_ERRORS = (OfficeArchiveUnpublished,)
    module_version = OFFICE_PATCH_SHA256

    def __init__(self, pack: Optional[OfficeAssetPack] = None) -> None:
        self._pack = pack
        self._lock = threading.Lock()
        # The document surface and Settings > Features can both start the
        # download; the second waits for the first instead of fetching 700 MB again.
        self._install_lock = threading.Lock()
        self.live_bridge = OfficeLiveBridge()

    def load(self) -> OfficeAssetPack:
        """The installed pack, verified on first use (it hashes every file)."""
        with self._lock:
            if self._pack is None:
                self._pack = host.load_installed_office_pack()
            return self._pack

    @property
    def pack(self) -> OfficeAssetPack:
        return self.load()

    @pack.setter
    def pack(self, value: OfficeAssetPack) -> None:
        with self._lock:
            self._pack = value

    @staticmethod
    def is_office_host(scope, port: int) -> bool:
        return host.is_office_host(scope, port)

    async def serve_asset(self, scope, receive, send, port: int, frame_ancestors: str) -> None:
        await host.serve_asset(scope, receive, send, self.pack, port, frame_ancestors)

    def availability(self, request) -> dict:
        return host.office_host_availability(request, self.pack)

    @staticmethod
    def install_rejection(request) -> dict | None:
        return host.office_install_rejection(request)

    def install(self, progress=None) -> OfficeAssetPack:
        """Download and select the pinned pack, unless one is already available.

        ``progress``, when given, follows :func:`install.download_office_pack`.
        """
        with self._install_lock:
            if self.pack.available:
                return self.pack
            from . import install
            from .assets import remove_earlier_office_packs
            self.pack = install.download_office_pack(progress)
            # An earlier version's pack (about 900 MB) is never loaded again.
            remove_earlier_office_packs()
            return self.pack

    def outdated(self) -> bool:
        """An earlier version's pack is here and this version's is not."""
        from .assets import earlier_office_packs
        return bool(earlier_office_packs()) and not self.load().available

    def downloading(self) -> bool:
        """Whether a download of the pack is running in this process."""
        return self._install_lock.locked()

    def remove(self) -> None:
        """Delete every downloaded pack and forget the loaded one."""
        from .assets import remove_office_packs
        remove_office_packs()
        self.pack = host.load_installed_office_pack()

    def module_response(self, port: int):
        return host.ParentModuleResponse(self.pack, port)

    def register_live_editors(self, owner, editors: list[dict], send_frame) -> int:
        return self.live_bridge.register_editors(owner, editors, send_frame)

    def release_live_owner(self, owner) -> None:
        self.live_bridge.release_owner(owner)

    def receive_live_result(self, owner, req_id: str, payload: dict) -> bool:
        return self.live_bridge.receive_result(owner, req_id, payload)

    def list_live_editors(self) -> list[dict]:
        return self.live_bridge.list_editors()

    def execute_live_command(
        self,
        file_path: str,
        op: str,
        params: dict | None = None,
        *,
        save: bool = True,
        timeout: float = 15.0,
    ) -> dict:
        return self.live_bridge.execute_command(
            file_path, op, params, save=save, timeout=timeout,
        )
