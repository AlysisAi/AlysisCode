from io import BytesIO

import pytest
from pptx import Presentation
from pptx.util import Inches

from alysis_code.bots import documents
from alysis_code.office import slides


def read_deck(path):
    data = path.read_bytes()
    return documents.read(
        path.name, data, documents.sniff(data), offset=0, length=12000, page=None, image_input=False
    )["content"]


def test_existing_powerpoint_links_stay_attached_to_the_correct_text_and_shapes(tmp_path):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    shape = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1))
    p = shape.text_frame.paragraphs[0]
    p.add_run().text = "Données — "
    run = p.add_run()
    run.text, run.hyperlink.address = "Ly", "https://service.invalid/lyon?semaine=1"
    run = p.add_run()
    run.text, run.hyperlink.address = "on", "https://service.invalid/lyon?semaine=1"
    run.font.bold = True
    p.add_line_break()
    p.add_run().text = "Defer until Tuesday."
    shape = slide.shapes.add_textbox(Inches(1), Inches(3), Inches(5), Inches(1))
    shape.text = "Εκτίμηση"
    shape.click_action.hyperlink.address = "https://planning.invalid/report#annex"
    cell = slide.shapes.add_table(1, 1, Inches(1), Inches(5), Inches(4), Inches(1)).table.cell(0, 0)
    run = cell.text_frame.paragraphs[0].add_run()
    run.text, run.hyperlink.address = "資料", "https://records.invalid/東京"
    deck.slides.add_slide(deck.slide_layouts[6])
    jump = slide.shapes.add_textbox(Inches(7), Inches(2), Inches(2), Inches(1))
    jump.text = "Next slide"
    jump.click_action.target_slide = deck.slides[1]
    path = tmp_path / "sources.pptx"
    deck.save(path)
    text = read_deck(path)
    assert "Données — Lyon (https://service.invalid/lyon?semaine=1)" in text
    assert "Εκτίμηση (https://planning.invalid/report#annex)" in text
    assert "資料 (https://records.invalid/東京)" in text
    assert "Defer until Tuesday." in text and "Next slide" in text and "rId" not in text
    report = slides.inspect(path)["slides"][0]["shapes"]
    assert report[0]["paragraphs"][0]["runs"][1]["url"] == "https://service.invalid/lyon?semaine=1"
    assert report[1]["url"] == "https://planning.invalid/report#annex"
    assert (
        report[2]["cells"][0]["paragraphs"][0]["runs"][0]["url"] == "https://records.invalid/東京"
    )


def test_author_edit_and_reopen_a_slide_with_named_citations(tmp_path):
    url = "https://reports.invalid/forecast?rev=1#cost"
    rich = {"runs": [{"text": "Fonte — "}, {"text": "Previsão", "url": url}, {"text": "."}]}
    path = tmp_path / "brief.pptx"
    deck_spec = {
        "slides": [
            {"title": "Decisão", "body": ["Custo aprovado.", rich]},
            {
                "elements": [
                    {"type": "text", **rich, "x": 0.5, "y": 0.6, "width": 7, "height": 1},
                    {
                        "type": "table",
                        "rows": [["証拠", rich]],
                        "x": 0.5,
                        "y": 2,
                        "width": 7,
                        "height": 1,
                    },
                ],
            },
        ]
    }
    report = slides.create(deck_spec, path, tmp_path)
    updated = tmp_path / "revised.pptx"
    title = report["slides"][0]["shapes"][0]
    slides.edit(
        path,
        {
            "expected_source_sha256": report["source_sha256"],
            "edits": [
                {
                    "slide": 1,
                    "shape_id": title["shape_id"],
                    "expected_text_sha256": title["text_sha256"],
                    "text": "Decisão revista",
                }
            ],
        },
        updated,
        tmp_path,
    )
    native = Presentation(BytesIO(updated.read_bytes()))
    assert native.slides[0].shapes[0].text == "Decisão revista"
    frames = [
        native.slides[0].shapes[1].text_frame,
        native.slides[1].shapes[0].text_frame,
        native.slides[1].shapes[1].table.cell(0, 1).text_frame,
    ]
    for frame in frames:
        assert frame.paragraphs[-1].text == "Fonte — Previsão."
        assert [
            (r.text, r.hyperlink.address) for r in frame.paragraphs[-1].runs if r.hyperlink.address
        ] == [("Previsão", url)]
    assert read_deck(updated).count(f"Previsão ({url})") == 3


@pytest.mark.parametrize(
    "url",
    ["relative/report", "file:///notes.pdf", "https://", "#target", "https://u:p@host.invalid"],
)
def test_unsupported_source_url_is_refused_without_a_deck(tmp_path, url):
    path = tmp_path / "bad.pptx"
    with pytest.raises(ValueError, match="URL"):
        slides.create(
            {"slides": [{"body": [{"runs": [{"text": "Record", "url": url}]}]}]}, path, tmp_path
        )
    assert not path.exists()
