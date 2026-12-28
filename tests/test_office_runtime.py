from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document

from alysis_code.office import office_capability_status
from alysis_code.office.__main__ import _package, _spec, run


def args(root, command="create", **values):
    return SimpleNamespace(
        workspace=str(root),
        command=command,
        format="docx",
        spec="request.json",
        source=None,
        output="result.docx",
        **values,
    )


def test_real_command_creates_editable_file_and_rejects_overwrite(tmp_path):
    request = {
        "blocks": [
            {"kind": "heading", "text": "Ελληνική αναφορά"},
            {"kind": "paragraph", "text": "Original content."},
        ]
    }
    (tmp_path / "request.json").write_text(json.dumps(request), encoding="utf-8")
    created = run(args(tmp_path))
    assert created["status"] == "created"
    assert Document(tmp_path / "result.docx").paragraphs[0].text == "Ελληνική αναφορά"
    original = (tmp_path / "result.docx").read_bytes()
    assert created["sha256"] == hashlib.sha256(original).hexdigest()
    assert created["preview"]["visual_review"] == "not_performed"
    with pytest.raises(ValueError, match="new output"):
        run(args(tmp_path))
    assert (tmp_path / "result.docx").read_bytes() == original
    assert not list(tmp_path.glob(".alysis-office-*"))


def test_file_created_during_inspection_keeps_its_bytes(tmp_path, monkeypatch):
    from alysis_code.office import word

    output = tmp_path / "result.docx"
    inspect = word.inspect

    def competing_write(staged):
        result = inspect(staged)
        output.write_bytes(b"Already published by another writer")
        return result

    monkeypatch.setattr(word, "inspect", competing_write)
    (tmp_path / "request.json").write_text('{"blocks":[{"kind":"paragraph","text":"sample"}]}')
    with pytest.raises(FileExistsError):
        run(args(tmp_path))
    assert output.read_bytes() == b"Already published by another writer"
    assert not list(tmp_path.glob(".alysis-office-*"))


def test_command_rejects_symlink_and_escape_outputs_before_writing(tmp_path):
    (tmp_path / "request.json").write_text('{"blocks":[{"kind":"paragraph","text":"sample"}]}')
    link = tmp_path / "linked"
    link.symlink_to(tmp_path, target_is_directory=True)
    for output in ("linked/result.docx", "../escape.docx"):
        request = args(tmp_path)
        request.output = output
        with pytest.raises(ValueError, match="symbolic|inside"):
            run(request)


def test_hardlinked_inputs_are_read_only_snapshots(tmp_path):
    document = Document()
    document.add_paragraph("Original")
    source = tmp_path / "original.docx"
    document.save(source)
    before = source.read_bytes()
    os.link(source, tmp_path / "checkpoint.docx")
    inspected = run(SimpleNamespace(workspace=str(tmp_path), command="inspect", source=source.name))
    paragraph = inspected["content"]["paragraphs"][0]
    spec = {
        "expected_source_sha256": inspected["source_sha256"],
        "edits": [
            {
                "locator": paragraph["locator"],
                "expected_text_sha256": paragraph["text_sha256"],
                "find": "Original",
                "replace": "Revised",
            }
        ],
    }
    (tmp_path / "request.json").write_text(json.dumps(spec))
    os.link(tmp_path / "request.json", tmp_path / "request-checkpoint.json")
    result = run(
        SimpleNamespace(
            workspace=str(tmp_path),
            command="edit",
            source=source.name,
            spec="request.json",
            output="revised.docx",
        )
    )
    assert result["status"] == "edited"
    assert Document(tmp_path / "revised.docx").paragraphs[0].text == "Revised"
    assert source.read_bytes() == (tmp_path / "checkpoint.docx").read_bytes() == before


def test_missing_renderer_does_not_modify_editable_file(tmp_path, monkeypatch):
    monkeypatch.setattr("alysis_code.office.rendering.renderer_path", lambda: None)
    source = tmp_path / "original.docx"
    Document().save(source)
    original = source.read_bytes()
    with pytest.raises(ValueError, match="preview is unavailable"):
        run(
            SimpleNamespace(
                workspace=str(tmp_path),
                command="render",
                source="original.docx",
                preview_dir="preview",
            )
        )
    assert source.read_bytes() == original
    assert not (tmp_path / "preview").exists()
    assert not list(tmp_path.glob(".alysis-office-*"))


@pytest.mark.parametrize("part", ["source", "text"])
@pytest.mark.parametrize("slip", ["swapped", "dropped", "other"])
def test_a_digest_copied_with_a_slip_is_not_called_a_changed_file(tmp_path, part, slip):
    """A model swapped two characters of the digest, was told that the file had changed, and
    copied the same slip after each new inspection until it gave up."""
    from alysis_code.office import word

    source = tmp_path / "Αναφορά.docx"
    document = Document()
    document.add_paragraph("Σύνολο")
    document.save(source)
    read = word.inspect(source)
    digests = {"source": read["source_sha256"], "text": read["paragraphs"][0]["text_sha256"]}
    right = digests[part]
    middle = len(right) // 2
    at = next(n for n in range(middle, len(right) - 1) if right[n] != right[n + 1])
    digests[part] = {
        "swapped": right[:at] + right[at + 1] + right[at] + right[at + 2 :],
        "dropped": right[:at] + right[at + 1 :],
        "other": hashlib.sha256(b"something else").hexdigest(),
    }[slip]
    spec = {
        "expected_source_sha256": digests["source"],
        "edits": [
            {
                "locator": "paragraph:1",
                "expected_text_sha256": digests["text"],
                "find": "Σύνολο",
                "replace": "Total",
            }
        ],
    }
    (tmp_path / "request.json").write_text(json.dumps(spec))
    with pytest.raises(ValueError) as failed:
        run(
            SimpleNamespace(
                workspace=str(tmp_path),
                command="edit",
                source=source.name,
                spec="request.json",
                output="new.docx",
            )
        )
    message = str(failed.value)
    if slip == "other":  # Content the model has not read: it has to look again.
        assert right not in message and ("changed" in message or "Stale" in message)
    else:
        assert "copied with a mistake" in message and right in message
    assert not (tmp_path / "new.docx").exists()


def test_stale_edit_fails_before_adapter_and_leaves_original(tmp_path):
    source = tmp_path / "original.docx"
    Document().save(source)
    original = source.read_bytes()
    (tmp_path / "request.json").write_text('{"expected_source_sha256":"stale","edits":[]}')
    with pytest.raises(ValueError, match="Source changed"):
        run(
            SimpleNamespace(
                workspace=str(tmp_path),
                command="edit",
                source="original.docx",
                spec="request.json",
                output="edited.docx",
            )
        )
    assert source.read_bytes() == original
    assert not (tmp_path / "edited.docx").exists()


@pytest.mark.parametrize("name", ["../evil.xml", "/evil.xml"])
def test_invalid_office_package_rejected(name):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(name, "<data/>")
    with pytest.raises(ValueError):
        _package(data.getvalue())


@pytest.mark.parametrize("extension", ["docx", "xlsx", "pptx"])
@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("older format", "older or password-protected Office"),
        ("empty", "is empty"),
        ("web page", "not the Office format its name says"),
        ("cut short", "damaged or incomplete"),
        ("damaged", "damaged or incomplete"),
    ],
)
def test_a_file_that_cannot_be_opened_says_why(tmp_path, extension, kind, message):
    whole = io.BytesIO()
    with zipfile.ZipFile(whole, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>" * 200)
    whole = whole.getvalue()
    source = tmp_path / f"αρχείο.{extension}"
    source.write_bytes(
        {
            "older format": bytes.fromhex("D0CF11E0A1B11AE1") + bytes(2000),
            "empty": b"",
            "web page": b"<html><table></table></html>",
            "cut short": whole[:100],
            "damaged": whole[:52] + bytes(20) + whole[72:],
        }[kind]
    )
    with pytest.raises(ValueError, match=message):
        run(SimpleNamespace(workspace=str(tmp_path), command="inspect", source=source.name))


def test_request_saved_with_a_utf8_mark_is_read(tmp_path):
    (tmp_path / "request.json").write_text('{"title":"Αναφορά"}', encoding="utf-8-sig")
    assert _spec(tmp_path / "request.json") == {"title": "Αναφορά"}


@pytest.mark.parametrize("text", ['{"value":NaN}', '{"a":1,"a":2}', "[]"])
def test_request_rejects_ambiguous_json(tmp_path, text):
    path = tmp_path / "request.json"
    path.write_text(text)
    with pytest.raises(ValueError):
        _spec(path)


def test_capability_names_exact_interpreter_and_never_claims_rendered(monkeypatch):
    monkeypatch.setattr("alysis_code.office.renderer_path", lambda: None)
    status = office_capability_status()
    assert status["state"] == "ready"
    assert sys.executable in status["command"]
    assert status["preview"]["state"] == "unavailable"
    assert "not calculated" in status["limits"]
    assert "permissions" in status["guidance"]


def test_cli_describe_and_json_error(tmp_path):
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).parents[1] / "src"))
    for format_name in ("docx", "xlsx", "pptx"):
        result = subprocess.run(
            [sys.executable, "-m", "alysis_code.office", "describe", "--format", format_name],
            env=environment,
            capture_output=True,
            text=True,
            cwd=tmp_path,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["guide"]
    result = subprocess.run(
        [sys.executable, "-m", "alysis_code.office", "inspect", "--source", "missing.docx"],
        env=environment,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout)["status"] == "error"


@pytest.mark.skipif(sys.platform not in {"darwin", "linux", "win32"}, reason="Office renderer")
def test_preview_directory_publication_is_complete_and_exclusive(tmp_path):
    from alysis_code.office.rendering import _publish_directory

    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "page.png").write_bytes(b"complete")
    destination = tmp_path / "preview"
    destination.mkdir()
    with pytest.raises(FileExistsError):
        _publish_directory(stage, destination)
    assert stage.exists() and list(destination.iterdir()) == []
    destination.rmdir()
    _publish_directory(stage, destination)
    assert not stage.exists()
    assert (destination / "page.png").read_bytes() == b"complete"


@pytest.mark.skipif(os.name != "nt", reason="Windows native paths")
@pytest.mark.parametrize(
    "target,suffix", [("pdf", ".pdf"), ("xlsx:Calc MS Excel 2007 XML", ".xlsx")]
)
def test_windows_converter_receives_short_names_and_returns_the_expected_output(
    tmp_path, monkeypatch, target, suffix
):
    from alysis_code.office import rendering

    folder = Path("\\\\?\\" + str(tmp_path.resolve())) / ("a" * 95) / ("b" * 95)
    folder.mkdir(parents=True)
    source = folder / "Etat provisoire.xlsx"
    source.write_bytes(b"source")
    output = folder / "converted"
    output.mkdir()
    seen = []

    def convert(executable, short_inputs, short_output, short_profile, **options):
        [short_input] = short_inputs
        assert short_input.read_bytes() == b"source"
        assert all(
            len(str(path)) < 248 and not str(path).startswith("\\\\?\\")
            for path in (short_input, short_output, short_profile)
        )
        assert options["target_format"] == target
        (short_output / (short_input.stem + suffix)).write_bytes(b"result")
        seen.append(short_input.parent)

    monkeypatch.setattr(rendering, "_convert_with_profile", convert)
    rendering._convert(Path("soffice"), source, output, folder / "profile", target_format=target)
    assert (output / (source.stem + suffix)).read_bytes() == b"result"
    assert source.read_bytes() == b"source" and not seen[0].exists()


@pytest.mark.parametrize("busy", (True, False), ids=("slow but working", "stuck"))
def test_a_conversion_ends_when_it_stops_working_not_when_the_computer_is_slow(
    tmp_path, monkeypatch, busy
):
    from alysis_code.office import rendering
    from alysis_code.patient_wait import PatientLimit

    # Writes a little now and then, far longer than the quiet limit, as on a crowded computer.
    program = tmp_path / "converter.py"
    program.write_text(
        "import sys, time, pathlib\n"
        "for _ in range(30):\n"
        "    time.sleep(0.1)\n"
        + ("    sys.stdout.write('page '); sys.stdout.flush()\n" if busy else "")
        + "pathlib.Path(sys.argv[1]).write_text('done')\n",
        encoding="utf-8",
    )
    result = tmp_path / "result"
    start = rendering._converter_process
    monkeypatch.setattr(
        rendering,
        "_converter_process",
        lambda command, log: start([sys.executable, "-I", str(program), str(result)], log),
    )
    monkeypatch.setattr(rendering, "OFFICE_CONVERSION", PatientLimit(quiet_s=1, longest_s=60))
    arguments = (Path("soffice"), [tmp_path / "a.docx"], tmp_path, tmp_path / "profile")
    if busy:
        rendering._convert_with_profile(*arguments)
        assert result.read_text() == "done"
    else:
        with pytest.raises(ValueError, match="timed out"):
            rendering._convert_with_profile(*arguments)
        assert not result.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows converter Job Object")
def test_windows_converter_descendants_are_contained(tmp_path):
    import psutil

    from alysis_code.office.rendering import _converter_process

    pid_file = tmp_path / "child.pid"
    command = [
        sys.executable,
        "-I",
        "-c",
        (
            "import pathlib,subprocess,sys; "
            "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)']); "
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid))"
        ),
        str(pid_file),
    ]
    with (tmp_path / "log").open("wb") as log, _converter_process(command, log) as process:
        assert process.wait(timeout=15) == 0
        child = psutil.Process(int(pid_file.read_text()))
        assert child.is_running()
    assert not child.is_running()


@pytest.mark.skipif(os.name != "nt", reason="Windows converter Job Object")
def test_windows_converter_is_never_released_without_its_job(tmp_path, monkeypatch):
    from alysis_code.office.rendering import _converter_process

    marker = tmp_path / "started"
    command = [
        sys.executable,
        "-I",
        "-c",
        "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()",
        str(marker),
    ]

    def refuse(_process):
        raise OSError("job allocation refused")

    monkeypatch.setattr("alysis_code._windows_sandbox_job.WindowsSandboxJob", refuse)
    with (
        (tmp_path / "log").open("wb") as log,
        pytest.raises(OSError, match="job allocation refused"),
    ):
        with _converter_process(command, log):
            pytest.fail("converter started without being assigned to an owned job")
    assert not marker.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX renderer process group")
def test_converter_kills_child_even_when_launcher_exits(tmp_path):
    import psutil

    from alysis_code.office.rendering import _convert

    pid_file = tmp_path / "child.pid"
    launcher = tmp_path / "launcher"
    launcher.write_text(
        "#!" + sys.executable + "\nimport subprocess,sys,pathlib\n"
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
    )
    launcher.chmod(0o700)
    converted = tmp_path / "converted"
    converted.mkdir()
    _convert(launcher, tmp_path / "unused.docx", converted, tmp_path / "profile")
    pid = int(pid_file.read_text())
    try:
        for _ in range(50):
            try:
                status = psutil.Process(pid).status()
            except psutil.NoSuchProcess:
                break
            if status == psutil.STATUS_ZOMBIE:
                break
            time.sleep(0.01)
        else:
            pytest.fail("Converter descendant survived its owning process group")
    finally:
        try:
            psutil.Process(pid).kill()
        except psutil.NoSuchProcess:
            pass


@pytest.mark.skipif(os.name != "posix", reason="POSIX cancellation")
def test_signal_during_preview_publication_leaves_no_partial_result(tmp_path, monkeypatch):
    from reportlab.pdfgen.canvas import Canvas

    from alysis_code.office import rendering

    source = tmp_path / "source.docx"
    Document().save(source)
    original = source.read_bytes()
    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", sys.executable)

    def convert(executable, source, destination, profile):
        canvas = Canvas(str(destination / (source.stem + ".pdf")))
        canvas.drawString(60, 700, "Test page")
        canvas.save()

    def interrupted(source, destination):
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(rendering, "_convert", convert)
    monkeypatch.setattr(rendering, "_publish_directory", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run(
            SimpleNamespace(
                workspace=str(tmp_path),
                command="render",
                source="source.docx",
                preview_dir="preview",
            )
        )
    assert not (tmp_path / "preview").exists()
    assert not list(tmp_path.glob(".alysis-office-*"))
    assert source.read_bytes() == original


@pytest.fixture
def no_links(monkeypatch):
    """A USB drive or network folder that cannot hold hard links."""

    def link(*_args, **_kwargs):
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

    monkeypatch.setattr(os, "link", link)


@pytest.mark.skipif(os.name == "nt", reason="Windows publishes by renaming")
def test_files_are_published_to_drives_without_hard_links(tmp_path, no_links):
    (tmp_path / "request.json").write_text(
        '{"blocks":[{"kind":"paragraph","text":"Δοκιμή"}]}', encoding="utf-8"
    )
    result = run(args(tmp_path))
    output = tmp_path / "result.docx"
    assert hashlib.sha256(output.read_bytes()).hexdigest() == result["sha256"]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["request.json", "result.docx"]
    with pytest.raises(ValueError, match="new output path"):
        run(args(tmp_path))


@pytest.mark.skipif(os.name == "nt", reason="Windows publishes by renaming")
def test_a_drive_without_hard_links_never_gets_a_replaced_or_partial_file(
    tmp_path, no_links, monkeypatch
):
    from alysis_code.documents.__main__ import _publish_file

    staged, output = tmp_path / "staged", tmp_path / "output"
    staged.write_bytes(b"new")
    output.write_bytes(b"already there")
    with pytest.raises(FileExistsError):
        _publish_file(staged, output)
    assert output.read_bytes() == b"already there"
    output.unlink()

    def full_disk(source, target):
        target.write(b"n")
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr("shutil.copyfileobj", full_disk)
    with pytest.raises(OSError, match=re.escape(os.strerror(errno.ENOSPC))):
        _publish_file(staged, output)
    assert not output.exists()


@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="Native directory rename")
def test_previews_are_published_to_drives_without_an_exclusive_rename(tmp_path, monkeypatch):
    from alysis_code.office import rendering

    class Library:
        @staticmethod
        def rename(*_args):
            return -1

        renameat2 = renamex_np = rename

    monkeypatch.setattr(rendering.ctypes, "CDLL", lambda *_args, **_kwargs: Library)
    monkeypatch.setattr(rendering.ctypes, "get_errno", lambda: errno.EINVAL)
    stage, destination = tmp_path / "stage", tmp_path / "preview"
    stage.mkdir()
    (stage / "page.png").write_bytes(b"complete")
    rendering._publish_directory(stage, destination)
    assert (destination / "page.png").read_bytes() == b"complete"
    with pytest.raises(FileExistsError):
        rendering._publish_directory(stage, destination)
