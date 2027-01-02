"""Bounded Office helpers exposed through the ordinary authorized shell tool."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import io
import json
import os
import re
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath

from alysis_code.documents.__main__ import (
    _path,
    _shown_path,
    _source_path,
    _there,
    save_file,
)
from alysis_code.file_classification import binary_content_description
from alysis_code.office import FORMATS, office_capability_status, office_format
from alysis_code.office.digests import require_digest
from alysis_code.office.strict import declares_entities, is_strict

MAX_SPEC = 2 * 1024 * 1024
MAX_FILE = 50 * 1024 * 1024
MAX_PART = 20 * 1024 * 1024
MAX_EXPANDED = 100 * 1024 * 1024
# A worksheet of a million rows that is only read, a row at a time and never held as a whole.
MAX_SHEETS_READ = 1024 * 1024 * 1024
# How many cells a remark names.
_MAX_NAMED = 5


class _TooLarge(ValueError):
    """A sound file beyond the limits for opening it as a whole."""


def _read(path: Path, limit: int) -> bytes:
    # Inputs are read into private snapshots, never modified in place. Checkpoint
    # storage can hold another hard link to an otherwise ordinary workspace file.
    if not _there(path).is_file():
        raise ValueError("Input must be an existing regular file.")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(
            f"This file is larger than {limit // 2**20} MB, so it can't be opened here. "
            "A smaller copy, or one split into parts, can be."
        )
    return data


def written_out_spec(value: str) -> bool:
    """Whether a request stands in the call itself: JSON, not the path of a file."""
    return value.lstrip().startswith(("{", "["))


def spec_there(root: Path, value: str) -> bool:
    try:
        return _path(root, value).exists()
    except OSError:  # Longer than a file name can be.
        return False


def spec_file(root: Path, value: str) -> Path:
    """The file a request is read from. A request in plain words is no path: it says so."""
    if not spec_there(root, value):
        raise ValueError(
            "spec is neither JSON nor a file with JSON in this folder: "
            f"{value[:80]!r}. describe, with the file as source, shows the form it takes."
        )
    return _path(root, value)


def _spec(path: Path) -> dict:
    return _parsed_spec(_read(path, MAX_SPEC))


def _open_at(text: str) -> str:
    """Which object or list a piece of JSON has begun and not ended, such as ``changes[0]``."""
    path: list[str | int] = []  # An object by its newest key, a list by the place in it.
    for token in re.findall(r'"(?:[^"\\]|\\.)*"\s*:?|[][{},]', text, re.DOTALL):
        if token in "{[":
            path.append("" if token == "{" else 0)
        elif token in "}]":
            del path[-1:]
        elif path and token == "," and isinstance(path[-1], int):
            path[-1] += 1
        elif path and token.endswith(":") and isinstance(path[-1], str):
            path[-1] = "." + token[:-1].rstrip()[1:-1]
    return "".join(f"[{part}]" if isinstance(part, int) else part for part in path[:-1]).lstrip(".")


def _broken_json(error: json.JSONDecodeError) -> str:
    """Says where the text of a request breaks, so that it can be mended in one try."""
    before, after = error.doc[: error.pos], error.doc[error.pos :]
    message = (
        f"The request is not valid JSON. {error.msg.removesuffix(' at')} after {before[-60:]!r}"
    )
    message += f", before {after[:30]!r}." if after else ", where the text ends."
    inside = _open_at(before)
    return f"{message} There {inside} is not closed yet." if inside else message


def _parsed_spec(data: bytes) -> dict:
    if len(data) > MAX_SPEC:
        raise ValueError("Input exceeds the supported size limit.")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Request JSON contains duplicate keys.")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError("Request JSON must use finite numbers.")

    text = data.decode("utf-8-sig")  # Windows programs may add a UTF-8 mark.
    try:
        value = json.loads(text, object_pairs_hook=unique, parse_constant=invalid_constant)
    except json.JSONDecodeError as error:
        raise ValueError(_broken_json(error)) from error
    if not isinstance(value, dict):
        raise ValueError("Request JSON must be an object.")
    return value


def _package(data: bytes, *, by_row: bool = False) -> None:
    """Bound package expansion before passing a snapshot to format libraries.

    ``by_row`` is for a workbook whose sheets are only read through, however long they are.
    """
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise ValueError(_not_a_package(data))
    try:
        _check_package(data, by_row=by_row)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as exc:
        raise ValueError("This file is damaged or incomplete, so it can't be opened.") from exc


def _check_package(data: bytes, *, by_row: bool) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        sheets = {
            entry.filename
            for entry in entries
            if by_row and entry.filename.startswith("xl/worksheets/")
        }
        whole = sum(entry.file_size for entry in entries if entry.filename not in sheets)
        long = sum(entry.file_size for entry in entries if entry.filename in sheets)
        if len(entries) > 5000 or whole > MAX_EXPANDED or long > MAX_SHEETS_READ:
            raise _TooLarge(
                f"This file is too large to open here: it is {(whole + long) / 2**20:.0f} MB "
                "unpacked. Nothing is wrong with the file."
            )
        names = set()
        for entry in entries:
            name = entry.filename
            if (
                name in names
                or "\\" in name
                or name.startswith("/")
                or ".." in PurePosixPath(name).parts
            ):
                raise ValueError("Office package contains duplicate or invalid entries.")
            names.add(name)
            if entry.flag_bits & 1:
                raise ValueError("Encrypted Office parts are unsupported.")
            # Reading the cells needs the texts they share, but no picture.
            largest = MAX_EXPANDED if by_row else MAX_PART
            if entry.file_size > largest and name not in sheets:
                raise _TooLarge(
                    f"This file is too large to open here: {name} is "
                    f"{entry.file_size / 2**20:.0f} MB unpacked, over the limit of "
                    f"{largest // 2**20} MB for one part (a sheet, slide or picture). Nothing is "
                    "wrong with the file."
                )
            if name.endswith((".xml", ".rels")) and declares_entities(archive, entry):
                raise ValueError("Office XML entities are unsupported.")
        if "[Content_Types].xml" not in names:
            raise ValueError("Input is not an Office Open XML package.")
    if is_strict(data):
        raise ValueError(
            "This file was saved in Office's \"Strict Open XML\" variant, which can't be read here. "
            "In Office, Save As the ordinary Word, Excel or PowerPoint format makes a copy that can."
        )


def _bring_in_rows(root: Path, spec: dict, *, read_guard, **execution) -> None:
    """Replace each sheet's rows_from with the rows it names in another workbook."""
    from alysis_code.documents.__main__ import _check_execution

    from .cell_reading import copied_rows

    sheets, changes = spec.get("sheets"), spec.get("changes")
    added = [
        change.get("add_sheet")
        for change in (changes if isinstance(changes, list) else ())
        if isinstance(change, dict)
    ]
    for sheet in [*(sheets if isinstance(sheets, list) else ()), *added]:
        if not isinstance(sheet, dict) or "rows_from" not in sheet:
            continue
        wanted = sheet.pop("rows_from")
        if "rows" in sheet:
            raise ValueError("Give a sheet rows or rows_from, not both.")
        if (
            not isinstance(wanted, dict)
            or set(wanted) != {"source", "cells"}
            or not all(isinstance(value, str) and value for value in wanted.values())
        ):
            raise ValueError("rows_from needs source, a workbook's path, and cells, a range in it.")
        path = _source_path(root, wanted["source"])
        if _format(path) != "xlsx":
            raise ValueError("rows_from reads .xlsx workbooks.")
        if read_guard is not None:
            read_guard(wanted["source"])
        data = _read(path, MAX_FILE)
        _package(data, by_row=True)
        sheet["rows"] = copied_rows(
            data, wanted["cells"], check=lambda: _check_execution(**execution)
        )


def read_cells(
    root: Path,
    source: str,
    cells: str | None,
    output: str | None,
    *,
    find: str | None = None,
    write_guard,
    **execution,
) -> dict:
    """Part of a workbook's cells, those that hold the words to find, or all as a CSV file."""
    from alysis_code.documents.__main__ import _check_execution

    from .cell_reading import find_cells, read_part, save_csv

    path = _source_path(root, source)
    data = _read(path, MAX_FILE)
    _package(data, by_row=True)

    def check() -> None:
        _check_execution(**execution)

    if find is not None:
        found = {"status": "searched", **find_cells(data, find, cells, check=check)}
    elif output is None:
        found = {"status": "inspected", **read_part(data, cells, check=check)}
    else:
        found = {
            "status": "created",
            "output": output,
            **save_csv(
                data,
                cells,
                _path(root, output),
                allow=lambda: write_guard(output),
                check=check,
            ),
        }
    return {
        "format": "xlsx",
        "source": _shown_path(root, path),
        "source_sha256": hashlib.sha256(data).hexdigest(),
        **found,
    }


def _not_a_package(data: bytes) -> str:
    """Why bytes under an Office name can't be opened, in the person's terms."""
    from alysis_code.bots.documents import ENCRYPTED_PACKAGE_STREAMS, compound_stream_names

    if not data:
        return "This file is empty."
    if ENCRYPTED_PACKAGE_STREAMS <= compound_stream_names(data):
        return (
            "This file is protected with a password, so it can't be opened. A copy saved without "
            "the password works."
        )
    kind = binary_content_description(data)
    if data.startswith(b"PK"):
        return "This file is damaged or incomplete, so it can't be opened."
    return (
        f"This file is {kind or 'plain text'}, not the Office format its name says, so it can't be "
        "opened. Use a copy saved in that format, or its real extension."
    )


def _adapter(format_name: str):
    return importlib.import_module("alysis_code.office." + FORMATS[format_name][0])


def _format(path: Path) -> str:
    name = office_format(path)
    if name is None:
        raise ValueError(
            "Only .docx, .xlsx and .pptx files, and the same with macros (.docm, .xlsm, .pptm), "
            "are supported."
        )
    return name


def run(args) -> dict:
    if args.command == "describe":
        adapter = _adapter(args.format)
        return {
            "format": args.format,
            "guide": adapter.GUIDE,
            "example": adapter.example_spec()
            if hasattr(adapter, "example_spec")
            else adapter.GUIDE["create"],
        }
    root = Path(args.workspace).resolve(strict=True)
    source = _source_path(root, args.source) if getattr(args, "source", None) else None
    spec = spec_path = None
    if request := getattr(args, "spec", None):
        if written_out_spec(request):
            spec = _parsed_spec(request.encode("utf-8"))
        else:
            spec_path = spec_file(root, request)
            spec = _spec(spec_path)
    format_name = args.format if args.command == "create" else _format(source)
    input_check = None
    if format_name == "xlsx" and spec is not None:
        from .request_spelling import respelled

        spec = respelled(spec)
    if format_name == "xlsx" and spec is not None and "input_check" in spec:
        input_check = spec.pop("input_check")
        if not isinstance(input_check, dict):
            raise ValueError("input_check must be an object")
    if args.command in {"create", "edit"} and format_name == "xlsx":
        _bring_in_rows(
            root,
            spec,
            read_guard=getattr(args, "read_guard", None),
            execution_deadline=getattr(args, "execution_deadline", None),
            cancel_check=getattr(args, "cancel_check", None),
        )
    if args.command == "inspect" and spec is not None and (input_check is None or spec):
        raise ValueError("An XLSX inspect spec accepts only input_check")

    def check_inputs(path, stage, *, fresh_baseline=False):
        from .input_checks import verify

        return verify(
            path,
            input_check,
            stage,
            fresh_baseline=fresh_baseline,
            execution_deadline=getattr(args, "execution_deadline", None),
            cancel_check=getattr(args, "cancel_check", None),
        )

    if args.command == "recalculate" and format_name != "xlsx":
        raise ValueError("Recalculation requires an .xlsx workbook.")
    output = _path(root, args.output) if getattr(args, "output", None) else None
    replaces = getattr(args, "replaces", None)
    if output is not None:
        # A file with macros under the name of one without, or the reverse, doesn't open.
        extension = source.suffix.lower() if source is not None else "." + format_name
        if output.suffix.lower() != extension:
            raise ValueError(f"Output extension must match the document format: {extension}.")
        if output == spec_path or (output.exists() and replaces is None):
            raise ValueError("Choose a new output path; existing files stay as they are.")
    data = _read(source, MAX_FILE) if source else None
    source_hash = hashlib.sha256(data).hexdigest() if data is not None else None
    if data is not None:
        try:
            _package(data)
        except _TooLarge as exc:
            if args.command != "inspect" or format_name != "xlsx" or input_check is not None:
                raise
            from alysis_code.documents.__main__ import _check_execution

            from .cell_reading import overview

            _package(data, by_row=True)
            return {
                "status": "inspected",
                "format": format_name,
                "source": _shown_path(root, source),
                "source_sha256": source_hash,
                "content": overview(
                    data,
                    str(exc),
                    check=lambda: _check_execution(
                        getattr(args, "execution_deadline", None),
                        getattr(args, "cancel_check", None),
                    ),
                ),
            }
    if args.command == "edit" and not spec.get("expected_source_sha256"):
        raise ValueError(
            "The spec needs expected_source_sha256: copy source_sha256 from inspect, which shows "
            "which version of the file the changes are for."
        )
    if args.command == "edit":
        require_digest(
            spec["expected_source_sha256"],
            source_hash,
            "expected_source_sha256",
            "Source changed: inspect it again and use its expected_source_sha256.",
        )
    replaced: list[dict] = []
    if args.command == "edit" and format_name == "xlsx" and isinstance(spec.get("changes"), list):
        from alysis_code.documents.__main__ import _check_execution

        from .cell_reading import every_place

        spec["changes"], replaced = every_place(
            data,
            spec["changes"],
            check=lambda: _check_execution(
                getattr(args, "execution_deadline", None), getattr(args, "cancel_check", None)
            ),
        )
    with tempfile.TemporaryDirectory(prefix=".alysis-office-", dir=root) as temp:
        stage = Path(temp)
        snapshot = stage / ("source." + format_name)
        if data is not None:
            snapshot.write_bytes(data)
        if args.command == "render":
            from alysis_code.office.macros import without_macros
            from alysis_code.office.rendering import render

            snapshot.write_bytes(without_macros(data))
            return render(snapshot, _path(root, args.preview_dir), root, source_hash)
        adapter = _adapter(format_name)
        if args.command == "inspect":
            return {
                "status": "inspected",
                "format": format_name,
                "source": _shown_path(root, source),
                "source_sha256": source_hash,
                "content": adapter.inspect(snapshot),
                **(
                    {"input_check": check_inputs(snapshot, stage)}
                    if input_check is not None
                    else {}
                ),
            }
        staged_output = stage / ("result." + format_name)
        if args.command == "create":
            if format_name in {"docx", "pptx"}:
                details = adapter.create(
                    spec, staged_output, root, read_guard=getattr(args, "read_guard", None)
                )
            else:
                details = adapter.create(spec, staged_output, root)
        elif args.command == "edit":
            details = adapter.edit(snapshot, spec, staged_output, root)
            if replaced:
                details["replaced_everywhere"] = replaced
        else:
            details = {}

        calculation, attention, as_text, empty = None, [], None, None
        made_from = snapshot if args.command == "edit" else None
        saved_here = source_hash is not None and getattr(args, "saved_here", None) == source_hash
        added_cells = details.pop("added_cells", [])
        left_out_cells = details.pop("left_out_cells", [])
        has_formulas = format_name == "xlsx" and details.get("formula_count", 0) > 0
        if details.pop("results_kept", False) and has_formulas:
            calculation = {
                "state": "unchanged",
                "formula_count": details["formula_count"],
                "guidance": "No value and no formula changed, so every formula keeps the result "
                "that was saved with the file.",
            }
        elif args.command == "recalculate" or (
            has_formulas and office_capability_status()["calculation"]["state"] == "configured"
        ):
            from alysis_code.execution_deadline import deadline_timeout_or_raise
            from alysis_code.office.calculation import UnknownToCalculator, recalculate, work_out
            from alysis_code.patient_wait import OFFICE_CONVERSION

            calculated = stage / "calculated.xlsx"
            try:
                calculation = recalculate(
                    snapshot if args.command == "recalculate" else staged_output,
                    calculated,
                    root,
                    made_from=made_from,
                    timeout_seconds=deadline_timeout_or_raise(
                        getattr(args, "execution_deadline", None),
                        OFFICE_CONVERSION.longest_s,
                        reserve_seconds=1.0,
                        operation="document_operation",
                    ),
                    cancel_check=getattr(args, "cancel_check", None),
                )
            except ValueError as error:
                # The edit itself is sound: a workbook made in Excel may use formulas this
                # calculator doesn't take, and Excel works them out when it opens the file.
                if args.command != "edit" or (
                    details.get("edit_profile") != "cells_in_place"
                    and not isinstance(error, UnknownToCalculator)
                ):
                    raise
                calculated.unlink(missing_ok=True)
                calculation = work_out(
                    staged_output, calculated, made_from=made_from, saved_here=saved_here
                )
                if calculation["state"] != "passed":
                    calculation["reason"] = str(error)
            if (
                details.get("edit_profile") == "preserve_package_cells"
                and calculation["state"] != "passed"
            ):
                raise ValueError(
                    "Fresh calculation of the preserved edit failed; the candidate was not published."
                )
            staged_output = calculated
            if args.command == "recalculate":
                details = calculation
        elif has_formulas:
            from alysis_code.office.calculation import work_out

            calculated = stage / "calculated.xlsx"
            calculation = work_out(
                staged_output, calculated, made_from=made_from, saved_here=saved_here
            )
            staged_output = calculated
        if calculation and (missing := calculation.pop("missing", None)):
            empty = (
                f"{len(missing)} of the {calculation['formula_count']} formulas have no result in "
                f"the file: {', '.join(missing[:_MAX_NAMED])}. Excel works them out when it opens "
                "the file; a preview, as in mail or on a phone, shows them empty until then."
            )
        produced = _read(staged_output, MAX_FILE)
        _package(produced)
        inspected = adapter.inspect(staged_output)
        if input_check is not None:
            if not has_formulas:
                raise ValueError("An input check requires a workbook with a formula result")
            tested = check_inputs(
                staged_output, stage, fresh_baseline=calculation["state"] == "passed"
            )
            if tested["state"] == "failed":
                raise ValueError(
                    "Input check failed; the candidate was not published. Check how the authoritative input feeds the reported formulas. "
                    + json.dumps(tested, ensure_ascii=False)
                )
            calculation["input_check"] = tested
        elif has_formulas:
            calculation["input_check"] = {
                "state": "not_checked",
                "detail": "Recalculation checks current results. To verify an editable report, try one authoritative input change with input_check.",
            }
        if format_name == "xlsx" and args.command == "edit":
            # Imported here: it brings openpyxl, and every engine start imports this module.
            from alysis_code.office import edit_review

            evidence = details["revision_evidence"]
            evidence["output_sha256"] = inspected["source_sha256"]
            attention = edit_review.findings(
                produced, adapter.written_cells(spec["changes"]), added_cells, left_out_cells
            )
            if calculation and calculation["state"] == "passed":
                evidence["formula_displays"] = adapter.formula_changes(
                    snapshot, staged_output, calculation
                )
            else:
                evidence["formula_displays"] = {
                    "state": calculation["state"] if calculation else "no_formulas"
                }
            as_text = adapter.formulas_kept_as_text([], spec["changes"])
        elif format_name == "xlsx" and args.command == "create":
            as_text = adapter.formulas_kept_as_text(spec["sheets"])
        if as_text:
            attention = [*attention, as_text]
        if calculation and calculation["state"] not in {"unavailable", "unchanged"}:
            inspected.update(
                formula_results="recalculated",
                cached_values="recalculated_this_operation",
                needs_recalculation=calculation["state"] != "passed",
            )
    if guard := getattr(args, "write_guard", None):
        # Asked about a file that is ready, a person never allows a change that then fails. No copy
        # of it lies in their folder while they decide.
        guard(_shown_path(root, output))
    if source is not None and hashlib.sha256(_read(source, MAX_FILE)).hexdigest() != source_hash:
        raise ValueError("Source changed during the operation; output was not published.")
    _path(root, str(output))
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".alysis-office-", dir=root) as temp:
        ready = Path(temp) / output.name
        ready.write_bytes(produced)
        save_file(ready, output, root, replaces=replaces)
    return {
        "status": {"create": "created", "edit": "edited", "recalculate": "recalculated"}[
            args.command
        ],
        "format": format_name,
        **({"check_before_answering": attention} if attention else {}),
        **({"tell_the_person": empty} if empty else {}),
        "output": str(output.relative_to(root)),
        "sha256": hashlib.sha256(produced).hexdigest(),
        "source_sha256": source_hash,
        "details": {key: value for key, value in details.items() if key not in inspected},
        "content": inspected,
        **({"calculation": calculation} if calculation else {}),
        "preview": {"state": "not_rendered", "visual_review": "not_performed"},
        "next": "Render and inspect all page previews when a renderer is configured.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Create, inspect, edit and render local Office files."
    )
    parser.add_argument(
        "--workspace", default=os.getcwd(), help="Authorized workspace (default cwd)."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    describe = sub.add_parser("describe", help="Exact request schema, example and limits.")
    describe.add_argument("--format", choices=FORMATS, required=True)
    create = sub.add_parser("create")
    create.add_argument("--format", choices=FORMATS, required=True)
    create.add_argument("--spec", required=True)
    create.add_argument("--output", required=True)
    for command in ("inspect", "edit", "render", "recalculate"):
        item = sub.add_parser(command)
        item.add_argument("--source", required=True)
        if command == "edit":
            item.add_argument("--spec", required=True)
        elif command == "inspect":
            item.add_argument("--spec", help="Optional XLSX input_check specification.")
        if command in {"edit", "recalculate"}:
            item.add_argument("--output", required=True)
        if command == "render":
            item.add_argument(
                "--preview-dir",
                required=True,
                help="New scratch directory for PDF and every page PNG.",
            )
    args = parser.parse_args()
    try:
        result = run(args)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return int(result.get("calculation", {}).get("state") == "failed")
    except (ValueError, OSError, ImportError, zipfile.BadZipFile, RecursionError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 1
    except KeyboardInterrupt:
        print(json.dumps({"status": "cancelled", "error": "Office operation cancelled."}))
        return 130


if __name__ == "__main__":
    sys.exit(main())
