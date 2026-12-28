"""Work on PDFs in a program of its own, with limits.

A damaged or hostile PDF can end the PDF library, and with it the program that uses it, keep it busy
forever or fill the memory. So whatever draws or changes pages runs apart: when that goes wrong, only
this one piece of work fails, not the engine with everything that is going on in it.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from alysis_code.engine_program import engine_program

_MOST_MEMORY = 2 * 1024**3
_DRAWING_SECONDS = 60


class NoAnswer(ValueError):
    """The program was ended, or ended by itself, before it was done."""


def run(request: dict, seconds: float, *, data: bytes = b"", **execution) -> dict:
    """The program's answer. The request, which can hold a password, goes in by a pipe."""
    import psutil

    from .__main__ import _check_execution

    command = engine_program("alysis_code.documents.pdf_program", "--alysis-internal-pdf-worker")
    until = time.monotonic() + seconds
    with (
        tempfile.TemporaryFile() as answer,
        tempfile.TemporaryFile() as asked,
        tempfile.TemporaryFile() as failure,
    ):
        asked.write(json.dumps(request).encode() + b"\n")
        asked.write(data)
        asked.seek(0)
        process = subprocess.Popen(
            command,
            stdin=asked,
            stdout=answer,
            stderr=failure,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            while True:
                try:
                    process.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                _check_execution(**execution)
                if time.monotonic() > until:
                    raise NoAnswer(
                        f"This took longer than {seconds:.0f} seconds and was stopped; "
                        "nothing was written. For a long PDF, take fewer pages at once."
                    )
                try:
                    used = psutil.Process(process.pid).memory_info().rss
                except psutil.Error:
                    continue
                if used > _MOST_MEMORY:
                    raise NoAnswer(
                        "This PDF needs more memory than the work here may take, so it was "
                        "stopped and nothing was written."
                    )
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        answer.seek(0)
        try:
            result = json.loads(answer.read())
        except ValueError:
            failure.seek(0)
            if missing := re.findall(rb"No module named '([\w.]+)'", failure.read()):
                raise ValueError(
                    f"This engine lacks a library for this work: {missing[-1].decode()}. "
                    "Nothing was written, and trying again won't help."
                ) from None
            raise NoAnswer(
                "The work ended without a result, so nothing was written. The PDF may be damaged."
            ) from None
    if error := result.get("error"):
        raise ValueError(error)
    return result


def draw(source: bytes | Path, pages: list[dict], **execution) -> None:
    """Draw pages into PNG files. Each entry has page, scale and output, and may have crop."""
    if not pages:
        return
    named = {} if isinstance(source, bytes) else {"source": str(source)}
    try:
        run(
            {"work": "draw", **named, "pages": pages},
            _DRAWING_SECONDS + 5 * len(pages),
            data=source if isinstance(source, bytes) else b"",
            **execution,
        )
    except NoAnswer as exc:
        # In order, so the first page without a picture is the one that did it.
        page = next(
            (p["page"] for p in pages if not Path(p["output"]).is_file()), pages[-1]["page"]
        )
        raise ValueError(
            f"Page {page} can't be drawn: something on it is damaged, or it never comes to an end. "
            "Its text may still be read, and other pages looked at."
        ) from exc


def _draw(source, pages: list[dict]) -> dict:
    import pypdfium2 as pdfium

    from .pdf_reading import open_failure, open_pdf

    try:
        with open_pdf(source) as pdf:
            for wanted in pages:
                with closing(pdf[wanted["page"] - 1]) as page:
                    crop = tuple(wanted.get("crop") or (0, 0, 0, 0))
                    with closing(page.render(scale=wanted["scale"], crop=crop)) as bitmap:
                        # Under its name only once whole: a missing one tells where it ended.
                        packed = io.BytesIO()
                        bitmap.to_pil().save(packed, "PNG", compress_level=wanted.get("pack", 6))
                Path(wanted["output"]).write_bytes(packed.getvalue())
    except pdfium.PdfiumError as exc:
        raise ValueError(open_failure(exc)) from exc
    return {}


def _work(request: dict, data: bytes) -> dict:
    if request["work"] == "draw":
        return _draw(request.get("source") or data, request["pages"])
    if request["work"] == "join":
        from .joining import write_joined

        return write_joined(request["parts"], Path(request["output"]))
    if request["work"] == "connect":
        from .joined_links import connect

        connect(
            Path(request["source"]),
            request["links"],
            request["bookmarks"],
            request["layers"],
            Path(request["output"]),
        )
        return {}
    data = Path(request["source"]).read_bytes()
    if request["work"] == "convert":
        from alysis_code.office.from_pdf import converted

        return converted(data, request["format"], request["pages"], Path(request["output"]))
    from .pdf_change.worker import change, look

    if request["work"] == "look":
        return look(data, request.get("password"))
    result, plain, answer = change(data, request)
    Path(request["output"]).write_bytes(result)
    Path(request["preview"]).write_bytes(plain)
    return answer


def main() -> int:
    asked = sys.stdin.buffer.read()
    request, _, data = asked.partition(b"\n")
    try:
        answer = _work(json.loads(request), data)
    except ImportError:
        raise
    except ValueError as exc:
        answer = {"error": str(exc)}
    except (MemoryError, RecursionError):
        answer = {"error": "This PDF needs more memory than the work here may take."}
    except Exception as exc:  # noqa: BLE001 - a damaged file fails in any way
        answer = {
            "error": "This PDF has something that can't be handled here "
            f"({type(exc).__name__}), so nothing was written."
        }
    sys.stdout.buffer.write(json.dumps(answer).encode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
