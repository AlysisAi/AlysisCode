"""Word sources keep their observed destinations through Owl reading and authoring."""

from io import BytesIO

import pytest
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from alysis_code.bots import documents
from alysis_code.office import word


def append_link(p, label, target, anchor=None):
    link = OxmlElement("w:hyperlink")
    if target:
        link.set(qn("r:id"), p.part.relate_to(target, RT.HYPERLINK, is_external=True))
    if anchor:
        link.set(qn("w:anchor"), anchor)
    for chunk in [label[:1], label[1:]]:
        link.append(p.add_run(chunk)._r)
    p._p.append(link)


def append_field(p, label, instruction, complex_field):
    if complex_field:

        def marker(value):
            element = OxmlElement("w:fldChar")
            element.set(qn("w:fldCharType"), value)
            p.add_run()._r.append(element)

        marker("begin")
        for chunk in [instruction[:6], instruction[6:]]:
            element = OxmlElement("w:instrText")
            element.text = chunk
            p.add_run()._r.append(element)
        marker("separate")
        p.add_run(label)
        marker("end")
    else:
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), instruction)
        field.append(p.add_run(label)._r)
        p._p.append(field)


def content(data, offset=0, length=12000):
    return documents.read(
        "sources.docx",
        data,
        documents.sniff(data),
        offset=offset,
        length=length,
        page=None,
        image_input=False,
    )["content"]


def test_read_source_destinations_next_to_the_observed_label(tmp_path):
    doc = Document()
    p = doc.add_paragraph("Décision — ")
    append_link(p, "Απόφαση", "https://board.invalid/έλεγχος?period=2", "item")
    p.add_run(" et ")
    append_link(p, "Απόφαση", "https://board.invalid/archive")
    p.add_run(".")
    t = doc.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    append_field(t, "予算", r' HYPERLINK "https://finance.invalid/b" \l "q1" ', False)
    p = doc.add_paragraph()
    append_field(p, "Équipe", r' HYPERLINK "mailto:team@example.invalid" ', True)
    p.add_run(" · ")
    append_field(p, "2026", r' DATE \@ "yyyy" ', True)
    p = doc.add_paragraph()
    append_link(p, "locally", "../private.pdf")
    p.add_run(", ")
    append_link(p, "section", None, "internal")
    p.add_run(", ")
    append_link(p, "https://docs.invalid/", "https://docs.invalid/")
    doc.add_paragraph("Plain: https://text.invalid/\tGrüße")
    source = tmp_path / "source.docx"
    doc.save(source)
    data = source.read_bytes()
    expected = "Décision — Απόφαση (https://board.invalid/έλεγχος?period=2#item) et Απόφαση (https://board.invalid/archive)."
    result = content(data)
    assert expected in result
    assert "予算 (https://finance.invalid/b#q1)" in result
    assert "Équipe (mailto:team@example.invalid) · 2026" in result
    assert "locally, section, https://docs.invalid/\n" in result
    assert "Plain: https://text.invalid/\tGrüße" in result
    assert "../private" not in result and result.count("https://docs.invalid/") == 1
    assert content(data, 15, 40) == result[15:55]
    rows = word.inspect(source)["paragraphs"]
    assert rows[0]["links"] == [
        {"text": "Απόφαση", "url": "https://board.invalid/έλεγχος?period=2#item"},
        {"text": "Απόφαση", "url": "https://board.invalid/archive"},
    ]
    assert rows[0]["text"] == "Décision — Απόφαση et Απόφαση."
    assert "links" not in rows[-1]


def test_make_clickable_sources_and_preserve_them_after_a_followup(tmp_path):
    source = tmp_path / "board.docx"
    target = "https://evidence.invalid/決定?quarter=2#appendix"
    runs = [{"text": "Source — "}, {"text": "決定 / απόφαση", "url": target}, {"text": "."}]
    report = word.create(
        {
            "blocks": [
                {"kind": "heading", "level": 2, "runs": runs},
                {"kind": "paragraph", "text": "Status: draft"},
                {"kind": "table", "rows": [["Item", {"runs": runs}], ["1", {"runs": runs}]]},
            ]
        },
        source,
        tmp_path,
    )
    first, second = report["paragraphs"][:2]
    assert first["links"] == [{"text": "決定 / απόφαση", "url": target}]
    revised = tmp_path / "revised.docx"
    word.edit(
        source,
        {
            "expected_source_sha256": report["source_sha256"],
            "edits": [
                {
                    "locator": second["locator"],
                    "expected_text_sha256": second["text_sha256"],
                    "find": "draft",
                    "replace": "final",
                }
            ],
        },
        revised,
        tmp_path,
    )
    doc = Document(BytesIO(revised.read_bytes()))
    assert doc.paragraphs[0].hyperlinks[0].url == target
    assert doc.paragraphs[0].text == "Source — 決定 / απόφαση."
    assert doc.paragraphs[1].text == "Status: final"
    header = doc.tables[0].cell(0, 1).paragraphs[0].hyperlinks[0]
    assert header.url == target and header.runs[0].bold is True
    assert doc.tables[0].cell(1, 1).paragraphs[0].hyperlinks[0].url == target
    assert f"決定 / απόφαση ({target})" in content(revised.read_bytes())


@pytest.mark.parametrize(
    "url",
    [
        "../local.pdf",
        "https://",
        "file:///report.pdf",
        "#bookmark",
        "https://name:pass@site.invalid/",
        "https://test.invalid/\nnext",
    ],
)
def test_bad_outgoing_destinations_write_nothing(tmp_path, url):
    output = tmp_path / "out.docx"
    with pytest.raises(ValueError, match="URL"):
        word.create(
            {"blocks": [{"kind": "paragraph", "runs": [{"text": "Open", "url": url}]}]},
            output,
            tmp_path,
        )
    assert not output.exists()


@pytest.mark.parametrize(
    "block",
    [
        {"kind": "paragraph", "runs": []},
        {"kind": "heading", "text": "A", "runs": [{"text": "B"}]},
        {"kind": "paragraph", "runs": [{"text": " ", "url": "https://example.invalid"}]},
        {"kind": "paragraph", "runs": [{"text": "x"}] * 257},
        {"kind": "table", "rows": [[{"runs": [{"text": "x" * 2501}] * 2}]]},
    ],
)
def test_invalid_link_specs_write_nothing(tmp_path, block):
    output = tmp_path / "out.docx"
    with pytest.raises(ValueError):
        word.create({"blocks": [block]}, output, tmp_path)
    assert not output.exists()
