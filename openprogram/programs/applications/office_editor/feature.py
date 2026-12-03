"""The Office editor's row in Settings > Features.

The application provides it as the service ``feature.office`` beside the
``office_editor`` service (``openprogram.interfaces.server.optional_features``
lists every ``feature.*`` service); disposing the application withdraws both,
and the row is gone with the editor.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable


class OfficeFeature:
    """Download, check and delete the pinned Office pack through the editor's service."""

    id = "office"
    label = "Office documents"
    label_zh = "Office 文档"
    description = "Open and edit Word, Excel and PowerPoint files inside the App."
    description_zh = "在 App 内打开和编辑 Word、Excel、PowerPoint 文件。"
    #: Shown with the applications.
    group = "apps"
    order = 10
    #: The download reports each megabyte, so Cancel stops it at the next one.
    cancellable = True

    def __init__(self, service) -> None:
        self.service = service

    def probe(self) -> dict[str, Any]:
        if self.service.load().available:
            return {"installed": True}
        if self.service.downloading():
            # Started from an Office document's Install button.
            return {"installed": False, "downloading": True}
        return {"installed": False, "size": "about 700 MB", "size_zh": "约 700 MB"}

    def install(self, progress: Callable[[float], None]) -> None:
        try:
            self.service.install(progress)
        except self.service.UNPUBLISHED_ERRORS:
            # Its message says which version to update to; an Office document's page reads its fields too.
            raise
        except self.service.INSTALL_ERRORS as exc:
            raise RuntimeError("Office support could not be downloaded.") from exc

    def remove(self) -> None:
        self.service.remove()

    def outdated(self) -> bool:
        """A pack an earlier version pinned is here instead of this version's: downloaded again by itself."""
        return self.service.outdated()

    @staticmethod
    def folders() -> tuple[Path, ...]:
        from .assets import prepared_office_cache
        return (prepared_office_cache().parent,)
