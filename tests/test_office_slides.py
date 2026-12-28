from __future__ import annotations

import hashlib
import json
import socket
import struct
import warnings
import zlib
from io import BytesIO
from zipfile import ZipFile

import pytest
from PIL import Image
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.enum.text import PP_ALIGN
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt

from alysis_code.office import pictures, slides


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def create_deck(root, spec=None):
    path = root / "source.pptx"
    result = slides.create(
        spec
        or {
            "slides": [
                {"title": "Αρχικός τίτλος", "body": ["Πρώτη παράγραφος", "Δεύτερη παράγραφος"]}
            ]
        },
        path,
        root,
    )
    return path, result


def change_for(result, *, shape=0, text="Νέος τίτλος", **kwargs):
    item = result["slides"][0]["shapes"][shape]
    return {
        "expected_source_sha256": result["source_sha256"],
        "edits": [
            {
                "slide": 1,
                "shape_id": item["shape_id"],
                "expected_text_sha256": item["text_sha256"],
                "text": text,
                **kwargs,
            }
        ],
    }


def test_create_inspect_greek_tables_images_and_no_network(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("PPTX operations must not access the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    Image.new("RGB", (200, 100), "red").save(tmp_path / "picture.png")
    spec = {
        "title": "Ελληνική παρουσίαση",
        "slides": [
            {
                "title": "Προγραμματισμός",
                "elements": [
                    {
                        "type": "text",
                        "text": "Αθήνα και Θεσσαλονίκη",
                        "x": 0.6,
                        "y": 1.5,
                        "width": 6,
                        "height": 1,
                    },
                    {
                        "type": "table",
                        "rows": [["Πόλη", "Ποσό"], ["Αθήνα", "42"]],
                        "x": 0.6,
                        "y": 3,
                        "width": 6,
                        "height": 2,
                    },
                    {
                        "type": "image",
                        "path": "picture.png",
                        "x": 7,
                        "y": 1.5,
                        "width": 5,
                        "height": 4,
                    },
                ],
            }
        ],
    }
    path, result = create_deck(tmp_path, spec)
    assert result["status"] == "created"
    assert result["slide_count"] == 1
    assert result["visual_review"] == "not_performed"
    assert result["text_overflow"] == "not_verified"
    assert result["source_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    items = result["slides"][0]["shapes"]
    assert not any(item["outside_slide"] for item in items)
    assert items[0]["text"] == "Προγραμματισμός"
    assert items[2]["cells"][2]["text"] == "Αθήνα"
    assert items[3]["text_editable"] is False
    picture = Presentation(path).slides[0].shapes[3]
    assert picture.width == picture.height * 2
    assert Presentation(path).core_properties.title == "Ελληνική παρουσίαση"
    json.dumps(result)


def test_layout_evidence_and_targeted_repair_preserve_other_shapes_and_slides(tmp_path):
    from alysis_code.artifact_checks import ArtifactChecks
    from alysis_code.bots.owl_documents import _summary

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    body = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(2))
    body.text = "Αποτελέσματα\n結果"
    footer = slide.shapes.add_textbox(Inches(1), Inches(2.75), Inches(5), Inches(0.5))
    footer.text = "出典"
    footer.text_frame.paragraphs[0].runs[0].font.bold = True
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(2))  # empty layer
    deck.slides.add_slide(deck.slide_layouts[6])
    source = tmp_path / "notes.pptx"
    deck.save(source)

    checked = ArtifactChecks(tmp_path).check(source.name)
    evidence = _summary(checked)["text_box_overlaps"]
    assert evidence == {
        "count": 1,
        "examples": [
            {
                "slide": 1,
                "shape_ids": [body.shape_id, footer.shape_id],
                "width_inches": 5,
                "height_inches": 0.25,
            }
        ],
    }
    edit = {
        "slide": 1,
        "shape_id": footer.shape_id,
        "bounds": {"x": 1, "y": 3, "width": 5, "height": 0.5},
    }
    spec = {"expected_source_sha256": checked["documentSha256"], "edits": [edit]}
    output = tmp_path / "revised.pptx"
    result = slides.edit(source, spec, output, tmp_path)
    assert result["text_box_overlaps"] == {"count": 0, "examples": []}  # touching edges
    assert result["changed_package_parts"] == ["ppt/slides/slide1.xml"]
    revised = Presentation(output).slides[0].shapes[1]
    assert revised.text == "出典" and revised.text_frame.paragraphs[0].runs[0].font.bold
    assert revised.top == Inches(3) and footer.top == Inches(2.75)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == checked["documentSha256"]
    edit["bounds"]["y"] = 40
    with pytest.raises(ValueError, match="outside"):
        slides.edit(source, spec, tmp_path / "bad.pptx", tmp_path)
    assert not (tmp_path / "bad.pptx").exists()


def test_edit_preserves_source_other_slide_chart_media_and_style(tmp_path):
    source, _ = create_deck(tmp_path)
    presentation = Presentation(source)
    data = CategoryChartData()
    data.categories = ["A", "B"]
    data.add_series("Counts", [2, 3])
    presentation.slides[0].shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(7), Inches(3), Inches(4), Inches(3), data
    )
    second = presentation.slides.add_slide(presentation.slide_layouts[6])
    second.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(2)).text = "Unchanged slide"
    Image.new("RGB", (32, 32)).save(tmp_path / "image.png")
    second.shapes.add_picture(str(tmp_path / "image.png"), Inches(6), Inches(1), Inches(1))
    presentation.save(source)
    original = source.read_bytes()
    before = slides.inspect(source)
    output = tmp_path / "revision.pptx"
    result = slides.edit(source, change_for(before), output, tmp_path)
    assert source.read_bytes() == original
    assert result["slides"][0]["shapes"][0]["text"] == "Νέος τίτλος"
    assert result["changed_package_parts"] == ["ppt/slides/slide1.xml"]
    edited = Presentation(output)
    assert edited.slides[0].shapes[0].text_frame.paragraphs[0].runs[0].font.bold
    assert edited.slides[0].shapes[2].chart.series[0].values == (2.0, 3.0)
    with ZipFile(source) as before_zip, ZipFile(output) as after_zip:
        assert before_zip.namelist() == after_zip.namelist()
        for name in before_zip.namelist():
            if name != "ppt/slides/slide1.xml":
                assert before_zip.read(name) == after_zip.read(name), name


def test_precise_run_edit_keeps_formatting_links_and_surrounding_text(tmp_path):
    source, _ = create_deck(tmp_path)
    presentation = Presentation(source)
    paragraph = presentation.slides[0].shapes[0].text_frame.paragraphs[0]
    run = paragraph.add_run()
    run.text = " linked"
    run.font.italic = True
    run.hyperlink.address = "https://example.com/"
    presentation.save(source)
    result = slides.inspect(source)
    inspected_text = result["slides"][0]["shapes"][0]
    assert inspected_text["text_editable"] and not inspected_text["whole_text_editable"]
    assert result["text_editing"] == slides.GUIDE["text_editing"]
    assert "edit this native text directly in PowerPoint" in result["text_editing"]
    spec = change_for(result, text=" revised", paragraph=1, run=2)
    spec["edits"][0]["expected_text_sha256"] = digest(" linked")
    output = tmp_path / "revised.pptx"
    slides.edit(source, spec, output, tmp_path)
    paragraph = Presentation(output).slides[0].shapes[0].text_frame.paragraphs[0]
    assert paragraph.text == "Αρχικός τίτλος revised"
    assert paragraph.runs[0].font.bold
    assert paragraph.runs[1].font.italic
    assert paragraph.runs[1].hyperlink.address == "https://example.com/"


def run_change(item, paragraph, run, before, text):
    return {
        "slide": 1,
        "shape_id": item["shape_id"],
        "paragraph": paragraph,
        "run": run,
        "expected_text_sha256": digest(before),
        "text": text,
    }


def test_several_runs_of_one_text_box_are_changed_in_one_edit(tmp_path):
    source, _ = create_deck(
        tmp_path,
        {"slides": [{"title": "Ergebnisse", "body": ["Umsatz 1,2 €", "Κόστος 0,9 €", "Q3"]}]},
    )
    presentation = Presentation(source)
    added = presentation.slides[0].shapes[1].text_frame.paragraphs[0].add_run()
    added.text = " (vorläufig)"
    added.font.italic = True
    presentation.save(source)
    result = slides.inspect(source)
    item = result["slides"][0]["shapes"][1]
    output = tmp_path / "revised.pptx"
    slides.edit(
        source,
        {
            "expected_source_sha256": result["source_sha256"],
            "edits": [
                run_change(item, 1, 2, " (vorläufig)", " (geprüft)"),
                run_change(item, 2, 1, "Κόστος 0,9 €", "Κόστος 1,0 €"),
                run_change(item, 1, 1, "Umsatz 1,2 €", "Umsatz 1,5 €"),
            ],
        },
        output,
        tmp_path,
    )
    paragraphs = Presentation(output).slides[0].shapes[1].text_frame.paragraphs
    assert [paragraph.text for paragraph in paragraphs] == [
        "Umsatz 1,5 € (geprüft)",
        "Κόστος 1,0 €",
        "Q3",
    ]
    assert paragraphs[0].runs[1].font.italic


def test_several_runs_of_one_table_cell_are_changed_in_one_edit(tmp_path):
    table = {"type": "table", "rows": [["Ποσό", "x"]], "x": 1, "y": 1, "width": 8, "height": 3}
    source, _ = create_deck(tmp_path, {"slides": [{"elements": [table]}]})
    presentation = Presentation(source)
    cell = presentation.slides[0].shapes[0].table.cell(0, 0)
    cell.text_frame.paragraphs[0].add_run().text = " 2025"
    presentation.save(source)
    result = slides.inspect(source)
    item = result["slides"][0]["shapes"][0]
    changes = [
        {**run_change(item, 1, 1, "Ποσό", "Σύνολο"), "row": 1, "column": 1},
        {**run_change(item, 1, 2, " 2025", " 2026"), "row": 1, "column": 1},
    ]
    output = tmp_path / "revised.pptx"
    slides.edit(
        source,
        {"expected_source_sha256": result["source_sha256"], "edits": changes},
        output,
        tmp_path,
    )
    assert Presentation(output).slides[0].shapes[0].table.cell(0, 0).text == "Σύνολο 2026"


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("other", ["same run", "whole text"])
def test_changes_that_touch_the_same_text_are_refused(tmp_path, order, other):
    source, result = create_deck(tmp_path)
    item = result["slides"][0]["shapes"][0]
    changes = [run_change(item, 1, 1, "Αρχικός τίτλος", "Νέος τίτλος")]
    changes.append(run_change(item, 1, 1, "Αρχικός τίτλος", "Τρίτος τίτλος"))
    if other == "whole text":
        del changes[1]["paragraph"], changes[1]["run"]
    output = tmp_path / "revised.pptx"
    reason = "changed twice" if other == "same run" else "not both"
    with pytest.raises(ValueError, match=reason):
        slides.edit(
            source,
            {"expected_source_sha256": result["source_sha256"], "edits": changes[::order]},
            output,
            tmp_path,
        )
    assert not output.exists()


@pytest.mark.parametrize(
    "kind",
    [
        "source",
        "text",
        "complex",
        "unknown_shape",
        "same_output",
        "overlap",
        "run_with_paragraph_break",
    ],
)
def test_invalid_edits_preserve_original_without_output(tmp_path, kind):
    source, result = create_deck(tmp_path)
    original = source.read_bytes()
    output = tmp_path / "revision.pptx"
    spec = change_for(result)
    if kind == "source":
        spec["expected_source_sha256"] = "0" * 64
    elif kind == "text":
        spec["edits"][0]["expected_text_sha256"] = "0" * 64
    elif kind == "complex":
        spec = change_for(result, shape=1)
    elif kind == "unknown_shape":
        spec["edits"][0]["shape_id"] = 900
    elif kind == "same_output":
        output = source
    elif kind == "overlap":
        spec["edits"] *= 2
    elif kind == "run_with_paragraph_break":
        spec["edits"][0] |= {"text": "Two\nparagraphs", "paragraph": 1, "run": 1}
    with pytest.raises(ValueError):
        slides.edit(source, spec, output, tmp_path)
    assert source.read_bytes() == original
    if output != source:
        assert not output.exists()


def test_table_cell_edit_and_merged_cell_rejection(tmp_path):
    source, result = create_deck(
        tmp_path,
        {
            "slides": [
                {
                    "elements": [
                        {
                            "type": "table",
                            "rows": [["Name", "Value"], ["Alice", "42"]],
                            "x": 1,
                            "y": 1,
                            "width": 8,
                            "height": 3,
                        }
                    ]
                }
            ]
        },
    )
    item = result["slides"][0]["shapes"][0]
    spec = {
        "expected_source_sha256": result["source_sha256"],
        "edits": [
            {
                "slide": 1,
                "shape_id": item["shape_id"],
                "row": 2,
                "column": 2,
                "text": "84",
                "expected_text_sha256": digest("42"),
            }
        ],
    }
    output = tmp_path / "revised.pptx"
    slides.edit(source, spec, output, tmp_path)
    assert Presentation(output).slides[0].shapes[0].table.cell(1, 1).text == "84"
    presentation = Presentation(source)
    presentation.slides[0].shapes[0].table.cell(1, 0).merge(
        presentation.slides[0].shapes[0].table.cell(1, 1)
    )
    presentation.save(source)
    spec["expected_source_sha256"] = slides.inspect(source)["source_sha256"]
    with pytest.raises(ValueError, match="Merged"):
        slides.edit(source, spec, tmp_path / "invalid.pptx", tmp_path)


@pytest.mark.parametrize(
    "element,reason",
    [
        ({"type": "text", "text": "Outside", "x": 12, "y": 1, "width": 2, "height": 1}, "outside"),
        (
            {"type": "text", "text": "A", "x": True, "y": 1, "width": 5, "height": 1},
            "finite number",
        ),
        (
            {"type": "text", "text": "A", "x": 1, "y": 1, "width": float("nan"), "height": 1},
            "finite number",
        ),
        ({"type": "text", "text": "A\x00B", "x": 1, "y": 1, "width": 5, "height": 1}, "control"),
        ({"type": "video"}, "Supported element"),
        ({"type": "chart", "x": 1, "y": 1, "width": 5, "height": 3}, "categories: is required"),
        (
            {"type": "table", "rows": [["A"], ["B", "C"]], "x": 1, "y": 1, "width": 5, "height": 3},
            "equal column",
        ),
    ],
)
def test_invalid_creation_has_no_output(tmp_path, element, reason):
    output = tmp_path / "output.pptx"
    with pytest.raises(ValueError, match=reason):
        slides.create({"slides": [{"elements": [element]}]}, output, tmp_path)
    assert not output.exists()


@pytest.mark.parametrize(
    "path",
    ["../outside.png", "/tmp/outside.png", "https://example.com/a.png", "link.png", "broken.png"],
)
def test_images_reject_unsafe_or_invalid_paths(tmp_path, path, require_symlinks):
    Image.new("RGB", (2, 2)).save(tmp_path / "safe.png")
    (tmp_path / "link.png").symlink_to(tmp_path / "safe.png")
    (tmp_path / "broken.png").write_bytes(b"not an image")
    with pytest.raises(ValueError):
        slides.create(
            {
                "slides": [
                    {
                        "elements": [
                            {"type": "image", "path": path, "x": 1, "y": 1, "width": 2, "height": 2}
                        ]
                    }
                ]
            },
            tmp_path / "output.pptx",
            tmp_path,
        )
    assert not (tmp_path / "output.pptx").exists()


def test_an_image_too_large_to_decode_is_refused_by_its_size(tmp_path):
    header = struct.pack(">IIBBBBB", 10_000, 10_000, 8, 2, 0, 0, 0)
    chunk = struct.pack(">I", 13) + b"IHDR" + header
    chunk += struct.pack(">I", zlib.crc32(b"IHDR" + header))
    (tmp_path / "huge.png").write_bytes(b"\x89PNG\r\n\x1a\n" + chunk + bytes(4) + b"IDAT")
    with (
        pytest.warns(Image.DecompressionBombWarning),
        pytest.raises(ValueError, match="at most 25 million pixels"),
    ):
        pictures.image_bytes("huge.png", tmp_path)


def test_checking_an_image_leaves_the_warning_filters_of_other_threads_alone(tmp_path, monkeypatch):
    Image.new("RGB", (2, 2)).save(tmp_path / "small.png")
    filters, seen, real = warnings.filters, [], Image.open

    def opened(*args, **kwargs):
        seen.append(warnings.filters is filters)
        return real(*args, **kwargs)

    monkeypatch.setattr(pictures.Image, "open", opened)
    pictures.image_bytes("small.png", tmp_path)
    assert seen == [True, True]


def test_dynamic_fields_are_not_flattened_and_groups_are_not_editable(tmp_path):
    source, _ = create_deck(tmp_path)
    presentation = Presentation(source)
    paragraph = presentation.slides[0].shapes[0].text_frame.paragraphs[0]
    field = OxmlElement("a:fld")
    field.set("id", "{00000000-0000-0000-0000-000000000001}")
    field.set("type", "slidenum")
    content = OxmlElement("a:t")
    content.text = "1"
    field.append(content)
    paragraph._p.append(field)
    group = presentation.slides[0].shapes.add_group_shape()
    group.shapes.add_textbox(Inches(1), Inches(1), Inches(1), Inches(1)).text = "Group text"
    presentation.save(source)
    result = slides.inspect(source)
    assert not result["slides"][0]["shapes"][0]["whole_text_editable"]
    assert "Grouped" in result["slides"][0]["shapes"][2]["unsupported_edit_reason"]
    with pytest.raises(ValueError, match="several lines or runs"):
        slides.edit(source, change_for(result), tmp_path / "revised.pptx", tmp_path)


def test_inspect_reports_existing_shape_outside_slide(tmp_path):
    source, _ = create_deck(tmp_path)
    presentation = Presentation(source)
    presentation.slides[0].shapes[0].left = Inches(-1)
    presentation.save(source)
    assert slides.inspect(source)["slides"][0]["shapes"][0]["outside_slide"]


def test_slide_limit_unknown_fields_and_invalid_package(tmp_path):
    with pytest.raises(ValueError, match="slides"):
        slides.create({"slides": [{"title": "A"}] * 51}, tmp_path / "x.pptx", tmp_path)
    with pytest.raises(ValueError, match="Unsupported"):
        slides.create(
            {"slides": [{"title": "A"}], "transitions": True}, tmp_path / "x.pptx", tmp_path
        )
    (tmp_path / "bad.pptx").write_bytes(b"not zip")
    with pytest.raises(ValueError, match="Cannot read"):
        slides.inspect(tmp_path / "bad.pptx")


def test_inspection_rejects_excess_empty_text_nodes(tmp_path):
    source, _ = create_deck(tmp_path)
    presentation = Presentation(source)
    paragraph = presentation.slides[0].shapes[0].text_frame.paragraphs[0]
    for _ in range(20_001):
        paragraph.add_run()
    presentation.save(source)
    with pytest.raises(ValueError, match="inspection limits"):
        slides.inspect(source)


def test_metadata_title_is_not_silently_truncated(tmp_path):
    with pytest.raises(ValueError, match="255"):
        slides.create(
            {"title": "A" * 256, "slides": [{"title": "Hello"}]}, tmp_path / "output.pptx", tmp_path
        )
    assert not (tmp_path / "output.pptx").exists()


def test_layout_is_not_decided_from_character_width_estimates(tmp_path):
    text = "iiiiiiiiiiiiiiiiiiii Ω δοκιμή 漢字 " * 80
    source, result = create_deck(
        tmp_path,
        {
            "slides": [
                {
                    "elements": [
                        {"type": "text", "text": text, "x": 1, "y": 1, "width": 5, "height": 1}
                    ]
                }
            ]
        },
    )
    assert Presentation(source).slides[0].shapes[0].text == text
    assert result["text_overflow"] == "not_verified"
    assert result["visual_review"] == "not_performed"


def test_default_body_uses_readable_type_for_wrapped_text_and_respects_explicit_sizes(tmp_path):
    # The same number of characters and paragraphs produces different physical widths.
    wide = [" ".join(["MWMW"] * 20)] * 7
    narrow = [" ".join(["ilil"] * 20)] * 7
    spec = {
        "slides": [
            {"body": wide},
            {"body": narrow},
            {"title": "Ενέργειες", "body": ["次の会議", "Révision", "مرحبا"]},
            {
                "elements": [
                    {
                        "type": "text",
                        "text": "\n".join(wide),
                        "font_size": 31,
                        "x": 0.6,
                        "y": 1.5,
                        "width": 12.1,
                        "height": 5.4,
                    }
                ]
            },
        ]
    }
    path, report = create_deck(tmp_path, spec)
    deck = Presentation(path)
    frames = [slide.shapes[-1].text_frame for slide in deck.slides]
    sizes = [f.paragraphs[0].runs[0].font.size.pt for f in frames]
    assert 16 <= sizes[0] < sizes[1] == 24
    assert sizes[2:] == [24, 31]
    assert frames[0].text == "\n".join(wide) and frames[1].text == "\n".join(narrow)
    assert report["visual_review"] == "not_performed"


def test_default_body_reports_uncut_content_that_needs_another_slide(tmp_path):
    path = tmp_path / "long.pptx"
    with pytest.raises(ValueError, match="16 pt"):
        slides.create({"slides": [{"body": [f"Decision {i}" for i in range(32)]}]}, path, tmp_path)
    assert not path.exists()


def test_grouped_text_speaker_notes_and_hidden_slides_are_reported(tmp_path):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Τίτλος"
    slide.notes_slide.notes_text_frame.text = "Πες για τις καθυστερήσεις"
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(0, 0, 900000, 300000).text_frame.text = "Βήμα 1"
    inner = group.shapes.add_group_shape()
    inner.shapes.add_textbox(0, 0, 900000, 300000).text_frame.text = "Step 2"
    hidden = deck.slides.add_slide(deck.slide_layouts[5])
    hidden.element.set("show", "0")
    deck.save(tmp_path / "deck.pptx")
    first, second = slides.inspect(tmp_path / "deck.pptx")["slides"]
    assert first["shapes"][1]["texts"] == ["Βήμα 1", "Step 2"]
    assert first["speaker_notes"] == "Πες για τις καθυστερήσεις" and "hidden" not in first
    assert second["hidden"] is True and "speaker_notes" not in second


@pytest.mark.parametrize("suffix", ["jpg", "png"])
def test_a_turned_photo_is_upright_on_the_slide(tmp_path, suffix):
    photo = Image.new("RGB", (400, 200), "red")
    photo.paste("blue", (0, 0, 200, 200))  # Blue half to the left as stored, at the top when seen.
    exif = Image.Exif()
    exif[0x0112] = 6
    photo.save(tmp_path / f"φωτο.{suffix}", exif=exif)
    element = {"type": "image", "path": f"φωτο.{suffix}", "x": 1, "y": 1, "width": 4, "height": 4}
    path, _ = create_deck(tmp_path, {"slides": [{"elements": [element]}]})
    picture = Presentation(path).slides[0].shapes[0]
    assert picture.height == picture.width * 2
    with Image.open(BytesIO(picture.image.blob)) as saved:
        assert saved.size == (200, 400)
        assert saved.getexif().get(0x0112, 1) == 1
        top, bottom = saved.getpixel((100, 50)), saved.getpixel((100, 350))
    assert top[2] > 200 > 50 > top[0]
    assert bottom[0] > 200 > 50 > bottom[2]


@pytest.mark.parametrize("orientation", [1, 8])
def test_a_photo_with_a_second_embedded_picture_is_accepted(tmp_path, orientation):
    photo, depth = Image.new("RGB", (300, 100), "green"), Image.new("RGB", (30, 10))
    exif = Image.Exif()
    exif[0x0112] = orientation
    photo.save(tmp_path / "写真.jpg", "MPO", save_all=True, append_images=[depth], exif=exif)
    element = {"type": "image", "path": "写真.jpg", "x": 1, "y": 1, "width": 3, "height": 3}
    path, _ = create_deck(tmp_path, {"slides": [{"elements": [element]}]})
    with Image.open(BytesIO(Presentation(path).slides[0].shapes[0].image.blob)) as saved:
        assert saved.format == "JPEG"
        assert saved.size == ((300, 100) if orientation == 1 else (100, 300))


def test_a_placeholder_its_layout_does_not_place_can_be_inspected_edited_and_placed(tmp_path):
    # Left behind when a slide moves to a layout, or a theme, without that placeholder.
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Τίτλος"
    body = slide.placeholders[1]
    body.text_frame.text = "Κείμενο"
    body.text_frame.paragraphs[0].runs[0].font.size = Pt(20)
    body._element.xpath(".//p:ph")[0].set("idx", "77")
    path = tmp_path / "source.pptx"
    deck.save(path)
    result = slides.inspect(path)
    item = result["slides"][0]["shapes"][1]
    assert item["text"] == "Κείμενο"
    assert item["bounds_inches"] is None
    assert item["outside_slide"] is False
    change = change_for(result, shape=1, text="Νέο κείμενο")
    bounds = {"x": 1, "y": 2, "width": 6, "height": 2}
    change["edits"].append({"slide": 1, "shape_id": item["shape_id"], "bounds": bounds})
    edited = slides.edit(path, change, tmp_path / "edited.pptx", tmp_path)
    item = edited["slides"][0]["shapes"][1]
    assert item["text"] == "Νέο κείμενο"
    assert item["bounds_inches"] == bounds


def test_a_shape_of_no_known_kind_does_not_make_the_deck_unreadable(tmp_path):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    shape = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    shape.text_frame.text = "Ετικέτα"
    shape._element.nvSpPr.cNvSpPr.attrib.pop("txBox")
    shape._element.spPr.remove(shape._element.spPr.prstGeom)
    path = tmp_path / "source.pptx"
    deck.save(path)
    result = slides.inspect(path)
    assert result["slides"][0]["shapes"][0]["text"] == "Ετικέτα"
    edited = slides.edit(path, change_for(result, text="Νέα"), tmp_path / "out.pptx", tmp_path)
    assert edited["slides"][0]["shapes"][0]["text"] == "Νέα"


@pytest.mark.parametrize("word", ["البند", "סעיף"])
def test_right_to_left_text_is_laid_out_from_the_right(tmp_path, word):
    table = {"type": "table", "x": 1, "y": 3, "width": 6, "height": 2}
    spec = {
        "slides": [
            {
                "title": f"1. {word} (2026)!",
                "body": [
                    word,
                    f"English ({word})",
                    {"runs": [{"text": word}, {"text": " Alysis"}]},
                ],
                "elements": [
                    {**table, "rows": [[word, word], ["Alysis", "10"]]},
                    {**table, "rows": [["Item", "Value"], [word, "10"]]},
                ],
            }
        ]
    }
    path, _ = create_deck(tmp_path, spec)
    title, body, right, left = Presentation(path).slides[0].shapes

    def is_marked(paragraph):
        marked = paragraph._p.pPr.get("rtl") == "1"
        assert not marked or paragraph.alignment == PP_ALIGN.RIGHT
        return marked

    assert is_marked(title.text_frame.paragraphs[0])
    assert [is_marked(p) for p in body.text_frame.paragraphs] == [True, False, True]

    def cells(shape):
        return [is_marked(c.text_frame.paragraphs[0]) for r in shape.table.rows for c in r.cells]

    assert right.table._tbl.tblPr.get("rtl") == "1"
    assert cells(right) == [True, True, False, True]
    assert left.table._tbl.tblPr.get("rtl") is None
    assert cells(left) == [False, False, True, False]


def _list_slide(tmp_path):
    source, _ = create_deck(tmp_path)
    presentation = Presentation(source)
    box = presentation.slides[0].shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(3))
    frame = box.text_frame
    for index, text in enumerate(("Δίκτυα 1.200 €", "Εκθέσεις 2.500 €", "Σύνολο: ")):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.level = index % 2
        run = paragraph.add_run()
        run.text, run.font.size = text, Pt(20 + index)
    bold = frame.paragraphs[2].add_run()
    bold.text, bold.font.bold = "3.700 €", True
    presentation.save(source)
    result = slides.inspect(source)
    shape = next(item for item in result["slides"][0]["shapes"] if item["shape_id"] == box.shape_id)
    return source, result, shape


@pytest.mark.parametrize(
    ("lines", "looks"),
    [
        # A new line looks like the one before it; the others are untouched, bold words included.
        (
            ["Δίκτυα 1.200 €", "Εκθέσεις 2.500 €", "Έντυπα 640 €", "Σύνολο: 3.700 €"],
            [(0, 20), (1, 21), (1, 21), (0, 22)],
        ),
        (["Νέο", "Δίκτυα 1.200 €", "Σύνολο: 3.700 €"], [(0, 20), (0, 20), (0, 22)]),
        (["Δίκτυα 900 €", "Σύνολο: 3.700 €"], [(0, 20), (0, 22)]),
    ],
)
@pytest.mark.parametrize("as_list", [True, False])
def test_lines_of_a_slide_are_added_changed_and_removed(tmp_path, lines, looks, as_list):
    source, result, shape = _list_slide(tmp_path)
    change = {
        "slide": 1,
        "shape_id": shape["shape_id"],
        "expected_text_sha256": shape["text_sha256"],
        "text": lines if as_list else "\n".join(lines),
    }
    output = tmp_path / "revised.pptx"
    slides.edit(
        source,
        {"expected_source_sha256": result["source_sha256"], "edits": [change]},
        output,
        tmp_path,
    )
    frame = next(
        item for item in Presentation(output).slides[0].shapes if item.shape_id == shape["shape_id"]
    ).text_frame
    assert [paragraph.text for paragraph in frame.paragraphs] == lines
    assert [(p.level, p.runs[0].font.size.pt) for p in frame.paragraphs] == looks
    assert frame.paragraphs[-1].runs[1].font.bold


def test_new_lines_and_their_look_come_in_one_edit(tmp_path):
    source, result, shape = _list_slide(tmp_path)
    change = {
        "slide": 1,
        "shape_id": shape["shape_id"],
        "expected_text_sha256": shape["text_sha256"],
        "text": ["Δίκτυα 1.200 €", "Έντυπα 640 €", "Σύνολο: 3.700 €"],
        "format": {"italic": True, "font_size": 18},
    }
    spec = {"expected_source_sha256": result["source_sha256"], "edits": [change]}
    output = tmp_path / "revised.pptx"
    slides.edit(source, spec, output, tmp_path)
    frame = next(
        item for item in Presentation(output).slides[0].shapes if item.shape_id == shape["shape_id"]
    ).text_frame
    assert [paragraph.text for paragraph in frame.paragraphs] == change["text"]
    runs = [run for paragraph in frame.paragraphs for run in paragraph.runs]
    assert [(run.font.italic, run.font.size.pt) for run in runs] == [(True, 18)] * 4
    assert [bool(run.font.bold) for run in runs] == [False, False, False, True]


def test_a_line_with_bold_words_is_not_flattened(tmp_path):
    source, result, shape = _list_slide(tmp_path)
    assert not shape["whole_text_editable"]
    change = {
        "slide": 1,
        "shape_id": shape["shape_id"],
        "expected_text_sha256": shape["text_sha256"],
        "text": ["Δίκτυα 1.200 €", "Εκθέσεις 2.500 €", "Σύνολο: 4.340 €"],
    }
    spec = {"expected_source_sha256": result["source_sha256"], "edits": [change]}
    with pytest.raises(ValueError, match="Line 3 has several runs"):
        slides.edit(source, spec, tmp_path / "revised.pptx", tmp_path)


def test_points_get_bullets_and_later_slides_their_number(tmp_path):
    points = ["Two shops", "Νέο μενού", "第五家分店"]
    deck, _ = create_deck(
        tmp_path,
        {
            "slides": [
                {"title": "Plan", "body": points},
                {"title": "One text", "body": "A single paragraph"},
                {"title": "Own marks", "body": ["1. First", "2. Second"]},
                {"title": "Own dashes", "body": ["– eins", "– zwei"]},
            ]
        },
    )
    presentation = Presentation(deck)

    def bullets(slide):
        frame = slide.shapes[1].text_frame
        return [p._p.pPr.find(qn("a:buChar")) is not None for p in frame.paragraphs]

    assert [bullets(slide) for slide in presentation.slides] == [
        [True] * 3,
        [False],
        [False] * 2,
        [False] * 2,
    ]
    assert [p.text for p in presentation.slides[0].shapes[1].text_frame.paragraphs] == points
    # The number comes from the layout, so a slide holds nothing but its own content.
    assert all(len(slide.shapes) == 2 for slide in presentation.slides)
    layout = presentation.slides[1].slide_layout
    assert layout._element.xpath('//a:fld[@type="slidenum"]')
    assert [slide._element.get("showMasterSp") for slide in presentation.slides] == [
        "0",
        None,
        None,
        None,
    ]


def test_a_slide_table_shares_its_width_by_content_and_lines_numbers_up(tmp_path):
    rows = [["No.", "Description", "Amount"], ["1", "Καφές και πρωινό για όλους", "1.234,50 €"]]
    element = {"type": "table", "rows": rows, "x": 1, "y": 1, "width": 9, "height": 2}
    deck, _ = create_deck(tmp_path, {"slides": [{"elements": [element]}]})
    table = Presentation(deck).slides[0].shapes[0].table
    widths = [column.width for column in table.columns]
    assert sum(widths) == Inches(9)
    assert widths[1] > widths[2] > widths[0]
    right = [c.text_frame.paragraphs[0].alignment == PP_ALIGN.RIGHT for c in table.rows[1].cells]
    assert right == [True, False, True]


def test_titles_are_title_fields_that_look_and_change_as_before(tmp_path):
    spec = {
        "slides": [
            {"title": "Επισκόπηση", "body": ["Πρώτο", "Δεύτερο"]},
            {"title": {"text": "Übersicht", "format": {"align": "center"}}, "body": "Text"},
            {"title": "نظرة عامة", "body": "نص"},
            {"body": "Χωρίς τίτλο"},
        ]
    }
    path, result = create_deck(tmp_path, spec)
    deck = Presentation(path)
    titles = [slide.shapes.title for slide in deck.slides]
    assert [title and title.text for title in titles] == [
        "Επισκόπηση",
        "Übersicht",
        "نظرة عامة",
        None,
    ]
    assert [title.text_frame.paragraphs[0].alignment for title in titles[:3]] == [
        PP_ALIGN.LEFT,
        PP_ALIGN.CENTER,
        PP_ALIGN.RIGHT,
    ]
    for slide, title in zip(deck.slides, titles[:3], strict=False):
        # "Reset slide" in PowerPoint puts the title back where it stands.
        assert title.left == slide.slide_layout.placeholders[0].left == Inches(0.5)
        assert not any(shape.is_placeholder and not shape.text for shape in slide.shapes)
    output = tmp_path / "geändert.pptx"
    slides.edit(path, change_for(result), output, tmp_path)
    assert Presentation(output).slides[0].shapes.title.text == "Νέος τίτλος"
