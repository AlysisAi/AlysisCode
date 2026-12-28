"""Change an existing PDF: the side that starts the work, limits it and saves the result.

The work itself runs in a program of its own (``pdf_program``).
"""

from __future__ import annotations

import hashlib
import importlib.util
import tempfile
from pathlib import Path

from . import pdf_program
from .__main__ import (
    MAX_PAGES,
    MAX_PDF_BYTES,
    _path,
    _pdf_snapshot,
    _pictures,
    _render,
    _shown_path,
    _source_path,
    save_when_allowed,
)
from .pdf_change import request as requests
from .pdf_change.words import Words

CHANGE_SECONDS = 150
_LOOK_SECONDS = 20
_MOST_PREVIEWS = 20
_MAX_PICTURE = 20 * 1024 * 1024


def available() -> bool:
    return importlib.util.find_spec("pypdf") is not None


def form_fields(source: Path, **execution) -> list[dict]:
    """The fields of a form with their options, for whoever is to fill it in."""
    return pdf_program.run({"work": "look", "source": str(source)}, _LOOK_SECONDS, **execution)[
        "form_fields"
    ]


def edit_pdf(
    root: Path,
    source_name: str,
    spec: str,
    output_name: str,
    preview_name: str,
    *,
    read_guard,
    write_guard=None,
    replaces: str | None = None,
    **execution,
) -> dict:
    if not available():
        raise ValueError("Changing a PDF needs the pypdf library, which this engine lacks.")
    request = requests.checked(spec)
    source, output = _source_path(root, source_name), _path(root, output_name)
    preview = _path(root, preview_name)
    if output.suffix.lower() != ".pdf":
        raise ValueError("PDF output must use the .pdf extension.")
    in_place = output.exists() and source.exists() and output.samefile(source)
    if in_place and any(key.startswith("black_out") for edit in request["edits"] for key in edit):
        raise ValueError(
            "Choose a new output path for blacking out: it can't be undone, so the file with the "
            "words stays until the person deletes it."
        )
    data = _pdf_snapshot(source)
    made_from = {source_name: data}
    with tempfile.TemporaryDirectory(prefix=".alysis-pdf-", dir=root) as temp:
        stage = Path(temp)
        for index, edit in enumerate(request["edits"]):
            if "picture" in edit:
                read_guard(edit["picture"])
                picture = _source_path(root, edit["picture"])
                if not picture.is_file() or picture.stat().st_size > _MAX_PICTURE:
                    raise ValueError(f"{edit['picture']} is no picture of up to 20 MB.")
                copy = stage / f"picture-{index}"
                made_from[edit["picture"]] = picture.read_bytes()
                copy.write_bytes(made_from[edit["picture"]])
                edit["picture"] = str(copy)
        before, changed, plain = stage / "before.pdf", stage / "changed.pdf", stage / "plain.pdf"
        before.write_bytes(data)
        work = {"work": "change", "source": before, "output": changed, "preview": plain}
        report = pdf_program.run(
            {**request, **{key: str(value) for key, value in work.items()}},
            CHANGE_SECONDS,
            **execution,
        )
        if report.pop("signed") and in_place:
            raise ValueError(
                "This PDF is digitally signed, and the change ends the signature. Choose a new "
                "output path, so that the signed file stays."
            )
        if changed.stat().st_size > MAX_PDF_BYTES:
            raise ValueError("The changed PDF would be larger than 50 MiB; nothing was written.")
        look_at = report.pop("look_at")
        pages = stage / "preview"
        pages.mkdir()
        shown = look_at[:_MOST_PREVIEWS] or [1]
        rendered = _render(plain, pages, only=shown, **execution)["pages"]
        ready, pictures = changed.read_bytes(), _pictures(pages)
    save_when_allowed(
        root,
        ready,
        output_name,
        pictures,
        preview_name,
        made_from=made_from,
        write_guard=write_guard,
        replaces=replaces,
        **execution,
    )
    words = [word for edit in request["edits"] for word in edit.get("black_out", ())]
    if words and Words(words).within(output.stem.replace("_", " ")):
        report["notes"] = [
            *report.get("notes", ()),
            "The new file's name itself holds a word that was blacked out: choose another.",
        ]
    return {
        "status": "changed",
        "pdf": _shown_path(root, output),
        "pdf_sha256": hashlib.sha256(ready).hexdigest(),
        **report,
        "changed_pages": ", ".join(map(str, look_at[:MAX_PAGES])),
        "pages": [
            {"page": page["page"], "image": str((preview / page["image"]).relative_to(root))}
            for page in rendered
        ],
        "next": "Look at the changed pages with asset_view, and tell the person what notes says.",
    }
