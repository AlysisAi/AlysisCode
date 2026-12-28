from __future__ import annotations

import hashlib
import json
import socket
from io import BytesIO
from zipfile import ZipFile

import pytest
from docx import Document
from docx.enum.table import WD_TABLE_DIRECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt
from lxml import etree

from alysis_code.office import word
from alysis_code.office.column_widths import column_widths
from alysis_code.office.word_links import annotated_paragraph


def digest(value):
    return hashlib.sha256(value).hexdigest()


def make_docx(tmp_path, texts=("Original text",)):
    doc = Document()
    for text in texts:
        doc.add_paragraph(text)
    path = tmp_path / "source.docx"
    doc.save(path)
    return path


def package(path):
    with ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def mutate_package(path, replacements):
    stream = BytesIO()
    with ZipFile(path) as original, ZipFile(stream, "w") as updated:
        updated.comment = b"Preserve this archive comment"
        for item in original.infolist():
            updated.writestr(item, replacements.pop(item.filename, original.read(item)))
        for name, data in replacements.items():
            updated.writestr(name, data)
    path.write_bytes(stream.getvalue())


def selections(source, *edits):
    inspected = word.inspect(source)
    return {
        "expected_source_sha256": inspected["source_sha256"],
        "edits": [
            {
                "locator": f"paragraph:{index}",
                "expected_text_sha256": inspected["paragraphs"][index - 1]["text_sha256"],
                "find": find,
                "replace": replace,
            }
            for index, find, replace in edits
        ],
    }


def test_create_inspect_greek_headings_and_table_without_network(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("Word helper must not connect to the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    output = tmp_path / "report.docx"
    spec = {
        "title": "Εβδομαδιαία έκθεση",
        "blocks": [
            {"kind": "heading", "text": "Σύνοψη", "level": 2},
            {"kind": "paragraph", "text": "Δοκιμή με τόνο και €10."},
            {"kind": "table", "rows": [["Περιγραφή", "Ποσό"], ["Αμοιβή", "10"]]},
        ],
    }
    result = word.create(spec, output, tmp_path)
    reopened = word.inspect(output)
    doc = Document(output)
    assert doc.paragraphs[0].text == spec["title"]
    assert doc.paragraphs[1].style.name == "Heading 2"
    assert doc.tables[0].cell(1, 0).text == "Αμοιβή"
    assert (
        doc.tables[0].rows[0]._tr.find("w:trPr/w:tblHeader", doc.tables[0]._tbl.nsmap) is not None
    )
    assert result["output_sha256"] == reopened["source_sha256"] == digest(output.read_bytes())
    assert reopened["paragraph_count"] == 7
    assert reopened["table_count"] == 1
    assert reopened["coverage"]["status"] == "complete_for_supported_content"
    assert reopened["visual_review"] == "not_performed"
    assert all(item["editable"] for item in reopened["paragraphs"])
    assert reopened["paragraphs"][5]["locator"] == "paragraph:6"
    assert reopened["paragraphs"][5]["text"] == "Αμοιβή"
    json.dumps(result, ensure_ascii=False, allow_nan=False)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["report.docx"]


@pytest.mark.parametrize(
    "spec,message",
    [
        ({"blocks": []}, "1 and 200"),
        ({"blocks": [{"kind": "video"}]}, "Unsupported block"),
        ({"blocks": [{"kind": "chart"}]}, "Block 1 \\(chart\\): categories: is required"),
        ({"blocks": [{"kind": "heading", "text": "X", "level": True}]}, "Heading level"),
        ({"blocks": [{"kind": "heading", "text": "X", "level": 10}]}, "Heading level"),
        ({"blocks": [{"kind": "paragraph", "text": "bad\x00"}]}, "unsupported by document XML"),
        ({"blocks": [{"kind": "paragraph", "text": "bad\ud800"}]}, "unsupported by document XML"),
        ({"blocks": [{"kind": "paragraph", "text": "X", "style": "custom"}]}, "Unsupported block"),
        ({"blocks": [{"kind": "table", "rows": [["A", "B"], ["C"]]}]}, "same column"),
        ({"blocks": [{"kind": "table", "rows": [[1]]}]}, "cell must be text"),
        ({"blocks": [{"kind": "table", "rows": [["A"] * 9]}]}, "1-8 columns"),
        (
            {"template": "untrusted.docx", "blocks": [{"kind": "paragraph", "text": "X"}]},
            "Unsupported specification",
        ),
    ],
)
def test_invalid_create_writes_nothing(tmp_path, spec, message):
    with pytest.raises(ValueError, match=message):
        word.create(spec, tmp_path / "invalid.docx", tmp_path)
    assert not list(tmp_path.iterdir())


def test_create_sizes_table_columns_to_their_content(tmp_path):
    output = tmp_path / "checklist.docx"
    rows = [
        ["#", "Task", "Owner", "Due day", "Done"],
        [
            "1",
            "Set up the laptop, email and the shared drive before the first morning",
            "IT",
            "Day 1",
            "\u2610",
        ],
        [
            "2",
            "Meet the team and the mentor",
            "\u039c\u03b1\u03c1\u03af\u03b1 \u03a0\u03b1\u03c0\u03b1\u03b4\u03bf\u03c0\u03bf\u03cd\u03bb\u03bf\u03c5",
            "Day 10",
            "\u2611",
        ],
    ]
    word.create({"blocks": [{"kind": "table", "rows": rows}]}, output, tmp_path)
    document = Document(output)
    table, section = document.tables[0], document.sections[0]
    grid = [int(column.get(qn("w:w"))) for column in table._tbl.tblGrid.findall(qn("w:gridCol"))]
    # The columns fill the text width (twips) between the margins.
    assert sum(grid) == int((section.page_width - section.left_margin - section.right_margin) / 635)
    assert grid[1] == max(grid), "the column holding the most text is the widest"
    assert grid[0] < grid[2] and grid[4] < grid[2], "short values keep narrow columns"
    # A short heading stays on one line: "Due day" (7 characters) and the cell margins, about 0.56 em
    # (117.6 twips) a character at 10.5 pt.
    assert grid[3] >= (7 + 2.5) * 117.6 - 1
    assert table._tbl.tblPr.find(qn("w:tblLayout")).get(qn("w:type")) == "fixed"
    assert [cell.width.twips for cell in table.rows[1].cells] == grid
    assert table.cell(1, 4).text == "\u2610"


def test_column_widths_count_wide_characters_twice():
    narrow = column_widths([["Name", "x"], ["abcdef", "y"]], 9000, 117.6)
    wide = column_widths(
        [["Name", "x"], ["\u5f20\u4e09\u674e\u56db\u738b\u4e94", "y"]], 9000, 117.6
    )
    assert wide[0] > narrow[0]
    assert sum(narrow) == sum(wide) == 9000


def test_create_rejects_total_cell_limit_before_allocating_document(tmp_path, monkeypatch):
    def should_not_construct():
        raise AssertionError("Input limits must be validated before constructing a document")

    monkeypatch.setattr(word, "Document", should_not_construct)
    spec = {"blocks": [{"kind": "table", "rows": [[""] * 8] * 200}] * 7}
    with pytest.raises(ValueError, match="10000 main-body paragraphs"):
        word.create(spec, tmp_path / "out.docx", tmp_path)
    assert not list(tmp_path.iterdir())


def test_edit_greek_across_runs_preserves_other_parts_and_paragraphs(tmp_path):
    document = Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("Αγαπητή ")
    paragraph.add_run("Μα").bold = True
    paragraph.add_run("ρία").italic = True
    paragraph.add_run(", καλημέρα.")
    document.add_paragraph("Keep this paragraph")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "Table source"
    document.sections[0].header.paragraphs[0].text = "Header unchanged"
    document.sections[0].footer.paragraphs[0].text = "Footer unchanged"
    source = tmp_path / "source.docx"
    document.save(source)
    mutate_package(
        source, {"customXml/item99.xml": b'<private xmlns="urn:test">keep exactly</private>'}
    )
    original = source.read_bytes()
    before = package(source)
    before_doc = etree.fromstring(before[word.DOC_PART])
    output = tmp_path / "revision.docx"
    result = word.edit(
        source,
        selections(source, (1, "Μαρία", "Ελένη"), (3, "source", "revised")),
        output,
        tmp_path,
    )
    after = package(output)
    assert source.read_bytes() == original
    assert after.keys() == before.keys()
    assert all(after[name] == value for name, value in before.items() if name != word.DOC_PART)
    after_doc = etree.fromstring(after[word.DOC_PART])
    assert etree.tostring(before_doc.xpath("//w:p", namespaces=word.NS)[1]) == etree.tostring(
        after_doc.xpath("//w:p", namespaces=word.NS)[1]
    )
    revised = Document(output)
    assert revised.paragraphs[0].text == "Αγαπητή Ελένη, καλημέρα."
    assert revised.paragraphs[0].runs[1].text == "Ελένη"
    assert revised.paragraphs[0].runs[1].bold
    assert revised.paragraphs[0].runs[2].text == ""
    assert revised.paragraphs[0].runs[2].italic
    assert revised.tables[0].cell(0, 0).text == "Table revised"
    with ZipFile(output) as archive:
        assert archive.comment == b"Preserve this archive comment"
    assert result["preservation"]["changed_paragraphs"] == ["paragraph:1", "paragraph:3"]
    assert result["preservation"]["package_parts_preserved"]
    assert result["input_sha256"] == digest(original)


@pytest.mark.parametrize(
    "runs,find,replacement,expected",
    [
        (["abc", "def"], "cd", "XY", "abXYef"),
        (["abc", "", "def"], "def", "XYZ", "abcXYZ"),
        (["abc", "def"], "abcdef", "", ""),
        (["a", "b", "c"], "abc", " x & < y ", " x & < y "),
        (["a", "b", "c"], "a", "XYZ", "XYZbc"),
        (["a", "b", "c"], "c", "XYZ", "abXYZ"),
    ],
)
def test_inline_replacement_boundaries(tmp_path, runs, find, replacement, expected):
    document = Document()
    paragraph = document.add_paragraph()
    for value in runs:
        paragraph.add_run(value)
    source = tmp_path / "source.docx"
    document.save(source)
    output = tmp_path / "out.docx"
    word.edit(source, selections(source, (1, find, replacement)), output, tmp_path)
    assert Document(output).paragraphs[0].text == expected


def test_several_edits_fill_in_one_paragraph_and_each_keeps_its_own_look(tmp_path):
    document = Document()
    paragraph = document.add_paragraph("Αγαπητέ ")
    paragraph.add_run("{{ΟΝΟΜΑ}}").bold = True
    paragraph.add_run(", οφείλετε ")
    paragraph.add_run("{{ΠΟ").italic = True
    paragraph.add_run("ΣΟ}} €").italic = True
    paragraph.add_run().add_break()
    paragraph.add_run("Λήξη: {{ΗΜΕΡΟΜΗΝΙΑ}}")
    source = tmp_path / "letter.docx"
    document.save(source)
    spec = selections(
        source,
        (1, "{{ΠΟΣΟ}}", "4.170,50"),
        (1, "{{ΟΝΟΜΑ}}", "Żaneta O'Connor-Παπαδοπούλου"),
        (1, "{{ΗΜΕΡΟΜΗΝΙΑ}}", "31/1"),
        (1, "Λήξη:", "Λήξη:"),
    )
    del spec["edits"][3]["replace"]
    spec["edits"][3]["format"] = {"underline": True}
    whole = {key: spec["edits"][0][key] for key in ("locator", "expected_text_sha256")}
    spec["edits"].append({**whole, "format": {"font_size": 13}})
    output = tmp_path / "out.docx"
    result = word.edit(source, spec, output, tmp_path)
    saved = Document(output).paragraphs[0]
    assert saved.text == ("Αγαπητέ Żaneta O'Connor-Παπαδοπούλου, οφείλετε 4.170,50 €\nΛήξη: 31/1")
    assert "".join(run.text for run in saved.runs if run.bold) == "Żaneta O'Connor-Παπαδοπούλου"
    assert "".join(run.text for run in saved.runs if run.italic) == "4.170,50 €"
    assert "".join(run.text for run in saved.runs if run.underline) == "Λήξη:"
    assert {run.font.size.pt for run in saved.runs if run.text.strip()} == {13}
    assert result["preservation"]["changed_paragraphs"] == ["paragraph:1"]


def test_a_whole_document_is_put_into_other_words_in_one_edit(tmp_path):
    """A model that translated a contract would have copied each paragraph's whole old text and
    a 64-character digest, at most 100 at a time. It built the file anew and its look was gone."""
    document = Document()
    document.styles["Normal"].font.name = "Georgia"
    document.add_heading("Mietvertrag", 1)
    for number in range(150):
        paragraph = document.add_paragraph(f"§ {number} ", style="List Bullet")
        paragraph.add_run("Die Kaution beträgt 850 €.").bold = True
    source = tmp_path / "Vertrag.docx"
    document.save(source)
    read = word.inspect(source)
    assert {len(item["text_sha256"]) for item in read["paragraphs"]} == {12}
    new = ["租赁合同"] + [f"§ {number} Η εγγύηση είναι 850 €." for number in range(150)]
    spec = {
        "expected_source_sha256": read["source_sha256"],
        "edits": [
            {
                "locator": item["locator"],
                "expected_text_sha256": item["text_sha256"],
                "text": text,
            }
            for item, text in zip(read["paragraphs"], new, strict=True)
        ],
    }
    spec["edits"][0]["format"] = {"italic": True}
    output = tmp_path / "Σύμβαση.docx"
    word.edit(source, spec, output, tmp_path)
    saved = Document(output)
    assert [paragraph.text for paragraph in saved.paragraphs] == new
    assert [paragraph.style.name for paragraph in saved.paragraphs] == ["Heading 1"] + [
        "List Bullet"
    ] * 150
    assert all(run.italic for run in saved.paragraphs[0].runs if run.text)
    assert package(output)["word/styles.xml"] == package(source)["word/styles.xml"]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"text": "New", "replace": "New"}, "for the whole paragraph"),
        ({"text": "New", "find": "Summe"}, "for the whole paragraph"),
        ({"text": ""}, "text"),
        ({"text": "one\ntwo"}, "inline text"),
    ],
)
def test_a_whole_paragraph_text_that_is_unclear_changes_nothing(tmp_path, extra, message):
    source = make_docx(tmp_path, ("Summe 100 Euro", ""))
    spec = selections(source, (1, "", ""))
    del spec["edits"][0]["find"], spec["edits"][0]["replace"]
    spec["edits"][0].update(extra)
    output = tmp_path / "out.docx"
    with pytest.raises(ValueError, match=message):
        word.edit(source, spec, output, tmp_path)
    assert not output.exists()


def test_a_full_digest_and_a_longer_start_still_name_the_paragraph(tmp_path):
    source = make_docx(tmp_path)
    full = digest(b"Original text")
    for number, given in enumerate((full, full[:12], full[:20])):
        spec = selections(source, (1, "Original", "New"))
        spec["edits"][0]["expected_text_sha256"] = given
        output = tmp_path / f"out{number}.docx"
        word.edit(source, spec, output, tmp_path)
        assert Document(output).paragraphs[0].text == "New text"
    for given in (full[:11], "", None, digest(b"Another text")[:12]):
        spec["edits"][0]["expected_text_sha256"] = given
        with pytest.raises(ValueError, match="expected_text_sha256"):
            word.edit(source, spec, tmp_path / "no.docx", tmp_path)


def test_edits_of_one_paragraph_that_touch_the_same_words_change_nothing(tmp_path):
    source = make_docx(tmp_path, ("Summe 100 Euro",))
    output = tmp_path / "out.docx"
    with pytest.raises(ValueError, match="same words of paragraph:1"):
        word.edit(
            source,
            selections(source, (1, "Summe 100", "Summe 120"), (1, "100 Euro", "120 Euro")),
            output,
            tmp_path,
        )
    assert not output.exists()


@pytest.mark.parametrize("kind", ["source", "paragraph", "missing_source"])
def test_stale_and_missing_hashes_fail_without_touching_original(tmp_path, kind):
    source = make_docx(tmp_path)
    spec = selections(source, (1, "Original", "New"))
    if kind == "source":
        mutate_package(source, {"customXml/new.xml": b"<new/>"})
    elif kind == "paragraph":
        spec["edits"][0]["expected_text_sha256"] = "0" * 64
    else:
        del spec["expected_source_sha256"]
    before = source.read_bytes()
    output = tmp_path / "out.docx"
    with pytest.raises(ValueError, match="Stale"):
        word.edit(source, spec, output, tmp_path)
    assert source.read_bytes() == before
    assert not output.exists()


@pytest.mark.parametrize(
    "kind,message",
    [
        ("duplicate", "same words of paragraph:1"),
        ("missing", "match exactly once"),
        ("ambiguous", "match exactly once"),
        ("newline", "inline text"),
        ("bad_locator", "one-based"),
        ("out_of_bounds", "unavailable"),
        ("unknown_field", "Unsupported edit"),
    ],
)
def test_invalid_edits_publish_no_output(tmp_path, kind, message):
    source = make_docx(tmp_path, ("Original Original", "Another paragraph"))
    spec = selections(source, (1, "Original Original", "Revised"))
    if kind == "duplicate":
        spec["edits"] *= 2
    elif kind in {"missing", "ambiguous"}:
        spec["edits"][0]["find"] = "Absent" if kind == "missing" else "Original"
    elif kind == "newline":
        spec["edits"][0]["replace"] = "New\nparagraph"
    elif kind == "bad_locator":
        spec["edits"][0]["locator"] = "paragraph:01"
    elif kind == "out_of_bounds":
        spec["edits"][0]["locator"] = "paragraph:3"
    else:
        spec["edits"][0]["mode"] = "replace_all"
    before = source.read_bytes()
    output = tmp_path / "out.docx"
    with pytest.raises(ValueError, match=message):
        word.edit(source, spec, output, tmp_path)
    assert not output.exists()
    assert source.read_bytes() == before


@pytest.mark.parametrize(
    "marked_xml",
    [
        '<w:hyperlink w:anchor="target"><w:r><w:t>Complex</w:t></w:r></w:hyperlink>',
        '<w:bookmarkStart w:id="0" w:name="keep"/><w:r><w:t>Complex</w:t></w:r><w:bookmarkEnd w:id="0"/>',
        "<w:r><w:t>Complex</w:t><w:tab/></w:r>",
    ],
)
def test_text_beside_a_mark_is_edited_and_the_mark_stays(tmp_path, marked_xml):
    source = make_docx(tmp_path, ("Simple", "Complex"))
    parts = package(source)
    root = etree.fromstring(parts[word.DOC_PART])
    old = root.xpath("//w:p", namespaces=word.NS)[1]
    old.getparent().replace(old, etree.fromstring(f'<w:p xmlns:w="{word.W}">{marked_xml}</w:p>'))
    mutate_package(source, {word.DOC_PART: etree.tostring(root)})
    assert word.inspect(source)["paragraphs"][1]["editable"]
    selected = selections(source, (2, "Complex", "Απλό"))
    output = tmp_path / "good.docx"
    word.edit(source, selected, output, tmp_path)
    saved = etree.fromstring(package(output)[word.DOC_PART]).xpath("//w:p", namespaces=word.NS)[1]
    before = etree.fromstring(f'<w:p xmlns:w="{word.W}">{marked_xml}</w:p>')
    assert [node.tag for node in saved.iter()] == [node.tag for node in before.iter()]
    assert "Απλό" in word.inspect(output)["paragraphs"][1]["text"]


@pytest.mark.parametrize(
    "content",
    [
        '<w:r><w:fldChar w:fldCharType="begin"/><w:instrText>REF a</w:instrText>'
        '<w:fldChar w:fldCharType="separate"/><w:t>x</w:t><w:fldChar w:fldCharType="end"/></w:r>',
        '<w:fldSimple w:instr=" PAGE "><w:r><w:t>x</w:t></w:r></w:fldSimple>',
        "<w:r><w:drawing/></w:r>",
        '<w:r><w:footnoteReference w:id="2"/></w:r>',
        '<w:del w:id="7" w:author="Mira"><w:r><w:delText>x</w:delText></w:r></w:del>',
        '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><m:r>'
        "<m:t>x</m:t></m:r></m:oMath>",
        "<w:sdt><w:sdtContent><w:r><w:t>x</w:t></w:r></w:sdtContent></w:sdt>",
    ],
)
def test_text_beside_what_cannot_be_written_into_is_edited_and_that_stays(tmp_path, content):
    source = make_docx(tmp_path, ("Simple", "x"))
    root = etree.fromstring(package(source)[word.DOC_PART])
    old = root.xpath("//w:p", namespaces=word.NS)[1]
    inside = f"<w:r><w:t>Τιμή </w:t></w:r>{content}<w:r><w:t> ευρώ</w:t></w:r>"
    old.getparent().replace(old, etree.fromstring(f'<w:p xmlns:w="{word.W}">{inside}</w:p>'))
    mutate_package(source, {word.DOC_PART: etree.tostring(root)})
    shown = word.inspect(source)["paragraphs"][1]
    assert shown["editable"]
    output = tmp_path / "good.docx"
    word.edit(source, selections(source, (2, "Τιμή", "Ποσό")), output, tmp_path)
    assert word.inspect(output)["paragraphs"][1]["text"] == shown["text"].replace("Τιμή", "Ποσό")

    def kept(path):
        paragraph = etree.fromstring(package(path)[word.DOC_PART]).xpath(
            "//w:p", namespaces=word.NS
        )
        return etree.tostring(paragraph[1]).decode().replace(' xml:space="preserve"', "")

    assert kept(output) == kept(source).replace(
        "&#932;&#953;&#956;&#942;", "&#928;&#959;&#963;&#972;"
    )
    with pytest.raises(ValueError, match="one edit for the text on each side"):
        word.edit(
            source, selections(source, (2, shown["text"], "New")), tmp_path / "bad.docx", tmp_path
        )
    assert not (tmp_path / "bad.docx").exists()


def test_a_paragraph_that_is_all_field_is_not_editable(tmp_path):
    source = make_docx(tmp_path, ("Simple", "x"))
    root = etree.fromstring(package(source)[word.DOC_PART])
    old = root.xpath("//w:p", namespaces=word.NS)[1]
    field = '<w:fldSimple w:instr=" TOC "><w:r><w:t>1 Αρχή</w:t></w:r></w:fldSimple>'
    old.getparent().replace(old, etree.fromstring(f'<w:p xmlns:w="{word.W}">{field}</w:p>'))
    mutate_package(source, {word.DOC_PART: etree.tostring(root)})
    assert "field" in word.inspect(source)["paragraphs"][1]["edit_restriction"]


def test_content_control_ancestor_is_not_editable(tmp_path):
    source = make_docx(tmp_path)
    parts = package(source)
    root = etree.fromstring(parts[word.DOC_PART])
    paragraph = root.find("w:body/w:p", word.NS)
    body = paragraph.getparent()
    control = OxmlElement("w:sdt")
    content = OxmlElement("w:sdtContent")
    body.replace(paragraph, control)
    content.append(paragraph)
    control.append(content)
    mutate_package(source, {word.DOC_PART: etree.tostring(root)})
    assert not word.inspect(source)["paragraphs"][0]["editable"]
    with pytest.raises(ValueError, match="inside unsupported complex"):
        word.edit(
            source, selections(source, (1, "Original", "Revised")), tmp_path / "out.docx", tmp_path
        )


@pytest.mark.parametrize("restriction", ["signed", "protected"])
def test_document_restrictions_are_visible_and_prevent_edits(tmp_path, restriction):
    source = make_docx(tmp_path)
    if restriction == "signed":
        mutate_package(source, {"_xmlsignatures/sig1.xml": b"<signature/>"})
    else:
        root = etree.fromstring(package(source)["word/settings.xml"])
        protection = OxmlElement("w:documentProtection")
        protection.set(qn("w:enforcement"), "true")
        root.append(protection)
        mutate_package(source, {"word/settings.xml": etree.tostring(root)})
    result = word.inspect(source)
    assert not result["paragraphs"][0]["editable"]
    assert result["coverage"]["status"] == "partial"
    with pytest.raises(ValueError, match="signed|protection"):
        word.edit(
            source, selections(source, (1, "Original", "New")), tmp_path / "out.docx", tmp_path
        )


def test_entity_declaration_in_utf16_xml_is_rejected(tmp_path):
    source = make_docx(tmp_path)
    xml = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE a [<!ENTITY example "data">]><a>&example;</a>'
    mutate_package(source, {"customXml/entity.xml": xml.encode("utf-16")})
    with pytest.raises(ValueError, match="document type declarations"):
        word.inspect(source)


def test_output_never_overwrites_source_or_existing_file(tmp_path):
    source = make_docx(tmp_path)
    before = source.read_bytes()
    with pytest.raises(FileExistsError):
        word.edit(source, selections(source, (1, "Original", "New")), source, tmp_path)
    with pytest.raises(FileExistsError):
        word.create({"blocks": [{"kind": "paragraph", "text": "New"}]}, source, tmp_path)
    assert source.read_bytes() == before


def test_inspection_preserves_tabs_breaks_and_does_not_repeat_nested_paragraph_text(tmp_path):
    source = make_docx(tmp_path, ("A\tB\nC",))
    root = etree.fromstring(package(source)[word.DOC_PART])
    outer = root.find("w:body/w:p", word.NS)
    drawing = etree.fromstring(
        f'<w:r xmlns:w="{word.W}"><w:drawing><w:txbxContent><w:p><w:r><w:t>Nested</w:t></w:r></w:p></w:txbxContent></w:drawing></w:r>'
    )
    outer.append(drawing)
    mutate_package(source, {word.DOC_PART: etree.tostring(root)})
    result = word.inspect(source)
    assert [p["text"] for p in result["paragraphs"]] == ["A\tB\nC", "Nested"]
    assert [p["editable"] for p in result["paragraphs"]] == [True, False]
    assert result["coverage"]["status"] == "partial"


def test_a_nonbreaking_hyphen_is_part_of_the_text(tmp_path):
    source = make_docx(tmp_path, ("Τηλ. 210", "x"))
    document = Document(source)
    for paragraph in document.paragraphs:
        run = paragraph.add_run()._r
        run.append(OxmlElement("w:noBreakHyphen"))
        text = OxmlElement("w:t")
        text.text = "555"
        run.append(text)
    document.save(source)
    assert [p["text"] for p in word.inspect(source)["paragraphs"]] == [
        "Τηλ. 210-555",
        "x-555",
    ]
    assert annotated_paragraph(document.paragraphs[0]._p, {}) == "Τηλ. 210-555"


MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def test_text_in_a_text_box_is_listed_once(tmp_path):
    source = make_docx(tmp_path, ("Πριν", "Μετά"))
    root = etree.fromstring(package(source)[word.DOC_PART])
    box = "<w:txbxContent><w:p><w:r><w:t>Πλαίσιο</w:t></w:r></w:p></w:txbxContent>"
    root.find("w:body/w:p", word.NS).append(
        etree.fromstring(
            f'<w:r xmlns:w="{word.W}" xmlns:mc="{MC}"><mc:AlternateContent>'
            f'<mc:Choice Requires="wps"><w:drawing>{box}</w:drawing></mc:Choice>'
            f"<mc:Fallback><w:pict>{box}</w:pict></mc:Fallback></mc:AlternateContent></w:r>"
        )
    )
    mutate_package(source, {word.DOC_PART: etree.tostring(root)})
    assert [p["text"] for p in word.inspect(source)["paragraphs"]] == ["Πριν", "Πλαίσιο", "Μετά"]
    output = tmp_path / "revised.docx"
    word.edit(source, selections(source, (3, "Μετά", "Τέλος")), output, tmp_path)
    assert package(output)[word.DOC_PART].count("Πλαίσιο".encode()) == 2


def test_a_paragraph_word_marked_for_spelling_or_page_breaks_can_be_edited(tmp_path):
    source = make_docx(tmp_path, ("x",))
    root = etree.fromstring(package(source)[word.DOC_PART])
    paragraph = root.find("w:body/w:p", word.NS)
    paragraph.getparent().replace(
        paragraph,
        etree.fromstring(
            f'<w:p xmlns:w="{word.W}"><w:r><w:lastRenderedPageBreak/><w:t xml:space="preserve">Η '
            'εταιρεία </w:t></w:r><w:proofErr w:type="spellStart"/><w:r><w:rPr><w:b/></w:rPr>'
            '<w:t>Ακμη</w:t></w:r><w:proofErr w:type="spellEnd"/><w:r><w:t>.</w:t></w:r></w:p>'
        ),
    )
    mutate_package(source, {word.DOC_PART: etree.tostring(root)})
    assert word.inspect(source)["paragraphs"][0]["editable"]
    output = tmp_path / "revised.docx"
    word.edit(source, selections(source, (1, "Ακμη.", "Ακμή Α.Ε.")), output, tmp_path)
    paragraph = Document(output).paragraphs[0]
    assert paragraph.text == "Η εταιρεία Ακμή Α.Ε."
    assert [run.bold for run in paragraph.runs if run.text] == [None, True]


def test_titles_and_headings_use_the_font_of_the_text(tmp_path):
    output = tmp_path / "created.docx"
    blocks = [{"kind": "heading", "text": "Επισκόπηση", "level": level} for level in range(1, 10)]
    word.create({"title": "Αναφορά", "blocks": blocks}, output, tmp_path)
    paragraphs = Document(output).paragraphs
    assert len(paragraphs) == 10
    for paragraph in paragraphs:
        fonts = paragraph.style.element.rPr.rFonts
        assert fonts.get(qn("w:ascii")) == fonts.get(qn("w:hAnsi")) == "Arial"
        # Word ignores the named font where a theme font is also given.
        assert fonts.get(qn("w:asciiTheme")) is None
        assert fonts.get(qn("w:hAnsiTheme")) is None


@pytest.mark.parametrize(
    ("sentence", "word_", "label"),
    [
        ("السعر (150 يورو) يشمل Alysis. انتهى!", "البند", "السجل"),
        ('2. המחיר הוא 25% (כולל מע"מ).', "סעיף", "Alysis"),
    ],
)
def test_right_to_left_text_is_laid_out_from_the_right(tmp_path, sentence, word_, label):
    output = tmp_path / "created.docx"
    blocks = [
        {"kind": "heading", "text": word_},
        {"kind": "paragraph", "text": sentence},
        {
            "kind": "paragraph",
            "runs": [{"text": f"{word_}: "}, {"text": label, "url": "https://example.invalid"}],
        },
        {"kind": "paragraph", "text": f"English (with {word_})."},
        {"kind": "table", "rows": [[word_, word_], [word_, "10"]]},
        {"kind": "table", "rows": [["Item", "Value"], [word_, "10"]]},
    ]
    spec = {"title": word_, "header": "Alysis", "footer": word_, "blocks": blocks}
    result = word.create(spec, output, tmp_path)
    assert result["paragraphs"][2]["text"] == sentence
    document = Document(output)

    def is_marked(paragraph):
        return paragraph._p.pPr is not None and paragraph._p.pPr.find(qn("w:bidi")) is not None

    section = document.sections[0]
    assert is_marked(section.footer.paragraphs[0])
    assert not is_marked(section.header.paragraphs[0])
    paragraphs = document.paragraphs
    assert [is_marked(paragraph) for paragraph in paragraphs] == [True] * 4 + [False] * 2
    assert paragraphs[2].runs[0].font.rtl
    link = paragraphs[3].hyperlinks[0].runs[0]
    assert bool(link.font.rtl) is (label == "السجل")
    assert not paragraphs[4].runs[0].font.rtl
    for table, right in zip(document.tables, (True, False), strict=True):
        assert (table.table_direction == WD_TABLE_DIRECTION.RTL) is right
        header, number = table.cell(0, 0).paragraphs[0], table.cell(1, 1).paragraphs[0]
        assert is_marked(header) is is_marked(number) is right
        assert bool(header.runs[0].font.cs_bold) is right
        assert is_marked(table.cell(1, 0).paragraphs[0])


def _created(tmp_path, spec):
    output = tmp_path / "made.docx"
    word.create(spec, output, tmp_path)
    return Document(output)


def test_text_and_tables_below_a_table_keep_off_it(tmp_path):
    table = {"kind": "table", "rows": [["Stadt", "Größe"], ["Köln", "3"]]}
    blocks = [
        table,
        {"kind": "paragraph", "text": "Στοιχεία του Μαΐου."},
        table,
        table,
        {"kind": "list", "items": ["eins", "zwei"]},
        table,
        {"kind": "heading", "text": "Überblick"},
        {"kind": "paragraph", "text": "Ende"},
    ]
    document = _created(tmp_path, {"blocks": blocks})
    assert [
        (paragraph.text, paragraph.paragraph_format.space_before)
        for paragraph in document.paragraphs
    ] == [
        ("Στοιχεία του Μαΐου.", Pt(8)),
        ("", None),  # Word shows two tables with nothing between them as one.
        ("eins", Pt(8)),
        ("zwei", None),
        ("Überblick", None),  # a heading has its own space above
        ("Ende", None),
    ]


def test_the_direction_of_a_paragraph_stands_where_words_format_has_it(tmp_path):
    align = {"format": {"align": "center"}}
    blocks = [
        {"kind": "paragraph", "text": "السعر يشمل الضريبة", **align},
        {"kind": "list", "items": ["סעיף ראשון", "סעיף שני"]},
        {"kind": "table", "rows": [["البند", "10"], ["السجل", {"text": "נכון", **align}]]},
        {"kind": "paragraph", "text": "النهاية"},
    ]
    document = _created(tmp_path, {"title": "تقرير", "blocks": blocks})
    marks = document.element.body.findall(".//" + qn("w:bidi"))
    assert len(marks) == 9
    for mark in marks:
        before = {item.tag for item in mark.itersiblings(preceding=True)}
        assert not before & {qn("w:spacing"), qn("w:ind"), qn("w:jc"), qn("w:rPr")}


def test_a_long_document_gets_page_numbers_and_a_letter_none(tmp_path):
    def page_fields(document):
        return document.sections[0].footer._element.xpath(".//w:instrText")

    (tmp_path / "a").mkdir()
    letter = _created(tmp_path / "a", {"blocks": [{"kind": "paragraph", "text": "Γεια σας"}]})
    assert not page_fields(letter)
    report = {
        "header": "Έκθεση",
        "footer": "Internal",
        "blocks": [{"kind": "table", "rows": [["Shop", "Sales"]] + [["Athens", "12"]] * 90}],
    }
    long = _created(tmp_path, report)
    assert [field.text for field in page_fields(long)] == ["PAGE"]
    assert long.sections[0].header.paragraphs[0].text == "Έκθεση"
    assert long.sections[0].footer.paragraphs[0].text.startswith("Internal\t")
    (tmp_path / "b").mkdir()
    assert not page_fields(_created(tmp_path / "b", {**report, "page_numbers": False}))


def test_a_new_document_does_not_open_in_compatibility_mode(tmp_path):
    settings = _created(tmp_path, {"blocks": [{"kind": "paragraph", "text": "x"}]}).settings.element
    modes = settings.xpath('.//w:compatSetting[@w:name="compatibilityMode"]/@w:val')
    assert modes == ["15"]


def test_lists_are_native_and_each_ordered_one_starts_at_one(tmp_path):
    document = _created(
        tmp_path,
        {
            "blocks": [
                {"kind": "list", "items": ["Ένα", {"text": "Μέρος", "level": 2}]},
                {
                    "kind": "list",
                    "ordered": True,
                    "items": ["a", {"text": "a1", "level": 2}, "b", {"text": "b1", "level": 2}],
                },
                {"kind": "list", "ordered": True, "items": ["c"]},
            ]
        },
    )
    assert [p.style.name for p in document.paragraphs] == [
        "List Bullet",
        "List Bullet 2",
        "List Number",
        "List Number 2",
        "List Number",
        "List Number 2",
        "List Number",
    ]
    numbers = [p._p.pPr.numPr.numId.val for p in document.paragraphs[2:]]
    assert numbers[0] == numbers[2]
    assert len({numbers[0], numbers[1], numbers[3], numbers[4]}) == 4
    numbering = document.part.numbering_part.element
    for number in numbers:
        own = numbering.num_having_numId(number)
        assert own.xpath("./w:lvlOverride/w:startOverride/@w:val") == ["1"]


def test_a_picture_fits_the_page_and_stays_in_the_file(tmp_path):
    from PIL import Image

    Image.new("RGB", (3000, 1500), "teal").save(tmp_path / "Φωτογραφία.jpg")
    checked = []
    output = tmp_path / "made.docx"
    word.create(
        {"blocks": [{"kind": "image", "path": "Φωτογραφία.jpg", "description": "A shop"}]},
        output,
        tmp_path,
        read_guard=checked.append,
    )
    assert checked == ["Φωτογραφία.jpg"]
    document = Document(output)
    section, picture = document.sections[0], document.inline_shapes[0]
    assert picture.width == section.page_width - section.left_margin - section.right_margin
    assert picture.height == pytest.approx(picture.width / 2, rel=0.01)
    assert picture._inline.docPr.get("descr") == "A shop"
    with pytest.raises(ValueError, match="inside the workspace"):
        word.create(
            {"blocks": [{"kind": "image", "path": "../x.png"}]}, tmp_path / "x.docx", tmp_path
        )


def test_numbers_of_a_table_line_up_at_the_right(tmp_path):
    rows = [["Shop", "Sales", "Since", "Code"], ["Αθήνα", "1.234,50 €", "2024-03-01", "A-12"]]
    rows.append(["München", "–4,2 €", "2025-01-15", "7"])
    table = _created(tmp_path, {"blocks": [{"kind": "table", "rows": rows}]}).tables[0]
    for row in table.rows:
        assert [cell.paragraphs[0].alignment for cell in row.cells] == [
            None,
            WD_ALIGN_PARAGRAPH.RIGHT,
            None,
            None,
        ]
