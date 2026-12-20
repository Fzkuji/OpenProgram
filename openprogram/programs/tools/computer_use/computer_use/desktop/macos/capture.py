"""Single macOS display screenshot capture implementation shared by ``MacScreen``, Live Control, and recording.

Every display screenshot flows through :func:`display_image` so application
exclusion is enforced in one place and never omitted. Individual window
captures use their own path and stay outside this module.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from ..cross_platform.base import ComputerUseError, NotDispatched
from .accessibility import _await
from .frameworks import _Frameworks

if TYPE_CHECKING:
    from .screen import Owner


def shareable_content(*, exclude_desktop: bool = False) -> Any:
    """Enumerate shareable displays and on-screen applications via ScreenCaptureKit."""
    _, _, _, sc = _Frameworks.get()
    return _await(
        lambda cb: sc.SCShareableContent
        .getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
            bool(exclude_desktop),
            True,
            cb,
        )
    )


def _excluded_applications(content: Any, hidden: Callable[[Owner], bool]) -> list[Any]:
    """Applications excluded from a capture; fails closed if enumeration is unavailable."""
    from .screen import Owner

    apps = content.applications()
    if apps is None:
        raise ComputerUseError("shareable applications could not be enumerated")
    return [
        app
        for app in apps
        if hidden(
            Owner(
                int(app.processID()),
                str(app.bundleIdentifier() or ""),
                str(app.applicationName() or ""),
            )
        )
    ]


def display_image(
    display_id: int,
    size: tuple[float, float],
    scale: float,
    *,
    hidden: Callable[[Owner], bool],
    region: tuple[float, float, float, float] | None = None,
    cursor: bool = False,
    _content: Any = None,
) -> Any:
    """CGImage of one display without the applications ``hidden`` names."""
    _, _, _, sc = _Frameworks.get()
    content = shareable_content() if _content is None else _content
    match = next((item for item in content.displays() if int(item.displayID()) == int(display_id)), None)
    if match is None:
        raise NotDispatched(f"display {display_id} is no longer connected; call list_displays.")
    excluded = _excluded_applications(content, hidden)
    rx, ry, rw, rh = region if region else (0.0, 0.0, float(size[0]), float(size[1]))
    config = sc.SCStreamConfiguration.alloc().init()
    if region:
        config.setSourceRect_(((rx, ry), (rw, rh)))
    config.setWidth_(max(1, int(round(rw * scale))))
    config.setHeight_(max(1, int(round(rh * scale))))
    config.setShowsCursor_(bool(cursor))
    content_filter = sc.SCContentFilter.alloc().initWithDisplay_excludingApplications_exceptingWindows_(
        match, excluded, []
    )
    return _await(
        lambda cb: sc.SCScreenshotManager
        .captureImageWithFilter_configuration_completionHandler_(content_filter, config, cb)
    )


def _encode(image: Any, file_type_attr: str, properties: dict[str, Any]) -> tuple[bytes, int, int]:
    appkit, _, _, _ = _Frameworks.get()
    rep = appkit.NSBitmapImageRep.alloc().initWithCGImage_(image)
    if rep is None:
        raise ComputerUseError("the screenshot could not be encoded")
    file_type = getattr(appkit, file_type_attr)
    data = rep.representationUsingType_properties_(file_type, properties)
    if data is None:
        raise ComputerUseError("the screenshot could not be encoded")
    width = int(rep.pixelsWide()) if hasattr(rep, "pixelsWide") else 0
    height = int(rep.pixelsHigh()) if hasattr(rep, "pixelsHigh") else 0
    return bytes(data), width, height


def png(image: Any) -> bytes:
    """Encode a ``CGImage`` as PNG bytes."""
    data, _, _ = _encode(image, "NSBitmapImageFileTypePNG", {})
    return data


def jpeg_with_size(image: Any, quality: float = 0.8) -> tuple[bytes, int, int]:
    """Encode a ``CGImage`` as JPEG bytes and return ``(jpeg, width, height)`` in one pass."""
    appkit, _, _, _ = _Frameworks.get()
    return _encode(
        image,
        "NSBitmapImageFileTypeJPEG",
        {appkit.NSImageCompressionFactor: float(quality)},
    )


def jpeg(image: Any, quality: float = 0.8) -> bytes:
    """Encode a ``CGImage`` as JPEG bytes."""
    data, _, _ = jpeg_with_size(image, quality=quality)
    return data


__all__ = ["display_image", "jpeg", "jpeg_with_size", "png", "shareable_content"]
