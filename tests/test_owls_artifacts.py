from __future__ import annotations

import base64
import hashlib
import io
import json
import random
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from openpyxl import load_workbook
from PIL import Image

from alysis_code import owls_artifacts
from alysis_code.acp.owl_files import OwlFileTools
from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.cancellation import CooperativeCancellationError
from alysis_code.owls_artifacts import OutputError, create_output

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
            "monthColumn": "date",
            "sumColumn": "amount",
        }
    )
    assert (group["rowCount"], group["categoryCount"], group["monthCount"]) == (40, 6, 3)
    assert max(group["rows"], key=lambda row: row[2]) == ["Groceries", "2026-10", 412.0]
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
    rows = [["Item", "Quantity"], ["Bags", 2], ["=2+3", 5], ["Boxes", 1], ["Tags", 8]]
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
    book.save(folder / "edited.xlsx")
    opened = approving_owl.tools()["read_owl_file"].run({"name": "edited.xlsx"})
    assert opened["sheets"][0]["rows"][1][:2] == ["Bags", 2]
    assert any("Formulas" in note for note in opened["notes"])


def test_path_is_only_for_a_replacement(tmp_path):
    spec = {"name": "a.txt", "summary": "s", "text": "x", "path": "juniper/2026-11-01/a.txt"}
    with pytest.raises(OutputError, match="use it with replace"):
        create_output(tmp_path, "juniper", spec)
