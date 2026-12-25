from __future__ import annotations

import hashlib
import json
import socket
from io import BytesIO
from zipfile import ZipFile

import pytest
from docx import Document
from docx.enum.table import WD_TABLE_DIRECTION
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree

from alysis_code.office import word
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
        ({"blocks": [{"kind": "image"}]}, "Unsupported block"),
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
    narrow = word._column_widths([["Name", "x"], ["abcdef", "y"]], 9000)
    wide = word._column_widths([["Name", "x"], ["\u5f20\u4e09\u674e\u56db\u738b\u4e94", "y"]], 9000)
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
        ("duplicate", "one edit per paragraph"),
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
    "complex_xml",
    [
        '<w:r><w:fldChar w:fldCharType="begin"/><w:t>Complex</w:t></w:r>',
        "<w:r><w:t>Complex</w:t><w:drawing/></w:r>",
        '<w:r><w:t>Complex</w:t></w:r><m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><m:r><m:t>x</m:t></m:r></m:oMath>',
    ],
)
def test_complex_selection_rejected_but_other_paragraph_edit_preserves_it(tmp_path, complex_xml):
    source = make_docx(tmp_path, ("Simple", "Complex"))
    parts = package(source)
    root = etree.fromstring(parts[word.DOC_PART])
    paragraphs = root.xpath("//w:p", namespaces=word.NS)
    complex_paragraph = etree.fromstring(f'<w:p xmlns:w="{word.W}">{complex_xml}</w:p>')
    paragraphs[1].getparent().replace(paragraphs[1], complex_paragraph)
    mutate_package(source, {word.DOC_PART: etree.tostring(root)})
    inspected = word.inspect(source)
    assert inspected["paragraphs"][0]["editable"]
    assert not inspected["paragraphs"][1]["editable"]
    assert inspected["coverage"]["status"] == "partial"
    with pytest.raises(ValueError, match="complex content|non-text run"):
        word.edit(
            source, selections(source, (2, "Complex", "New")), tmp_path / "bad.docx", tmp_path
        )
    output = tmp_path / "good.docx"
    word.edit(source, selections(source, (1, "Simple", "Revised")), output, tmp_path)
    assert word.inspect(output)["paragraphs"][1] == inspected["paragraphs"][1]
    assert not (tmp_path / "bad.docx").exists()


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


@pytest.mark.parametrize("restriction", ["tracked", "protected"])
def test_document_restrictions_are_visible_and_prevent_edits(tmp_path, restriction):
    source = make_docx(tmp_path)
    parts = package(source)
    if restriction == "tracked":
        root = etree.fromstring(parts[word.DOC_PART])
        root.find("w:body", word.NS).append(OxmlElement("w:ins"))
        mutate_package(source, {word.DOC_PART: etree.tostring(root)})
    else:
        root = etree.fromstring(parts["word/settings.xml"])
        protection = OxmlElement("w:documentProtection")
        protection.set(qn("w:enforcement"), "true")
        root.append(protection)
        mutate_package(source, {"word/settings.xml": etree.tostring(root)})
    result = word.inspect(source)
    assert not result["paragraphs"][0]["editable"]
    assert result["coverage"]["status"] == "partial"
    with pytest.raises(ValueError, match="Tracked changes|protection"):
        word.edit(
            source, selections(source, (1, "Original", "New")), tmp_path / "out.docx", tmp_path
        )


@pytest.mark.parametrize(
    "part",
    [
        "word/vbaProject.bin",
        "word/embeddings/file.bin",
        "word/activeX/1.xml",
        "_xmlsignatures/sig1.xml",
    ],
)
def test_unsupported_active_packages_rejected(tmp_path, part):
    source = make_docx(tmp_path)
    mutate_package(source, {part: b"unsupported"})
    with pytest.raises(ValueError, match="unsupported"):
        word.inspect(source)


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
    assert not any(p["editable"] for p in result["paragraphs"])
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
    result = word.create({"title": word_, "blocks": blocks}, output, tmp_path)
    assert result["paragraphs"][2]["text"] == sentence
    document = Document(output)

    def is_marked(paragraph):
        return paragraph._p.pPr is not None and paragraph._p.pPr.find(qn("w:bidi")) is not None

    paragraphs = document.paragraphs
    assert [is_marked(paragraph) for paragraph in paragraphs] == [True] * 4 + [False]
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
