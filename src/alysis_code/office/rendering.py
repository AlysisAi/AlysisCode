"""Optional host-configured Office rendering. No downloads or user-profile reuse."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from alysis_code.documents.__main__ import (
    PreviewLimitError,
    _check_execution,
    _path,
    _pictures,
    _publish_preview,
    _render,
    _shown_path,
    _source_path,
    keep_reviews_out_of_git,
    save_when_allowed,
)
from alysis_code.execution_deadline import deadline_timeout_or_raise
from alysis_code.office import office_format, renderer_path
from alysis_code.office.macros import without_macros
from alysis_code.patient_wait import (
    OFFICE_CONVERSION,
    PatientLimit,
    ProgressWatch,
    process_tree_work,
)


def _check_renderable(source, *, embedded=False) -> None:
    from .__main__ import _package

    with zipfile.ZipFile(source) as archive:
        for name in archive.namelist():
            if any(part in name.lower() for part in ("vbaproject", "/activex/")):
                raise ValueError("Embedded programs and macros cannot be rendered by this helper.")
            if "/embeddings/" in name.lower():
                # Ordinary PowerPoint/Word charts contain a data workbook. A
                # blanket embeddings rejection treated that data as a program.
                # Validate the actual OOXML package; keep OLE/programs, macros,
                # external content and nested embeddings outside this renderer.
                if embedded or not name.lower().endswith(".xlsx"):
                    raise ValueError(
                        "Embedded programs and macros cannot be rendered by this helper."
                    )
                data = archive.read(name)
                try:
                    _package(data)
                    with zipfile.ZipFile(io.BytesIO(data)) as workbook:
                        if "xl/workbook.xml" not in workbook.namelist():
                            raise ValueError("Embedded chart data must be an OOXML workbook.")
                    _check_renderable(io.BytesIO(data), embedded=True)
                except zipfile.BadZipFile:
                    raise ValueError(
                        "Embedded chart data must be a valid OOXML workbook."
                    ) from None
            if name.endswith(".rels"):
                for relation in ET.fromstring(archive.read(name)):
                    if relation.attrib.get("TargetMode") == "External" and not relation.attrib.get(
                        "Type", ""
                    ).endswith("/hyperlink"):
                        raise ValueError(
                            "Linked external document content must be removed before rendering."
                        )


@contextmanager
def _cancellation():
    def cancelled(signum, frame):
        raise KeyboardInterrupt

    old = None
    if threading.current_thread() is threading.main_thread():
        old = signal.signal(signal.SIGTERM, cancelled)
    try:
        yield
    finally:
        if old is not None:
            signal.signal(signal.SIGTERM, old)


def _publish_directory(source: Path, destination: Path) -> None:
    """Publish a complete directory atomically without replacing even an empty one."""
    if os.name == "nt":
        # On Windows rename always refuses an existing destination.
        source.rename(destination)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(os.fsencode(source), os.fsencode(destination), 4)  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        result = rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    else:
        raise ValueError("Atomic Office preview publication is not supported on this platform.")
    if result:
        code = ctypes.get_errno()
        if code not in (errno.EEXIST, errno.ENOTEMPTY):
            # USB drives, network folders and folders on another disk may not take this rename.
            _publish_preview(source, destination)
            return
        raise OSError(code, os.strerror(code), str(destination))


@contextmanager
def _converter_process(command, log):
    if os.name == "nt":
        from alysis_code._windows_sandbox_job import WindowsSandboxJob

        # This trusted launcher blocks on stdin. The converter and all its children
        # inherit our kill-on-close job before they can open the document.
        launcher = (
            "import subprocess,sys; "
            "sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL) "
            "if sys.stdin.buffer.read(1) == b'1' else 1)"
        )
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", launcher, *command],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        job = None
        try:
            job = WindowsSandboxJob(process)
            process.stdin.write(b"1")
            process.stdin.close()
            yield process
        finally:
            try:
                if job is not None:
                    try:
                        job.terminate_and_drain()
                    finally:
                        job.close()
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                process.stdin.close()
        return

    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
    )
    try:
        yield process
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.kill()
        process.wait()


def _convert(
    executable: Path, sources: Path | list[Path], destination: Path, profile: Path, **options
) -> None:
    """Convert one file, or several with different names in one start of LibreOffice."""
    sources = [sources] if isinstance(sources, Path) else sources
    if os.name != "nt":
        _convert_with_profile(executable, sources, destination, profile, **options)
        return
    # LibreOffice needs conventional filesystem paths and a short private profile.
    # Python can still stage and publish in the Owl's original long-path workspace.
    with tempfile.TemporaryDirectory(prefix="ao-") as temp:
        stage = Path(temp)
        profile = stage / "p"
        local_sources = [_conventional_windows_path(source) for source in sources]
        local_destination = _conventional_windows_path(destination)
        extension = options.get("target_format", "pdf").split(":", 1)[0]
        expected = [source.stem + "." + extension for source in sources]
        paths = [*local_sources, *(local_destination / name for name in expected)]
        if max(len(str(path)) for path in paths) < 248:
            _convert_with_profile(executable, local_sources, local_destination, profile, **options)
            return
        short_sources = []
        for number, source in enumerate(sources):
            short_sources.append(stage / f"document{number}{source.suffix}")
            shutil.copyfile(source, short_sources[-1])
        short_output = stage / "out"
        short_output.mkdir()
        _convert_with_profile(executable, short_sources, short_output, profile, **options)
        for number, name in enumerate(expected):
            result = short_output / f"document{number}.{extension}"
            if result.is_file() and not result.is_symlink():
                shutil.copyfile(result, destination / name)


def _conventional_windows_path(path: Path) -> Path:
    text = str(path)
    if text.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + text[8:])
    return Path(text.removeprefix("\\\\?\\"))


def _convert_with_profile(
    executable: Path,
    sources: list[Path],
    destination: Path,
    profile: Path,
    *,
    target_format: str = "pdf",
    timeout_seconds: float = OFFICE_CONVERSION.longest_s,
    cancel_check: Callable[[], bool] | None = None,
) -> None:
    profile.mkdir()
    (profile / "user").mkdir()
    # DisableActiveContent also hides ordinary OOXML charts. Reject programs,
    # macros and external data in _check_renderable; disable macro execution
    # here without suppressing the validated chart data itself.
    (profile / "user/registrymodifications.xcu").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
        '<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>'
        '<prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>'
        '</item><item oor:path="/org.openoffice.Office.Calc/Formula/Load">'
        '<prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop>'
        "</item></oor:items>",
        encoding="utf-8",
    )
    command = [
        str(executable),
        "-env:UserInstallation=" + profile.as_uri(),
        "--headless",
        "--nologo",
        "--nodefault",
        "--norestore",
        "--convert-to",
        target_format,
        "--outdir",
        str(destination),
        *map(str, sources),
    ]
    # Log to a file instead of an unbounded PIPE. The entire temporary tree is removed on exit.
    with (
        _cancellation(),
        (destination / "converter.log").open("wb") as log,
        _converter_process(command, log) as process,
    ):
        try:
            deadline = time.monotonic() + timeout_seconds
            watch = ProgressWatch(
                PatientLimit(min(OFFICE_CONVERSION.quiet_s, timeout_seconds), timeout_seconds),
                lambda: process_tree_work(process.pid),
            )
            while process.poll() is None:
                if cancel_check and cancel_check():
                    raise KeyboardInterrupt
                remaining = deadline - time.monotonic()
                if remaining <= 0 or watch.verdict() is not None:
                    raise subprocess.TimeoutExpired(command, timeout_seconds)
                try:
                    process.wait(timeout=min(0.2, remaining))
                except subprocess.TimeoutExpired:
                    continue
            status = process.returncode
            if status:
                raise ValueError(
                    f"Office renderer failed (exit {status}); no preview was published."
                )
        except subprocess.TimeoutExpired as exc:
            raise PreviewLimitError(
                "Office rendering timed out; no preview was published."
            ) from exc


def render(source: Path, preview: Path, root: Path, source_hash: str, **conversion_options) -> dict:
    with _cancellation():
        return _render_office(source, preview, root, source_hash, **conversion_options)


def _render_office(
    source: Path,
    preview: Path,
    root: Path,
    source_hash: str,
    *,
    execution_deadline=None,
    **conversion_options,
) -> dict:
    execution_options = {
        "execution_deadline": execution_deadline,
        "cancel_check": conversion_options.get("cancel_check"),
    }
    _check_execution(**execution_options)
    executable = renderer_path()
    if executable is None:
        raise ValueError(
            "Office preview is unavailable: the host must configure ALYSIS_OFFICE_SOFFICE. The editable file remains usable."
        )
    if preview.exists():
        raise ValueError("Use a new preview directory for every revision.")
    _check_renderable(source)
    with tempfile.TemporaryDirectory(prefix=".alysis-office-render-", dir=root) as temp:
        stage = Path(temp)
        converted = stage / "converted"
        converted.mkdir()
        _convert(executable, source, converted, stage / "profile", **conversion_options)
        pdf = converted / (source.stem + ".pdf")
        if not pdf.is_file() or pdf.is_symlink():
            raise ValueError("Office renderer did not create its expected PDF.")
        pages = stage / "preview"
        pages.mkdir()
        shutil.copyfile(pdf, pages / "preview.pdf")
        # A long table or report is a good file, even when its preview cannot hold every page.
        result = _render(pages / "preview.pdf", pages, first_pages=True, **execution_options)
        # A rendering defect is precisely when the caller needs these images.
        # Preserve the observations and publish the preview; artifact_check
        # records the failed bounds check separately from conversion success.
        result.update(
            {
                "status": "rendered",
                "source_sha256": source_hash,
                "renderer": "LibreOffice",
                "formula_calculation": "not_verified",
                "pdf": str((preview / "preview.pdf").relative_to(root)),
            }
        )
        for page in result["pages"]:
            page["image"] = str((preview / page["image"]).relative_to(root))
        (pages / "preview.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _path(root, str(preview))
        _check_execution(**execution_options)
        preview.parent.mkdir(parents=True, exist_ok=True)
        _publish_directory(pages, preview)
        keep_reviews_out_of_git(preview)
        return result


def convert_to_pdf(
    root: Path,
    source_name: str,
    output_name: str,
    preview_name: str,
    *,
    write_guard=None,
    replaces: str | None = None,
    execution_deadline=None,
    cancel_check=None,
) -> dict:
    """Save an Office file as a PDF that looks like it, with an image of each page to look at."""
    from .__main__ import MAX_FILE, _package, _read

    if renderer_path() is None:
        raise ValueError(
            "Nothing was written: saving an Office file as a PDF with its own look needs "
            "LibreOffice, which this computer doesn't have. Another installed program that opens the file "
            "and saves PDFs may do it. A PDF made from Markdown would hold the text but not the "
            "look of the file. If you make one and it looks different, tell the person what differs "
            "and that with LibreOffice installed the PDF keeps the look."
        )
    source = _source_path(root, source_name)
    output = _path(root, output_name)
    if output.suffix.lower() != ".pdf":
        raise ValueError("PDF output must use the .pdf extension.")
    data = _read(source, MAX_FILE)
    _package(data)
    with tempfile.TemporaryDirectory(prefix=".alysis-pdf-", dir=root) as temp:
        stage = Path(temp)
        snapshot = stage / f"document.{office_format(source)}"
        snapshot.write_bytes(without_macros(data))
        # The pictures are named from here as they will be from the person's folder.
        pages = stage / preview_name
        result = render(
            snapshot,
            pages,
            stage,
            hashlib.sha256(data).hexdigest(),
            execution_deadline=execution_deadline,
            timeout_seconds=deadline_timeout_or_raise(
                execution_deadline,
                OFFICE_CONVERSION.longest_s,
                reserve_seconds=1.0,
                operation="document_operation",
            ),
            cancel_check=cancel_check,
        )
        ready, pictures = (pages / "preview.pdf").read_bytes(), _pictures(pages)
    save_when_allowed(
        root,
        ready,
        output_name,
        pictures,
        preview_name,
        made_from={source_name: data},
        write_guard=write_guard,
        replaces=replaces,
        execution_deadline=execution_deadline,
        cancel_check=cancel_check,
    )
    return result | {
        "status": "created",
        "pdf": _shown_path(root, output),
        "editable_source": _shown_path(root, source),
    }
