from __future__ import annotations

import base64
import contextlib
import csv
import hashlib
import io
import json
import os
import random
import re
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from openpyxl import load_workbook
from PIL import Image

from alysis_code import owls_artifacts
from alysis_code.acp.owl_files import INPUT_ROWS, MAX_ATTACHED, OwlFileTools
from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.cancellation import CooperativeCancellationError
from alysis_code.owls_artifacts import OutputError, create_output, read_output

FIXTURES = Path(__file__).parent / "fixtures" / "owl-artifacts"


@pytest.fixture
def owl_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path))
    files = OwlFileTools()
    files.begin(
        "juniper",
        {
            "alysis": {
                "owlFiles": [
                    {"name": file.name, "text": file.read_text()} for file in FIXTURES.glob("*.csv")
                ]
            }
        },
    )
    return files.tools()


def excel_spec(rows=None):
    return {
        "name": "Κατηγορίες.xlsx",
        "summary": "Δαπάνες ανά κατηγορία",
        "sheets": [
            {
                "name": "Δαπάνες",
                "rows": [
                    ["Date", "Category", "Amount"],
                    *(rows or [["2026-10-01", "Groceries", 112]]),
                ],
                "formats": {"Date": "yyyy-mm-dd", "Amount": '#,##0.00 "€"'},
            }
        ],
    }


def test_group_fixture_and_reopen_workbook(tmp_path, owl_tools):
    reader = owl_tools["read_owl_csv"]
    raw = reader.run({"name": "expenses.csv"})
    group = owl_tools["group_owl_csv"].run(
        {
            "name": "expenses.csv",
            "groupColumn": "category",
            "dateColumn": "date",
            "per": "month",
            "sumColumn": "amount",
        }
    )
    assert (group["rowCount"], group["categoryCount"], group["monthCount"]) == (40, 6, 3)
    assert max(group["rows"], key=lambda row: row[2]) == ["Groceries", "2026-10", 412.0, 4]
    spec = excel_spec([[day, cat, float(amount)] for day, cat, amount, _ in raw["rows"]])
    spec["sheets"].append({"name": "Totals", "rows": [group["columns"], *group["rows"]]})
    result = owl_tools["make_owl_file"].run(spec)
    artifact = result["_owl_artifact"]
    path = tmp_path / "owl-outputs" / artifact["path"]
    assert path.is_file()
    assert artifact["sizeBytes"] == path.stat().st_size
    assert artifact["artifactId"].split(".")[1] == hashlib.sha256(path.read_bytes()).hexdigest()
    workbook = load_workbook(path)
    try:
        assert workbook.sheetnames == ["Δαπάνες", "Totals"]
        sheet = workbook.active
        assert sheet.freeze_panes == "A2" and all(cell.font.bold for cell in sheet[1])
        rows = sheet["A2"].font
        assert all((c.font.name, c.font.sz) == (rows.name, rows.sz) for c in sheet[1])
        assert isinstance(sheet["A2"].value, datetime)
        assert sheet["C2"].value == 112 and sheet["C2"].number_format == '#,##0.00 "€"'
        assert (sheet.max_row, sheet.max_column) == (41, 3)
        assert all(cell.data_type != "f" for row in sheet for cell in row)
    finally:
        workbook.close()
    previews = json.loads(artifact["preview"]["text"])["sheets"]
    assert previews[0]["rowCount"] == 40 and len(previews[0]["rows"]) == 20
    assert previews[0]["rows"][0][-1] == "112.00 €"
    assert previews[1]["rowCount"] == 18


def test_output_name_collision_and_csv_formula_safety(tmp_path):
    args = {"name": "report.csv", "summary": "Two rows", "rows": [["Label"], ["=2+2"], ["Other"]]}
    first = create_output(tmp_path, "owl", args)
    second = create_output(tmp_path, "owl", args)
    assert first["name"] == "report.csv"
    assert second["name"] == "report-2.csv"
    # The card names the file as it was saved, under the summary the owl wrote.
    assert second["summary"] == "Two rows"
    assert "'=2+2" in (tmp_path / first["path"]).read_text(encoding="utf-8-sig")
    assert len(list(tmp_path.glob("owl/*/*.csv"))) == 2


def test_output_name_collision_preserves_filename_limits(tmp_path):
    name = "α" * 88 + ".csv"
    args = {"name": name, "summary": "One row", "rows": [["Label"], ["Other"]]}
    first = create_output(tmp_path, "owl", args)
    second = create_output(tmp_path, "owl", args)
    assert first["name"] == name
    assert second["name"].endswith("-2.csv")
    assert owls_artifacts.safe_name(second["name"]) == second["name"]
    assert (tmp_path / first["path"]).is_file()
    assert (tmp_path / second["path"]).is_file()


def test_same_named_csv_uploads_remain_separately_readable():
    files = OwlFileTools()
    files.begin(
        "owl",
        {
            "alysis": {
                "owlFiles": [
                    {"name": "Δαπάνες.csv", "text": "Κατηγορία,Ποσό\nΤρόφιμα,12"},
                    {"name": "δαπάνες.csv", "text": "Κατηγορία,Ποσό\nΜεταφορές,35"},
                    {"name": "δαπάνες-2.csv", "text": "Κατηγορία,Ποσό\nΒιβλία,19"},
                ]
            }
        },
    )
    read = files.tools()["read_owl_csv"]
    assert read.run({"name": "Δαπάνες.csv"})["rows"] == [["Τρόφιμα", "12"]]
    assert read.run({"name": "δαπάνες-3.csv"})["rows"] == [["Μεταφορές", "35"]]
    assert read.run({"name": "δαπάνες-2.csv"})["rows"] == [["Βιβλία", "19"]]
    assert "'Δαπάνες.csv', 'δαπάνες-3.csv', 'δαπάνες-2.csv'" in files.context()


@pytest.mark.parametrize(
    ("encoding", "text", "total"),
    [
        ("cp1253", "Πελάτης;Ποσό\r\nΆννα;65,50\r\nΆννα;10,00\r\n", ["Άννα", 75.5]),
        ("cp1250", "Jméno;Částka\r\nJiří;100\r\nJiří;1\r\n", ["Jiří", 101.0]),
    ],
)
def test_csv_saved_in_another_encoding_is_read_when_the_owl_names_it(encoding, text, total):
    data = base64.b64encode(text.encode(encoding)).decode()
    files = OwlFileTools()
    files.begin("owl", {"alysis": {"owlFiles": [{"name": "a.csv", "data": data}]}})
    tools = files.tools()
    asked = tools["read_owl_csv"].run({"name": "a.csv"})
    assert asked["readable"] is False and "encoding" in asked["reason"]
    headings = text.splitlines()[0].split(";")
    read = tools["read_owl_csv"].run({"name": "a.csv", "encoding": encoding})
    assert read["columns"] == headings and read["rowCount"] == 2
    grouped = tools["group_owl_csv"].run(
        {
            "name": "a.csv",
            "encoding": encoding,
            "groupColumn": headings[0],
            "sumColumn": headings[1],
        }
    )
    assert _sums(grouped) == [total]
    for wrong in ("ascii", "rot13", ""):
        assert tools["read_owl_csv"].run({"name": "a.csv", "encoding": wrong})["readable"] is False
    files.clear()
    assert tools["read_owl_csv"].run({"name": "a.csv", "encoding": encoding})["readable"] is False


def test_unreadable_input_and_unwritable_output(owl_tools, monkeypatch):
    result = owl_tools["read_owl_csv"].run({"name": "unreadable.csv"})
    assert result["readable"] is False
    assert "new export" in result["reason"]

    def denied(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(owls_artifacts.os, "link", denied)
    result = owl_tools["make_owl_file"].run(excel_spec())
    assert result["dispatched"] is False
    assert "_owl_artifact" not in result
    assert "couldn't be written" in result["error"]


def test_verification_retries_once_and_fails_closed(tmp_path, monkeypatch, owl_tools):
    calls = []

    def damaged(path, **kwargs):
        calls.append(path.stat().st_size)
        raise ValueError("unreadable")

    monkeypatch.setattr("openpyxl.load_workbook", damaged)
    create = owl_tools["make_owl_file"].run(excel_spec())
    assert len(calls) == 2 and all(calls)
    assert not list(tmp_path.rglob("*.xlsx"))
    events = []
    turn = OwlTurnStream(("first", "owl"), lambda frame: events.append(frame["event"]))
    turn.state("thinking")
    turn.start_step({"call_id": "create", "name": "make_owl_file"})
    turn.file_receipt({"failure": create["_owl_file_failure"]})
    turn.answer_chunk("Made your spreadsheet.")
    turn.end_answer()
    turn.finish("completed", {"verified_success": True})
    assert events[-1]["type"] == "turn.failed"
    assert events[-1]["cause"] == "fileGenerationFailed"
    assert events[-1]["reason"] == "Couldn't make the file."
    assert events[-1]["unchanged"] == "Nothing was saved."
    assert events[-1]["next"] == {"label": "Try again", "action": "retry"}
    assert all(
        event["type"] not in {"artifact.created", "message.delta", "turn.done"} for event in events
    )


def test_two_outputs_have_ordered_cards_and_file_proofs(tmp_path):
    events = []
    turn = OwlTurnStream(("job", "owl"), lambda frame: events.append(frame["event"]))
    turn.state("thinking")
    for number in range(2):
        turn.start_step({"call_id": str(number), "name": "make_owl_file"})
        artifact = create_output(
            tmp_path,
            "owl",
            {
                "name": f"report-{number}.txt",
                "summary": f"Notes {number}",
                "text": f"Read on day {number}",
            },
        )
        turn.file_receipt({"name": artifact["name"], "artifact": artifact})
        turn.finish_step({"call_id": str(number), "success": True})
    turn.answer_chunk("I saved both reports.")
    turn.reply_checked = True
    turn.finish("completed", {})
    files = [event for event in events if event["type"] == "artifact.created"]
    assert [file["name"] for file in files] == ["report-0.txt", "report-1.txt"]
    assert events[-1]["summary"] == "I saved both reports."
    assert events[-1]["proof"] == [{"kind": "file", "ref": file["artifactId"]} for file in files]
    assert [event["type"] for event in events].count("turn.done") == 1
    assert not any(event["type"] == "message.delta" for event in events)


def test_workbook_keeps_blank_cells_and_international_currency(tmp_path):
    spec = excel_spec([["2026-10-01", "備品", 110], [None, "", None], [None, "書籍", 8.5]])
    spec["sheets"][0]["formats"]["Amount"] = '#,##0.00 "₹"'
    artifact = create_output(tmp_path, "owl", spec)
    book = load_workbook(tmp_path / artifact["path"])
    try:
        sheet = book.active
        assert [cell.value for cell in sheet[3]] == [None, None, None]
        assert sheet["C4"].value == 8.5
        assert sheet["C4"].number_format == '#,##0.00 "₹"'
        assert json.loads(artifact["preview"]["text"])["sheets"][0]["rows"][-1] == [
            "",
            "書籍",
            "8.50 ₹",
        ]
    finally:
        book.close()


@pytest.mark.parametrize(
    ("outcome", "extra_step", "terminal"),
    [
        ({"outcome": "incomplete"}, None, "turn.blocked"),
        ({"reason": "prompt_blocked"}, None, "turn.blocked"),
        ({}, ("read_file", False), "turn.blocked"),
        ({}, ("write_file", True), "turn.blocked"),
        ({"verified_success": True}, ("write_file", True), "turn.done"),
    ],
)
def test_file_proof_does_not_confirm_unverified_work(tmp_path, outcome, extra_step, terminal):
    events = []
    turn = OwlTurnStream(("job", "owl"), lambda frame: events.append(frame["event"]))
    turn.state("thinking")
    turn.start_step({"call_id": "file", "name": "make_owl_file"})
    file = create_output(
        tmp_path, "owl", {"name": "notes.txt", "summary": "Notes", "text": "Agenda"}
    )
    turn.file_receipt({"name": file["name"], "artifact": file})
    turn.finish_step({"call_id": "file", "success": True})
    if extra_step:
        operation, ok = extra_step
        turn.start_step({"call_id": "other", "name": operation})
        turn.finish_step({"call_id": "other", "success": ok})
    turn.answer_chunk("The notes are attached.")
    turn.reply_checked = True
    turn.finish("completed", outcome)
    assert events[-1]["type"] == terminal
    if extra_step == ("read_file", False):
        # A failed lookup must not invite replay of a confirmed file write.
        assert events[-1]["unblock"]["action"] == "review"
        assert "retry" not in str(events[-1])
    assert [event["artifactId"] for event in events if event["type"] == "artifact.created"] == [
        file["artifactId"]
    ]


@pytest.mark.parametrize(
    "text",
    [
        "Password: trustworthy-test-password",
        "Card number: 4111 1111 1111 1111",
        "٤١١١\u202f١١١١\u202f١١١١\u202f١١١١ ٠٩/٢٩ ٣٤٥",
        "4111111111111111 345",
        "4111 1111 1111 11-11",
        "4111 1111 1111 1111 09/29 1234",
        "0000000000000000",
    ],
)
def test_blocks_sensitive_text_without_writing_a_file(tmp_path, text):
    with pytest.raises(OutputError, match="private credentials or payment details"):
        create_output(tmp_path, "owl", {"name": "report.txt", "summary": "Notes", "text": text})
    assert not list(tmp_path.rglob("*"))


@pytest.mark.parametrize(
    "text",
    [
        "IBAN: DE89 3704 0044 0532 0130 00",
        "Überweisung an GR16 0110 1250 0000 0001 2300 695, danke",
        "at61 1904 3002 3457 3201",
        "Barcode 4006381333931, 9780201379624",
        "Bestellung 302-1000014-3000022 / 302-1000007-3000008",
        "20260001\t50667\n20260002\t50668\n20260019\t50669",
    ],
)
def test_bank_account_and_order_numbers_are_no_card_numbers(tmp_path, text):
    assert create_output(tmp_path, "owl", {"name": "a.txt", "summary": "s", "text": text})


@pytest.mark.parametrize(
    "text",
    [
        "DE89 3704 0044 0532 0130 00 4111 1111 1111 1111",
        "DE12 4111 1111 1111 1111 00",
        "Karte 3782 822463 10005",
        "Karte 30569309025904",
    ],
)
def test_card_numbers_beside_account_numbers_are_still_found(tmp_path, text):
    with pytest.raises(OutputError, match="payment details"):
        create_output(tmp_path, "owl", {"name": "a.txt", "summary": "s", "text": text})


@pytest.mark.parametrize(
    "text",
    [
        "Barcode 5901234123457",
        "Phone IMEI 490154203237518",
        "Τηλέφωνο +30 694 123 4567 890",
        "Export 20261224000749",
        "銷售 100 220 310 480 512 640 700",
    ],
)
def test_a_file_can_hold_ordinary_numbers(tmp_path, text):
    receipt = create_output(tmp_path, "owl", {"name": "notes.md", "summary": "Notes", "text": text})
    assert receipt["verified"] is True


def test_ordinary_numbers_are_not_taken_for_cards():
    numbers = random.Random(2)
    barcodes = [str(numbers.randrange(10**12, 10**13)) for _ in range(2_000)]
    rows = [" ".join(str(numbers.randrange(1, 1_000)) for _ in range(12)) for _ in range(2_000)]
    assert owls_artifacts.safe_content("\n".join(barcodes + rows))


@pytest.mark.parametrize(
    "card",
    [  # The test numbers that payment companies publish, one for each network and way of writing.
        "4242424242424242",
        "4000 0000 0000 0000 006",
        "5555-5555-5555-4444",
        "2223 0031 2200 3222",
        "3782 822463 10005",
        "6011111111111117",
        "3056 930902 5904",
        "3566 0020 2036 0505",
        "6200 0000 0000 0005",
        "6759 6498 2643 8453",
        "2200 0000 0000 0004",
        "9792 0300 0000 0000",
        "9558 8000 0000 0000 000",
        "4 2 4 2 4 2 4 2 4 2 4 2 4 2 4 2",
        "4 2 4 2 4 2 4 2 4 2 4 2 4 2 4 2 12/29",
    ],
)
def test_a_card_of_any_network_is_blocked(card):
    with pytest.raises(OutputError, match="payment details"):
        owls_artifacts.safe_content(f"Pay with {card} today")


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("login.py", 'password = "Kalokairi2026!"'),
        ("login.ts", "const apiKey = 'sk-proj-abcdefghijklmnop1234567890';"),
        ("login.js", 'const config = { password: "correct horse" };'),
        ("run.sh", "PASSWORD=correcthorse ./run"),
        ("settings.yaml", "password: correcthorse"),
        ("settings.json", '{"password": "correcthorse"}'),
        ("notes.md", "Hello {{ name }}, password: Kalokairi2026!"),
        ("notes.md", "password: <your password> Kalokairi2026!"),
        ("notes.md", 'password: "" Kalokairi2026!'),
        ("notes.md", "password: $PRING2026"),
        ("run.sh", "DB_PASSWORD=${DB_PASSWORD:-Kalokairi2026}"),
        ("db.py", 'db_password: str = "Kalokairi2026!"'),
        ("db.py", 'password = os.getenv("DB_PASSWORD", "Kalokairi2026!")'),
        ("db.py", 'password = os.environ["DB_PASSWORD"] or "Kalokairi2026!"'),
        ("db.py", 'password = b"Kalokairi2026!"'),
        ("db.py", 'password = SecretStr("Kalokairi2026!")'),
        ("db.py", 'password = (\n    "Kalokairi2026!"\n)'),
        ("db.py", 'password = prefix\\\n    + "Kalokairi2026!"'),
        ("db.py", "# admin password: kalokairi"),
        ("db.py", "# It doesn't change.\nprint('admin password: kalokairi')"),
        ("db.py", '"""\nAdmin password: kalokairi\n"""'),
        ("db.py", 'url = "https://admin:kalokairi@example.com"'),
        ("db.ts", 'const apiKey: string = "Kalokairi2026!";'),
        ("db.ts", 'const token = process.env.TOKEN ?? "Kalokairi2026!";'),
        ("db.js", "/*\n Admin password: kalokairi\n*/"),
        ("db.js", "const help = `\nAdmin password: kalokairi\n`;"),
        ("db.rs", 'const API_KEY: &str = "Kalokairi2026!";'),
        ("db.sql", "ALTER ROLE app WITH PASSWORD = N'Kalokairi2026!'"),
        ("db.c", 'char *h = "Authorization: Bearer q8Zx81kdPq0sWm22";'),
        ("db.cs", 'var c = "Server=db;Password=Kalokairi;";'),
        ("db.rb", 'password = ENV.fetch("DB_PASSWORD") { "Kalokairi2026!" }'),
        ("key.py", "KEY = '''\nPuTTY-User-Key-File-2: ssh-rsa\nabc\nPrivate-MAC: 12\n'''"),
    ],
)
def test_a_file_never_holds_a_password_itself(tmp_path, name, text):
    with pytest.raises(OutputError, match="private credentials"):
        create_output(tmp_path, "owl", {"name": name, "summary": "Settings", "text": text})


def test_word_and_pdf_files_are_on_the_same_paper_as_works_own(tmp_path):
    from docx import Document
    from pypdf import PdfReader

    from alysis_code.office.word import new_document

    text = "# Προσφορά\n\n| Είδος | Ποσό |\n|---|---|\n| Βαφή | 120 € |\n\nΜε εκτίμηση"
    paths = {
        kind: tmp_path
        / create_output(
            tmp_path, "owl", {"name": f"προσφορά.{kind}", "summary": "Προσφορά", "text": text}
        )["path"]
        for kind in ("docx", "pdf")
    }
    a4 = pytest.approx((210, 297), abs=0.5)
    document = Document(paths["docx"])
    for made in (document, new_document("Προσφορά")):
        page = made.sections[0]
        assert (page.page_width.mm, page.page_height.mm) == a4
    page = document.sections[0]
    inside = page.page_width - page.left_margin - page.right_margin
    assert sum(column.width for column in document.tables[0].columns) <= inside
    sheet = PdfReader(paths["pdf"]).pages[0].mediabox
    assert (float(sheet.width) / 72 * 25.4, float(sheet.height) / 72 * 25.4) == a4


def test_pdf_doc_and_image_previews(tmp_path):
    for name in ("notes.docx", "notes.pdf"):
        artifact = create_output(
            tmp_path, "owl", {"name": name, "summary": "Notes", "text": "Test notes."}
        )
        assert (tmp_path / artifact["path"]).is_file()
        if name.endswith(".pdf"):
            assert artifact["preview"]["pageCount"] == 1
            assert artifact["preview"]["text"].startswith("data:image/jpeg;base64,")
        else:
            assert artifact["preview"]["text"] == "Test notes."
    source = io.BytesIO()
    with Image.new("RGB", (40, 24), color="blue") as image:
        image.save(source, format="PNG")
    artifact = create_output(
        tmp_path,
        "owl",
        {"name": "image.png", "summary": "Blue image"},
        image=source.getvalue(),
    )
    assert artifact["preview"]["width"] == 40 and artifact["preview"]["height"] == 24
    assert artifact["preview"]["text"].startswith("data:image/jpeg;base64,")
    events = []
    turn = OwlTurnStream(("job", "owl"), lambda frame: events.append(frame["event"]))
    turn.state("thinking")
    turn.start_step({"call_id": "image", "name": "image_generate"})
    turn.finish_step({"call_id": "image", "success": True})
    turn.start_step({"call_id": "file", "name": "make_owl_file"})
    turn.file_receipt({"name": "image.png", "artifact": artifact})
    turn.finish_step({"call_id": "file", "success": True})
    turn.finish("completed", {})
    assert events[-1]["type"] == "turn.done"
    assert events[-1]["proof"] == [{"kind": "file", "ref": artifact["artifactId"]}]


def _shown_on_the_card(tmp_path, picture: Image.Image) -> Image.Image:
    source = io.BytesIO()
    picture.save(source, format="PNG")
    spec = {"name": "εικόνα.png", "summary": "Μια εικόνα"}
    preview = create_output(tmp_path, "owl", spec, image=source.getvalue())["preview"]["text"]
    assert preview.startswith("data:image/jpeg;base64,")
    # What the card takes (Artifacts.tsx posterPreview).
    assert len(preview) < 48_000
    return Image.open(io.BytesIO(base64.b64decode(preview.partition(",")[2])))


def test_a_picture_full_of_detail_shows_on_its_card(tmp_path):
    # A meadow of flowers, confetti, a mosaic: every little tile has a colour of its own.
    colours = random.Random(1)
    tiles = Image.new("RGB", (128, 128))
    tiles.putdata([tuple(colours.randbytes(3)) for _ in range(128 * 128)])
    shown = _shown_on_the_card(tmp_path, tiles.resize((1024, 1024), Image.Resampling.NEAREST))
    assert min(shown.size) >= 200


def test_a_logo_on_a_clear_background_can_be_seen_on_its_card(tmp_path):
    logo = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    logo.paste((20, 20, 20, 255), (30, 30, 70, 70))
    shown = _shown_on_the_card(tmp_path, logo).convert("L")
    assert shown.getpixel((50, 50)) < 60 < 200 < shown.getpixel((10, 10))


def test_pdf_delivered_when_only_the_thumbnail_fails(tmp_path, monkeypatch):
    import pypdfium2

    def render_failed(*args, **kwargs):
        raise pypdfium2.PdfiumError("Thumbnail unavailable")

    monkeypatch.setattr(pypdfium2.PdfPage, "render", render_failed)
    artifact = create_output(
        tmp_path, "owl", {"name": "notes.pdf", "summary": "Notes", "text": "Test notes."}
    )
    assert artifact["verified"] is True
    assert artifact["preview"] == {"pageCount": 1}


def test_explicit_replacement_uses_fresh_approval(tmp_path):
    original = {"name": "report.txt", "summary": "Original", "text": "Original note"}
    receipt = create_output(tmp_path, "owl", original)
    replacement = {**original, "text": "Revised note", "replace": True}
    path = tmp_path / receipt["path"]
    with pytest.raises(OutputError, match="wasn't approved"):
        create_output(tmp_path, "owl", replacement, confirm_replace=lambda name: False)
    assert path.read_text() == "Original note"
    asked = []
    updated = create_output(
        tmp_path,
        "owl",
        replacement,
        confirm_replace=lambda name: asked.append(name) is None,
    )
    assert asked == [path.name] and updated["path"] == receipt["path"]
    assert path.read_text() == "Revised note"
    assert updated["artifactId"] != receipt["artifactId"]


def test_limit_and_cancellation_stop_publication(tmp_path, monkeypatch):
    from alysis_code.cancellation import CooperativeCancellationError

    monkeypatch.setattr(owls_artifacts, "MAX_BYTES", 10)
    spec = {"name": "report.txt", "summary": "Notes", "text": "More than ten bytes"}
    with pytest.raises(OutputError, match="larger than"):
        create_output(tmp_path, "owl", spec)
    checks = []

    def interrupted():
        checks.append(True)
        if len(checks) == 3:
            raise CooperativeCancellationError

    with pytest.raises(CooperativeCancellationError):
        create_output(tmp_path, "owl", {**spec, "text": "Notes"}, checkpoint=interrupted)
    assert not list(tmp_path.rglob("*.txt"))


def test_partial_file_failure_keeps_verified_artifact(tmp_path):
    events = []
    turn = OwlTurnStream(("job", "owl"), lambda frame: events.append(frame["event"]))
    turn.state("thinking")
    turn.start_step({"call_id": "first", "name": "make_owl_file"})
    artifact = create_output(
        tmp_path,
        "owl",
        {
            "name": "notes.txt",
            "summary": "Meeting notes",
            "text": "Agenda",
        },
    )
    turn.file_receipt({"name": "notes.txt", "artifact": artifact})
    turn.finish_step({"call_id": "first", "success": True})
    turn.start_step({"call_id": "second", "name": "make_owl_file"})
    turn.file_receipt(
        {"failure": {"name": "budget.xlsx", "reason": "The folder couldn't be written."}}
    )
    turn.finish_step({"call_id": "second", "success": False})
    turn.finish("completed", {})
    assert [event["artifactId"] for event in events if event["type"] == "artifact.created"] == [
        artifact["artifactId"]
    ]
    assert events[-1]["type"] == "turn.failed"
    assert "budget.xlsx" in events[-1]["reason"]
    assert events[-1]["unchanged"] == "The verified files are attached."
    assert events[-1]["retryable"] is False
    assert events[-1]["next"]["action"] == "editMessage"


def test_word_tables_are_editable_and_keep_the_rest_of_the_report(tmp_path):
    from docx import Document
    from docx.table import Table

    tail = "Na de tabel volgt de uitleg. " * 400 + "Τέλος."
    lines = [
        "Vergelijking — １２月",
        "",
        "| Leverancier | Bedrag | Σχόλιο |",
        "|:---|---:|:---:|",
        r"| 北京 | 12,00 € | A \| B |",
        "| Αθήνα | 18,00 € | |",
        tail,
        "",
        "الخيار | النتيجة",
        "--- | ---",
        "الأول | جيد",
        "",
        "Laatste regel.",
    ]
    text = "\r\n".join(lines)
    artifact = create_output(
        tmp_path, "owl", {"name": "verslag.docx", "summary": "Verslag", "text": text}
    )
    path = tmp_path / artifact["path"]
    doc = Document(path)
    body = list(doc.iter_inner_content())
    assert [index for index, b in enumerate(body) if isinstance(b, Table)] == [2, 5]
    assert [p.text for p in doc.paragraphs] == [lines[0], "", tail, "", "", lines[-1]]
    assert [[cell.text for cell in row.cells] for row in doc.tables[0].rows] == [
        ["Leverancier", "Bedrag", "Σχόλιο"],
        ["北京", "12,00 €", "A | B"],
        ["Αθήνα", "18,00 €", ""],
    ]
    assert doc.tables[1].cell(1, 1).text == "جيد"
    assert doc.tables[0].cell(0, 0).paragraphs[0].runs[0].bold
    assert artifact["artifactId"].split(".")[1] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_word_literal_pipes_and_code_remain_plain_text(tmp_path):
    from docx import Document

    text = "A | B\n\n```text\n| A | B |\n|---|---|\n| X | Y |\n```\n\n    A | B\n    --- | ---\n    X | Y\n\n  Καλημέρα  "
    artifact = create_output(
        tmp_path, "owl", {"name": "code.docx", "summary": "Code", "text": text}
    )
    doc = Document(tmp_path / artifact["path"])
    assert [p.text for p in doc.paragraphs] == text.splitlines()
    assert not doc.tables


def test_word_table_verification_rejects_lost_content_and_moved_tables(tmp_path):
    from docx import Document

    path = tmp_path / "test.docx"
    text = "Intro\n\nA | B\n---|---\n1 | 2\n\nTail"
    write, verify = owls_artifacts._document({"text": text}, ".docx")
    for damaged in ("cell", "order", "tail"):
        write(path)
        doc = Document(path)
        if damaged == "cell":
            doc.tables[0].cell(1, 1).text = "changed"
        elif damaged == "order":
            doc.paragraphs[0]._p.addprevious(doc.tables[0]._tbl)
        else:
            doc.paragraphs[-1].text = ""
        doc.save(path)
        with pytest.raises(OutputError):
            verify(path)


def test_word_headings_and_bold_totals_survive_reopening(tmp_path):
    from docx import Document

    totals = ["Totaal", "€ 10", "20%", "三", "Δ", "نعم"]
    text = "\n".join(
        [
            "# Verslag",
            "## Ημερήσια αναφορά ##",
            "Kies **vandaag** of **morgen**.",
            "",
            "A | B | C | D | E | F",
            "---|---|---|---|---|---",
            " | ".join(f"**{v}**" for v in totals),
            "",
            "Na de tabel **volgt** de uitleg. `**literal**`",
        ]
    )
    path = tmp_path / "report.docx"
    write, verify = owls_artifacts._document({"text": text}, ".docx")
    write(path)
    verify(path)
    doc = Document(path)
    first, second, intro, _, _, tail = doc.paragraphs
    assert (first.style.name, first.text) == ("Heading 1", "Verslag")
    assert (second.style.name, second.text) == ("Heading 2", "Ημερήσια αναφορά")
    assert intro.text == "Kies vandaag of morgen."
    assert [r.text for r in intro.runs if r.bold] == ["vandaag", "morgen"]
    assert tail.text == "Na de tabel volgt de uitleg. `**literal**`"
    cells = doc.tables[0].rows[1].cells
    assert [c.text for c in cells] == totals
    assert all(c.paragraphs[0].runs[0].bold for c in cells)
    first.style = "Normal"
    doc.save(path)
    with pytest.raises(OutputError):
        verify(path)
    first.style = "Heading 1"
    cells[0].paragraphs[0].runs[0].bold = False
    doc.save(path)
    with pytest.raises(OutputError):
        verify(path)


def test_word_markdown_keeps_literal_text_and_code(tmp_path):
    from docx import Document

    text = "#123\nx ** 2\n`**literal**`\n\n~~~\n# **literal**\n~~~\n\n    **code**\n\n  你好！  "
    write, verify = owls_artifacts._document({"text": text}, ".docx")
    path = tmp_path / "literal.docx"
    write(path)
    verify(path)
    doc = Document(path)
    assert [p.text for p in doc.paragraphs] == text.splitlines()
    assert all(p.style.name == "Normal" for p in doc.paragraphs)
    assert not any(run.bold for p in doc.paragraphs for run in p.runs)


@pytest.mark.parametrize(
    "text",
    [
        "**Password**: example",
        "**API key** | Title\n---|---\nA | B",
        "A | B\n---|---\nPassword\\|example | C",
    ],
)
def test_word_checks_displayed_content_and_table_headers(text):
    with pytest.raises(OutputError):
        owls_artifacts._document({"text": text}, ".docx")


def test_word_does_not_truncate_rows_or_content_after_a_table(tmp_path):
    from docx import Document

    tail = ["A | B | extra", "tekst", "末尾"]
    text = "\n".join(["A | B", "---|---", "1 | 2", *tail])
    path = tmp_path / "table.docx"
    write, verify = owls_artifacts._document({"text": text}, ".docx")
    write(path)
    verify(path)
    doc = Document(path)
    assert len(doc.tables[0].rows) == 2
    assert [p.text for p in doc.paragraphs] == tail


@pytest.mark.parametrize(
    "row, column, change", [(2, 1, "wrong"), (5, 2, 300), (4, 2, True), (3, 1, "=2+3")]
)
def test_workbook_verification_checks_all_rows_and_types(tmp_path, row, column, change):
    rows = [["Item", "Quantity"], ["Bags", 2], ["'=2+3", 5], ["Boxes", 1], ["Tags", 8]]
    write, verify = owls_artifacts._workbook(
        {"sheets": [{"name": "Packing", "rows": rows}]}, lambda: None
    )
    path = tmp_path / "packing.xlsx"
    write(path)
    verify(path)
    with closing(load_workbook(path)) as book:
        book.active.cell(row, column).value = change
        book.save(path)
    with pytest.raises(owls_artifacts.OutputError, match="cell"):
        verify(path)


def test_workbook_cancellation_at_reopen_skips_rewrite_and_publish(tmp_path, monkeypatch):
    rows = [["Quantity"], [1]]
    spec = {"name": "count.xlsx", "summary": "Count", "sheets": [{"name": "Orders", "rows": rows}]}
    checks = []

    def reopen(*args, **kwargs):
        checks.append("open")
        raise CooperativeCancellationError()

    monkeypatch.setattr("openpyxl.load_workbook", reopen)
    with pytest.raises(CooperativeCancellationError):
        owls_artifacts.create_output(tmp_path, "night", spec)
    assert checks == ["open"]
    assert not list(tmp_path.rglob("*.xlsx"))


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_nonstandard_numbers_are_not_delivered_as_valid_json(tmp_path, value):
    spec = {"name": "list.json", "summary": "Count", "text": f"[{value}]"}
    with pytest.raises(owls_artifacts.OutputError, match="JSON"):
        owls_artifacts.create_output(tmp_path, "night", spec)
    assert not list(tmp_path.rglob("*.json"))


@pytest.mark.parametrize("empty_page", [1, 2])
def test_page_numbers_alone_do_not_verify_a_pdf(tmp_path, empty_page):
    from reportlab.pdfgen.canvas import Canvas

    path = tmp_path / "notes.pdf"
    pdf = Canvas(str(path))
    for number in [1, 2]:
        pdf.drawString(500, 30, str(number))
        if number != empty_page:
            pdf.drawString(100, 700, "Meeting notes")
        pdf.showPage()
    pdf.save()
    _, verify = owls_artifacts._document({"text": "Meeting notes"}, ".pdf")
    with pytest.raises(owls_artifacts.OutputError, match="readable text"):
        verify(path)


def test_word_preview_matches_the_editable_document(tmp_path):
    from docx import Document

    text = (
        "# **Ημερήσια αναφορά**\n\n"
        "| Είδος | Ποσό |\n|---|---:|\n| Δείγμα | 7 |\n| **Σύνολο** | **7** |\n\n"
        "Το **σύνολο** είναι 7."
    )
    receipt = owls_artifacts.create_output(
        tmp_path, "night", {"name": "map.docx", "text": text, "summary": "Πίνακας"}
    )
    doc = Document(tmp_path / receipt["path"])
    preview = receipt["preview"]["text"].splitlines()
    assert preview[0] == doc.paragraphs[0].text
    assert preview[-1] == doc.paragraphs[-1].text
    assert len(preview) == len(doc.paragraphs) + len(doc.tables[0].rows)
    for row, line in zip(doc.tables[0].rows, preview[2:5], strict=True):
        assert all(cell.text in line for cell in row.cells)
    assert not any("**" in line or "---" in line for line in preview)


def _printed_iban(country: str, account: str) -> str:
    """A valid IBAN (ISO 13616) in groups of four, as banks and invoices print it."""
    digits = "".join(str(int(char, 36)) for char in account + country + "00")
    iban = f"{country}{98 - int(digits) % 97:02d}{account}"
    return " ".join(iban[index : index + 4] for index in range(0, len(iban), 4))


def test_a_file_can_hold_bank_account_numbers(tmp_path):
    # Four in ten German IBANs hold a run of digits that passes the card checksum by chance.
    numbers = random.Random(1)
    accounts = [_printed_iban("DE", f"{numbers.randrange(10**18):018d}") for _ in range(200)] + [
        "GR16 0110 1250 0000 0001 2300 695",
        "GR1601101250000000012300695",
        "gb29 nwbk 6016 1331 9268 19",
    ]
    assert (
        sum(any(owls_artifacts.payment_numbers(iban, include_repeated=True)) for iban in accounts)
        == 0
    )
    text = "\n".join(
        f"Please pay invoice {index} to IBAN {iban} EUR." for index, iban in enumerate(accounts)
    )
    assert owls_artifacts.safe_content(text) == text
    receipt = create_output(
        tmp_path, "owl", {"name": "invoices.txt", "summary": "Invoices", "text": text}
    )
    assert receipt["verified"] is True
    files = OwlFileTools()
    rows = "Customer,IBAN\n" + "\n".join(
        f"Customer {index},{iban}" for index, iban in enumerate(accounts)
    )
    files.begin("owl", {"alysis": {"owlFiles": [{"name": "customers.csv", "text": rows}]}})
    assert files.tools()["read_owl_csv"].run({"name": "customers.csv"})["rowCount"] == len(accounts)


@pytest.mark.parametrize(
    "text",
    [
        # A card number after an account number, and one that only looks like an account number.
        "DE89 3704 0044 0532 0130 00 4111 1111 1111 1111",
        "IBAN DE89 3704 0044 0532 0130 00, card 4111111111111111",
        "ID42 4111 1111 1111 1111",
        "DE00 4111 1111 1111 1111 00",
    ],
)
def test_a_card_number_beside_an_account_number_is_still_blocked(tmp_path, text):
    with pytest.raises(OutputError, match="private credentials or payment details"):
        create_output(tmp_path, "owl", {"name": "report.txt", "summary": "Notes", "text": text})
    assert not list(tmp_path.rglob("*"))


@pytest.mark.parametrize(
    "name",
    [
        # An order number that passes the card checksum by chance.
        "order_4000123412341234.csv",
        "销售报表" * 16 + ".csv",
        'my "final" list.csv',
        "x" * 141 + ".csv",
    ],
)
def test_an_attached_csv_is_read_whatever_the_person_named_it(name):
    files = OwlFileTools()
    rows = "Date,Amount\n2026-12-01,10\n2026-12-02,5"
    files.begin(
        "owl",
        {
            "alysis": {
                "owlFiles": [
                    {"name": "totals.csv", "text": "Month,Total\n2026-12,15"},
                    {"name": name, "text": rows},
                    {"name": name, "text": rows},
                ]
            }
        },
    )
    # The owl is told plain names, and the name the person gave finds the file too.
    assert files.context().count(".csv") == 3
    assert name not in files.context()
    assert list(files.inputs) == ["totals.csv", "attached-2.csv", "attached-3.csv"]
    read = files.tools()["read_owl_csv"].run
    assert read({"name": "totals.csv"})["columns"] == ["Month", "Total"]
    for label in (name, "attached-2.csv", "attached-3.csv"):
        assert read({"name": label}) == {
            "readable": True,
            "columns": ["Date", "Amount"],
            "rowCount": 2,
            "offset": 0,
            "rows": [["2026-12-01", "10"], ["2026-12-02", "5"]],
        }
    grouped = files.tools()["group_owl_csv"].run(
        {"name": name, "groupColumn": "Date", "sumColumn": "Amount"}
    )
    assert grouped["calculated"] is True and grouped["rowCount"] == 2
    files.clear()
    assert read({"name": name})["readable"] is False


def test_a_file_card_keeps_the_owls_own_summary_when_the_name_was_taken(tmp_path, monkeypatch):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    files = OwlFileTools()
    files.begin("owl", {})
    request = {"name": "Bericht.md", "summary": "Der Quartalsbericht.", "text": "# Bericht"}
    first = files.tools()["make_owl_file"].run(dict(request))
    second = files.tools()["make_owl_file"].run({**request, "text": "# Bericht 2"})
    assert first["name"] == "Bericht.md" and "note" not in first
    # The card shows what the owl wrote, in the person's language, and the name the file got.
    card = second["_owl_artifact"]
    assert (card["name"], card["summary"]) == ("Bericht-2.md", "Der Quartalsbericht.")
    assert second["summary"] == "Der Quartalsbericht."
    # The owl is told why, so its answer can say it in that language.
    assert second["note"] == "Saved as Bericht-2.md because Bericht.md already exists."


def test_csv_payment_data_is_blocked_before_read_or_group():
    files = OwlFileTools()
    text = "分類,売上\n４１１１\u00a0１１１１\u00a0１１１１\u00a0１１１１ ３４５,50"
    files.begin("owl", {"alysis": {"owlFiles": [{"name": "表.csv", "text": text}]}})
    for tool in ("read_owl_csv", "group_owl_csv"):
        result = files.tools()[tool].run(
            {"name": "表.csv", "groupColumn": "分類", "sumColumn": "売上"}
        )
        assert "payment details" in result["reason"]
        assert "４１１１" not in str(result)


def test_payment_checks_do_not_split_or_truncate_identifiers():
    text = "注文 4111111111111112; 41111111111111111234; 2026-12-13; " + "1" * 100_000
    assert owls_artifacts.safe_content(text) == text
    with pytest.raises(OutputError, match="payment details"):
        owls_artifacts.safe_content(text + " 備考4111\u202f1111\u202f1111\u202f1111完了")


@pytest.mark.parametrize(
    "text,said",
    [
        ("Λίστα: 🎒 σακίδιο 🧦 κάλτσες", ("🎒", "🧦", "Word")),
        ("שלום לכולם", ("script", "Word")),
        ("|" + "Στήλη|" * 9 + "\n|" + "---|" * 9 + "\n|" + "α|" * 9, ("eight columns",)),
    ],
)
def test_a_pdf_that_cannot_be_made_says_what_is_in_the_way(owl_tools, text, said):
    result = owl_tools["make_owl_file"].run({"name": "Λίστα.pdf", "summary": "Λίστα", "text": text})
    assert all(part in result["error"] for part in said)


def test_invisible_characters_never_stop_a_pdf(tmp_path, owl_tools):
    import pypdfium2

    text = "Καλη\u200bμέρα\ufe0f σε\u2060 όλους"
    result = owl_tools["make_owl_file"].run(
        {"name": "α.pdf", "summary": "Χαιρετισμός", "text": text}
    )
    assert result.get("saved") is True
    with closing(
        pypdfium2.PdfDocument(tmp_path / "owl-outputs" / result["_owl_artifact"]["path"])
    ) as pdf:
        assert "Καλημέρα σε όλους" in pdf[0].get_textpage().get_text_bounded()


def _sums(result):
    """The groups with their sums, without how many rows each has."""
    return [row[:-1] for row in result["rows"]]


def _grouped(*amounts):
    files = OwlFileTools()
    text = "Κατηγορία;Ποσό\n" + "\n".join(f"Τρόφιμα;{amount}" for amount in amounts)
    files.begin("owl", {"alysis": {"owlFiles": [{"name": "Έξοδα.csv", "text": text}]}})
    return files.tools()["group_owl_csv"].run(
        {"name": "Έξοδα.csv", "groupColumn": "Κατηγορία", "sumColumn": "Ποσό"}
    )


@pytest.mark.parametrize(
    "amounts,total",
    [
        (["1,50", "2,25"], 3.75),
        (["1.234,50", "-34,50", "100"], 1300.0),
        (["1.234", "5,5"], 1239.5),
        (["1.5", "2.25"], 3.75),
        (["1,234.50", "2.5"], 1237.0),
        (["1.248,50 €", "€ 24,00", "-12,50 €", "− 10 €"], 1250.0),
        (["1\u202f234,56", "12\xa0000"], 13234.56),
        (["CHF 1'200.50", "CHF 9.50"], 1210.0),
        (["0.500", "1.250"], 1.75),
    ],
)
def test_amounts_are_added_up_however_the_export_writes_them(amounts, total):
    assert _sums(_grouped(*amounts)) == [["Τρόφιμα", total]]


@pytest.mark.parametrize(
    "amounts",
    [
        ["1,234", "5,678"],
        ["1.234", "5.678"],
        ["1,50", "2.25"],
        ["1,50", "n/a"],
        ["5 €", "5 $"],
        ["1 23", "4"],
    ],
)
def test_amounts_that_could_mean_two_things_are_never_guessed(amounts):
    assert _grouped(*amounts)["calculated"] is False


def test_an_empty_amount_is_counted_and_adds_nothing():
    result = _grouped("1,50", "", "2,00")
    assert (_sums(result), result["emptyAmounts"]) == ([["Τρόφιμα", 3.5]], 1)
    assert "emptyAmounts" not in _grouped("1,50")


def _by_month(*dates):
    files = OwlFileTools()
    text = "Kasse;Datum;Betrag\n" + "\n".join(f"Büro;{day};10,00" for day in dates)
    files.begin("owl", {"alysis": {"owlFiles": [{"name": "Kasse.csv", "text": text}]}})
    asked = {"groupColumn": "Kasse", "dateColumn": "Datum", "per": "month", "sumColumn": "Betrag"}
    return files.tools()["group_owl_csv"].run({"name": "Kasse.csv", **asked})


@pytest.mark.parametrize(
    "dates,months",
    [
        (["03.04.2026", "05.04.26", ""], [["", 10.0], ["2026-04", 20.0]]),
        (["03/04/2026", "25/04/2026"], [["2026-04", 20.0]]),
        (["04/03/2026 18:20", "4/25/2026"], [["2026-04", 20.0]]),
        (["2026-04-03", "2026-04-05T10:00:00Z", "20260406"], [["2026-04", 30.0]]),
    ],
)
def test_amounts_are_added_up_by_month_however_the_dates_are_written(dates, months):
    assert [row[1:] for row in _sums(_by_month(*dates))] == months


@pytest.mark.parametrize(
    "dates,said",
    [
        (["03/04/2026", "05/06/2026"], "day or the month first"),
        (["13/04/2026", "04/25/2026"], "day or the month first"),
        (["31.02.2026"], "31.02.2026"),
        (["April"], "'April'"),
    ],
)
def test_dates_that_cannot_be_read_are_said_not_guessed(dates, said):
    result = _by_month(*dates)
    assert result["calculated"] is False and said in result["reason"]


def test_a_wrong_heading_is_answered_with_the_right_ones():
    files = OwlFileTools()
    files.begin("owl", {"alysis": {"owlFiles": [{"name": "a.csv", "text": "Ort;Betrag\nUlm;5\n"}]}})
    group = files.tools()["group_owl_csv"]
    reason = group.run({"name": "a.csv", "groupColumn": "Stadt", "sumColumn": "Betrag"})["reason"]
    assert "'Stadt'" in reason and "Ort, Betrag" in reason


def test_a_csv_too_large_to_read_is_not_called_badly_encoded():
    files = OwlFileTools()
    uploads = [
        {"name": "Μεγάλο.csv", "tooLarge": True},
        {"name": "Χαλασμένο.csv"},
    ]
    files.begin("owl", {"alysis": {"owlFiles": uploads}})
    read = files.tools()["read_owl_csv"]
    reason = read.run({"name": "Μεγάλο.csv"})["reason"]
    assert "data tools" in reason and "UTF-8" not in reason
    assert "UTF-8" in read.run({"name": "Χαλασμένο.csv"})["reason"]


def test_a_shortened_csv_cell_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path))
    files = OwlFileTools()
    text = "Σχόλιο\n" + "α" * 900 + "\n" + "β" * 90_000 + "\nτέλος\n"
    files.begin("owl", {"alysis": {"owlFiles": [{"name": "a.csv", "text": text}]}})
    rows = files.tools()["read_owl_csv"].run({"name": "a.csv"})["rows"]
    assert rows[0] == ["α" * 900]
    assert rows[1][0].endswith("β…") and len(rows[1][0]) < 5_000
    assert rows[2] == ["τέλος"]


@pytest.mark.parametrize("name", ["Ω" * 100 + ".txt", "a" * 150 + ".txt"])
def test_a_name_too_long_is_said_to_be_too_long(owl_tools, name):
    result = owl_tools["make_owl_file"].run({"name": name, "summary": "Σημείωση", "text": "α"})
    assert "too long" in result["error"]


def test_word_right_to_left_text_and_table_are_laid_out_from_the_right(tmp_path):
    from docx import Document

    text = "التقرير (2026).\n\n**البند** | القيمة\n---|---\nشاي | 10\n\nEnglish."
    artifact = create_output(tmp_path, "owl", {"name": "t.docx", "summary": "x", "text": text})
    xml = Document(tmp_path / artifact["path"])._element.xml
    assert xml.count("<w:bidi/>") == 5
    assert xml.count("<w:bidiVisual/>") == 1


def chart_book(charts, *, extra_sheet=None, chart_sheet="Ventas"):
    sheets = [
        {
            "name": "Ventas",
            "rows": [
                ["Fruta", "Cantidad", "Precio"],
                ["manzanas", 3, 1.5],
                ["ciruelas", 9, 2.0],
                ["cerezas", 12, 3.25],
            ],
            "formats": {"Precio": '#,##0.00 "€"'},
        }
    ]
    if extra_sheet:
        sheets.append(extra_sheet)
    for sheet in sheets:
        if sheet["name"] == chart_sheet:
            sheet["charts"] = charts
    return {"name": "frutas.xlsx", "summary": "Frutas con gráficos", "sheets": sheets}


def test_workbook_charts_are_native_and_checked_after_saving(tmp_path):
    from alysis_code.office.charts import xlsx_charts

    totals = {"name": "Σύνολα", "rows": [["Μήνας", "Σύνολο"], ["Ιαν", 10], ["Φεβ", 14]]}
    spec = chart_book(
        [
            {
                "chart": "column",
                "title": "Cantidad por fruta",
                "categories": "A2:A4",
                "series": [{"name": "Cantidad", "values": "B2:B4"}],
                "y_title": "Cantidad",
            },
            {
                "chart": "line",
                "title": "Σύνολο ανά μήνα",
                "categories": "'Σύνολα'!A2:A3",
                "series": [{"name": "Σύνολο", "values": "'Σύνολα'!B2:B3"}],
                "anchor": "h30",
            },
            {
                "chart": "pie",
                "categories": "A2:A4",
                "series": [{"name": "Precio", "values": "C2:C4"}],
            },
        ],
        extra_sheet=totals,
    )
    receipt = create_output(tmp_path, "juniper", spec)
    data = (tmp_path / receipt["path"]).read_bytes()

    saved = xlsx_charts(data)
    assert list(saved) == ["Ventas"]
    column, line, pie = saved["Ventas"]
    assert column == {
        "chart": "column",
        "title": "Cantidad por fruta",
        "series": [
            {
                "name": "Cantidad",
                "points": 3,
                "values_range": "'Ventas'!$B$2:$B$4",
                "categories_range": "'Ventas'!$A$2:$A$4",
            }
        ],
        "y_title": "Cantidad",
        "anchor": "E2",
    }
    assert (line["chart"], line["title"], line["anchor"]) == ("line", "Σύνολο ανά μήνα", "H30")
    assert line["series"][0]["values_range"] == "'Σύνολα'!$B$2:$B$3"
    assert (pie["chart"], pie["series"][0]["points"]) == ("pie", 3)
    # The table itself is unchanged by its charts.
    with closing(load_workbook(io.BytesIO(data))) as book:
        assert [[cell.value for cell in row] for row in book["Ventas"].iter_rows()][1] == [
            "manzanas",
            3,
            1.5,
        ]


def test_workbook_chart_check_fails_when_the_saved_chart_differs(tmp_path):
    chart = {
        "chart": "bar",
        "title": "Precio",
        "categories": "A2:A4",
        "series": [{"name": "Precio", "values": "C2:C4"}],
    }
    _, verify = owls_artifacts._workbook(chart_book([chart]), lambda: None)
    path = tmp_path / "frutas.xlsx"
    for saved in ([], [{**chart, "title": "Otro"}], [{**chart, "chart": "column"}]):
        write, _ = owls_artifacts._workbook(chart_book(saved), lambda: None)
        write(path)
        with pytest.raises(OutputError, match="chart"):
            verify(path)


@pytest.mark.parametrize(
    "spec, message",
    [
        # The shape a Cloud owl sent: dropping it quietly made a card claim a chart.
        (
            chart_book([{"type": "bar", "title": "t", "x_axis": "Fruta", "data_range": "A1:B4"}]),
            "can't use data_range, x_axis",
        ),
        (
            chart_book(
                [
                    {
                        "type": "bar",
                        "categories": "A2:A4",
                        "series": [{"name": "n", "values": "B2:B4"}],
                    }
                ]
            ),
            "name the kind of chart",
        ),
        (
            {
                "name": "a.xlsx",
                "summary": "s",
                "sheets": [{"name": "S", "rows": [["A"], [1]], "chart": {"chart": "bar"}}],
            },
            "can't use chart",
        ),
        (
            chart_book(
                [{"categories": ["a", "b", "c"], "series": [{"name": "n", "values": [1, 2, 3]}]}]
            ),
            "cell ranges",
        ),
        (
            chart_book([{"categories": "A1:A4", "series": [{"name": "n", "values": "B1:B4"}]}]),
            "B1 is the column heading",
        ),
        (
            chart_book([{"categories": "A2:A4", "series": [{"name": "n", "values": "A2:A4"}]}]),
            "A2 holds no number",
        ),
        (
            chart_book([{"categories": "A2:A9", "series": [{"name": "n", "values": "B2:B9"}]}]),
            "reaches past the data",
        ),
        (
            chart_book([{"categories": "A2:A4", "series": [{"name": "n", "values": "B2:C3"}]}]),
            "one row or one column",
        ),
        (
            chart_book([{"categories": "A2:A4", "series": [{"name": "n", "values": "B2:B3"}]}]),
            "one value per category",
        ),
        (
            chart_book(
                [{"categories": "Otra!A2:A4", "series": [{"name": "n", "values": "B2:B4"}]}]
            ),
            "doesn't have",
        ),
        ({**excel_spec(), "text": "Notas"}, "can't use text"),
        ({"name": "nota.docx", "summary": "s", "text": "Hola", "sheets": [{}]}, "can't use sheets"),
        ({"name": "lista.csv", "summary": "s", "rows": [["A"]], "bold": True}, "can't use bold"),
    ],
)
def test_workbook_refuses_what_it_cannot_make(tmp_path, spec, message):
    with pytest.raises(OutputError, match=message):
        create_output(tmp_path, "juniper", spec)
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


def test_unused_fields_sent_empty_are_not_refused(tmp_path):
    spec = {**excel_spec(), "text": None, "rows": [], "imageFrom": "", "replace": False}
    spec["sheets"][0]["charts"] = []
    assert create_output(tmp_path, "juniper", spec)["verified"] is True
    chart = {"categories": "A2:A4", "series": [{"name": "n", "values": "B2:B4"}], "anchor": ""}
    spec = chart_book([{**chart, "title": None, "legend": False}])
    assert create_output(tmp_path, "juniper", spec)["verified"] is True


def test_make_owl_file_reports_checked_charts(owl_tools):
    created = owl_tools["make_owl_file"].run(
        chart_book([{"categories": "A2:A4", "series": [{"name": "n", "values": "B2:B4"}]}])
    )
    assert created["saved"] is True and created["charts"] == 1
    refused = owl_tools["make_owl_file"].run(
        chart_book([{"type": "bar", "title": "t", "data_range": "A1:B4"}])
    )
    assert refused["dispatched"] is False and "data_range" in refused["error"]


@pytest.fixture
def approving_owl(tmp_path, monkeypatch):
    from alysis_code.surface.types import ApprovalDecision

    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path))
    files = OwlFileTools()
    files.begin("juniper", {})
    files.asked = []

    def approve(request):
        files.asked.append(request.preview)
        return ApprovalDecision(allow=files.allow)

    files.allow = True
    files.approve = approve
    return files


def move_to_earlier_day(tmp_path, receipt, day="2026-11-30"):
    earlier = tmp_path / "owl-outputs" / "juniper" / day
    earlier.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "owl-outputs" / receipt["path"]
    source.rename(earlier / source.name)
    return f"juniper/{day}/{source.name}"


def test_an_owl_reopens_and_changes_a_workbook_it_saved_on_an_earlier_day(tmp_path, approving_owl):
    tools = approving_owl.tools()
    made = tools["make_owl_file"].run(
        {
            "name": "φρούτα.xlsx",
            "summary": "Φρούτα με γράφημα",
            "sheets": [
                {
                    "name": "Φρούτα",
                    "rows": [["Φρούτο", "Πλήθος"], ["μήλα", 5], ["δαμάσκηνα", 8]],
                    "charts": [
                        {
                            "chart": "column",
                            "title": "Πλήθος",
                            "categories": "A2:A3",
                            "series": [{"name": "Πλήθος", "values": "B2:B3"}],
                            "y_title": "Τεμάχια",
                        }
                    ],
                }
            ],
        }
    )
    earlier = move_to_earlier_day(tmp_path, made["_owl_artifact"])

    # The name from the file card finds it, in any letter case.
    opened = tools["read_owl_file"].run({"name": "ΦΡΟΎΤΑ.xlsx"})
    assert opened["read"] is True and opened["path"] == earlier
    (sheet,) = opened["sheets"]
    assert sheet["rows"] == [["Φρούτο", "Πλήθος"], ["μήλα", 5], ["δαμάσκηνα", 8]]
    (chart,) = sheet["charts"]
    assert chart == {
        "chart": "column",
        "categories": "'Φρούτα'!$A$2:$A$3",
        "series": [{"name": "Πλήθος", "values": "'Φρούτα'!$B$2:$B$3"}],
        "title": "Πλήθος",
        "y_title": "Τεμάχια",
        "anchor": "D2",
    }

    sheet["rows"][2][1] = 9
    sheet["rows"].append(["κεράσια", 12])
    chart["categories"] = "'Φρούτα'!$A$2:$A$4"
    chart["series"][0]["values"] = "'Φρούτα'!$B$2:$B$4"
    changed = tools["make_owl_file"].run(
        {
            "name": opened["name"],
            "summary": "Δαμάσκηνα 9, κεράσια 12",
            "sheets": opened["sheets"],
            "replace": True,
            "path": opened["path"],
        }
    )
    assert changed["saved"] is True and changed["charts"] == 1
    assert changed["_owl_artifact"]["path"] == earlier
    assert approving_owl.asked == ["Replace φρούτα.xlsx"]
    saved = [path for path in (tmp_path / "owl-outputs").rglob("*") if path.is_file()]
    assert [path.relative_to(tmp_path / "owl-outputs").as_posix() for path in saved] == [earlier]

    reopened = tools["read_owl_file"].run({"path": earlier})
    assert reopened["sheets"][0]["rows"][2:] == [["δαμάσκηνα", 9], ["κεράσια", 12]]
    assert reopened["sheets"][0]["charts"][0]["series"][0]["values"].endswith("$B$4")


def test_replace_without_a_path_changes_the_newest_saved_copy(tmp_path, approving_owl):
    spec = {"name": "notes.md", "summary": "Notes", "text": "first"}
    first = create_output(tmp_path / "owl-outputs", "juniper", spec)
    older = move_to_earlier_day(tmp_path, first, "2026-11-01")
    second = create_output(tmp_path / "owl-outputs", "juniper", {**spec, "text": "second"})
    newer = move_to_earlier_day(tmp_path, second, "2026-11-20")
    tools = approving_owl.tools()
    assert tools["read_owl_file"].run({"name": "notes.md"})["otherCopies"] == [older]

    approving_owl.allow = False
    refused = tools["make_owl_file"].run({**spec, "text": "third", "replace": True})
    assert "wasn't approved" in refused["error"]
    assert (tmp_path / "owl-outputs" / newer).read_text() == "second"

    approving_owl.allow = True
    changed = tools["make_owl_file"].run({**spec, "text": "third", "replace": True})
    assert changed["_owl_artifact"]["path"] == newer
    assert (tmp_path / "owl-outputs" / newer).read_text() == "third"
    assert (tmp_path / "owl-outputs" / older).read_text() == "first"


def test_read_owl_file_lists_files_and_reads_each_kind(tmp_path, approving_owl):
    root = tmp_path / "owl-outputs"
    report = (
        "# Αναφορά\n\nΚείμενο με **έντονο** μέρος.\n\n| Είδος | Ποσό |\n| --- | --- |\n| μήλα | 3 |"
    )
    create_output(root, "juniper", {"name": "αναφορά.docx", "summary": "s", "text": report})
    create_output(root, "juniper", {"name": "lista.csv", "summary": "s", "rows": [["a"], ["1"]]})
    foreign = create_output(root, "other-owl", {"name": "ajeno.md", "summary": "s", "text": "x"})
    tools = approving_owl.tools()

    listed = tools["read_owl_file"].run({})
    assert sorted(item["name"] for item in listed["files"]) == ["lista.csv", "αναφορά.docx"]
    document = tools["read_owl_file"].run({"name": "αναφορά.docx"})
    assert owls_artifacts._word_blocks(document["text"]) == owls_artifacts._word_blocks(report)
    assert tools["read_owl_file"].run({"name": "lista.csv"})["rows"] == [["a"], ["1"]]

    missing = tools["read_owl_file"].run({"name": "ajeno.md"})
    assert missing["read"] is False and "lista.csv" in missing["error"]
    # Another owl's file stays out of reach, even by its exact path.
    assert tools["read_owl_file"].run({"path": foreign["path"]})["read"] is False


def test_a_workbook_edited_elsewhere_says_what_it_cannot_keep(tmp_path, approving_owl):
    from openpyxl import Workbook

    folder = tmp_path / "owl-outputs" / "juniper" / "2026-11-02"
    folder.mkdir(parents=True)
    book = Workbook()
    book.active.append(["Item", "Price", "Double"])
    book.active.append(["Bags", 2, "=B2*2"])
    book.active.append(["Boxes", 3, "=[other.xlsx]Sheet1!A1"])
    book.save(folder / "edited.xlsx")
    opened = approving_owl.tools()["read_owl_file"].run({"name": "edited.xlsx"})
    assert opened["sheets"][0]["rows"][1] == ["Bags", 2, {"formula": "=B2*2"}]
    assert opened["sheets"][0]["rows"][2] == ["Boxes", 3, None]
    assert any("formulas" in note for note in opened["notes"])


def test_path_is_only_for_a_replacement(tmp_path):
    spec = {"name": "a.txt", "summary": "s", "text": "x", "path": "juniper/2026-11-01/a.txt"}
    with pytest.raises(OutputError, match="use it with replace"):
        create_output(tmp_path, "juniper", spec)


def test_a_table_is_saved_at_the_first_try_with_its_total_named_in_any_column(tmp_path):
    rows = [
        ["Μέλος", "Εγγραφή", "Συνδρομή"],
        ["Ζωή", "2021-12-21", 1248.5],
        ["Νίκος", None, "—"],
        ["", "Σύνολο", {"formula": "=SUM(C2:C3)"}],
    ]
    sheet = {
        "name": "Μέλη",
        "rows": rows,
        "formats": {"Εγγραφή": "yyyy-mm-dd", "Συνδρομή": "#,##0.00 €"},
    }
    saved = create_output(
        tmp_path,
        "juniper",
        {
            "name": "Συνδρομές 2026",
            "path": "Syndromes 2026.xlsx",
            "summary": "s",
            "sheets": [sheet],
        },
    )
    assert saved["name"] == "Συνδρομές 2026.xlsx"
    book = load_workbook(tmp_path / saved["path"])
    try:
        cells = book["Μέλη"]
        assert cells["B2"].value == datetime(2021, 12, 21)
        assert (cells["B4"].value, cells["C3"].value) == ("Σύνολο", "—")
        assert cells["C2"].number_format == '#,##0.00 "€"'
    finally:
        book.close()


@pytest.mark.parametrize(
    ("spec", "name"),
    [
        ({"rows": [["a"], ["b"]]}, "Liste v1.2.csv"),
        ({"text": "x", "path": "notiz.md"}, "Liste v1.2.md"),
    ],
)
def test_a_name_without_a_type_gets_the_one_its_content_gives(tmp_path, spec, name):
    saved = create_output(tmp_path, "juniper", {"name": "Liste v1.2", "summary": "s", **spec})
    assert saved["name"] == name


@pytest.mark.parametrize("cells", ["B2:B3", "B1:B3", "B", "B:B", "$B$2:$B$3"])
def test_a_column_may_be_named_by_its_cells(tmp_path, cells):
    assert cell_formats(tmp_path, {cells: "0.00"}) == ["0.00", "0.00"]


def cell_formats(tmp_path, formats):
    sheet = {"name": "A", "rows": [["Tag", "Preis"], ["x", 5], ["y", 6]], "formats": formats}
    spec = {"name": "a.xlsx", "summary": "s", "sheets": [sheet]}
    book = load_workbook(tmp_path / create_output(tmp_path, "juniper", spec)["path"])
    try:
        return [row[1].number_format for row in book["A"].iter_rows(min_row=2)]
    finally:
        book.close()


def test_a_cell_can_differ_from_its_column(tmp_path):
    euros = '#,##0.00 "€"'
    assert cell_formats(tmp_path, {"B3": "0", "Preis": euros}) == [euros, "0"]


@pytest.mark.parametrize("cells", ["C2:C3", "B7", "B2:B9", "Preise", "2:3"])
def test_cells_outside_the_sheet_have_no_format(tmp_path, cells):
    with pytest.raises(OutputError, match=f"'{cells}' is neither a heading nor cells"):
        cell_formats(tmp_path, {cells: "0.00"})


def test_a_sheet_opened_and_saved_again_keeps_each_cells_format(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path))
    files = OwlFileTools()
    files.begin("juniper", {})
    tools = files.tools()
    sheet = {
        "name": "Έξοδα",
        "rows": [
            ["Ημέρα", "Ποσό"],
            ["2026-01-03", 240],
            ["2026-01-04", 38.5],
            ["Σύνολο", {"formula": "=SUM(B2:B3)"}],
            ["Άτομα", 2],
            ["Ποσοστό", 0.5],
        ],
        "formats": {"Ημέρα": "yyyy-mm-dd", "Ποσό": '#,##0.00 "€"', "B5": "0", "B6": "0%"},
    }
    spec = {"name": "έξοδα.xlsx", "summary": "s", "sheets": [sheet]}
    assert tools["make_owl_file"].run(spec)["verified"] is True
    opened = tools["read_owl_file"].run({"name": "έξοδα.xlsx"})
    assert opened["sheets"][0]["formats"] == sheet["formats"]
    again = tools["make_owl_file"].run({**spec, "sheets": opened["sheets"]})
    assert again["verified"] is True


def test_a_name_without_a_type_says_what_is_missing(tmp_path):
    with pytest.raises(OutputError, match="End the name with the file's type"):
        create_output(tmp_path, "juniper", {"name": "Liste", "summary": "s", "text": "x"})


@pytest.mark.parametrize(
    ("day", "amount", "formats", "said"),
    [
        ("21.12.2021", 5, {"Tag": "yyyy-mm-dd"}, "'Tag'.*'21.12.2021'.*2026-12-31"),
        ("", "12 €", {"Preis": "0.00"}, "'Preis'.*'12 €'.*numbers as numbers"),
        ("", 5, {"Preis": "0,00 kg/m"}, "'Preis'.*'0,00 kg/m'.*yyyy-mm-dd"),
    ],
)
def test_a_refused_cell_or_format_is_named(tmp_path, day, amount, formats, said):
    sheet = {"name": "A", "rows": [["Tag", "Preis"], [day, amount]], "formats": formats}
    with pytest.raises(OutputError, match=said):
        create_output(tmp_path, "juniper", {"name": "a.xlsx", "summary": "s", "sheets": [sheet]})


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            "συνάντηση.ics",
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:1\r\n"
            "DTSTAMP:20270101T000000Z\r\nDTSTART:20270112T130000Z\r\nSUMMARY:Συνάντηση 会议\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n",
        ),
        ("名片.vcf", "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Εύα 会议\r\nEND:VCARD\r\n"),
        ("Untertitel für alle.srt", "1\r\n00:00:01,000 --> 00:00:02,000\r\nΓεια 会议\r\n"),
        ("logo.svg", '<svg xmlns="http://www.w3.org/2000/svg"><text>会议</text></svg>\r\n'),
    ],
)
def test_calendar_contact_subtitle_and_drawing_files_are_saved_as_written(
    tmp_path, monkeypatch, name, text
):
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path))
    files = OwlFileTools()
    files.begin("juniper", {})
    saved = files.tools()["make_owl_file"].run({"name": name, "summary": "s", "text": text})
    assert saved["verified"] is True, saved
    path = tmp_path / "owl-outputs" / saved["_owl_artifact"]["path"]
    assert path.read_bytes().decode("utf-8") == text


@pytest.mark.parametrize(
    ("text", "saved_as"),
    [
        ("+49 30 1234", "+49 30 1234"),
        ("+30 (0) 694", "+30 (0) 694"),
        ("-12,50 €", "-12,50 €"),
        ("-", "-"),
        ("+49-30-1234", "'+49-30-1234"),  # Excel would subtract.
        ("-A1", "'-A1"),
        ("+1+cmd|' /C calc'!A0", "'+1+cmd|' /C calc'!A0"),
        ("@SUM(1)", "'@SUM(1)"),
        ("=1", "'=1"),
    ],
)
def test_only_what_a_spreadsheet_would_run_gets_an_apostrophe(tmp_path, text, saved_as):
    made = create_output(
        tmp_path,
        "juniper",
        {"name": "επαφές.csv", "summary": "s", "rows": [["Name", "Telefon"], ["Εύα", text]]},
    )
    with (tmp_path / made["path"]).open(newline="", encoding="utf-8-sig") as source:
        assert list(csv.reader(source))[1] == ["Εύα", saved_as]


@pytest.mark.parametrize(
    ("name", "text", "reason"),
    [
        ("logo.svg", "<svg xmlns='http://www.w3.org/2000/svg'><text>饭</svg>", "couldn't open"),
        ("logo.svg", "<svg><text>饭</text></svg>", "xmlns="),
        ("liste.xml", "<a><b></a>", "couldn't open"),
    ],
)
def test_a_drawing_no_program_can_open_is_refused(tmp_path, name, text, reason):
    with pytest.raises(owls_artifacts.OutputError, match=reason):
        create_output(tmp_path, "juniper", {"name": name, "summary": "s", "text": text})


def test_a_pdf_is_read_without_its_page_numbers(owl_tools):
    text = "# Πρόγραμμα\n\n" + "\n\n".join(f"Absatz {n}: 饭 und Brot." for n in range(1, 61))
    assert owl_tools["make_owl_file"].run({"name": "a.pdf", "summary": "s", "text": text})["saved"]
    opened = owl_tools["read_owl_file"].run({"name": "a.pdf"})
    lines = opened["text"].split()
    assert lines[0] == "Πρόγραμμα" and lines[-1] == "Brot."
    assert not {"1", "2", "3"} & set(lines)
    assert any("Markdown" in note for note in opened["notes"])


def test_a_calendar_file_is_opened_as_it_was_written_and_a_broken_one_is_refused(owl_tools):
    make = owl_tools["make_owl_file"].run
    event = "BEGIN:VEVENT\nDTSTART:20270112T130000\nSUMMARY:" + "Παρασκευή " * 12 + "\nEND:VEVENT"
    text = f"BEGIN:VCALENDAR\n{event}\nEND:VCALENDAR"
    assert make({"name": "Τραπέζι.ics", "summary": "s", "text": text})["saved"]
    opened = owl_tools["read_owl_file"].run({"name": "Τραπέζι.ics"})["text"]
    assert "Παρασκευή " * 12 in opened and "\r" not in opened
    broken = make({"name": "b.ics", "summary": "s", "text": text.replace("END:VEVENT\n", "")})
    assert "VEVENT is still open" in broken["error"]


@pytest.mark.parametrize(
    ("asked", "saved_as", "shown"),
    [
        ("dd.mm.yyyy", "dd.mm.yyyy", "05.11.2026"),
        ("DD/MM/YYYY", "dd/mm/yyyy", "05/11/2026"),
        ("d/m/yy", "d/m/yy", "5/11/26"),
        ("yyyy/mm/dd", "yyyy/mm/dd", "2026/11/05"),
        ("mm-dd-yy", "mm-dd-yy", "2026-11-05"),
    ],
)
def test_dates_are_saved_and_shown_in_the_order_asked_for(tmp_path, asked, saved_as, shown):
    rows = [["Ημερομηνία", "Ποσό"], ["2026-11-05", 5], [shown, 7]]
    sheet = {"name": "A", "rows": rows, "formats": {"Ημερομηνία": asked}}
    spec = {"name": "a.xlsx", "summary": "s", "sheets": [sheet]}
    saved = create_output(tmp_path, "juniper", spec)
    preview = json.loads(saved["preview"]["text"])["sheets"][0]
    assert [row[0] for row in preview["rows"]] == [shown, shown]
    book = load_workbook(tmp_path / saved["path"])
    try:
        for cell in ("A2", "A3"):
            assert book["A"][cell].value == datetime(2026, 11, 5)
            assert book["A"][cell].number_format == saved_as
    finally:
        book.close()


@pytest.mark.parametrize(
    ("asked", "saved_as", "number", "shown"),
    [
        ("0000", "0000", 42, "0042"),
        ("0.0%", "0.0%", 0.1234, "12.3%"),
        ("#,##0 km", '#,##0 "km"', 1234, "1,234 km"),
        ("₺#,##0.00", '"₺"#,##0.00', 9.5, "₺9.50"),
        ("#,##0.00\\ [$€-407]", '#,##0.00" ""€"', -3, "-3.00 €"),
        ("$#,##0", "$#,##0", 1200, "$1,200"),
    ],
)
def test_a_number_format_people_use_is_saved_shown_and_kept(
    tmp_path, monkeypatch, asked, saved_as, number, shown
):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    files = OwlFileTools()
    files.begin("juniper", {})
    tools = files.tools()
    sheet = {"name": "A", "rows": [["Αριθμός"], [number]], "formats": {"Αριθμός": asked}}
    spec = {"name": "a.xlsx", "summary": "s", "sheets": [sheet]}
    receipt = tools["make_owl_file"].run(spec)["_owl_artifact"]
    assert json.loads(receipt["preview"]["text"])["sheets"][0]["rows"] == [[shown]]
    with closing(load_workbook(tmp_path / "owl-outputs" / receipt["path"])) as book:
        assert (book["A"]["A2"].value, book["A"]["A2"].number_format) == (number, saved_as)
    opened = tools["read_owl_file"].run({"name": "a.xlsx"})
    assert opened["sheets"][0]["formats"] == {"Αριθμός": saved_as}


@pytest.mark.parametrize("wrong", ["dd.mm", "dd.dd.yyyy", "ddd.mm.yyyy", "[Red]0", "0E+00", "0;0"])
def test_a_format_that_would_be_saved_as_another_is_refused(tmp_path, wrong):
    sheet = {"name": "A", "rows": [["Tag"], ["2026-11-05"]], "formats": {"Tag": wrong}}
    with pytest.raises(OutputError, match="can't have the format"):
        create_output(tmp_path, "juniper", {"name": "a.xlsx", "summary": "s", "sheets": [sheet]})


TOTALS = {
    "name": "Umsätze",
    "formats": {"Ποσό (€)": '#,##0.00 "€"'},
    "rows": [
        ["Μήνας", "Ποσό (€)"],
        ["Ιαν", 1234.5],
        ["Φεβ", 980],
        ["Μάρ", {"formula": "=ROUND(B2*0.5,2)"}],
        ["Σύνολο", {"formula": "=SUM(B2:B4)"}],
    ],
}


def _saved(tmp_path, spec, name="βιβλίο.xlsx"):
    return (
        tmp_path
        / create_output(tmp_path, "juniper", {"name": name, "summary": "s", **spec})["path"]
    )


def test_a_total_is_a_formula_with_its_result_beside_it(tmp_path):
    more = {
        "name": "总计",
        "rows": [
            ["项目", "值"],
            ["一", {"formula": "='Umsätze'!B5*2"}],
            ["二", {"formula": "=B2>1"}],
        ],
    }
    path = _saved(tmp_path, {"sheets": [TOTALS, more]})
    with closing(load_workbook(path)) as book:
        cell = book["Umsätze"]["B5"]
        assert (cell.value, cell.data_type) == ("=SUM(B2:B4)", "f")
        assert cell.number_format == '#,##0.00 "€"'
        assert book.calculation.fullCalcOnLoad
    with closing(load_workbook(path, data_only=True)) as book:
        assert book["Umsätze"]["B4"].value == 617.25
        assert book["Umsätze"]["B5"].value == 2831.75
        assert [book["总计"][cell].value for cell in ("B2", "B3")] == [5663.5, True]


@pytest.mark.parametrize(
    ("columns", "orientation"),
    [(4, None), (10, "portrait"), (14, "landscape"), (40, None)],
)
def test_a_workbook_prints_its_columns_side_by_side(tmp_path, columns, orientation):
    rows = [["Είδος", *(f"Τιμή {n}" for n in range(1, columns))], ["Καφές", *range(1, columns)]]
    path = _saved(tmp_path, {"sheets": [{"name": "Λίστα", "rows": rows}]})
    with closing(load_workbook(path)) as book:
        sheet = book.active
        assert sheet.print_title_rows == "$1:$1"
        assert bool(sheet.sheet_properties.pageSetUpPr.fitToPage) is bool(orientation)
        assert sheet.page_setup.orientation == orientation
        assert sheet.page_setup.paperSize == 9
        if orientation:
            assert (sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight) == (1, 0)


@pytest.mark.parametrize(
    ("anchor", "orientation"),
    # So far away, the list would shrink to under half its size.
    [(None, "landscape"), ("A9", None), ("J2", "landscape"), ("AB2", None)],
)
def test_a_chart_is_printed_on_the_page_of_its_list(tmp_path, anchor, orientation):
    chart = {
        "chart": "pie",
        "title": "Έξοδα",
        "categories": "A2:A3",
        "series": [{"name": "Summe", "values": "E2:E3"}],
        **({"anchor": anchor} if anchor else {}),
    }
    rows = [["Posten", "Jan", "Feb", "Mär", "Summe"], ["Miete", 1, 2, 3, 6], ["Kaffee", 1, 1, 1, 3]]
    path = _saved(tmp_path, {"sheets": [{"name": "A", "rows": rows, "charts": [chart]}]})
    with closing(load_workbook(path)) as book:
        assert book.active.page_setup.orientation == orientation
        assert bool(book.active.sheet_properties.pageSetUpPr.fitToPage) is bool(orientation)


def test_a_heading_stands_over_its_numbers_and_long_text_wraps(tmp_path):
    rows = [
        ["Posten", "Menge", "Summe", "Kennung", "Notiz"],
        ["Kaffee", 3, {"formula": "=B2*2"}, 17, "kurz"],
        ["Tee", "", {"formula": "=B3*2"}, "A-18", "sehr lang " * 12],
        ["Μέλι", 1, 2, "A-19", "Hauptstr. 1\n10115 Berlin"],
    ]
    path = _saved(tmp_path, {"sheets": [{"name": "Liste", "rows": rows}]})
    with closing(load_workbook(path)) as book:
        sheet = book.active
        assert [cell.alignment.horizontal for cell in sheet[1]] == [
            None,
            "right",
            "right",
            None,
            None,
        ]
        assert [bool(sheet[cell].alignment.wrap_text) for cell in ("E2", "E3", "E4")] == [
            False,
            True,
            True,
        ]
        assert [sheet[cell].alignment.vertical for cell in ("A2", "A3", "E3")] == [
            None,
            "top",
            "top",
        ]


@pytest.mark.parametrize(
    "table",
    [
        {"name": "Τιμές.xlsx", "sheets": [{"name": "Τιμές", "rows": [["Είδος"], ["Ελιές"]]}]},
        {"name": "Preise.csv", "rows": [["Artikel"], ["Oliven"]]},
    ],
)
def test_a_table_is_saved_without_a_look_it_cannot_have(owl_tools, table):
    make = owl_tools["make_owl_file"].run
    plain = make({**table, "summary": "s"})
    styled = make({**table, "summary": "s", "style": {"headings": {"color": "#FFFFFF"}}})
    assert plain["saved"] is styled["saved"] is True
    assert "without the style" in styled["note"]
    assert "without the style" not in plain.get("note", "")


def test_saving_a_workbook_tells_the_owl_what_its_formulas_came_to(owl_tools):
    """The owl answers with the file's own figures, not with a sum it did in its head."""
    make = owl_tools["make_owl_file"].run
    rows = [
        ["Κόστος", "€"],
        ["Ενοίκιο", 850],
        ["Ρεύμα", 92.5],
        ["Σύνολο", {"formula": "=SUM(B2:B3)"}],
    ]
    as_text = [*rows[:3], ["Σύνολο", "=SUM(B2:B3)"]]
    written = make({"name": "κ.xlsx", "summary": "s", "sheets": [{"name": "κ", "rows": as_text}]})
    assert written["formula_results"] == {"κ": {"B4": 942.5}}
    long = [["n", "2n"], *([n, {"formula": f"=A{n + 1}*2"}] for n in range(1, 101))]
    spec = {"name": "Έξοδα.xlsx", "summary": "Τα έξοδα."}
    saved = make({**spec, "sheets": [{"name": "Έξοδα", "rows": rows}, {"name": "n", "rows": long}]})
    assert saved["formula_results"]["Έξοδα"] == {"B4": 942.5}
    assert len(saved["formula_results"]["n"]) == 30
    assert saved["formula_results"]["n"]["B101"] == 200
    assert "Use these figures" in saved["note"]
    plain = make({**spec, "sheets": [{"name": "Έξοδα", "rows": rows[:3]}]})
    assert plain["saved"] and "formula_results" not in plain

    # Neither is a formula that rightly comes to nothing taken for one without a result.
    rows[3][1] = {"formula": '=IF(B2>900,"πολύ","")'}
    empty = make({**spec, "sheets": [{"name": "Έξοδα", "rows": rows}]})
    assert empty["formula_results"] == {"Έξοδα": {"B4": ""}} and "calculated_on_open" not in empty

    # A formula only Excel works out is no reason to make the file again.
    rows[3][1] = {"formula": "=STDEV(B2:B3)"}
    later = make({**spec, "sheets": [{"name": "Έξοδα", "rows": rows}]})
    assert later["calculated_on_open"] == {"Έξοδα": ["B4"]} and "formula_results" not in later
    assert "The file is complete" in later["note"] and "Use these figures" not in later["note"]
    assert "pages" not in later


@pytest.mark.parametrize("line", ["Eine Zeile über Kosten.", "Μια γραμμή για τα έξοδα.", "费用"])
def test_a_made_pdf_says_how_many_pages_it_has(owl_tools, line):
    make = owl_tools["make_owl_file"].run
    short = make({"name": "a.pdf", "summary": "A.", "text": line})
    long = make({"name": "b.pdf", "summary": "B.", "text": "\n\n".join([line] * 120)})
    assert short["pages"] == 1 and long["pages"] > 2


def test_the_file_card_shows_a_formulas_result_and_a_chart_can_plot_it(tmp_path):
    chart = {
        "chart": "column",
        "categories": "A2:A5",
        "series": [{"name": "Ποσό", "values": "B2:B5"}],
    }
    unknown = ["Διάμεσος", {"formula": "=STDEV(B2:B4)"}]
    spec = {"name": "τ.xlsx", "summary": "s", "sheets": [{**TOTALS, "charts": [chart]}]}
    spec["sheets"][0] = {**spec["sheets"][0], "rows": [*TOTALS["rows"], unknown]}
    receipt = create_output(tmp_path, "juniper", spec)
    rows = json.loads(receipt["preview"]["text"])["sheets"][0]["rows"]
    assert rows[3:] == [["Σύνολο", "2,831.75 €"], ["Διάμεσος", "=STDEV(B2:B4)"]]


@pytest.mark.parametrize(
    ("cell", "said"),
    [
        ("=B2", '{"formula": "=B2"}'),
        ('=HYPERLINK("https://example.com/"&B2)', "start the text with an apostrophe"),
        ({"formula": "SUM(B2:B3)"}, "begin with ="),
        ({"formula": "=Άλλο!A1"}, "missing sheet"),
        ({"formula": "=[b.xlsx]S!A1"}, "another workbook"),
        ({"formula": "=1", "value": 1}, "formula"),
    ],
)
def test_a_formula_that_would_not_work_is_refused_with_what_to_do(tmp_path, cell, said):
    rows = [["名称", "价格"], ["茶", 3], ["米", 4], ["合计", cell]]
    with pytest.raises(OutputError, match=re.escape(said)):
        _saved(tmp_path, {"sheets": [{"name": "表", "rows": rows}]})
    assert not list(tmp_path.rglob("*.xlsx"))


def test_a_sum_written_as_text_is_calculated(tmp_path):
    rows = [["名称", "价格"], ["茶", 3], ["米", "=ROUND(B2*1.5,1)"], ["合计", "=SUM(B2:B3)"]]
    path = _saved(tmp_path, {"sheets": [{"name": "表", "rows": rows}]})
    with closing(load_workbook(path)) as book, closing(load_workbook(path, data_only=True)) as seen:
        assert [book["表"][cell].data_type for cell in ("B3", "B4")] == ["f", "f"]
        assert [seen["表"][cell].value for cell in ("B3", "B4")] == [4.5, 7.5]


def test_a_formula_takes_the_sheet_that_looks_like_the_one_it_names(tmp_path):
    first = {"name": "Février", "rows": [["n", "€"], ["thé", 3]]}
    total = {"name": "Σ", "rows": [["n", "€"], ["Σ", {"formula": "='F\u200bévrier'!B2*2"}]]}
    path = _saved(tmp_path, {"sheets": [first, total]})
    with closing(load_workbook(path)) as book, closing(load_workbook(path, data_only=True)) as seen:
        assert "\u200b" not in book["Σ"]["B2"].value
        assert seen["Σ"]["B2"].value == 6


def test_written_lines_in_word_are_no_further_apart_than_written(tmp_path):
    from docx import Document

    text = "Μαρία Παπαδοπούλου\nΛεωφ. Κηφισίας 12\n\n您好，\n\n- 一\n  - 二"
    doc = Document(_saved(tmp_path, {"text": text}, name="επιστολή.docx"))
    assert [p.text for p in doc.paragraphs] == [
        "Μαρία Παπαδοπούλου",
        "Λεωφ. Κηφισίας 12",
        "",
        "您好，",
        "",
        "一",
        "二",
    ]
    for paragraph in doc.paragraphs:
        style, after = paragraph.style, paragraph.paragraph_format.space_after
        while after is None and style is not None:
            style, after = style.base_style, style.paragraph_format.space_after
        assert after == 0


def test_a_task_list_has_boxes_in_word(tmp_path):
    from docx import Document

    text = "- [ ] Κράνος\n- [x] 水\n- [Link](https://example.com)\n- [ ]"
    path = _saved(tmp_path, {"text": text}, name="λίστα.docx")
    boxed, checked, link, _ = Document(path).paragraphs
    assert [boxed.text, checked.text] == ["☐ Κράνος", "☑ 水"]
    # The box stands in for the bullet, at the bullet's place; other items keep theirs.
    for item in (boxed, checked):
        assert item._p.pPr.numPr.numId.val == 0
        assert item.paragraph_format.first_line_indent.pt == -18
    assert link._p.pPr.numPr is None


@pytest.mark.parametrize(
    ("cell", "said"),
    [
        ("=B6-B2", "B6 is empty, because that sheet ends at C4"),
        ("=IF(B2>0,$D$2,0)", "$D$2 is empty"),
        ("='Έξοδα 2027'!B9*2", "ends at C4"),
        ("=SUM(C2:C9)", "it counts its own cell in C2:C9"),
        ("=C4", "it counts its own cell"),
        ("=SUM(C:C)", "it counts its own cell"),
        ("=SUM(B2:B400)", None),
        ("=SUM(B:B)", None),
        ("=ROW(C4)-ROW(C1)", None),
        ("=OFFSET(C4,-1,0)+B3", None),
        ("=IF(B3>0,B2/B3,0)", None),
    ],
)
def test_a_formula_that_points_at_the_wrong_cell_is_not_saved(tmp_path, cell, said):
    rows = [
        ["Κατηγορία", "Ποσό", "Διαφορά"],
        ["Ενοίκιο", 600, 0],
        ["Ρεύμα", None, 0],
        ["Σύνολο", {"formula": "=SUM(B2:B3)"}, {"formula": cell}],
    ]
    sheets = {"sheets": [{"name": "Έξοδα 2027", "rows": rows}]}
    if said is None:
        assert _saved(tmp_path, sheets).is_file()
        return
    with pytest.raises(OutputError, match=re.escape(said)) as refused:
        _saved(tmp_path, sheets)
    assert "row 4 of 'Έξοδα 2027'" in str(refused.value)
    assert not list(tmp_path.rglob("*.xlsx"))


def test_a_formula_can_be_shown_as_text(tmp_path):
    rows = [["Beispiel"], ["'=SUM(A1:A2)"], ["=== Ende ==="], ["=> 5"], ["= "]]
    path = _saved(tmp_path, {"sheets": [{"name": "T", "rows": rows}]})
    with closing(load_workbook(path)) as book:
        cells = [book["T"][cell] for cell in ("A2", "A3")]
        assert [(c.value, c.data_type) for c in cells] == [
            ("=SUM(A1:A2)", "s"),
            ("=== Ende ===", "s"),
        ]


def test_a_saved_workbook_opens_and_saves_again_with_its_formulas(tmp_path, approving_owl):
    path = _saved(tmp_path / "owl-outputs", {"sheets": [TOTALS]})
    opened = approving_owl.tools()["read_owl_file"].run({"name": path.name})
    (sheet,) = opened["sheets"]
    assert sheet["rows"] == TOTALS["rows"] and sheet["formats"] == TOTALS["formats"]
    assert sheet["results"] == {"B4": 617.25, "B5": 2831.75}
    again = _saved(tmp_path, {"sheets": opened["sheets"]}, "ξανά.xlsx")
    with closing(load_workbook(again)) as book:
        assert book["Umsätze"]["B5"].value == "=SUM(B2:B4)"


@pytest.mark.parametrize(
    ("formula", "result"),
    [
        ("=2+3*4^2/8-1", 7),
        ("=-2^2", 4),
        ("=(1+2)*50%", 1.5),
        ("=AVERAGE(A1:A3)", 2),
        ("=MAX(A1:B2)-MIN(A1:A3)", 1),
        ("=COUNT(A1:B3)", 3),
        ("=PRODUCT(A1:A3,2)", 12),
        ("=ROUND(2.675,2)", 2.68),
        ("=ROUND(-1250,-2)", -1300),
        ("=ABS(A1-A3)", 2),
        ("=C1", 0),
        ("=B1", "δύο"),
        ("=A1/0", None),
        ("=B1+1", None),
        ("=SUM(A:A)", None),
        ("=SUM(D1:D2)", None),
        ("=(-8)^0.5", None),
        ("=10^400", None),
        ("=B2", None),
    ],
)
def test_a_formulas_result_is_right_or_left_out(formula, result):
    from datetime import date

    from alysis_code.office.formula_results import FormulaResults

    cells = {(1, 1): 1, (2, 1): 2, (3, 1): 3, (1, 2): "δύο", (3, 2): True, (1, 4): date(2027, 1, 2)}
    cells |= {(9, 9): (formula,), (2, 2): ("=C2",), (2, 3): ("=B2",)}
    if "B" in formula and formula != "=B2":
        cells[2, 2] = None
    found = FormulaResults(lambda _sheet, row, column: cells.get((row, column))).of("s", 9, 9)
    assert found == result and type(found) is not bool


@pytest.mark.parametrize(
    ("formula", "result"),
    [
        ('=IF(A1+A2=A3,"OK","Λάθος")', "OK"),
        ("=A1+A2>A3", False),
        ("=ROUND((A1+A2)*10,0)", 3),
        ("=ROUND(A4*100,0)", None),  # 100.49999999999999
        ("=ROUNDUP(A1+A2,1)", None),
        ("=INT((A1+A2)/A1)", None),
        ("=MOD(1,A1)", None),
        ("=A1+A2-A3", None),
        ("=SUM(A1,A2,-A3)", None),
        ("=MOD(7,2)", 1),
        ("=ROUND(2.5,0)", 3),
    ],
)
def test_the_last_digits_of_a_fraction_decide_nothing(formula, result):
    from alysis_code.office.formula_results import FormulaResults

    cells = {(1, 1): 0.1, (2, 1): 0.2, (3, 1): 0.3, (4, 1): 1.005, (9, 9): (formula,)}
    found = FormulaResults(lambda _sheet, row, column: cells.get((row, column))).of("s", 9, 9)
    assert found == result and type(found) in (type(result), float)


# Rows 1 to 5: what, whose, how much, paid, when.
@pytest.mark.parametrize(
    ("formula", "certain"),
    [
        ("=A1/B1", True),
        ("=1+SUM(C1,3)*2", True),
        ("=IF(A1/B1>1,1,2)", True),
        ("=AVERAGE(B1:B1)", True),
        ("=MOD(A1,A1-A1)", True),
        ('=IFERROR(C1,"–")', False),
        ("=IF(B1=0,0,A1/B1)", False),
        # These show no error although a cell they look at has one.
        ("=COUNT(C1,3)", False),
        ("=ISERROR(C1)", False),
        ("=A1/VLOOKUP(1,A1:B1,2)", False),
    ],
)
def test_a_division_by_zero_is_told_from_what_cannot_be_worked_out(formula, certain):
    from alysis_code.office.formula_results import FormulaResults

    cells = {(1, 1): 12.5, (1, 3): ("=A1/B1",), (9, 9): (formula,)}
    results = FormulaResults(lambda _sheet, row, column: cells.get((row, column)))
    assert results.divides_by_zero("s", 9, 9) is certain


def test_a_formula_that_divides_by_an_empty_cell_is_refused_with_what_to_do(tmp_path):
    def saved(formula):
        rows = [["Είδος", "Ποσό"], ["Ελιές", None], ["Anteil", {"formula": formula}]]
        return _saved(tmp_path, {"sheets": [{"name": "Λίστα", "rows": rows}]})

    with pytest.raises(owls_artifacts.OutputError, match=r"#DIV/0!") as refusal:
        saved("=100/B2")
    fixed = '=IFERROR(100/B2, "")'
    assert fixed in str(refusal.value)
    assert saved(fixed)


TABLE = [
    ["Ενοίκιο", "Anna", 850, "yes", (2026, 12, 25)],
    ["Φαγητό", "Bob", 120.5, "no", (2027, 1, 1)],
    ["Ενοίκιο", "bob", 30, "YES", (2027, 1, 4)],
    ["食费", None, 9, None, None],
    ["Room 5", "Anna", None, "no", (2027, 1, 9)],
]


@pytest.mark.parametrize(
    ("formula", "result"),
    [
        ('=IF(C1>100,"πολύ","λίγο")', "πολύ"),
        ("=IF(C5=0,0,C1/C5)", 0),
        ("=IF(C1<0,1)", False),
        ('=IF(AND(C1>0,NOT(C2>200)),"ok","")', "ok"),
        ('=IF(B4="","-",B4)', "-"),
        ("=IFERROR(C1/2,0)", 425),
        ("=IFERROR(C1/C5,0)", 0),
        ('=IF(D1="Yes",C1,0)', 850),
        ('=SUMIF(A1:A5,"Ενοίκιο",C1:C5)', 880),
        ("=SUMIF(A1:A5,A2,C1:C5)", 120.5),
        ('=SUMIF(C1:C5,">=100")', 970.5),
        ('=SUMIFS(C1:C5,A1:A5,"Ενοίκιο",B1:B5,"Bob")', 30),
        ('=COUNTIF(D1:D5,"yes")', 2),
        ('=COUNTIF(B1:B5,"<>Anna")', 3),
        ('=COUNTIFS(B1:B5,"Anna",D1:D5,"no")', 1),
        ('=AVERAGEIF(B1:B5,"bob",C1:C5)', 75.25),
        ("=COUNTA(B1:B5)", 4),
        ("=MEDIAN(C1:C4)", 75.25),
        ("=SUMPRODUCT(C1:C3,C1:C3)", 737920.25),
        ('=C1&" "&A4', "850 食费"),
        ("=ROUNDUP(C2,0)+ROUNDDOWN(C2,0)+INT(-0.5)", 240),
        ("=MOD(-7,3)", 2),
        ("=E3-E1", 10),
        ("=_xlfn.DAYS(E3,E1)", 10),
        ('=_xlfn.IFS(C1>900,"a",C1>800,"b",C1/C5>1,"c")', "b"),
        ('=_xlfn.IFS(C1/C5>1,"a",C1>800,"b")', None),
        ("=NETWORKDAYS(E1,E3)", 7),
        ("=NETWORKDAYS(E1+1,E3,E1:E2)", 5),
        ("=E2>E1", True),
        ("=MAX(0,DATE(2027,1,15)-E3)", 11),
        ("=YEAR(E1)*100+MONTH(E1)+DAY(E1)", 202637),
        ("=DATE(2027,13,1)", None),
        ("=E1+7", 46388),
        # What this can't be sure of has no result.
        ('=COUNTIF(A1:A5,"Ε*")', None),
        ("=COUNTIF(A1:A5,5)", None),
        ('=COUNTIF(A1:A5,"ΕΝΟΊΚΙΟ")', None),
        ('=SUMIF(A1:A5,"Φαγητό",C1:C4)', None),
        ('=SUMIF(A1:A5,"<>5",C1:C5)', None),
        ('=C2&""', None),
        ("=SUM(E1:E2)", None),
        ("=E1*2", None),
        ("=TODAY()-E1", None),
        ('=IF(A1:A2="x",1,2)', None),
        ("=AND(C1>0,B4)", None),
        ("=NETWORKDAYS(E3,E1)", None),
        ("=IF(C1>0,C1/C5,1)", None),
    ],
)
def test_the_functions_of_everyday_tables(formula, result):
    from datetime import date

    from alysis_code.office.formula_results import FormulaResults

    def read(_sheet, row, column):
        if (row, column) == (9, 9):
            return (formula,)
        value = TABLE[row - 1][column - 1] if row <= 5 and column <= 5 else None
        return date(*value) if isinstance(value, tuple) else value

    found = FormulaResults(read).of("s", 9, 9)
    assert found == result and (found is None) == (result is None)
    assert isinstance(found, bool) == isinstance(result, bool)


def test_many_long_ranges_end_without_a_result():
    from alysis_code.office.formula_results import FormulaResults

    def read(_sheet, row, column):
        return (f"=SUM(A1:A{row})",) if column == 2 else 1

    results = FormulaResults(read)
    found = [results.of("s", row, 2) for row in range(1, 5000)]
    assert found[:3] == [1, 2, 3] and found[-1] is None


def test_a_file_made_another_way_is_looked_for_in_the_working_folder(approving_owl):
    opened = approving_owl.tools()["read_owl_file"].run({"name": "报告.xlsx"})
    assert opened["read"] is False
    assert "working folder" in opened["reason"]


def test_word_shows_italics_bullets_and_rules_instead_of_their_marks(tmp_path):
    from docx import Document

    text = (
        "# Βιογραφικό\n\n*Μάρτιος 2024* – _σήμερα_\n\n---\n\n"
        "- **Σέρβις:** 80 *άτομα*\n  - βραδινή βάρδια\n    - κουζίνα\n      - αποθήκη\n"
        "* 接待\n+ Kasse\n\n1. Erstens\n\nالسعر ***مهم***"
    )
    artifact = create_output(tmp_path, "owl", {"name": "cv.docx", "summary": "s", "text": text})
    doc = Document(tmp_path / artifact["path"])
    shown = [(p.style.name, p.text) for p in doc.paragraphs if p.text]
    assert shown == [
        ("Heading 1", "Βιογραφικό"),
        ("Normal", "Μάρτιος 2024 – σήμερα"),
        ("List Bullet", "Σέρβις: 80 άτομα"),
        ("List Bullet 2", "βραδινή βάρδια"),
        ("List Bullet 3", "κουζίνα"),
        ("List Bullet 3", "αποθήκη"),
        ("List Bullet", "接待"),
        ("List Bullet", "Kasse"),
        ("Normal", "1. Erstens"),
        ("Normal", "السعر مهم"),
    ]
    runs = [run for p in doc.paragraphs for run in p.runs]
    assert [r.text for r in runs if r.italic] == ["Μάρτιος 2024", "σήμερα", "άτομα", "مهم"]
    assert [r.text for r in runs if r.bold] == ["Σέρβις:", "مهم"]
    assert runs[-1].font.cs_italic
    assert doc._element.xml.count("<w:pBdr>") == 1
    assert "---" not in artifact["preview"]["text"]


def test_a_word_file_reads_back_as_the_markdown_it_was_made_from(owl_tools):
    text = "*Mars* et **avril**\n\n---\n\n- un ***deux***\n  - trois\n\nFin."
    owl_tools["make_owl_file"].run({"name": "note.docx", "summary": "s", "text": text})
    assert owl_tools["read_owl_file"].run({"name": "note.docx"})["text"] == text


@pytest.mark.parametrize(
    "text",
    [
        "5*3*2 = 30",
        "Preis* und Steuer*",
        "*.txt και *.csv",
        "last_year_total",
        "2 * 3 * 4",
        "-5 °C",
        "– Bonjour",
        "`*code*`",
        "```\n- a\n---\n*b*\n```",
        r"\*όχι\*",
    ],
)
def test_word_keeps_signs_that_are_not_formatting(tmp_path, text):
    from docx import Document

    path = tmp_path / "literal.docx"
    write, verify = owls_artifacts._document({"text": text}, ".docx")
    write(path)
    verify(path)
    doc = Document(path)
    assert [p.text for p in doc.paragraphs] == text.splitlines()
    assert not any(run.italic for p in doc.paragraphs for run in p.runs)


def test_word_italics_in_a_script_without_spaces(tmp_path):
    blocks = owls_artifacts._word_blocks("这是*重点*内容")
    assert [run[:3] for run in blocks[0].runs] == [
        ("这是", False, False),
        ("重点", False, True),
        ("内容", False, False),
    ]


@pytest.mark.parametrize("suffix", [".docx", ".pdf"])
@pytest.mark.parametrize(
    ("text", "tag"),
    [
        ('<h1 style="font-size: 30pt;">Όνομα</h1>\n\nΚείμενο', "<h1>"),
        ("Der <b>Preis</b> gilt.", "<b>"),
        ("| A | B |\n|---|---|\n| uno<hr>dos | 3 |", "<hr>"),
        ("<div align='center'>\n标题\n</div>", "<div>"),
        ("# <SPAN style='color:red'>Titre</SPAN>", "<span>"),
    ],
)
def test_html_is_not_printed_in_a_document(suffix, text, tag):
    with pytest.raises(OutputError, match=tag) as refused:
        owls_artifacts._document({"text": text}, suffix)
    assert "Markdown" in str(refused.value)


@pytest.mark.parametrize("suffix", [".docx", ".pdf"])
@pytest.mark.parametrize(
    "text",
    [
        "Αγαπητέ <name>, <address>",
        "a < b and c > d, <3",
        "Schreibe `<b>fett</b>` so.",
        "```html\n<h1>Titre</h1><br>\n```",
        "<ana@example.com>",
        "Marque <s> et <i> ici",
    ],
)
def test_text_that_only_looks_like_html_is_kept(suffix, text):
    owls_artifacts._document({"text": text}, suffix)


ADDRESSES = (
    "| Από | Προς |\n|---|---|\n| **Εύα** <br>Hauptstr. 1<br/>[Ort] | Café Lindner  <BR> 10115 Berlin |\n"
    "\nMit Gruß<br>*Εύα*"
)


def test_a_line_break_in_a_table_cell_is_one_in_word_and_stays_when_saved_again(tmp_path):
    from docx import Document

    def saved(text):
        write, verify = owls_artifacts._document({"text": text}, ".docx")
        write(tmp_path / "a.docx")
        verify(tmp_path / "a.docx")
        return Document(tmp_path / "a.docx")

    document = saved(ADDRESSES)
    cells = [cell.text for cell in document.tables[0].rows[1].cells]
    assert cells == ["Εύα\nHauptstr. 1\n[Ort]", "Café Lindner\n10115 Berlin"]
    assert document.paragraphs[-1].text == "Mit Gruß\nΕύα"
    assert [run.italic for run in document.paragraphs[-1].runs][-1]
    again = saved(owls_artifacts._read_document(tmp_path / "a.docx"))
    assert [cell.text for cell in again.tables[0].rows[1].cells] == cells


def test_a_word_file_an_owl_opens_and_saves_again_stays_the_same(tmp_path):
    from docx import Document

    def saved(text):
        write, verify = owls_artifacts._document({"text": text}, ".docx")
        write(tmp_path / "a.docx")
        verify(tmp_path / "a.docx")
        looks = [
            (p.style.name, [(r.text, bool(r.bold), bool(r.italic)) for r in p.runs])
            for p in Document(tmp_path / "a.docx").paragraphs
        ]
        return looks, owls_artifacts._read_document(tmp_path / "a.docx")

    text = """1. Berichte
   - Vorstand
     - Kasse
   - Παρατηρήσεις
2. Verkneten:

   - 10 min
12. Wahl
    - Vorsitz
- oben
  - unten

**Mehr auf www.example.com oder [hier](https://example.com/a), bis morgen**
**fett _und kursiv_**
Unterschrift
____"""
    looks, read = saved(text)
    assert [style for style, _ in looks].count("List Bullet 2") == 5
    assert saved(read) == (looks, read)


def test_bold_text_of_another_program_is_never_read_with_stray_stars(tmp_path):
    from docx import Document

    document = Document()
    for words in (
        [("Name: ", True), ("Εύα", None)],
        [("Preis", True), (" netto", True), (" 5 * 3", None)],
        [("Achtung!", True), ("Jetzt", None)],
        [(" ", True), ("x", None)],
    ):
        paragraph = document.add_paragraph()
        for text, bold in words:
            paragraph.add_run(text).bold = bold
    document.save(tmp_path / "a.docx")
    assert owls_artifacts._read_document(tmp_path / "a.docx").splitlines() == [
        "**Name:** Εύα",
        "**Preis netto** 5 * 3",
        "Achtung!Jetzt",
        " x",
    ]


INVITATION = "| | |\n|---|---|\n| **Wann** | 12. März |\n| **Πού** | Vereinsheim |"


def test_a_word_table_without_headings_has_no_empty_row_and_stays_so_when_saved_again(tmp_path):
    from docx import Document

    path, text = tmp_path / "a.docx", INVITATION
    for _ in range(2):
        write, verify = owls_artifacts._document({"text": text}, ".docx")
        write(path)
        verify(path)
        (table,) = Document(path).tables
        assert [[c.text for c in r.cells] for r in table.rows] == [
            ["Wann", "12. März"],
            ["Πού", "Vereinsheim"],
        ]
        assert not table._tbl.xpath(".//w:tblHeader | .//w:shd")
        text = owls_artifacts._read_document(path)
        assert "**Wann**" in text


def test_a_pdf_table_without_headings_has_no_empty_row(tmp_path):
    import pypdfium2

    def top_of(text, name):
        write, verify = owls_artifacts._document({"text": text}, ".pdf")
        write(tmp_path / name)
        verify(tmp_path / name)
        with closing(pypdfium2.PdfDocument(tmp_path / name)) as pdf:
            page = pdf[0].get_textpage()
            return page.get_charbox(page.get_text_range().index("Vereinsheim"))[3]

    without, headed = top_of(INVITATION, "a.pdf"), INVITATION.replace("| | |", "| A | B |")
    assert without > top_of(headed, "b.pdf") + 15


def test_a_short_bold_word_with_wide_letters_stays_whole_in_a_narrow_column():
    from reportlab.pdfbase.pdfmetrics import stringWidth

    from alysis_code.office.column_widths import column_widths

    rows = [
        ["Tag", "Vormittag", "Nachmittag", "Kosten"],
        ["1", "Ankunft und Fahrt zum Hotel mit der Metro", "Baixa und Chiado zu Fuß " * 3, "75 €"],
        ["Summe", "", "", "285 €"],
    ]
    # Twips, as in Word files: 20 to a point, and 0.08 inch of margin on each side of a cell.
    room = column_widths(rows, 8640, 117.6)[0] / 20 - 2 * 0.08 * 72
    assert stringWidth("Summe", "Helvetica-Bold", 10.5) < room


def test_a_line_break_in_a_table_cell_is_one_in_a_pdf(tmp_path):
    write, verify = owls_artifacts._document({"text": ADDRESSES}, ".pdf")
    write(tmp_path / "a.pdf")
    verify(tmp_path / "a.pdf")
    lines = [line.strip() for line in owls_artifacts._read_pdf(tmp_path / "a.pdf").splitlines()]
    assert not any("<" in line or "|" in line for line in lines)
    assert {"Mit Gruß", "Εύα"} <= set(lines)


STYLE = {
    "title": {"size": 30, "color": "#C00000", "align": "center"},
    "headings": {"color": "#1F4E79"},
    "body": {"size": 12.5, "align": "justify"},
}
STYLED = "# Μαρία 生日\n\n## Πότε\n\nΣάββατο, 19:00\n\n| A | B |\n| --- | --- |\n| عربي | 2 |"


def test_a_word_file_takes_the_asked_size_color_and_alignment_and_keeps_them(owl_tools, tmp_path):
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    spec = {"name": "κάρτα.docx", "summary": "s", "text": STYLED, "style": STYLE}
    made = owl_tools["make_owl_file"].run(spec)
    assert made["saved"] is True, made
    opened = owl_tools["read_owl_file"].run({"name": "κάρτα.docx"})
    assert opened["style"] == STYLE and opened["text"] == STYLED

    # Saving what was read gives the same look again.
    again = owl_tools["make_owl_file"].run(
        {"name": "δεύτερη.docx", "summary": "s", "text": opened["text"], "style": opened["style"]}
    )
    doc = Document(tmp_path / "owl-outputs" / again["_owl_artifact"]["path"])
    title, heading, body = (doc.styles[n] for n in ("Heading 1", "Heading 2", "Normal"))
    assert (title.font.size.pt, str(title.font.color.rgb)) == (30, "C00000")
    assert title.paragraph_format.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert title.element.xml.count('<w:szCs w:val="60"/>') == 1
    assert str(heading.font.color.rgb) == "1F4E79"
    assert heading.paragraph_format.alignment == WD_ALIGN_PARAGRAPH.LEFT
    assert body.font.size.pt == 12.5


def test_a_plain_word_file_names_no_style(owl_tools):
    owl_tools["make_owl_file"].run({"name": "a.docx", "summary": "s", "text": "# Τίτλος\n\nα"})
    assert "style" not in owl_tools["read_owl_file"].run({"name": "a.docx"})


def test_a_pdf_takes_the_asked_size_color_and_alignment(tmp_path):
    import pypdfium2

    def title_box(style):
        path = tmp_path / "t.pdf"
        path.unlink(missing_ok=True)
        write, verify = owls_artifacts._document({"text": "# Año\n\nTexto", "style": style}, ".pdf")
        write(path)
        verify(path)
        pdf = pypdfium2.PdfDocument(path)
        try:
            objects = [o for o in pdf[0].get_objects() if o.type == 1]
            box = max((o.get_bounds() for o in objects), key=lambda b: b[1])
            image = pdf[0].render(scale=1).to_pil().convert("RGB")
            red = sum(1 for r, g, b in image.getdata() if r > 170 and g < 90 and b < 90)
            return box, red
        finally:
            pdf.close()

    (left, bottom, right, top), red = title_box(None)
    (left2, bottom2, right2, top2), red2 = title_box(
        {"title": {"size": 48, "color": "#C00000", "align": "center"}}
    )
    assert red == 0 and red2 > 0
    assert (right2 - left2) == pytest.approx(2 * (right - left), rel=0.05)
    assert (left2 + right2) / 2 == pytest.approx(595.28 / 2, abs=3)


def test_a_pdf_table_grows_with_the_text_around_it(tmp_path):
    import pypdfium2

    def width(style):
        path = tmp_path / "t.pdf"
        path.unlink(missing_ok=True)
        text = "| Ποσό |\n| --- |\n| Σύνολο |"
        write, verify = owls_artifacts._document({"text": text, "style": style}, ".pdf")
        write(path)
        verify(path)
        pdf = pypdfium2.PdfDocument(path)
        try:
            words = [o.get_bounds() for o in pdf[0].get_objects() if o.type == 1]
            # The header is the highest text of the page.
            left, _, right, _ = max(words, key=lambda b: b[1])
            return right - left
        finally:
            pdf.close()

    assert width({"body": {"size": 21}}) == pytest.approx(2 * width(None), rel=0.05)


@pytest.mark.parametrize(
    ("style", "said"),
    [
        ({"title": {"color": "κόκκινο"}}, "#RRGGBB"),
        ({"title": {"size": 500}}, "6 to 72"),
        ({"body": {"align": "right"}}, "center or justify"),
        ({"title": {"font": "Arial"}}, "can't use font"),
        ({"footer": {"size": 9}}, "can't use footer"),
        ("red", "title, headings and body"),
    ],
)
def test_a_style_a_document_cant_have_is_refused(style, said):
    with pytest.raises(OutputError, match=said):
        owls_artifacts._document({"text": "α", "style": style}, ".docx")


def test_only_documents_take_a_style(tmp_path):
    spec = {"name": "a.txt", "summary": "s", "text": "α", "style": STYLE}
    with pytest.raises(OutputError, match="can't use style"):
        create_output(tmp_path, "owl", spec)


def test_links_in_a_word_file_open_their_address_and_read_back_the_same(owl_tools, tmp_path):
    from docx import Document

    text = (
        "# Πηγές [εδώ](https://example.com/ένα)\n"
        "\n"
        "Δες [το **μενού** τους](https://example.com/a_(b)?x=1&y=2) και <https://example.org>.\n"
        "- [Mail](mailto:info@example.com) **ή** [菜单：](https://example.com/菜单)内容\n"
        "- www.example.net/μενού: **https://example.net/x_y_z**\n"
        "\n"
        "| Site | Τιμή |\n"
        "| --- | --- |\n"
        "| [A](https://example.com/a) | 3 |"
    )
    made = owl_tools["make_owl_file"].run({"name": "πηγές.docx", "summary": "s", "text": text})
    assert made["saved"] is True, made
    doc = Document(tmp_path / "owl-outputs" / made["_owl_artifact"]["path"])
    links = [
        (link.text, link.url)
        for p in (*doc.paragraphs, doc.tables[0].cell(1, 0).paragraphs[0])
        for link in p.hyperlinks
    ]
    assert ("το ", "https://example.com/a_(b)?x=1&y=2") in links
    assert ("https://example.org", "https://example.org") in links
    assert ("Mail", "mailto:info@example.com") in links
    assert ("www.example.net/μενού", "http://www.example.net/μενού") in links
    assert ("https://example.net/x_y_z", "https://example.net/x_y_z") in links
    assert ("A", "https://example.com/a") in links
    assert doc.paragraphs[2].text == "Δες το μενού τους και https://example.org."
    assert "[" not in "".join(p.text for p in doc.paragraphs)

    # Changing the file starts from what is read, so its links are there and stay.
    read = owl_tools["read_owl_file"].run({"name": "πηγές.docx"})["text"]
    assert "- [Mail](mailto:info@example.com) **ή** [菜单：](" in read
    assert "- www.example.net/μενού: " in read
    owl_tools["make_owl_file"].run({"name": "ξανά.docx", "summary": "s", "text": read})
    assert owl_tools["read_owl_file"].run({"name": "ξανά.docx"})["text"] == read


@pytest.mark.parametrize(
    "text",
    [
        "[a](file:///etc/passwd)",
        "[](https://example.com)",
        "[σημείωση](#μέρος)",
        "a < b and [x] (y)",
        "`[code](https://example.com)`",
    ],
)
def test_what_is_no_link_stays_as_written_in_a_word_file(tmp_path, text):
    from docx import Document

    path = _saved(tmp_path, {"text": text}, name="a.docx")
    assert Document(path).paragraphs[0].text == text


@pytest.mark.parametrize(
    "formula",
    [
        "=" + "(" * 400 + "1" + ")" * 400,
        "=PRODUCT(A2,A2,1E300)",
        "=ROUND(A2,15)",
        "=1E400",
        "=MOD(A2,1E-300)",
        "=" + "&".join(["B2"] * 40),
    ],
)
def test_a_formula_out_of_reach_is_saved_without_a_result(tmp_path, formula):
    rows = [["n", "text", "result"], [10**14, "x" * 1000, {"formula": formula}]]
    spec = {"name": "far.xlsx", "summary": "Far", "sheets": [{"name": "S", "rows": rows}]}
    create_output(tmp_path, "owl", spec)

    sheet = read_output(tmp_path, "owl", name="far.xlsx")["sheets"][0]
    assert sheet["rows"][1][2] == {"formula": formula}
    assert sheet["results"] == {"C2": None}


def test_each_line_of_a_long_column_can_lean_on_the_next(tmp_path):
    rows = [["left"], *([{"formula": f"=IF(A{n}>0,SUM(A{n},1),1)"}] for n in range(3, 300)), [1]]
    spec = {"name": "chain.xlsx", "summary": "Chain", "sheets": [{"name": "S", "rows": rows}]}
    create_output(tmp_path, "owl", spec)

    results = read_output(tmp_path, "owl", name="chain.xlsx")["sheets"][0]["results"]
    assert results["A298"] == 2
    assert all(value in (None, 300 - int(cell[1:])) for cell, value in results.items())


def test_an_owl_is_told_that_a_saved_file_needs_no_second_copy(owl_tools):
    # Asked for a file again, owls wrote its whole content once more under a second name.
    for name in ("make_owl_file", "read_owl_file"):
        assert "stays on its card in the chat" in owl_tools[name].description


def test_csv_for_a_spreadsheet_with_decimal_commas_opens_in_columns(tmp_path):
    rows = [["Πελάτης, πόλη", "Ποσό"], ["Άννα; Νάξος", 65.5], ["Müller", -1200], ["Zoë", None]]
    spec = {"name": "Έσοδα.csv", "summary": "Έσοδα", "rows": rows}
    saved = create_output(tmp_path, "owl", {**spec, "decimalComma": True})
    text = (tmp_path / saved["path"]).read_text(encoding="utf-8-sig")
    assert text.splitlines() == [
        "Πελάτης, πόλη;Ποσό",
        '"Άννα; Νάξος";65,5',
        "Müller;-1200",
        "Zoë;",
    ]
    opened = read_output(tmp_path, "owl", name="Έσοδα.csv")
    assert opened["decimalComma"] is True
    assert opened["rows"][1:3] == [["Άννα; Νάξος", "65,5"], ["Müller", "-1200"]]
    # Without it the file stays as it was, also with one column that holds semicolons.
    one = [["Σημείωση"], ["ναι; όχι"], ["ίσως; ποτέ"]]
    create_output(tmp_path, "owl", {**spec, "name": "b.csv", "rows": one})
    opened = read_output(tmp_path, "owl", name="b.csv")
    assert opened["rows"] == one and "decimalComma" not in opened
    with pytest.raises(OutputError, match="decimalComma"):
        create_output(tmp_path, "owl", {**spec, "decimalComma": "yes"})


@pytest.mark.parametrize("kind", ["Word", "pdf"])
def test_a_file_made_from_half_a_document_is_held_back_once(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path))
    files = OwlFileTools()
    files.begin("juniper", {"alysis": {}})
    make = files.tools()["make_owl_file"].run
    asked = {"action": "read", "source": "Mietvertrag.docx"}

    def part(text, on):
        if kind == "pdf":
            result = {"status": "extracted", "pages": [{"page": 1, "content": text}]}
            return {**result, **({"next_pages": f"{on}-60"} if on else {})}
        return {
            "status": "read",
            "format": kind,
            "text": text,
            **({"next_offset": on} if on else {}),
        }

    def saw(arguments, text, on):
        files.documents.saw(
            {**asked, **arguments}, {**part(text, on), "source": "Mietvertrag.docx"}
        )

    def made(name, text):
        return make({"name": name, "summary": "合同", "text": text})

    # Looking for words, or at one place, is not reading the document from its start.
    saw({"find": "Kaution"}, "x" * 4_000, 7)
    saw({"offset": 900} if kind == "Word" else {"pages": "3"}, "x" * 4_000, 7)
    assert made("a.docx", "租赁" * 1_000)["saved"]

    saw({}, "Klausel " * 500, 5)
    assert made("summary.docx", "Kurz: Kaution 850 €.")["saved"]
    held = made("Contract.docx", "合同条款" * 400)
    assert "Mietvertrag.docx" in held["error"] and "5" in held["error"] and "saved" not in held
    assert held["dispatched"] is False and "_owl_file_failure" not in held
    # The model says that it needs only this part.
    assert made("Contract.docx", "合同条款" * 400)["saved"]

    saw({"offset": 5} if kind == "Word" else {"pages": "5-60"}, "Klausel " * 500, 9)
    assert "9" in made("Contract 2.docx", "合同条款" * 600)["error"]
    saw({"offset": 9} if kind == "Word" else {"pages": "9-60"}, "Klausel " * 500, None)
    assert made("Contract 2.docx", "合同条款" * 900)["saved"]


def _workbook_from(monkeypatch, tmp_path, text, **sheet):
    """What the tool answered for a sheet taken from an attached list, and the saved sheet."""
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    files = OwlFileTools()
    files.begin("juniper", {"alysis": {"owlFiles": [{"name": "Λίστα.csv", "text": text}]}})
    result = files.tools()["make_owl_file"].run(
        {
            "name": "Λίστα.xlsx",
            "summary": "Λίστα",
            "sheets": [{"name": "Λίστα", "rows_from": "Λίστα.csv", **sheet}],
        }
    )
    if not result.get("saved"):
        return result, None
    with closing(load_workbook(tmp_path / "owl-outputs" / result["_owl_artifact"]["path"])) as book:
        return result, [
            [(cell.value, cell.number_format) for cell in row] for row in book.active.iter_rows()
        ]


def test_an_attached_list_fills_a_sheet_without_being_typed_again(monkeypatch, tmp_path):
    body = "".join(
        f"{n:04};Käse {n};1.{n:03},50 €;{n % 28 + 1:02}.11.2026\n" for n in range(1, 301)
    )
    result, rows = _workbook_from(
        monkeypatch,
        tmp_path,
        "Nr;Artikel;Preis;Datum\n" + body,
        column_formulas={"Neu": "=ROUND(C2*1.05,1)"},
        rows=[["Summe", None, {"formula": "=SUM(C2:C301)"}]],
    )
    assert result["rows_taken"] == {"Λίστα": 300}
    assert "left_as_text" not in result
    assert len(rows) == 302
    assert rows[0] == [(name, "General") for name in ("Nr", "Artikel", "Preis", "Datum", "Neu")]
    # A number with a leading zero is a code, and the last row's formula reads its own row.
    assert rows[300] == [
        ("0300", "General"),
        ("Käse 300", "General"),
        (1300.5, '#,##0.00 "€"'),
        (datetime(2026, 11, 21), "dd.mm.yyyy"),
        ("=ROUND(C301*1.05,1)", "General"),
    ]
    assert result["formula_results"]["Λίστα"]["C302"] == pytest.approx(
        sum(1000 + n + 0.5 for n in range(1, 301))
    )


@pytest.mark.parametrize(
    ("cells", "kept", "number_format"),
    [
        (["12", "7", ""], [12, 7, None], "General"),
        (["19 %", "7%", ""], [0.19, 0.07, None], "0%"),
        (["2,5 %", "-10 %"], [0.025, -0.1], "0.0%"),
        (["20,00-", "(1,50)"], [-20, -1.5], "#,##0.00"),
        (["(1)", "12-"], ["(1)", "12-"], "General"),
        (["1,250", "980", "2,000,000"], [1250, 980, 2000000], "#,##0"),
        (["CHF 1'250.50", "CHF 3.00"], [1250.5, 3], '#,##0.00 "CHF"'),
        (["4.5", "3.25", "0.125"], [4.5, 3.25, 0.125], "General"),
        (["7", "8", "9", "10", "—"], [7, 8, 9, 10, "—"], "General"),
        (["2026-12-01 14:30", "2026-12-02 09:00"], None, "General"),
        (["A1", "A2", "A30"], None, "General"),
        (["01067", "69120"], None, "General"),
        (["340434161094000001", "340434161094000002"], None, "General"),
        (["202311", "202312"], [202311, 202312], "General"),
        (["+30 210 123 4567", "210 765 4321"], None, "General"),
    ],
)
def test_a_list_keeps_its_codes_and_gets_real_numbers(
    monkeypatch, tmp_path, cells, kept, number_format
):
    text = "X;Y\n" + "".join(f"x;{cell}\n" for cell in cells)
    _, rows = _workbook_from(monkeypatch, tmp_path, text)
    assert [row[1][0] for row in rows[1:]] == (cells if kept is None else kept)
    assert {row[1][1] for row in rows[1:]} == {number_format}


@pytest.mark.parametrize("cells", [["1.234", "5.678"], ["03/04/2026", "05/06/2026"]])
def test_a_list_that_could_mean_two_things_says_so(monkeypatch, tmp_path, cells):
    text = "X;Y\n" + "".join(f"x;{cell}\n" for cell in cells)
    result, rows = _workbook_from(monkeypatch, tmp_path, text)
    assert [row[1][0] for row in rows[1:]] == cells
    assert "Ask the person" in result["left_as_text"]["Λίστα"]["Y"]


@pytest.mark.parametrize(
    ("sheet", "said"),
    [
        ({"rows_from": "other.csv"}, "no saved file named other.csv"),
        ({"rows_from": ["Λίστα.csv"]}, "as the name of a file"),
        ({"column_formulas": {"Y": "=B2*2"}}, "a column of the file already"),
        ({"column_formulas": {"Z": "B2*2"}}, "for row 2"),
        ({"rows": [["a", "b", "c"]]}, "same number of columns"),
        (
            {
                "column_formulas": {"Z": "=B2*2"},
                "rows": [[None, "Σύνολο", {"formula": "=SUM(B2:B2)"}]],
            },
            "total of 'Y' has to be cell 2",
        ),
    ],
)
def test_a_sheet_from_a_list_says_what_is_wrong(monkeypatch, tmp_path, sheet, said):
    result, _ = _workbook_from(monkeypatch, tmp_path, "X;Y\nx;1\n", **sheet)
    assert said in result["error"]


@pytest.mark.parametrize("formula", ["=SUM(A2:A2)", "=COUNTA($A$2:$A$2)"])
def test_a_figure_on_the_first_column_stands_beside_its_label(monkeypatch, tmp_path, formula):
    row = ["Σύνολο", {"formula": formula}]
    result, rows = _workbook_from(monkeypatch, tmp_path, "X;Y\n5;α\n", rows=[row])
    assert result["saved"] and rows[-1][1][0] == formula


def test_one_row_below_a_list_needs_no_list_around_it(monkeypatch, tmp_path):
    row = ["Σύνολο", {"formula": "=SUM(B2:B3)"}]
    result, rows = _workbook_from(monkeypatch, tmp_path, "X;Y\nx;1\ny;2\n", rows=row)
    assert result["formula_results"]["Λίστα"]["B4"] == 3
    assert [cell for cell, _ in rows[-1]] == ["Σύνολο", "=SUM(B2:B3)"]


def test_a_long_list_says_how_to_save_it_without_typing_it(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    files = OwlFileTools()
    long = "Είδος;Τιμή\n" + "".join(f"Ρύζι {n};{n},50\n" for n in range(40))
    texts = {"Τιμές.csv": long, "kurz.csv": "a;b\n1;2\n"}
    files.begin(
        "juniper",
        {"alysis": {"owlFiles": [{"name": name, "text": text} for name, text in texts.items()]}},
    )
    tools = files.tools()
    assert "'Τιμές.csv'" in tools["read_owl_csv"].run({"name": "Τιμές.csv"})["to_save_these_rows"]
    assert "to_save_these_rows" not in tools["read_owl_csv"].run({"name": "kurz.csv"})
    sheet = {"name": "Τιμές", "rows_from": "Τιμές.csv"}
    spec = {"name": "Τιμές.xlsx", "summary": "s", "sheets": [sheet]}
    assert tools["make_owl_file"].run(spec)["verified"] is True
    assert (
        "'Τιμές.xlsx'" in tools["read_owl_file"].run({"name": "Τιμές.xlsx"})["to_save_these_rows"]
    )


def test_a_very_long_list_is_added_up_whole(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    count = INPUT_ROWS + 20_000
    text = "Stadt;Netto\n" + "".join(f"{'Köln' if n % 2 else 'Αθήνα'};1,50\n" for n in range(count))
    files = OwlFileTools()
    files.begin("juniper", {"alysis": {"owlFiles": [{"name": "alle.csv", "text": text}]}})
    tools = files.tools()
    read = tools["read_owl_csv"].run({"name": "alle.csv"})
    assert (read["rowCount"], "to_save_these_rows" in read) == (count, False)
    asked = {"name": "alle.csv", "groupColumn": "Stadt", "sumColumn": "Netto"}
    half = count * 0.75
    assert _sums(tools["group_owl_csv"].run(asked)) == [["Köln", half], ["Αθήνα", half]]
    sheet = {"name": "A", "rows_from": "alle.csv"}
    refused = tools["make_owl_file"].run({"name": "a.xlsx", "summary": "s", "sheets": [sheet]})
    assert "data tools" in str(refused)


@pytest.mark.parametrize(
    "written", [["20,00-", "1.000,50"], ["(20,00)", "1.000,50 "], ["-20,00", "–", "1.000,50"]]
)
def test_amounts_as_bookkeeping_exports_write_them(written):
    result = _grouped(*written)
    assert _sums(result) == [["Τρόφιμα", 980.5]]
    assert result.get("emptyAmounts", 0) == written.count("–")


@pytest.mark.parametrize("text", ["", "\ufeff\r\n"])
def test_an_empty_list_is_called_empty(monkeypatch, tmp_path, text):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    files = OwlFileTools()
    files.begin("juniper", _attached({"name": "a.csv", "text": text}))
    assert "is empty" in files.tools()["read_owl_csv"].run({"name": "a.csv"})["reason"]


def test_names_that_look_the_same_are_one_group(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    files = OwlFileTools()
    text = "Stadt;Netto\nKöln;1\nKöln ;2\nBad  Tölz;3\nBad\u00a0Tölz;4\n"
    files.begin("juniper", _attached({"name": "a.csv", "text": text}))
    asked = {"name": "a.csv", "groupColumn": "Stadt", "sumColumn": "Netto"}
    result = files.tools()["group_owl_csv"].run(asked)
    assert result["rows"] == [["Bad Tölz", 7.0, 2], ["Köln", 3.0, 2]]


def test_a_total_row_in_the_list_is_pointed_out(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    files = OwlFileTools()
    text = "Stadt;Netto\nKöln;1,50\nBonn;2\nKöln;3\n"
    files.begin("juniper", _attached({"name": "a.csv", "text": text + "Σύνολο;6,50\n"}))
    asked = {"name": "a.csv", "groupColumn": "Stadt", "sumColumn": "Netto"}
    note = files.tools()["group_owl_csv"].run(asked)["counted_twice"]
    assert "Σύνολο" in note and "the total is 6.50" in note
    files.begin("juniper", _attached({"name": "a.csv", "text": text}))
    assert "counted_twice" not in files.tools()["group_owl_csv"].run(asked)


def test_the_rows_with_a_text_are_found_in_a_long_list(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    text = "Nr;Πελάτης;Ποσό\n" + "".join(f"{n};Πελάτης {n % 900};{n},50\n" for n in range(9_000))
    files = OwlFileTools()
    files.begin("juniper", _attached({"name": "a.csv", "text": text}))
    read = files.tools()["read_owl_csv"].run
    found = read({"name": "a.csv", "search": "ΠΕΛΆΤΗΣ  877"})
    assert (found["rows_found"], found["rowCount"], len(found["rows"])) == (10, 9_000, 10)
    assert "only_some_rows_shown" not in found and "to_save_these_rows" not in found
    assert read({"name": "a.csv", "search": "Müller"})["rows"] == []


def test_a_sum_for_each_of_very_many_names_shows_the_largest(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    text = "Πελάτης;Ποσό\n" + "".join(f"Πελάτης {n};{n},50\n" for n in range(900))
    files = OwlFileTools()
    files.begin(
        "juniper", _attached({"name": "a.csv", "text": text + "Πελάτης 5;1000\nΕπιστροφή;-2000\n"})
    )
    asked = {"name": "a.csv", "groupColumn": "Πελάτης", "sumColumn": "Ποσό"}
    result = files.tools()["group_owl_csv"].run(asked)
    assert result["rows"][:2] == [["Επιστροφή", -2000, 1], ["Πελάτης 5", 1005.5, 2]]
    assert result["largest_first"]["total of the first 3"] == -2000 + 1005.5 + 899.5
    assert (result["groupCount"], len(result["rows"])) == (901, 100)
    assert result["total"] == sum(range(900)) + 450 + 1000 - 2000
    assert "100 largest" in result["only_the_largest_shown"]


def test_groups_stand_by_size_unless_they_are_days(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    days = [f"{day:02}.01.2026" for day in range(1, 31)]
    for names, first in ((days, days[0]), ([f"Kunde {n}" for n in range(30)], "Kunde 29")):
        text = "Wer;Netto\n" + "".join(f"{name};{at}\n" for at, name in enumerate(names))
        files = OwlFileTools()
        files.begin("juniper", _attached({"name": "a.csv", "text": text}))
        asked = {"name": "a.csv", "groupColumn": "Wer", "sumColumn": "Netto"}
        result = files.tools()["group_owl_csv"].run(asked)
        assert result["rows"][0][0] == first
        assert ("largest_first" in result) is (names is not days)


def test_an_account_export_is_added_up_and_taken_over_below_its_first_lines(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    text = (
        '"Λογαριασμός:";"GR16 0110";\n\n"Ημερομηνία";"Είδος";"Ποσό";\n'
        '"02/11/2026";"Ρεύμα";"-84,10";\n"13/11/2026";"Ενοίκιο";"1.250,00";\n'
    )
    files = OwlFileTools()
    files.begin("juniper", {"alysis": {"owlFiles": [{"name": "Κινήσεις.csv", "text": text}]}})
    tools = files.tools()
    read = tools["read_owl_csv"].run({"name": "Κινήσεις.csv"})
    assert read["lines_above_the_table"] == [["Λογαριασμός:", "GR16 0110"]]
    asked = {"name": "Κινήσεις.csv", "groupColumn": "Είδος", "sumColumn": "Ποσό"}
    assert _sums(tools["group_owl_csv"].run(asked)) == [["Ενοίκιο", 1250.0], ["Ρεύμα", -84.1]]
    sheet = {"name": "A", "rows_from": "Κινήσεις.csv"}
    spec = {"name": "a.xlsx", "summary": "s", "sheets": [sheet]}
    receipt = tools["make_owl_file"].run(spec)["_owl_artifact"]
    with closing(load_workbook(tmp_path / "owl-outputs" / receipt["path"])) as book:
        assert [cell.value for cell in book.active[3]] == [datetime(2026, 11, 13), "Ενοίκιο", 1250]


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        (["21.12.2026", "", "03.04.2026"], "dd.mm.yyyy"),
        (["3/12/26", "25/4/26"], "d/m/yy"),
        (["12/25/2026", "01/02/2026"], "mm/dd/yyyy"),
        (["2026/12/25", "2026/01/02"], "yyyy/mm/dd"),
        (["2026-12-25", "02.01.2026"], "yyyy-mm-dd"),
    ],
)
def test_a_lists_dates_keep_the_order_they_were_written_in(monkeypatch, tmp_path, written, shown):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    text = "Tag;Wert\n" + "".join(f"{day};1\n" for day in written)
    files = OwlFileTools()
    files.begin("juniper", {"alysis": {"owlFiles": [{"name": "a.csv", "text": text}]}})
    sheet = {"name": "A", "rows_from": "a.csv"}
    spec = {"name": "a.xlsx", "summary": "s", "sheets": [sheet]}
    receipt = files.tools()["make_owl_file"].run(spec)["_owl_artifact"]
    rows = json.loads(receipt["preview"]["text"])["sheets"][0]["rows"]
    if shown != "yyyy-mm-dd":  # Dates written in two ways are shown in one.
        assert [row[0] for row in rows] == written
    with closing(load_workbook(tmp_path / "owl-outputs" / receipt["path"])) as book:
        assert {cell.number_format for (cell,) in book.active["A2:A4"] if cell.value} == {shown}


def test_a_list_too_long_to_read_through_is_added_up_and_taken_over_whole(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    count = 9_400
    text = "Πελάτης;Ποσό\n" + "".join(f"Πελάτης με αριθμό {n};{n},50\n" for n in range(count))
    files = OwlFileTools()
    files.begin("juniper", {"alysis": {"owlFiles": [{"name": "Έσοδα.csv", "text": text}]}})
    tools = files.tools()
    read = tools["read_owl_csv"].run({"name": "Έσοδα.csv"})
    assert read["rowCount"] == count and len(read["rows"]) == 20
    assert "next_offset" not in read and "group_owl_csv" in read["only_some_rows_shown"]
    later = tools["read_owl_csv"].run({"name": "Έσοδα.csv", "offset": count - 1})
    assert later["rows"] == [[f"Πελάτης με αριθμό {count - 1}", f"{count - 1},50"]]
    total = [["Σύνολο", {"formula": f"=SUM(B2:B{count + 1})"}]]
    sheet = {"name": "A", "rows_from": "Έσοδα.csv", "rows": total}
    spec = {"name": "a.xlsx", "summary": "s", "sheets": [sheet]}
    saved = tools["make_owl_file"].run(spec)
    assert saved["formula_results"]["A"] == {f"B{count + 2}": sum(range(count)) + count / 2}
    # In a later chat only the workbook is left, and it can't be shown whole either.
    files.begin("another", {})
    files.begin("juniper", {})
    opened = tools["read_owl_file"].run({"name": "a.xlsx"})
    assert opened["complete"] is False and "'a.xlsx'" in opened["to_save_these_rows"]
    sheet = {"name": "A", "rows_from": "a.xlsx", "column_formulas": {"ΦΠΑ": "=B2*0.24"}}
    again = tools["make_owl_file"].run({**spec, "name": "b.xlsx", "sheets": [sheet]})
    assert again["rows_taken"]["A"] == count + 1


def test_the_secrets_to_look_for_are_read_once_for_a_table_not_for_each_cell(monkeypatch, tmp_path):
    from alysis_code import owls_artifacts

    read = []
    real = owls_artifacts.secret_text_redactor
    monkeypatch.setattr(owls_artifacts, "secret_text_redactor", lambda: read.append(1) or real())
    rows = [["Name", "Wert"], *([f"Müller {n}", n] for n in range(300))]
    spec = {"name": "a.xlsx", "summary": "s", "sheets": [{"name": "A", "rows": rows}]}
    create_output(tmp_path, "juniper", spec)
    assert len(read) < 10
    monkeypatch.setenv("SOME_API_KEY", "geheimer-wert-123")
    rows[150][0] = "geheimer-wert-123"
    with pytest.raises(OutputError, match="private credentials"):
        create_output(tmp_path, "juniper", spec)


def test_a_list_in_an_older_encoding_is_taken_as_it_was_read(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    data = base64.b64encode("Ware;Zeichen\nKäse;=A1\n".encode("cp1252")).decode()
    files = OwlFileTools()
    files.begin("juniper", {"alysis": {"owlFiles": [{"name": "Käse.csv", "data": data}]}})
    tools = files.tools()
    spec = {
        "name": "Käse.xlsx",
        "summary": "Käse",
        "sheets": [{"name": "Käse", "rows_from": "Käse.csv"}],
    }
    assert "encoding" in tools["make_owl_file"].run(spec)["error"]
    assert tools["read_owl_csv"].run({"name": "Käse.csv", "encoding": "cp1252"})["readable"]
    receipt = tools["make_owl_file"].run(spec)["_owl_artifact"]
    with closing(load_workbook(tmp_path / "owl-outputs" / receipt["path"])) as book:
        assert [(cell.value, cell.data_type) for cell in book.active[2]] == [
            ("Käse", "s"),
            ("=A1", "s"),
        ]


PRICES = "Code;Ware;Preis\n007;Käse;2,50\n012;Brot;3,10\n"


def test_a_column_is_added_to_a_table_from_an_earlier_request(monkeypatch, tmp_path):
    from alysis_code.surface.types import ApprovalDecision

    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    files = OwlFileTools()
    files.approve = lambda request: ApprovalDecision(allow=True)
    make = files.tools()["make_owl_file"].run

    def ask(name, *attached, **sheet):
        files.begin("juniper", {"alysis": {"owlFiles": list(attached)}})
        if attached:
            files.tools()["read_owl_csv"].run({"name": "Preise.csv"})
        result = make(
            {"name": name, "summary": "s", "replace": True, "sheets": [{"name": "Preise", **sheet}]}
        )
        files.clear()
        assert result.get("saved"), result
        with closing(
            load_workbook(tmp_path / "owl-outputs" / result["_owl_artifact"]["path"])
        ) as book:
            return result, book.active, [[cell.value for cell in row] for row in book.active]

    # The list came with the first request; the later ones take it, then the saved workbook.
    ask("Erste.xlsx", {"name": "Preise.csv", "text": PRICES}, rows_from="Preise.csv")
    chart = {
        "chart": "column",
        "categories": "B2:B3",
        "series": [{"name": "Preis", "values": "C2:C3"}],
    }
    ask(
        "Preise.xlsx",
        rows_from="Preise.csv",
        rows=[["Summe", None, {"formula": "=SUM(C2:C3)"}]],
        formats={"Code": "000", "Preis": '#,##0.00 "€"'},
        charts=[chart],
    )
    for rate in (1.05, 1.07):
        result, sheet, rows = ask(
            "Preise.xlsx", rows_from="Preise.xlsx", column_formulas={"Neu": f"=ROUND(C2*{rate},1)"}
        )
    assert rows == [
        ["Code", "Ware", "Preis", "Neu"],
        ["007", "Käse", 2.5, "=ROUND(C2*1.07,1)"],
        ["012", "Brot", 3.1, "=ROUND(C3*1.07,1)"],
        ["Summe", None, "=SUM(C2:C3)", None],
    ]
    assert sheet["C2"].number_format == '#,##0.00 "€"'
    assert len(sheet._charts) == 1
    assert "not_taken" not in result


def test_a_list_read_for_one_owl_is_not_there_for_another(monkeypatch, tmp_path):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path)
    files = OwlFileTools()
    files.begin("juniper", {"alysis": {"owlFiles": [{"name": "Preise.csv", "text": PRICES}]}})
    assert files.tools()["read_owl_csv"].run({"name": "Preise.csv"})["readable"]
    files.clear()
    files.begin("maple", {"alysis": {}})
    result = files.tools()["make_owl_file"].run(
        {
            "name": "Preise.xlsx",
            "summary": "s",
            "sheets": [{"name": "Preise", "rows_from": "Preise.csv"}],
        }
    )
    assert "no saved file named Preise.csv" in result["error"]


def _attached(*files):
    return {"alysis": {"owlFiles": list(files)}}


def test_a_question_about_a_list_can_come_messages_after_it():
    german = "Straße;Betrag\nMühlweg;1,50\nMühlweg;2,00\n"
    raw = base64.b64encode(german.encode("cp1252")).decode()
    files = OwlFileTools()
    tools = files.tools()
    grouped = {"groupColumn": "Straße", "sumColumn": "Betrag"}
    files.begin("juniper", _attached({"name": "alt.csv", "data": raw}))
    files.clear()  # The first request was answered without a look at the file.
    files.begin("juniper", {})
    assert "'alt.csv'" in files.context()
    assert "windows-1252" in tools["read_owl_csv"].run({"name": "alt.csv"})["reason"]
    read = tools["read_owl_csv"].run({"name": "alt.csv", "encoding": "windows-1252"})
    assert read["rows"][0] == ["Mühlweg", "1,50"]
    files.clear()
    files.begin("juniper", _attached({"name": "neu.csv", "text": "a;b\n1;2\n"}))
    assert tools["read_owl_csv"].run({"name": "neu.csv"})["rowCount"] == 1
    # The encoding of the older file was named once.
    assert _sums(tools["group_owl_csv"].run({"name": "alt.csv", **grouped})) == [["Mühlweg", 3.5]]
    path = ".alysis_files/717d4a50ef324fe8/alt.csv"
    assert _sums(tools["group_owl_csv"].run({"name": path, **grouped})) == [["Mühlweg", 3.5]]
    # A file sent again under its name is the one that counts, and another owl gets none of them.
    files.clear()
    files.begin("juniper", _attached({"name": "alt.csv", "text": "a;b\n7;8\n"}))
    assert tools["read_owl_csv"].run({"name": "alt.csv"})["rows"] == [["7", "8"]]
    files.clear()
    files.begin("fern", {})
    assert files.inputs == {} and files.context() == ""


def test_only_the_latest_lists_stay_within_reach():
    files = OwlFileTools()
    for n in range(MAX_ATTACHED + 4):
        files.begin("juniper", _attached({"name": f"{n}.csv", "text": "a;b\n1;2\n"}))
        files.clear()
    files.begin("juniper", {})
    assert sorted(files.inputs, key=lambda name: int(name[:-4])) == [
        f"{n}.csv" for n in range(4, MAX_ATTACHED + 4)
    ]


def test_a_tab_separated_list_is_a_list():
    files = OwlFileTools()
    tools = files.tools()
    files.begin("juniper", _attached({"name": "ventes.TSV", "text": "Ville\tTotal\nNîmes\t1,5\n"}))
    assert "'ventes.TSV'" in files.context()
    assert tools["read_owl_csv"].run({"name": "ventes.TSV"})["rows"] == [["Nîmes", "1,5"]]


def test_after_a_restart_the_lists_of_the_conversation_are_still_there(tmp_path):
    kept = tmp_path / ".alysis_files"
    raw = "Straße;Betrag\nMühlweg;1,50\n"
    for age, (folder, name, content) in enumerate(
        [
            ("aa", "alt.csv", raw.encode("cp1252")),
            ("bb", "Excel.csv", raw.encode("utf-16")),
            ("cc", "alt.csv", b"a;b\n7;8\n"),
            ("dd", "brief.txt", b"a;b\n1;2\n"),
            ("ee", "leer.csv", b""),
            ("ff", "west.csv", raw.encode("cp1252")),
        ]
    ):
        (kept / folder).mkdir(parents=True)
        (kept / folder / name).write_bytes(content)
        os.utime(kept / folder / name, (1_000 + age, 1_000 + age))
    outside = tmp_path / "other.csv"
    outside.write_text("a;b\n1;2\n")
    (kept / "gg").mkdir()
    with contextlib.suppress(OSError):  # Windows lets only some accounts make links.
        (kept / "gg" / "link.csv").symlink_to(outside)
    files = OwlFileTools(tmp_path)
    tools = files.tools()
    files.begin("juniper", _attached({"name": "neu.csv", "text": "a;b\n5;6\n"}))
    assert set(files.inputs) == {"alt.csv", "Excel.csv", "west.csv", "neu.csv"}
    read = tools["read_owl_csv"].run
    # Of two files with one name, the later one.
    assert read({"name": "alt.csv"})["rows"] == [["7", "8"]]
    assert read({"name": "Excel.csv"})["rows"] == [["Mühlweg", "1,50"]]
    assert read({"name": "west.csv", "encoding": "windows-1252"})["rows"] == [["Mühlweg", "1,50"]]


def test_the_lists_of_an_opened_zip_are_added_up_like_attached_ones(tmp_path):
    files = OwlFileTools(tmp_path)
    tools = files.tools()
    files.begin("juniper", _attached())
    assert not files.context()
    files.clear()

    opened = tmp_path / ".alysis_files" / "aa" / "Umsätze files"
    for month in range(1, 13):
        (opened / f"{month:02}").mkdir(parents=True)
        text = f"Stadt;Netto\nKöln;{month},50\n"
        (opened / f"{month:02}" / "umsatz.csv").write_bytes(text.encode("cp1252"))
    (opened / "Kunden.csv").write_text("Name;Offen\nJörg;3\n", encoding="utf-8")
    files.begin("juniper", _attached())
    assert len(files.inputs) == 13
    march = ".alysis_files/aa/Umsätze files/03/umsatz.csv"
    asked = {"groupColumn": "Stadt", "sumColumn": "Netto", "encoding": "cp1252"}
    assert _sums(tools["group_owl_csv"].run({"name": march, **asked})) == [["Köln", 3.5]]
    assert tools["read_owl_csv"].run({"name": "Kunden.csv"})["rows"] == [["Jörg", "3"]]
    year = [f".alysis_files/aa/Umsätze files/{month:02}/umsatz.csv" for month in range(1, 13)]
    whole = tools["group_owl_csv"].run({"names": year, **asked})
    assert (whole["rows"], whole["rowCount"]) == ([["Köln", 84.0, 12]], 12)
    refused = tools["group_owl_csv"].run({"names": [march, "Kunden.csv"], **asked})
    assert "'Kunden.csv'" in refused["reason"] and "Name, Offen" in refused["reason"]
    assert tools["group_owl_csv"].run(asked)["calculated"] is False
    # The next message still has them.
    files.clear()
    files.begin("juniper", _attached())
    assert len(files.inputs) == 13


def _formats_of(path):
    with closing(load_workbook(path)) as book:
        return {sheet.title: [cell.number_format for cell in sheet[2]] for sheet in book.worksheets}


def test_formats_beside_the_sheets_reach_every_sheet_with_that_heading(tmp_path):
    spec = {
        "name": "Gastos de viaje.xlsx",
        "summary": "Los gastos",
        "formats": {"Importe (€)": "0.00", "Ημερομηνία": "dd.mm.yyyy"},
        "sheets": [
            {"name": "Mayo", "rows": [["Concepto", "Importe (€)"], ["Tren", 12.5]]},
            {
                "name": "Junio",
                "rows": [["Ημερομηνία", "Importe (€)"], ["2026-06-01", 3]],
                "formats": {"Importe (€)": "#,##0"},
            },
        ],
    }
    given = json.dumps(spec)
    created = create_output(tmp_path, "juniper", spec)
    assert _formats_of(tmp_path / created["path"]) == {
        "Mayo": ["General", "0.00"],
        # A sheet's own format wins.
        "Junio": ["dd.mm.yyyy", "#,##0"],
    }
    assert json.dumps(spec) == given


def test_what_is_given_beside_a_single_sheet_belongs_to_it(tmp_path):
    chart = {"categories": "A2:A3", "series": [{"name": "n", "values": "B2:B3"}]}
    spec = {
        "name": "a.xlsx",
        "summary": "s",
        "sheets": [{"name": "S"}],
        "rows": [["Φρούτο", "Kilo"], ["Μήλα", 1], ["Σύκα", 2]],
        "formats": {"B3": "0.0"},
        "charts": [chart],
    }
    path = tmp_path / create_output(tmp_path, "juniper", spec)["path"]
    with closing(load_workbook(path)) as book:
        sheet = book["S"]
        assert [cell.number_format for cell in sheet["B"]] == ["General", "General", "0.0"]
        assert len(sheet._charts) == 1


def test_the_look_of_a_part_beside_the_style_is_used(tmp_path):
    spec = {"name": "carta.docx", "summary": "s", "text": "# Año\n\nHola", "body": {"size": 14}}
    path = create_output(tmp_path, "juniper", spec)["path"]
    assert read_output(tmp_path, "juniper", path=path)["style"] == {"body": {"size": 14}}


TWO_SHEETS = [
    {"name": "Mai", "rows": [["Betrag"], [1]]},
    {"name": "Juni", "rows": [["Betrag"], [2]]},
]


@pytest.mark.parametrize(
    "fields, place",
    [
        (
            {"name": "a.xlsx", "sheets": TWO_SHEETS, "formats": {"Summe": "0.00"}},
            "inside the sheet",
        ),
        ({"name": "a.xlsx", "sheets": TWO_SHEETS, "formats": {"A2": "0.00"}}, "inside the sheet"),
        ({"name": "a.xlsx", "sheets": TWO_SHEETS, "charts": [{"title": "x"}]}, "inside the sheet"),
        ({"name": "a.xlsx", "rows": [["Betrag"], [1]]}, "inside the sheet"),
        (
            {"name": "a.xlsx", "sheets": TWO_SHEETS[:1], "column_formulas": {"B": "=A2"}},
            "only with rows_from",
        ),
        ({"name": "a.docx", "text": "Hallo", "size": 14}, "inside style"),
        ({"name": "a.pdf", "text": "Hallo", "color": "#C00000"}, "inside style"),
    ],
)
def test_a_field_in_the_wrong_place_is_told_its_place(tmp_path, fields, place):
    """ "A .xlsx file can't use formats" made an owl tell a person that Excel files had none."""
    with pytest.raises(OutputError, match=place) as refused:
        create_output(tmp_path, "juniper", {"summary": "s", **fields})
    assert "can't use" not in str(refused.value)


def test_formats_beside_sheets_that_take_their_rows_from_a_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path))
    files = OwlFileTools()
    text = "Concepto;Importe\nTren;12,50\nTaxi;8,25\n"
    files.begin("juniper", {"alysis": {"owlFiles": [{"name": "gastos.csv", "text": text}]}})
    created = files.tools()["make_owl_file"].run(
        {
            "name": "gastos.xlsx",
            "summary": "Los gastos",
            "formats": {"Importe": '#,##0.0 "€"'},
            "sheets": [
                {"name": "Todo", "rows_from": "gastos.csv"},
                {"name": "Resumen", "rows": [["Importe"], [20.75]]},
            ],
        }
    )
    assert created["verified"], created
    path = next((tmp_path / "owl-outputs").rglob("gastos.xlsx"))
    assert _formats_of(path) == {
        "Todo": ["General", '#,##0.0 "€"'],
        "Resumen": ['#,##0.0 "€"'],
    }
