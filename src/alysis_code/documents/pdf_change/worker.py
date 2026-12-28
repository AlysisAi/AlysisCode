"""Change one PDF: the work itself, which ``pdf_program`` runs apart from the engine."""

from __future__ import annotations

import io
import secrets
from collections import Counter
from contextlib import closing
from itertools import groupby

import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter
from pypdf.constants import UserAccessPermissions
from pypdf.generic import DictionaryObject

from . import forms
from .arrange import arrange, turn
from .black_out import BlackOut
from .drawing import Drawer
from .pages import changed_pages, open_to_change, rewritten, saved
from .request import page_numbers
from .shrink import shrink
from .text import page_characters

_DRAWN = {"write", "picture", "tick", "stamp", "page_numbers"}
_NEEDS_PASSWORD = (
    "This PDF is protected with a password. Ask the person for it, and give it as password in spec."
)


class _Source:
    """The PDF without its password, and what has to be put back on it."""

    def __init__(self, data: bytes, password: str | None, kinds: set[str]) -> None:
        self.data = data
        self.password: str | None = None
        self.allowed = UserAccessPermissions.all()
        try:
            pdfium.PdfDocument(data, password=password).close()
        except pdfium.PdfiumError as exc:
            if exc.err_code != pdfium.raw.FPDF_ERR_PASSWORD:
                raise ValueError(
                    "This PDF is damaged or incomplete, so it can't be changed."
                ) from exc
            wrong = "The password is not right for this PDF." if password else _NEEDS_PASSWORD
            raise ValueError(wrong) from exc
        self.locked = pdfium_is_locked(data, password)
        if not self.locked:
            return
        self.password = password or ""
        reader = PdfReader(io.BytesIO(data))
        owner = reader.decrypt(self.password).name == "OWNER_PASSWORD"
        if not owner:
            self.allowed = reader.user_access_permissions or self.allowed
            needed = UserAccessPermissions.MODIFY
            if kinds == {"fill"}:
                needed = UserAccessPermissions.FILL_FORM_FIELDS | needed
            if not self.allowed & needed:
                raise ValueError(
                    "Whoever made this PDF protected it against changes. It can be changed only "
                    "with the password for that: ask the person for it, and give it as password."
                )
        self.data = rewritten(data, password)


def pdfium_is_locked(data: bytes, password: str | None) -> bool:
    with closing(pdfium.PdfDocument(data, password=password)) as pdf:
        return pdfium.raw.FPDF_GetSecurityHandlerRevision(pdf) != -1


def look(data: bytes, password: str | None) -> dict:
    """What a form asks for."""
    if pdfium_is_locked(data, password):
        data = rewritten(data, password)
    try:
        fields = forms.fields_of(PdfReader(io.BytesIO(data)))
    except Exception:  # noqa: BLE001 - some damaged files are read only once written anew
        fields = forms.fields_of(PdfReader(io.BytesIO(rewritten(data))))
    return {"form_fields": [forms.described(field) for field in fields]}


def _signatures(writer) -> list[DictionaryObject]:
    return [
        field.field
        for field in forms.fields_of(writer)
        if field.kind == "signature" and forms.inherited(field.field, "/V") is not None
    ]


def change(data: bytes, request: dict) -> tuple[bytes, bytes, dict]:
    """The new file, the same without a password to look at, and what to say about it."""
    edits = request["edits"]
    kinds = {next(kind for kind in edit if kind in _KINDS) for edit in edits}
    source = _Source(data, request.get("password"), kinds)
    writer = open_to_change(source.data)
    signed = len(_signatures(writer))
    keeps_signature = signed and kinds == {"fill"} and not source.locked
    if keeps_signature:
        writer = PdfWriter(io.BytesIO(data), incremental=True)
    state = _State(writer)
    for kind, group in groupby(edits, key=_group):
        state.apply(kind, list(group))
    writer = state.writer
    password = source.password if state.password is None else state.password
    if source.locked or state.password:
        state.say(_protection(source, state))
    if keeps_signature:
        state.notes.append(
            "The signature stays in the file, because the answers were only added to it. PDF "
            "programs say that the form was filled in after signing."
        )
    elif signed:
        gone = " and was taken out" if "black_out" in kinds else ""
        state.notes.append(
            "The digital signature was for the old version of the file: in the new one it is no "
            f"longer valid{gone}. The first file still has it. Say so to the person."
        )
    plain = saved(writer)
    result = plain
    if password and not state.unlocked:
        writer.encrypt(
            user_password=password,
            owner_password=secrets.token_hex(16) if _is_restricted(source) else password,
            permissions_flag=source.allowed,
            algorithm="AES-256",
        )
        result = saved(writer)
    with closing(pdfium.PdfDocument(result, password=password or None)) as pdf:
        pages = len(pdf)
    if pages != len(state.writer.pages):
        raise ValueError("The changed PDF could not be read back, so nothing was written.")
    report = {"page_count": pages, **state.report}
    if state.notes:
        report["notes"] = list(dict.fromkeys(state.notes))
    report["signed"] = bool(signed) and not keeps_signature
    report["look_at"] = sorted(number for number in state.touched if number <= pages)
    return result, plain, report


def _is_restricted(source: _Source) -> bool:
    return source.allowed != UserAccessPermissions.all()


def _protection(source: _Source, state: _State) -> str:
    if state.unlocked:
        return "The new file opens without a password."
    if state.password:
        return "The new file opens only with the new password (AES-256)."
    return "The new file has the same password as before."


_KINDS = {
    "black_out", "black_out_area", "fill", "turn", "keep", "remove", "set_password",
    "remove_password", "compress", *_DRAWN,
}  # fmt: skip


def _group(edit: dict) -> str:
    """Neighbours that are done together."""
    kind = next(kind for kind in edit if kind in _KINDS)
    if kind in _DRAWN:
        return "draw"
    return "black_out" if kind.startswith("black_out") else kind


class _State:
    def __init__(self, writer: PdfWriter) -> None:
        self.writer = writer
        self.report: dict = {}
        self.notes: list[str] = []
        self.touched: set[int] = set()
        self.password: str | None = None
        self.unlocked = False

    def say(self, note: str) -> None:
        self.notes.append(note)

    def pages(self, chosen: str | None) -> list[int]:
        return page_numbers(chosen, len(self.writer.pages))

    def apply(self, kind: str, edits: list[dict]) -> None:
        getattr(self, f"_{kind}")(edits)

    def _black_out(self, edits: list[dict]) -> None:
        for field in _signatures(self.writer):
            # It holds the name of the person who signed, and is no longer valid anyway.
            field.pop("/V", None)
        for key in ("/Perms", "/DSS"):
            self.writer.root_object.pop(key, None)
        areas = [(edit["page"], edit["black_out_area"]) for edit in edits if "page" in edit]
        for page, _ in areas:
            self.pages(str(page))
        wanted = [(edit["black_out"], edit.get("pages")) for edit in edits if "black_out" in edit]
        reports = []
        # One pass for each choice of pages; the places in pictures go with the first.
        choices = list(dict.fromkeys(pages for _, pages in wanted)) or [None]
        for choice in choices:
            words = list(
                dict.fromkeys(w for some, pages in wanted if pages == choice for w in some)
            )
            only = None if choice is None else self.pages(choice)
            work = BlackOut(self.writer, words, areas, only)
            reports.append(work.run())
            self.writer = work.writer
            self.touched |= {number for number, boxes in work.places.items() if boxes}
            areas = []
        for report in reports:
            self.notes += report.pop("notes", [])
            for key, value in report.items():
                if isinstance(value, dict):
                    self.report.setdefault(key, {}).update(value)
        self.report["on_pages"] = ", ".join(map(str, sorted(self.touched)))

    def _fill(self, edits: list[dict]) -> None:
        values = {name: value for edit in edits for name, value in edit["fill"].items()}
        self.notes += forms.fill(self.writer, values)
        fields = {field.name: field for field in forms.fields_of(self.writer)}
        self.report["filled"] = len(values)
        self.touched |= {page for name in values for _, page in fields[name].boxes}

    def _draw(self, edits: list[dict]) -> None:
        before = saved(self.writer)
        drawer = Drawer(self.writer)
        touched: set[int] = set()
        try:
            for edit in edits:
                if "stamp" in edit or "page_numbers" in edit:
                    numbers = self.pages(edit.get("pages"))
                    (drawer.stamp if "stamp" in edit else drawer.page_numbers)(numbers, edit)
                    touched |= set(numbers)
                    continue
                number = self.pages(str(edit["page"]))[0]
                (drawer.tick if "tick" in edit else drawer.write)(number, edit)
                touched.add(number)
        finally:
            drawer.close()
        self.notes += drawer.notes
        self.touched |= touched
        with (
            closing(pdfium.PdfDocument(before)) as old,
            closing(pdfium.PdfDocument(saved(self.writer))) as new,
        ):
            for number in touched:
                was, now = (Counter(page_characters(pdf[number - 1])[0]) for pdf in (old, new))
                if any(not char.isspace() and char.isalnum() for char in was - now):
                    raise ValueError(
                        f"Page {number} is built so unusually that drawing on it would lose some "
                        "of it, so nothing was written."
                    )

    def _turn(self, edits: list[dict]) -> None:
        for edit in edits:
            numbers = self.pages(edit.get("pages"))
            turn(self.writer, numbers, edit["turn"])
            self.touched |= set(numbers)

    def _keep(self, edits: list[dict]) -> None:
        for edit in edits:
            order = self.pages(edit["keep"])
            self._arrange(order)

    def _remove(self, edits: list[dict]) -> None:
        for edit in edits:
            gone = set(self.pages(edit["remove"]))
            order = [number for number in self.pages(None) if number not in gone]
            if not order:
                raise ValueError("That would remove every page.")
            self._arrange(order)

    def _arrange(self, order: list[int]) -> None:
        before = saved(self.writer)
        self.notes += arrange(self.writer, order)
        # Written anew: a removed page must not stay in the file unseen.
        self.writer = PdfWriter(clone_from=PdfReader(io.BytesIO(saved(self.writer))))
        if changed_pages(before, saved(self.writer), order):
            raise ValueError(
                "The pages could not be arranged without a loss, so nothing was written."
            )
        self.touched = {order.index(number) + 1 for number in self.touched if number in order}
        self.report["pages_now"] = ", ".join(map(str, order[:100])) + (
            " ..." if len(order) > 100 else ""
        )

    def _set_password(self, edits: list[dict]) -> None:
        self.password = edits[-1]["set_password"]
        self.unlocked = False

    def _remove_password(self, edits: list[dict]) -> None:
        self.password = None
        self.unlocked = True

    def _compress(self, edits: list[dict]) -> None:
        before = saved(self.writer)
        pictures = shrink(self.writer)
        after = saved(self.writer)
        if changed_pages(before, after):
            raise ValueError("The PDF can't be made smaller without a visible loss.")
        self.report["bytes_before"], self.report["bytes_after"] = len(before), len(after)
        if len(after) > 0.95 * len(before):
            self.notes.append("It hardly became smaller: there was little to pack more tightly.")
        elif pictures:
            self.notes.append(f"{pictures} pictures were saved smaller, for reading and printing.")
