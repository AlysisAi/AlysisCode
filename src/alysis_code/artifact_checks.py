"""Observed checks bound to exact local deliverable bytes, independent of prose."""

from __future__ import annotations

import copy
import hashlib
import math
import re
import tempfile
import threading
import uuid
import zipfile
import zlib
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING

from .documents.__main__ import (
    REVIEWS,
    PreviewLimitError,
    _check_execution,
    _path,
    _publish_preview,
    _render,
    _shown_path,
    _source_path,
)
from .execution_deadline import DeadlineExhausted, ExecutionDeadline, deadline_timeout_or_raise
from .office import office_capability_status, office_format
from .office.__main__ import MAX_FILE, _adapter, _package, _read
from .office.macros import without_macros
from .patient_wait import OFFICE_CONVERSION

if TYPE_CHECKING:
    from .assets.local_tools import LocalAssetViewer

SUPPORTED_FORMATS = frozenset({"docx", "xlsx", "pptx", "pdf"})
# Enough characters of a SHA-256 to tell the versions of one file apart.
_VERSION_CHARS = 12


def _same_version(expected: str, sha256: str) -> bool:
    """Whether the digest a model wrote names the file's current content.

    Models write the digest out from what they read and slip in its later part: a few wrong
    characters, a missing end, or one part over and over. Two versions of a file never share
    their first characters by chance, so those decide.
    """
    return expected[:_VERSION_CHARS] == sha256[:_VERSION_CHARS]


def matches_current_bytes(root: Path, path: str, digest: str) -> bool:
    try:
        return hashlib.sha256(_read(_path(root.resolve(), path), MAX_FILE)).hexdigest() == digest
    except (ValueError, OSError):
        return False


def _cached_formula_values(path: Path) -> dict[tuple[str, str], tuple[str, object]]:
    from .office.calculation import NS, _worksheets

    result = {}
    with zipfile.ZipFile(path) as archive:
        for name, (_, tree) in _worksheets(archive).items():
            for cell in tree.iter(f"{{{NS}}}c"):
                if cell.find(f"{{{NS}}}f") is None:
                    continue
                value = cell.find(f"{{{NS}}}v")
                kind, text = cell.get("t", "n"), None if value is None else value.text or ""
                if kind == "n" and text is not None:
                    try:
                        text = Decimal(text)
                    except InvalidOperation:
                        pass
                result[name, cell.get("r")] = (kind, text)
    return result


def _same_result(left: tuple[str, object] | None, right: tuple[str, object] | None) -> bool:
    """Equal results; two calculators may differ in the last digit of a number they save."""
    if left is None or right is None or left[0] != right[0]:
        return left == right
    if isinstance(left[1], Decimal) and isinstance(right[1], Decimal):
        return math.isclose(left[1], right[1], rel_tol=1e-12)
    return left[1] == right[1]


# Where a # stands for a digit and is never shown itself: number formats, and formulas with one.
_DIGIT_PLACES = re.compile(
    rb"""formatCode=(?:"[^"]*"|'[^']*')|<(?:\w+:)?(f|formatCode)\b[^>]*>[^<]*"""
)


def _pages_with_hidden_numbers(workbook: Path, pdf_path: Path) -> list[int]:
    """The rendered pages of a workbook where a number shows as ### because it does not fit."""
    import pypdfium2

    from .documents import PDFIUM_LOCK

    with zipfile.ZipFile(workbook) as archive:
        if any(
            b"###" in _DIGIT_PLACES.sub(b"", archive.read(name))
            for name in archive.namelist()
            if name.endswith(".xml")
        ):
            return []  # The workbook holds such text itself.
    found = []
    with PDFIUM_LOCK, pypdfium2.PdfDocument(pdf_path) as pdf:
        for index in range(len(pdf)):
            with closing(pdf[index]) as page, closing(page.get_textpage()) as text:
                if "###" in text.get_text_range().split():
                    found.append(index + 1)
    return found


def _sheet_pages(pdf_path: Path) -> list[dict]:
    """The page each sheet of a workbook begins on, as the rendered PDF's outline names them."""
    import pypdfium2

    from .documents import PDFIUM_LOCK

    found = []
    with PDFIUM_LOCK, pypdfium2.PdfDocument(pdf_path) as pdf:
        for entry in pdf.get_toc(max_depth=1):
            target = entry.get_dest()
            page = target.get_index() if target else None
            if page is not None:
                found.append({"sheet": entry.get_title(), "page": page + 1})
    return found


#: How many page pictures a check brings along; a longer file's others are opened when needed.
_PAGES_SHOWN = 3


def show_first_pages(report: dict, viewer: LocalAssetViewer) -> dict:
    """The report with its first page pictures for the model, so that looking at them takes no
    further request. Of a workbook, each sheet's first page comes before a sheet's further pages."""
    preview = report["preview"]
    if not preview:
        return report
    pages = [page["image"] for page in preview["pages"]]
    first = pages[:_PAGES_SHOWN]
    if len(pages) > _PAGES_SHOWN and len(sheets := report.get("sheetPages", ())) > 1:
        # A long list fills the first pages alone; the sheet with the results is often the last.
        starts = list(dict.fromkeys(sheet["page"] for sheet in sheets))
        if len(starts) > _PAGES_SHOWN:
            starts = [*starts[: _PAGES_SHOWN - 1], starts[-1]]
        others = (page for page in range(1, len(pages) + 1) if page not in starts)
        chosen = [*starts, *others][:_PAGES_SHOWN]
        first = [pages[page - 1] for page in sorted(chosen) if page <= len(pages)]
    suggested = preview.get("suggestedPage", 1)
    if _PAGES_SHOWN < suggested <= len(pages):
        first[-1] = pages[suggested - 1]
    delivery_id, shown = viewer.view_together(first)
    if delivery_id is None:
        return report
    left = [page for page in pages if page not in shown]
    return {
        **report,
        "visual_delivery_id": delivery_id,
        "pagesShown": shown,
        "next": "The pictures of the pages in pagesShown follow this result. Look at them"
        + (" and open the other page images with asset_view" if left else "")
        + " before claiming layout review. Fix failed checks and check the new file again.",
    }


def with_its_check(written: dict, report: dict) -> dict:
    """The result of a saved document together with the check of it (see ``show_first_pages``)."""
    apart = ("preview", "visual_delivery_id", "pagesShown", "next")
    return {
        **{key: value for key, value in written.items() if key != "next"},
        "check": {key: value for key, value in report.items() if key not in apart},
        "check_pages": report["preview"],
        **{key: report[key] for key in apart[1:] if key in report},
    }


class ArtifactChecks:
    def __init__(
        self,
        root: Path,
        *,
        execution_deadline: ExecutionDeadline | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ):
        self.root = root.resolve()
        self.execution_deadline = execution_deadline
        self.cancel_check = cancel_check
        self._reports: dict[str, dict] = {}
        self._lock = threading.Lock()

    def reports(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(list(self._reports.values()))

    def _conversion_options(self) -> dict:
        return {
            "timeout_seconds": deadline_timeout_or_raise(
                self.execution_deadline,
                OFFICE_CONVERSION.longest_s,
                reserve_seconds=1.0,
                operation="artifact_check",
            ),
            "cancel_check": self.cancel_check,
        }

    def check(
        self,
        path: str,
        *,
        expected_sha256: str | None = None,
        write_guard: Callable[[str], None] | None = None,
        retain_report: Callable[[], bool] | None = None,
        preview: str | None = None,
    ) -> dict:
        """``preview`` is a new folder for the page pictures that was already allowed."""
        _check_execution(self.execution_deadline, self.cancel_check)
        source = _source_path(self.root, path)
        data = _read(source, MAX_FILE)
        sha = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and not _same_version(expected_sha256, sha):
            raise ValueError(
                "The artifact changed; inspect the current version before checking it."
            )
        format_name = office_format(source) or source.suffix.lower().removeprefix(".")
        if format_name not in SUPPORTED_FORMATS:
            raise ValueError(
                "Artifact checks support DOCX, XLSX, PPTX and PDF files. A picture needs none: "
                "asset_view shows it."
            )
        report = {
            "path": _shown_path(self.root, source),
            "documentSha256": sha,
            "format": format_name,
            "checkedAt": datetime.now(timezone.utc).isoformat(),
            "items": [],
            "preview": None,
            "scope": "Structure, calculation and rendered page checks only; verify source accuracy and task requirements separately.",
        }

        def record(identifier, label, state, detail=None):
            report["items"].append(
                {
                    "id": identifier,
                    "label": label,
                    "status": state,
                    "basis": "observed",
                    **({"detail": detail} if detail else {}),
                }
            )

        with tempfile.TemporaryDirectory(
            prefix=".alysis-artifact-check-", dir=self.root
        ) as temporary:
            stage = Path(temporary)
            snapshot = stage / ("source." + format_name)
            snapshot.write_bytes(data)
            try:
                if format_name != "pdf":
                    # What is checked is what the pages show. No macro reaches the converter.
                    _package(data)
                    snapshot.write_bytes(without_macros(data))
                if format_name == "pdf":
                    import pypdfium2
                    from pypdfium2.raw import FPDF_ERR_PASSWORD

                    from .documents import PDFIUM_LOCK

                    try:
                        with PDFIUM_LOCK, pypdfium2.PdfDocument(snapshot) as pdf:
                            if not len(pdf):
                                raise ValueError("PDF has no pages.")
                    except pypdfium2.PdfiumError as exc:
                        if exc.err_code != FPDF_ERR_PASSWORD:
                            raise
                        # What it holds stays unknown without the password; nothing is wrong with it.
                        record(
                            "structure",
                            "File structure",
                            "not_checked",
                            "The PDF opens only with its password.",
                        )
                        return self._publish(source, sha, report, retain_report=retain_report)
                    inspected = {}
                else:
                    inspected = _adapter(format_name).inspect(snapshot)
                record("structure", "File structure", "passed")
            except (
                # A damaged package fails in the unzipping, or in the XML of a part.
                ValueError,
                OSError,
                ImportError,
                RuntimeError,
                LookupError,
                zipfile.BadZipFile,
                zlib.error,
                SyntaxError,
            ) as exc:
                record("structure", "File structure", "failed", str(exc))
                return self._publish(source, sha, report, retain_report=retain_report)

            if format_name == "pptx" and inspected["text_box_overlaps"]["count"]:
                overlaps = inspected["text_box_overlaps"]
                sample = overlaps["examples"][0]
                report["textBoxOverlaps"] = overlaps
                record(
                    "text_box_layout",
                    "Text box layout",
                    "not_checked",
                    f"{overlaps['count']} pair(s) of text boxes share space. "
                    f"Inspect slide {sample['slide']}, shapes {sample['shape_ids'][0]} and "
                    f"{sample['shape_ids'][1]}. Box geometry alone cannot establish whether "
                    "the text collides. Review the slide and adjust bounds if needed.",
                )

            if format_name == "xlsx" and inspected.get("heading_fit", {}).get("count"):
                fit = inspected["heading_fit"]
                sample = fit["examples"][0]
                report["headingFit"] = fit
                record(
                    "heading_fit",
                    "Workbook headings",
                    "not_checked",
                    f"{fit['count']} unwrapped heading(s) may exceed their available column width. "
                    f"Review {sample['sheet']}!{sample['cell']} in the rendered sheet. "
                    "Widen the heading area or wrap its text if it is clipped.",
                )

            if format_name == "xlsx" and inspected.get("header_contrast", {}).get("count"):
                contrast = inspected["header_contrast"]
                sample = contrast["examples"][0]
                report["headerContrast"] = contrast
                detail = (
                    f"Stored text {sample['font']} on {sample['fill']} has a contrast ratio of "
                    f"{sample['ratio']}:1, below {sample['minimum']}:1."
                    if sample["reason"] == "low_contrast"
                    else f"Excel can supply the header text color over the explicit {sample['fill']} fill."
                )
                record(
                    "header_contrast",
                    "Workbook header contrast",
                    "not_checked",
                    f"Review {sample['sheet']}!{sample['cell']}. {detail} Inspect the rendered "
                    "header. If difficult to read, use a formatting-only font_color edit and recheck.",
                )

            if format_name == "xlsx" and inspected.get("print_coverage", {}).get("count"):
                coverage = inspected["print_coverage"]
                report["printCoverage"] = coverage
                first = coverage["examples"][0]
                record(
                    "print_coverage",
                    "Printed table coverage",
                    "not_checked",
                    f"On {first['sheet']}, rows {first['first_outside_row']} through "
                    f"{first['through_row']} continue below both table {first['table']} and "
                    "the print area. They will be absent in a print or PDF. Check those records "
                    "against the request. If they belong, use extend_printed_table and recheck.",
                )

            capabilities = office_capability_status()
            if format_name == "xlsx" and inspected.get("formula_count"):
                if capabilities["calculation"]["state"] != "configured":
                    from .office.calculation import work_out

                    worked_out = stage / "calculated.xlsx"
                    result = work_out(snapshot, worked_out)
                    saved = _cached_formula_values(snapshot)
                    matching = result["state"] == "passed" and all(
                        _same_result(saved.get(cell), fresh)
                        for cell, fresh in _cached_formula_values(worked_out).items()
                    )
                    record(
                        "calculation",
                        "Formula results",
                        "passed" if matching else "not_checked",
                        "Recalculated results match this file."
                        if matching
                        else "No compatible calculation route is available for this workbook.",
                    )
                else:
                    from .office.calculation import UnknownToCalculator, recalculate
                    from .office.sheets import UnsupportedFormula

                    try:
                        calculated = stage / "calculated.xlsx"
                        result = recalculate(
                            snapshot, calculated, self.root, **self._conversion_options()
                        )
                        saved = _cached_formula_values(snapshot)
                        fresh = _cached_formula_values(calculated)
                        differing = {
                            cell
                            for cell in saved.keys() | fresh.keys()
                            if not _same_result(saved.get(cell), fresh.get(cell))
                        }
                        if differing and all(cell in saved for cell in differing):
                            # A result such as the current time or a random number is new at
                            # every calculation, so a saved one that differs is not stale.
                            repeated = stage / "calculated-again.xlsx"
                            recalculate(snapshot, repeated, self.root, **self._conversion_options())
                            again = _cached_formula_values(repeated)
                            differing = {
                                cell
                                for cell in differing
                                if saved[cell] in (("n", None), ("n", ""))  # Never calculated.
                                or _same_result(fresh.get(cell), again.get(cell))
                            }
                        matching = not differing
                        passed = result["state"] == "passed" and matching
                        record(
                            "calculation",
                            "Formula results",
                            "passed" if passed else "failed",
                            "Recalculated results match this file."
                            if passed
                            else "Formula errors or stale/missing cached results; recalculate into a new workbook.",
                        )
                        report["calculation"] = {
                            "formulaCount": result["formula_count"],
                            "errorCount": result["error_count"],
                            "cachedResultsMatch": matching,
                        }
                    except DeadlineExhausted:
                        raise
                    except PreviewLimitError as exc:
                        record("calculation", "Formula results", "not_checked", str(exc))
                    except (UnsupportedFormula, UnknownToCalculator) as exc:
                        # Errors saved in the file are there for whoever opens it.
                        saved = [
                            f"{sheet}!{cell} {text}"
                            for (sheet, cell), (kind, text) in _cached_formula_values(
                                snapshot
                            ).items()
                            if kind == "e"
                        ]
                        if saved:
                            said = (
                                "But the file is saved with errors as results: "
                                f"{', '.join(saved[:5])} ({len(saved)} in all). Correct those that "
                                "are not meant to be there, and keep the other formulas."
                            )
                        elif getattr(exc, "errors", None):
                            said = (
                                "Look at what those calculate with. Keep the other formulas, and "
                                "mention that the results were not checked here."
                            )
                        else:
                            said = (
                                "This says nothing against the workbook: keep the formulas it has, "
                                "and mention that their results were not checked here."
                            )
                        record(
                            "calculation",
                            "Formula results",
                            "failed" if saved else "not_checked",
                            f"{exc} {said}",
                        )
                    except (ValueError, OSError, ImportError, RuntimeError) as exc:
                        record("calculation", "Formula results", "failed", str(exc))

            if format_name != "pdf" and capabilities["preview"]["state"] != "configured":
                record(
                    "render", "Rendered pages", "not_checked", "An Office renderer is unavailable."
                )
            else:
                pictures = _path(self.root, preview or f"{REVIEWS}/{uuid.uuid4().hex}")
                if write_guard is not None:
                    write_guard(str(pictures.relative_to(self.root)))
                try:
                    if format_name == "pdf":
                        pages = stage / "preview"
                        pages.mkdir()
                        execution_options = {
                            "execution_deadline": self.execution_deadline,
                            "cancel_check": self.cancel_check,
                        }
                        result = _render(snapshot, pages, **execution_options)
                        _publish_preview(pages, pictures, **execution_options)
                        for page in result["pages"]:
                            page["image"] = str((pictures / page["image"]).relative_to(self.root))
                    else:
                        from .office.rendering import render

                        result = render(
                            snapshot,
                            pictures,
                            self.root,
                            sha,
                            execution_deadline=self.execution_deadline,
                            **self._conversion_options(),
                        )
                    outside = sum(page["characters_outside_page"] for page in result["pages"])
                    if outside:
                        rendered = "failed", "Text extends outside page bounds."
                    elif result.get("pages_not_rendered"):
                        rendered = (
                            "not_checked",
                            f"The first {len(result['pages'])} of {result['page_count']} pages "
                            "rendered; the others were not checked. Inspect the images for layout "
                            "quality.",
                        )
                    else:
                        rendered = (
                            "passed",
                            "Every page rendered; inspect the images for layout quality.",
                        )
                    record("render", "Rendered pages", *rendered)
                    if format_name == "xlsx" and (
                        starts := _sheet_pages(_path(self.root, result["pdf"]))
                    ):
                        report["sheetPages"] = starts
                    if format_name == "xlsx" and (
                        hidden := _pages_with_hidden_numbers(
                            snapshot, _path(self.root, result["pdf"])
                        )
                    ):
                        report["hiddenNumbers"] = {"pages": hidden}
                        record(
                            "number_fit",
                            "Workbook numbers",
                            "not_checked",
                            f"Numbers or dates show as ### on rendered page {hidden[0]}"
                            + (f" and {len(hidden) - 1} more" if len(hidden) > 1 else "")
                            + ". Their column is too narrow. Use a wider column or a shorter "
                            "number format and check the new file.",
                        )
                    report["preview"] = {
                        "documentSha256": sha,
                        "pageCount": result["page_count"],
                        "pages": result["pages"],
                        "visualReview": "not_performed",
                    }
                    if (
                        report.get("textBoxOverlaps")
                        and result["page_count"] == inspected["slide_count"]
                    ):
                        report["preview"]["suggestedPage"] = report["textBoxOverlaps"]["examples"][
                            0
                        ]["slide"]
                    pdf_path = (
                        _shown_path(self.root, source) if format_name == "pdf" else result["pdf"]
                    )
                    report["preview"].update(
                        pdf=pdf_path,
                        pdfSha256=hashlib.sha256(
                            _read(_source_path(self.root, pdf_path), MAX_FILE)
                        ).hexdigest(),
                    )
                except DeadlineExhausted:
                    raise
                except PreviewLimitError as exc:
                    record("render", "Rendered pages", "not_checked", str(exc))
                except (ValueError, OSError, ImportError, RuntimeError) as exc:
                    record("render", "Rendered pages", "failed", str(exc))
        return self._publish(source, sha, report, retain_report=retain_report)

    def _publish(
        self, source: Path, sha: str, report: dict, *, retain_report: Callable[[], bool] | None
    ) -> dict:
        _check_execution(self.execution_deadline, self.cancel_check)
        if hashlib.sha256(_read(_source_path(self.root, str(source)), MAX_FILE)).hexdigest() != sha:
            raise ValueError("The artifact changed while checking; no evidence was recorded.")
        report["next"] = (
            "Inspect every returned page image with asset_view before claiming layout review. Fix failed checks and check the new file again."
        )
        with self._lock:
            # Evaluate after the read and preview guards: either can classify the
            # result as sensitive. Never retain it for a later public bridge read.
            self._reports.pop(report["path"], None)
            # What is kept is for the workspace's own files, which a host finds by these names.
            if source.is_relative_to(self.root) and (retain_report is None or retain_report()):
                self._reports[report["path"]] = copy.deepcopy(report)
            while len(self._reports) > 50:
                self._reports.pop(next(iter(self._reports)))
        return report
