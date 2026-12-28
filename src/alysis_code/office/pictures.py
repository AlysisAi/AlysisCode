"""Pictures from the workspace for new Word files and presentations."""

from __future__ import annotations

import io
from pathlib import Path

from PIL import ExifTags, Image, ImageOps

from ..unicode_text import existing_path_spelling

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000


def image_bytes(value: object, workspace: Path) -> tuple[bytes, int, int]:
    """The bytes and the size of a workspace picture for a new document, turned upright."""
    if not isinstance(value, str) or not value or ":" in value or "\\" in value:
        raise ValueError("Image path must be a relative workspace path")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Image path must be inside the workspace without traversal")
    root = workspace.resolve()
    candidate = root
    named = existing_path_spelling(root, root / relative, alike=True)
    for part in named.relative_to(root).parts:
        candidate /= part
        if candidate.is_symlink():
            raise ValueError("Image path must not contain symbolic links")
    if not candidate.resolve().is_relative_to(root) or not candidate.is_file():
        raise ValueError("Image must be a regular file inside the workspace")
    info = candidate.stat()
    if info.st_size > MAX_IMAGE_BYTES:
        raise ValueError("Image must be at most 20 MiB")
    data = candidate.read_bytes()
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image must be at most 20 MiB")
    try:
        # The size is checked before anything is decoded. Pillow's own warning about large
        # images can't do it: turning it into an error changes every thread of the process.
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            # Phone photos with extra data (depth, HDR) are JPEG files Pillow names MPO.
            if image.format not in {"PNG", "JPEG", "MPO"} or width * height > MAX_IMAGE_PIXELS:
                raise ValueError("Image must be PNG/JPEG with at most 25 million pixels")
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            if image.format == "MPO" or image.getexif().get(ExifTags.Base.Orientation, 1) != 1:
                # Cameras store a turned photo as a note beside unturned pixels. Office
                # files show the pixels, so turn them.
                upright = io.BytesIO()
                icc = image.info.get("icc_profile")
                turned = ImageOps.exif_transpose(image)
                file_format = "PNG" if image.format == "PNG" else "JPEG"
                turned.save(upright, file_format, quality=95, icc_profile=icc)
                data, (width, height) = upright.getvalue(), turned.size
    except (
        OSError,
        SyntaxError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise ValueError("Image could not be safely decoded") from exc
    return data, width, height
