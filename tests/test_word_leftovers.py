"""What a removed Word paragraph pointed to leaves the file with it."""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

import pytest
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree
from PIL import Image

from alysis_code.office import word

_W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
_W15 = "http://schemas.microsoft.com/office/word/2012/wordml"
_CID = "http://schemas.microsoft.com/office/word/2016/wordml/cid"
_CEX = "http://schemas.microsoft.com/office/word/2018/wordml/cex"


def _package(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _edit(source: Path, edits: list[dict], output: str = "new.docx") -> tuple[dict, dict]:
    inspected = word.inspect(source)
    digests = {p["locator"]: p["text_sha256"] for p in inspected["paragraphs"]}
    for edit in edits:
        edit["expected_text_sha256"] = digests[edit.get("remove") or edit["remove_row"]]
    spec = {"expected_source_sha256": inspected["source_sha256"], "edits": edits}
    result = word.edit(source, spec, source.parent / output, source.parent)
    return result, _package(source.parent / output)


def _with_word_comment_lists(path: Path, answers: dict[int, int]) -> None:
    """Add the lists Word itself keeps beside the comments, one entry for each."""
    parts = _package(path)
    comments = etree.fromstring(parts["word/comments.xml"])
    ids, authors = [], []
    for number, comment in enumerate(comments.iter(qn("w:comment"))):
        comment.findall(qn("w:p"))[-1].set(f"{{{_W14}}}paraId", f"5E5E5E0{number}")
        ids.append(number)
        authors.append(comment.get(qn("w:author")))
    parts["word/comments.xml"] = etree.tostring(comments)

    def entry(number: int) -> str:
        parent = f' w15:paraIdParent="5E5E5E0{answers[number]}"' if number in answers else ""
        return f'<w15:commentEx w15:paraId="5E5E5E0{number}"{parent} w15:done="0"/>'

    lists = {
        "commentsExtended": f'<w15:commentsEx xmlns:w15="{_W15}">'
        + "".join(map(entry, ids))
        + "</w15:commentsEx>",
        "commentsIds": f'<c:commentsIds xmlns:c="{_CID}">'
        + "".join(f'<c:commentId c:paraId="5E5E5E0{n}" c:durableId="A{n}"/>' for n in ids)
        + "</c:commentsIds>",
        "commentsExtensible": f'<x:commentsExtensible xmlns:x="{_CEX}">'
        + "".join(f'<x:commentExtensible x:durableId="A{n}"/>' for n in ids)
        + "</x:commentsExtensible>",
        "people": f'<w15:people xmlns:w15="{_W15}">'
        + "".join(f'<w15:person w15:author="{name}"/>' for name in dict.fromkeys(authors))
        + "</w15:people>",
    }
    rels, types = "", ""
    for name, xml in lists.items():
        parts[f"word/{name}.xml"] = xml.encode()
        rels += (
            f'<Relationship Id="x{name}" Type="http://x/relationships/{name}" Target="{name}.xml"/>'
        )
        types += f'<Override PartName="/word/{name}.xml" ContentType="application/xml"/>'
    for part, end, extra in (
        ("word/_rels/document.xml.rels", b"</Relationships>", rels),
        ("[Content_Types].xml", b"</Types>", types),
    ):
        parts[part] = parts[part].replace(end, extra.encode() + end)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)


@pytest.mark.parametrize("in_table", [False, True])
def test_a_comment_leaves_with_its_paragraph_and_the_others_stay(
    tmp_path: Path, in_table: bool
) -> None:
    document = Document()
    texts = ("Όρος", "解除", "Ende")
    if in_table:
        table = document.add_table(rows=3, cols=1)
        paragraphs = [table.cell(row, 0).paragraphs[0] for row in range(3)]
    else:
        paragraphs = [document.add_paragraph() for _ in texts]
    for paragraph, text in zip(paragraphs, texts, strict=True):
        paragraph.add_run(text)
    document.add_comment(paragraphs[0].runs, text="μένει", author="Ελένη")
    document.add_comment(paragraphs[1].runs, text="秘密の値引き", author="Jürgen")
    document.add_comment(paragraphs[1].runs, text="Antwort darauf", author="Ελένη")
    source = tmp_path / "Σύμβαση.docx"
    document.save(str(source))
    _with_word_comment_lists(source, {2: 1})

    action = "remove_row" if in_table else "remove"
    result, parts = _edit(source, [{action: "paragraph:2"}])

    everything = b"".join(parts.values()).decode("utf-8", "replace")
    assert "μένει" in everything and "Ελένη" in everything
    for gone in (
        "秘密の値引き",
        "Antwort darauf",
        "Jürgen",
        "5E5E5E01",
        "5E5E5E02",
        '"A1"',
        '"A2"',
    ):
        assert gone not in everything, gone
    assert everything.count('"5E5E5E00"') == 3 and everything.count('"A0"') == 2
    assert "2 comment(s) on it went with it" in result["preservation"]["added_or_removed"][0]
    [kept] = Document(str(tmp_path / "new.docx")).comments
    assert (kept.text, kept.author) == ("μένει", "Ελένη")


def test_an_answer_that_only_the_comment_list_names_leaves_too(tmp_path: Path) -> None:
    document = Document()
    first, second = document.add_paragraph("uno"), document.add_paragraph("dos")
    document.add_comment(first.runs, text="pregunta", author="Ana")
    document.add_comment(second.runs, text="otra", author="Luis")
    source = tmp_path / "s.docx"
    document.save(str(source))
    parts = _package(source)
    answer = parts["word/comments.xml"].replace(b"otra", b"respuesta")
    [copied] = re.findall(rb'<w:comment [^>]*w:id="1".*?</w:comment>', answer, re.S)
    copied = copied.replace(b'w:id="1"', b'w:id="2"')
    parts["word/comments.xml"] = parts["word/comments.xml"].replace(
        b"</w:comments>", copied + b"</w:comments>"
    )
    with zipfile.ZipFile(source, "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    _with_word_comment_lists(source, {2: 0})

    _, after = _edit(source, [{"remove": "paragraph:1"}])

    comments = after["word/comments.xml"].decode()
    assert "otra" in comments and "pregunta" not in comments and "respuesta" not in comments


def _footnotes(path: Path, texts: dict[int, str]) -> None:
    parts = _package(path)
    notes = "".join(
        f'<w:footnote w:id="{number}"><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:footnote>'
        for number, text in texts.items()
    )
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    parts["word/footnotes.xml"] = f'<w:footnotes xmlns:w="{w}">{notes}</w:footnotes>'.encode()
    kind = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"
    parts["word/_rels/document.xml.rels"] = parts["word/_rels/document.xml.rels"].replace(
        b"</Relationships>",
        f'<Relationship Id="fn" Type="{kind}" Target="footnotes.xml"/></Relationships>'.encode(),
    )
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
        b"</Types>",
        b'<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-'
        b'officedocument.wordprocessingml.footnotes+xml"/></Types>',
    )
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)


def test_a_footnote_goes_only_when_asked_and_then_wholly(tmp_path: Path) -> None:
    document = Document()
    for number, text in ((1, "eins"), (2, "zwei")):
        reference = OxmlElement("w:footnoteReference")
        reference.set(qn("w:id"), str(number))
        document.add_paragraph(text).runs[0]._r.append(reference)
    source = tmp_path / "s.docx"
    document.save(str(source))
    _footnotes(source, {1: "geheime Quelle", 2: "offene Quelle"})

    with pytest.raises(ValueError, match="a footnote.*with_contents: true"):
        _edit(source, [{"remove": "paragraph:1"}])
    result, parts = _edit(source, [{"remove": "paragraph:1", "with_contents": True}])

    notes = parts["word/footnotes.xml"].decode()
    assert "geheime Quelle" not in notes and "offene Quelle" in notes
    assert "a footnote in it went with it" in result["preservation"]["added_or_removed"][0]


def test_a_picture_goes_only_when_asked_and_one_used_elsewhere_stays(tmp_path: Path) -> None:
    def picture(colour: str) -> io.BytesIO:
        data = io.BytesIO()
        Image.new("RGB", (4, 3), colour).save(data, "PNG")
        return data

    document = Document()
    document.add_paragraph("Αρχή")
    own, shared = picture("navy"), picture("red")
    paragraph = document.add_paragraph("Εικόνες")
    paragraph.add_run().add_picture(own)
    paragraph.add_run().add_picture(shared)
    document.add_paragraph("τέλος").add_run().add_picture(shared)
    source = tmp_path / "s.docx"
    document.save(str(source))

    with pytest.raises(ValueError, match="a picture, chart or drawing.*with_contents: true"):
        _edit(source, [{"remove": "paragraph:2"}])
    for wrong in ("yes", 1):
        with pytest.raises(ValueError, match="with_contents must be true or false"):
            _edit(source, [{"remove": "paragraph:2", "with_contents": wrong}])
    assert not (tmp_path / "new.docx").exists()
    result, parts = _edit(source, [{"remove": "paragraph:2", "with_contents": True}])

    said = result["preservation"]["added_or_removed"][0]
    assert "a picture, chart or drawing in it went with it" in said
    assert own.getvalue() not in parts.values() and shared.getvalue() in parts.values()
    after = Document(str(tmp_path / "new.docx"))
    assert [p.text for p in after.paragraphs] == ["Αρχή", "τέλος"]
    assert after.inline_shapes[0]._inline is not None and len(after.inline_shapes) == 1


def test_a_chart_goes_with_its_data(tmp_path: Path) -> None:
    def chart(title: str, value: int) -> dict:
        return {
            "kind": "chart",
            "chart": "column",
            "title": title,
            "categories": ["α", "β"],
            "series": [{"name": title, "values": [value, 2]}],
        }

    source = tmp_path / "s.docx"
    blocks = [
        {"kind": "paragraph", "text": "Αρχή"},
        chart("μισθοί", 4177),
        chart("Umsatz", 5288),
    ]
    word.create({"blocks": blocks}, source, tmp_path)
    before = _package(source)
    gone, stays = word.inspect(source)["charts"]

    _, parts = _edit(source, [{"remove": gone["locator"], "with_contents": True}])

    kinds = ("word/charts/chart", "word/embeddings/")
    assert [sum(name.startswith(kind) for name in before) for kind in kinds] == [2, 2]
    assert [sum(name.startswith(kind) for name in parts) for kind in kinds] == [1, 1]
    everything = b"".join(v for k, v in parts.items() if k.endswith(".xml"))
    assert "μισθοί".encode() not in everything and b"4177" not in everything
    [left] = word.inspect(tmp_path / "new.docx")["charts"]
    assert left["title"] == stays["title"] == "Umsatz"
    listed = re.findall(rb'PartName="/([^"]+)"', parts["[Content_Types].xml"])
    assert {name.decode() for name in listed} <= set(parts)


@pytest.mark.parametrize("used_twice", [False, True])
def test_a_link_address_goes_with_the_last_text_that_used_it(
    tmp_path: Path, used_twice: bool
) -> None:
    document = Document()
    address = "https://intern.example/Gehälter"
    link_id = document.part.relate_to(address, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    for text, linked in (("eins", True), ("zwei", used_twice)):
        paragraph = document.add_paragraph(text)
        if linked:
            link = OxmlElement("w:hyperlink")
            link.set(qn("r:id"), link_id)
            link.append(paragraph.add_run("hier")._r)
            paragraph._p.append(link)
    source = tmp_path / "s.docx"
    document.save(str(source))

    _, parts = _edit(source, [{"remove": "paragraph:1"}])

    rels = parts["word/_rels/document.xml.rels"].decode()
    assert (address in rels) is used_twice


def test_everything_else_in_the_file_stays_byte_for_byte(tmp_path: Path) -> None:
    document = Document()
    for text in ("ένα", "δύο"):
        document.add_paragraph(text)
    document.add_comment(document.paragraphs[0].runs, text="μένει", author="Ελένη")
    source = tmp_path / "s.docx"
    document.save(str(source))
    before = _package(source)

    result, after = _edit(source, [{"remove": "paragraph:2"}])

    assert after.keys() == before.keys()
    assert [name for name in before if after[name] != before[name]] == ["word/document.xml"]
    assert result["preservation"]["unchanged_package_parts"] == len(before) - 1
