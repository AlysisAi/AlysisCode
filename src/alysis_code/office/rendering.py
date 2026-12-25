"""Optional host-configured Office rendering. No downloads or user-profile reuse."""

from __future__ import annotations

import ctypes
import errno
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

from alysis_code.documents.__main__ import _check_execution, _path, _publish_preview, _render
from alysis_code.office import renderer_path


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


def _convert(executable: Path, source: Path, destination: Path, profile: Path, **options) -> None:
    if os.name != "nt":
        _convert_with_profile(executable, source, destination, profile, **options)
        return
    # LibreOffice needs conventional filesystem paths and a short private profile.
    # Python can still stage and publish in the Owl's original long-path workspace.
    with tempfile.TemporaryDirectory(prefix="ao-") as temp:
        stage = Path(temp)
        profile = stage / "p"
        local_source = _conventional_windows_path(source)
        local_destination = _conventional_windows_path(destination)
        extension = options.get("target_format", "pdf").split(":", 1)[0]
        expected = source.stem + "." + extension
        if max(len(str(local_source)), len(str(local_destination / expected))) < 248:
            _convert_with_profile(executable, local_source, local_destination, profile, **options)
            return
        short_source = stage / ("document" + source.suffix)
        short_output = stage / "out"
        short_output.mkdir()
        shutil.copyfile(source, short_source)
        _convert_with_profile(executable, short_source, short_output, profile, **options)
        result = short_output / ("document." + extension)
        if result.is_file() and not result.is_symlink():
            shutil.copyfile(result, destination / expected)


def _conventional_windows_path(path: Path) -> Path:
    text = str(path)
    if text.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + text[8:])
    return Path(text.removeprefix("\\\\?\\"))


def _convert_with_profile(
    executable: Path,
    source: Path,
    destination: Path,
    profile: Path,
    *,
    target_format: str = "pdf",
    timeout_seconds: float = 90,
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
        str(source),
    ]
    # Log to a file instead of an unbounded PIPE. The entire temporary tree is removed on exit.
    with (
        _cancellation(),
        (destination / "converter.log").open("wb") as log,
        _converter_process(command, log) as process,
    ):
        try:
            deadline = time.monotonic() + timeout_seconds
            while process.poll() is None:
                if cancel_check and cancel_check():
                    raise KeyboardInterrupt
                remaining = deadline - time.monotonic()
                if remaining <= 0:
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
            raise ValueError("Office rendering timed out; no preview was published.") from exc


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
        return result
