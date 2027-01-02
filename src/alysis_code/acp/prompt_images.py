"""The pictures of a prompt, kept in the workspace."""

from __future__ import annotations

import io
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .errors import INTERNAL_ERROR, AcpError
from .prompt import PROMPT_IMAGE_TYPES, PromptImage

# Where the engine keeps images a person pastes, beside the workspace's own files (see clipboard.py).
PROMPT_IMAGE_FOLDER = ".alysis_images"


@dataclass(frozen=True)
class SavedImages:
    """Workspace-relative paths: every picture's file, those that can't be opened, and those from
    earlier messages."""

    files: tuple[str, ...]
    unreadable: tuple[str, ...]
    earlier: tuple[str, ...] = ()

    @property
    def new(self) -> tuple[str, ...]:
        """The pictures the person just sent."""
        return tuple(file for file in self.files if file not in self.earlier)


def _opens(image: PromptImage) -> bool:
    """Whether the picture is whole: a provider refuses the entire request over a broken one."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(image.data)) as picture:
            picture.load()
        return True
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        return False


def save_prompt_images(workspace: Path, images: tuple[PromptImage, ...]) -> SavedImages:
    """Each image as a new file in the workspace's image folder."""
    from ..private_artifact_io import _is_link_like

    root = workspace.resolve()
    folder = root / PROMPT_IMAGE_FOLDER
    if folder.is_symlink() or (folder.exists() and _is_link_like(folder)):
        raise AcpError(
            INTERNAL_ERROR,
            f"{PROMPT_IMAGE_FOLDER} in this folder is a link; images are not saved through one.",
        )
    folder.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    files: list[str] = []
    unreadable: list[str] = []
    earlier: list[str] = []
    for image in images:
        name = f"prompt_{stamp}_{uuid.uuid4().hex[:8]}{PROMPT_IMAGE_TYPES[image.mime_type]}"
        with open(folder / name, "xb") as file:
            file.write(image.data)
        files.append(f"{PROMPT_IMAGE_FOLDER}/{name}")
        if image.earlier:
            earlier.append(files[-1])
        if not _opens(image):
            unreadable.append(files[-1])
    return SavedImages(tuple(files), tuple(unreadable), tuple(earlier))


def images_note(saved: SavedImages, reads_images: bool) -> str:
    """The model-facing line that names a prompt's images, so it can refer to the files."""
    notes: list[str] = []
    if saved.earlier:
        shown = (
            "sent again so that you can still see them" if reads_images else "which you can't see"
        )
        notes.append(
            f"[Images from earlier messages, {shown}, saved in this workspace: "
            f"{', '.join(saved.earlier)}. They are not part of the message the person just sent: "
            "leave them out unless it is about them.]"
        )
    files = ", ".join(saved.new)
    if files and reads_images:
        notes.append(f"[Attached images, also saved in this workspace: {files}]")
    elif files:
        notes.append(
            f"[The person attached images, saved in this workspace: {files}. The model for this "
            "conversation reads text only, so you can't see them: say so in your reply, and offer "
            "what you can do with the files themselves.]"
        )
    if saved.unreadable:
        notes.append(
            f"[Damaged, so you can't see them: {', '.join(saved.unreadable)}. If they matter to "
            "what the person asks now, say so and ask for them again.]"
        )
    return "\n".join(notes)
