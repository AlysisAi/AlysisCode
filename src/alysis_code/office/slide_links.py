"""Read PowerPoint's explicit hyperlink actions without running or following them."""

from functools import partial
from itertools import groupby

from .source_links import source_url

A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
HYPERLINK = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"


def click_url(link, part) -> str | None:
    if link is None or link.get("action"):
        return None
    rid = link.get(R + "id")
    if not rid or rid not in part.rels:
        return None
    rel = part.rels[rid]
    if rel.reltype == HYPERLINK and rel.is_external:
        return source_url(rel.target_ref)
    return None


def run_url(node, part) -> str | None:
    return click_url(node.find(A + "rPr/" + A + "hlinkClick"), part)


def shape_url(shape) -> str | None:
    # Non-visual properties can name a click action for the entire shape.
    links = shape._element.xpath("./*/p:cNvPr/a:hlinkClick")
    return click_url(links[0], shape.part) if links else None


def annotated_frame(frame) -> str:
    lines = []
    link_characters = 0
    for paragraph in frame.paragraphs:
        chunks = []
        groups = groupby(paragraph._p.content_children, key=partial(run_url, part=paragraph.part))
        for url, nodes in groups:
            label = "".join(node.text for node in nodes)
            chunks.append(label)
            if url and label.strip() and label.strip() != url:
                link_characters += len(url)
                if link_characters > 1_000_000:
                    raise ValueError("PowerPoint text frame exceeds the source URL character limit")
                chunks.append(f" ({url})")
        lines.append("".join(chunks))
    return "\n".join(lines)
