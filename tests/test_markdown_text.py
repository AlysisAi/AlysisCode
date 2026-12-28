"""Bold words beside Chinese, Japanese and Korean text, and addresses written on their own."""

from __future__ import annotations

import pytest
from markdown_it import MarkdownIt

from alysis_code.markdown_text import with_bare_links, with_cjk_emphasis
from alysis_code.owls_artifacts import _document


@pytest.mark.parametrize(
    ("markdown", "shown"),
    [
        ("**注意：**请先付款", "<strong>注意：</strong>请先付款"),
        ("请看**“合同”**第二条", "请看<strong>“合同”</strong>第二条"),
        ("価格は**1,200円（税込）**です", "価格は<strong>1,200円（税込）</strong>です"),
        ("**서울(Seoul)**은 수도", "<strong>서울(Seoul)</strong>은 수도"),
        ("这是*重点。*后面", "这是<em>重点。</em>后面"),
        ("***重要！***继续", "<em><strong>重要！</strong></em>继续"),
        ("金额 3 * 4 * 5 元", "金额 3 * 4 * 5 元"),
        ("**没有结束，继续", "**没有结束，继续"),
        # Other scripts keep Markdown's own rule.
        ("**Σημείωση:**κείμενο", "**Σημείωση:**κείμενο"),
        ("**Note:** text", "<strong>Note:</strong> text"),
        ("2*3*4", "2<em>3</em>4"),
        ("👍**ok**", "👍<strong>ok</strong>"),
    ],
)
def test_stars_beside_text_without_spaces(markdown, shown):
    parser = with_cjk_emphasis(MarkdownIt("commonmark"))
    assert parser.renderInline(markdown) == shown


def test_a_word_file_shows_the_words_bold_and_reads_back_the_same(tmp_path):
    from docx import Document

    path = tmp_path / "合同.docx"
    write, verify = _document({"text": "**提示：**请先付款"}, ".docx")
    write(path)
    verify(path)
    runs = [(run.text, bool(run.bold)) for run in Document(path).paragraphs[0].runs]
    assert runs == [("提示：", True), ("请先付款", False)]


def test_a_pdf_shows_no_stars(tmp_path):
    import pypdfium2

    path = tmp_path / "a.pdf"
    write, verify = _document({"text": "**提示：**请先付款"}, ".pdf")
    write(path)
    verify(path)
    pdf = pypdfium2.PdfDocument(path)
    try:
        assert "*" not in pdf[0].get_textpage().get_text_range()
    finally:
        pdf.close()


@pytest.mark.parametrize(
    ("markdown", "links"),
    [
        ("Δες https://example.com/ένα_δύο_τρία.", ["https://example.com/ένα_δύο_τρία"]),
        (
            "(https://example.com/a_(b)), www.example.org!",
            ["https://example.com/a_(b)", "www.example.org"],
        ),
        ("官网https://example.com/a，然后", ["https://example.com/a"]),
        ("**https://example.com**", ["https://example.com"]),
        ("[site](https://example.com) `https://example.org`", ["site"]),
        ("a@www.example.com, https:// and www. or xhttps://example.com", []),
    ],
)
def test_an_address_written_on_its_own_is_a_link(markdown, links):
    parser = with_bare_links(MarkdownIt("commonmark"))
    children = parser.parseInline(markdown)[0].children
    found = [
        children[i + 1].content for i, token in enumerate(children) if token.type == "link_open"
    ]
    assert found == links
    shown = "".join(token.content for token in children)
    assert (
        "".join(t.content for t in MarkdownIt("commonmark").parseInline(markdown)[0].children)
        == shown
    )


def test_an_address_in_a_pdf_opens_and_list_items_stand_close_together(tmp_path):
    from alysis_code.documents.__main__ import _story

    path = tmp_path / "a.pdf"
    write, verify = _document({"text": "| Site |\n| --- |\n| https://example.com/a |"}, ".pdf")
    write(path)
    verify(path)
    assert b"/URI (https://example.com/a)" in path.read_bytes()

    def gaps(markdown):
        return [part.style.spaceAfter for part in _story(markdown) if hasattr(part, "style")]

    assert max(gaps("- ένα\n- δύο")) < min(gaps("- ένα\n\n- δύο"))
