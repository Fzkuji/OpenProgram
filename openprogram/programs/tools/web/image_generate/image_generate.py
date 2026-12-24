"""image_generate tool — prompt → PNG saved to disk; with images, an edit of them.

Per-backend differences (model IDs, size enums, response shapes) live
entirely in ``providers/*``. The tool itself handles:

  1. Picking a backend via registry.select().
  2. Asking that backend for ``GeneratedImage``s (bytes or URL).
  3. Writing each image to ``<output_dir>/<timestamp>_<i>.<ext>`` and
     returning absolute paths + metadata.

With ``image_paths`` the prompt describes a change to those images. Only the
``connected`` backend edits, so it takes the call whichever backend would
generate; ``provider`` then narrows it to that provider's models. The source
file is never written: the result is a new file.

``output_dir`` defaults to ``$OPENPROGRAM_IMAGE_DIR`` (if set) or
``generated_images/`` in the conversation's working folder. Agents
can override per-call with the ``output_dir`` arg.

In a conversation whose project is on another machine (an SSH host, a WSL
distribution) paths are that machine's: images are read there and saved
there, by default in ``generated_images/`` of the project folder.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any


from openprogram.host.security.url_policy import normalize_origin
from openprogram.programs.tools.web._owner_fetch import owner_open

from openprogram.programs._authoring.helpers import read_int_param, read_string_param
from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.runtime.permissions import refusal
from ..image_analyze._encode import detect_raster_mime
from . import providers as _  # registers builtins  # noqa: F401
from .registry import GeneratedImage, registry
from openprogram.host._platform.filesystem import make_staging_directory, remove_tree, replace_file


NAME = "image_generate"

DESCRIPTION = (
    "Generate one or more images from a text prompt and save them to "
    "disk, or edit images: pass `image_paths` and describe the change in "
    "`prompt` (an image attached to the chat is named by its path in the "
    "message). An edit saves a new file and leaves the original as it is. "
    "Pass `provider=openai|gemini|fal` to force a backend, else "
    "auto-selects by priority + availability. `size` accepts "
    "`1024x1024` / `512x512` / `1024x1792` / `1792x1024` / `768x1024` / "
    "`1024x768`; non-supporting providers map to the nearest aspect. "
    "Returns the saved file paths and the provider's echo of the prompt."
)


SPEC: dict[str, Any] = {
    "name": NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "Text description of the image; with `image_paths`, of the change to make and what must stay as it is."},
            "image_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Images to edit or combine (png/jpg/webp paths). Omit to make a new image.",
            },
            "mask_path": {
                "type": "string",
                "description": "PNG of the first image's size whose transparent part is the only part to change. Models without masks use it as a hint.",
            },
            "model": {
                "type": "string",
                "description": "Provider-specific model id (e.g. dall-e-3, imagen-3.0-generate-002, fal-ai/flux/schnell), or provider/model of a connected provider. Omit to use the provider default.",
            },
            "size": {
                "type": "string",
                "description": "WxH like 1024x1024. Providers that only support aspect ratios map automatically. Omit when editing to keep the image's shape.",
            },
            "n": {
                "type": "integer",
                "description": "Number of images to generate (default 1, max 4).",
            },
            "provider": {
                "type": "string",
                "description": "Force a specific backend: openai | gemini | fal | connected (the image models of the providers in Settings).",
            },
            "output_dir": {
                "type": "string",
                "description": "Absolute directory to save to. Defaults to $OPENPROGRAM_IMAGE_DIR or ./generated_images/.",
            },
        },
        "required": ["prompt"],
    },
}


def _resolve_output_dir(override: str | None) -> Path:
    raw = override or os.environ.get("OPENPROGRAM_IMAGE_DIR") or "./generated_images"
    from openprogram.state.worktree.path_resolve import resolve_path
    p = Path(resolve_path(raw)[0]).expanduser().resolve()
    from openprogram.host.sandbox import validate_write_path
    violation = validate_write_path(p)
    if violation:
        raise refusal.sandbox("image_generate", violation)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _ext_for_mime(mime: str) -> str:
    mime = (mime or "").lower()
    if "jpeg" in mime or "jpg" in mime:
        return ".jpg"
    if "webp" in mime:
        return ".webp"
    if "gif" in mime:
        return ".gif"
    if "bmp" in mime:
        return ".bmp"
    return ".png"


def _save(img: GeneratedImage, out_dir: Path, stem: str, idx: int, *, passing: bool = False) -> Path:
    """Write one image to ``out_dir``. ``passing`` is a folder of this call's own, on the way to another machine."""
    from openprogram.host.sandbox import validate_write_path as sandboxed

    def validate_write_path(path: Path) -> str | None:
        return None if passing else sandboxed(path)

    if img.data:
        mime = detect_raster_mime(img.data)
        if mime is None:
            raise RuntimeError("unsupported raster image bytes")
        target = out_dir / f"{stem}_{idx}{_ext_for_mime(mime)}"
        violation = validate_write_path(target)
        if violation:
            raise refusal.sandbox("image_generate", violation)
        target.write_bytes(img.data)
    elif img.url:
        # Imported at the first download: the HTTP client takes 0.06 s to
        # import, and this module is loaded with the Programs by every command.
        import httpx

        from openprogram.host.security.safe_http import safe_client

        safe_error: RuntimeError | None = None
        # The image is moved out of this folder, so it is one whose files keep
        # the access of ``out_dir`` on Windows.
        staging_dir = make_staging_directory(out_dir, f".{stem}_{idx}.")
        try:
            staging = staging_dir / "download"
            try:
                client_context = (safe_client("tool.image_result.download.owner") if owner_open()
                                  else safe_client("tool.image_result.download"))
                with client_context as client:
                    client.download(img.url, staging)
            except httpx.HTTPStatusError as e:
                safe_error = RuntimeError(
                    "failed to download image result: "
                    f"HTTP {e.response.status_code} {e.response.reason_phrase} "
                    f"for {normalize_origin(img.url)}"
                )
            except httpx.RequestError as e:
                safe_error = RuntimeError(
                    "failed to download image result: "
                    f"{type(e).__name__} for {normalize_origin(img.url)}"
                )
            except Exception as e:
                raise RuntimeError(
                    f"failed to download image result: {type(e).__name__}: {e}"
                ) from e
            if safe_error is not None:
                raise safe_error from None
            with staging.open("rb") as downloaded:
                mime = detect_raster_mime(downloaded.read(12))
            if mime is None:
                raise RuntimeError("unsupported raster image bytes")
            target = out_dir / f"{stem}_{idx}{_ext_for_mime(mime)}"
            violation = validate_write_path(target)
            if violation:
                raise refusal.sandbox("image_generate", violation)
            replace_file(staging, target)
        finally:
            remove_tree(staging_dir, ignore_errors=True)
    else:
        raise RuntimeError("GeneratedImage had neither bytes nor URL")
    return target


def _tool_check_fn() -> bool:
    # The first backend that can run answers: the last one reads the model lists.
    return any(registry.availability_problem(backend.name) is None for backend in registry.all())


#: The largest image an edit sends.
_MOST_BYTES = 20 * 1024 * 1024


def _picture(raw_path: str, data: bytes, filename: str) -> dict[str, Any]:
    if len(data) > _MOST_BYTES:
        raise ValueError(f"{raw_path} is over {_MOST_BYTES >> 20} MB")
    mime = detect_raster_mime(data)
    if mime is None:
        raise ValueError(f"{raw_path} is not a PNG, JPEG, WebP, GIF or BMP image")
    return {"mime": mime, "data": data, "filename": filename}


def _read_remote_picture(fs: Any, raw_path: str) -> dict[str, Any]:
    """An image on the conversation's machine, or one this conversation keeps here: an attached picture."""
    from openprogram.programs.tools.files._remote import resolve_remote
    from openprogram.state import attachments
    from openprogram.state.facts.execution import current_session_id
    session_id = current_session_id()
    kept = attachments.resolve_session_attachment(raw_path, session_id, attachments.sendable_roots(session_id))
    if kept is not None:
        return _picture(raw_path, kept.read_bytes(), kept.name)
    path, error = resolve_remote(raw_path, fs)
    if path is None:
        raise ValueError((error or "").removeprefix("Error: "))
    return _picture(raw_path, fs.read_bytes(path), path.rsplit("/", 1)[-1])


def _save_there(fs: Any, images: list[GeneratedImage], output_dir: str | None) -> tuple[str, list[str]]:
    """Save the images on the conversation's machine; the folder and the paths there."""
    import tempfile

    from openprogram.programs.tools.files._remote import resolve_remote
    folder, error = resolve_remote(output_dir or "generated_images", fs)
    if folder is None:
        raise ValueError((error or "").removeprefix("Error: "))
    # Random, for a name another call in the same second does not take.
    stem = f"{time.strftime('%Y%m%d_%H%M%S')}-{os.urandom(2).hex()}"
    saved = []
    with tempfile.TemporaryDirectory(prefix="openprogram-image-") as passing:
        for i, img in enumerate(images, 1):
            here = _save(img, Path(passing), stem, i, passing=True)
            path = f"{folder.rstrip('/')}/{here.name}"
            fs.write_bytes(path, here.read_bytes())
            saved.append(path)
    return folder, saved


def _read_picture(raw_path: str) -> dict[str, Any]:
    """``{"mime", "data"}`` of an image to edit."""
    from openprogram.host.sandbox import validate_read_path
    from openprogram.state.worktree.path_resolve import resolve_path
    path = Path(resolve_path(raw_path)[0]).expanduser()
    violation = validate_read_path(str(path))
    if violation:
        raise refusal.sandbox("image_generate", violation)
    if path.stat().st_size > _MOST_BYTES:
        raise ValueError(f"{raw_path} is over {_MOST_BYTES >> 20} MB")
    return _picture(raw_path, path.read_bytes(), path.name)


def _path_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    return [str(item) for item in value if item] if isinstance(value, (list, tuple)) else []


def _execute_result(
    prompt: str | None = None,
    model: str | None = None,
    size: str | None = None,
    n: int = 1,
    provider: str | None = None,
    output_dir: str | None = None,
    image_paths: list[str] | str | None = None,
    mask_path: str | None = None,
    **kw: Any,
) -> ToolReturn:
    prompt = prompt or read_string_param(kw, "prompt", "text")
    model = model or read_string_param(kw, "model", "modelId")
    provider = provider or read_string_param(kw, "provider", "backend")
    size = read_string_param(kw, "size", default=size) or size
    sources = _path_list(image_paths) or _path_list(kw.get("imagePaths") or kw.get("images"))
    mask_path = mask_path or read_string_param(kw, "maskPath", "mask")
    n = read_int_param(kw, "n", "numImages", "count", default=n) or n
    output_dir = output_dir or read_string_param(kw, "output_dir", "outputDir")

    if not prompt:
        return ToolReturn(text="Error: `prompt` is required.", is_error=True)
    from openprogram.models.providers.request_hygiene.raw_requests import LEFT_OUT, without_secrets
    prompt, left_out = without_secrets(prompt)
    if not prompt:
        return ToolReturn(text="Error: the prompt held only a secret, which is not sent to an image service.",
                          is_error=True)

    try:
        # An edit names a provider of the images API, which is no backend of its own.
        backend = registry.get("connected") if sources else registry.select(prefer=provider)
    except LookupError as e:
        return ToolReturn(text=f"Error: {e}", is_error=True)

    from openprogram.host.machines.remote import remote_fs
    there = remote_fs()

    def read_picture(path: str) -> dict[str, Any]:
        return _read_picture(path) if there is None else _read_remote_picture(there, path)

    count = max(1, min(int(n), 4))
    try:
        if sources:
            pictures = [read_picture(path) for path in sources]
            mask = read_picture(mask_path) if mask_path else None
            images = backend.edit(prompt, pictures, mask=mask, model=model, size=size, n=count, provider=provider)
        else:
            images = backend.generate(prompt, model=model, size=size or "1024x1024", n=count)
    except refusal.Refused:
        raise
    except Exception as e:
        failed = "image edit" if sources else f"{backend.name} generation"
        why = getattr(e, "message", None) or str(e)
        return ToolReturn(text=f"Error: {failed} failed: {type(e).__name__}: {why}", is_error=True)

    if not images:
        return ToolReturn(text=f"Error: {backend.name} returned no images for prompt {prompt!r}.", is_error=True)

    if there is not None:
        try:
            return _saved_result(backend, images, len(sources), prompt, *_save_there(there, images, output_dir),
                                 note=LEFT_OUT if left_out else "")
        except Exception as e:
            return ToolReturn(text=f"Error: {backend.name} save failed: {type(e).__name__}: {e}", is_error=True)

    try:
        out_dir = _resolve_output_dir(output_dir)
    except PermissionError as e:
        return ToolReturn(text=f"Error: {e}", is_error=True)
    stem = started = time.strftime("%Y%m%d_%H%M%S")
    taken = 1
    while any(out_dir.glob(f"{stem}_*")):
        # A call in the same second keeps its own files.
        taken += 1
        stem = f"{started}-{taken}"
    saved: list[Path] = []
    for i, img in enumerate(images, 1):
        try:
            saved.append(_save(img, out_dir, stem, i))
        except refusal.Refused:
            raise
        except Exception as e:
            return ToolReturn(text=f"Error: {backend.name} save failed at image {i}: {e}", is_error=True)

    return _saved_result(backend, images, len(sources), prompt, out_dir, saved, note=LEFT_OUT if left_out else "")


def _saved_result(backend: Any, images: list[GeneratedImage], sources: int, prompt: str,
                  out_dir: Path | str, saved: list[Path] | list[str], *, note: str = "") -> ToolReturn:
    drawn_by = images[0].extras.get("model") if sources or backend.name == "connected" else None
    how = f"edited {sources} image{'s' if sources != 1 else ''} with" if sources else "via"
    lines = [f"# image_generate ({how} {drawn_by or backend.name}, {len(saved)} image{'s' if len(saved) != 1 else ''})"]
    lines.append(f"output_dir: {out_dir}")
    if images[0].revised_prompt and images[0].revised_prompt != prompt:
        lines.append(f"revised_prompt: {images[0].revised_prompt!r}")
    lines.append("")
    for p in saved:
        lines.append(f"- {p}")
    if note:
        lines += ["", note]
    return ToolReturn(text="\n".join(lines))


def execute(
    prompt: str | None = None,
    model: str | None = None,
    size: str | None = None,
    n: int = 1,
    provider: str | None = None,
    output_dir: str | None = None,
    **kw: Any,
) -> str:
    """Retain the plain-call string contract; registered tools use typed outcomes."""
    return _execute_result(
        prompt=prompt, model=model, size=size, n=n,
        provider=provider, output_dir=output_dir, **kw,
    ).text or ""



# Register as an AgentTool. ``execute`` stays a plain callable so any
# existing import-and-call sites keep working; the return value (an
# AgentTool) is discarded — it's already in the registry.
function(
    name=NAME,
    description=DESCRIPTION,
    parameters=SPEC["parameters"],
    toolset=['core'],
    check_fn=_tool_check_fn,
    path_params={"output_dir": "write", "image_paths": "read", "mask_path": "read"},
)(_execute_result)

__all__ = ["NAME", "SPEC", "execute", "DESCRIPTION", "_tool_check_fn"]
