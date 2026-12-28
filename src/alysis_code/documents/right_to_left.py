"""Hebrew, Arabic and other right-to-left text of a PDF page, in the order it is read.

A PDF stores where each letter is drawn, not the order of reading, and PDFium returns a line's
words from left to right as drawn; for a right-to-left line that is backwards, and for some
fonts the letters inside a word are too. Here such a line is put in the order it is drawn, from
the letters' own positions, and then turned into reading order the way the Unicode bidirectional
algorithm lays it out, backwards: words run from the right, while numbers and left-to-right
phrases inside them keep their own order.

A left-to-right line needs less: PDFium gives it in the order its parts were drawn, which is not
the order they stand in when a program draws the words one font lacks after all the others.
"""

from __future__ import annotations

import itertools
import re
import unicodedata

# A number is drawn whole with the separators in it (C: the marks of 1,000.50 and 24/12). European
# digits (E) also keep a sign beside them (T) and between them (S). Arabic-Indic digits (A) don't,
# and neither do European ones after an Arabic letter: 2020-2024 is drawn there as 2024-2020.
_PIECE = re.compile(r"T*E+(?:[CST]E+)*T*|A+(?:CA+)*|.")
# PDFium's stand-in for a hyphen that ends a line, where it also leaves out the line break.
LINE_END_HYPHEN = "\ufffe"
_PAIRS = ("()", "[]", "{}", "«»")


def _direction(char: str) -> str:
    kind = unicodedata.bidirectional(char)
    if kind in ("R", "AL"):
        return "R"
    if kind in ("EN", "AN"):
        return kind[0]
    if kind == "L":
        return "L"
    return {"CS": "C", "ES": "S", "ET": "T"}.get(kind, " ")


def has_right_to_left(text: str) -> bool:
    return any(char > "\u0590" and _direction(char) == "R" for char in text)


def _pieces(drawn: list[str]) -> list[tuple[str, str]]:
    """The line as drawn, in pieces that stay whole: a number with its separators and signs."""
    kinds = [_direction(cluster[0]) for cluster in drawn]
    # The letter that a number follows is drawn to its right, unless it belongs to a
    # left-to-right word just before it.
    follows_word, last = [], " "
    for kind in kinds:  # a number right after a left-to-right word, as in "Windows 11"
        last = kind if kind in "RL" else last
        follows_word.append(last == "L")
    after_arabic = False
    for index in range(len(kinds) - 1, -1, -1):
        if kinds[index] in "RL":
            after_arabic = unicodedata.bidirectional(drawn[index][0]) == "AL"
        elif kinds[index] == "E" and after_arabic and not follows_word[index]:
            kinds[index] = "A"
    pieces = []
    for match in _PIECE.finditer("".join(kinds).replace(" ", "O")):
        kind = "N" if "E" in match[0] or "A" in match[0] else match[0]
        text = "".join(drawn[match.start() : match.end()])
        pieces.append((kind if kind in "RLN" else " ", text))
    return pieces


def reading_order(drawn: list[str], from_right: bool = True) -> str:
    """The text of one line whose characters (each with its marks) are given left to right.

    A line that starts and ends in one direction runs that way; between two, ``from_right``
    says which.
    """
    pieces = _pieces(drawn)
    letters = [kind for kind, _ in pieces if kind in "RL"]
    if not letters:
        return "".join(drawn)
    if letters[0] == letters[-1]:
        from_right = letters[0] == "R"
    line, inner = ("R", "L") if from_right else ("L", "R")
    if from_right:
        pieces.reverse()
    out: list[str] = []
    passed: list[str] = []
    index = 0
    while index < len(pieces):
        kind, text = pieces[index]
        if kind != inner:
            out.append(text)
            passed.append(kind)
            index += 1
            continue
        # A phrase in the other direction runs to its last word, over the spaces and numbers in
        # it, and its own order is the opposite of the line's.
        end = index
        for ahead in range(index, len(pieces)):
            if pieces[ahead][0] == line:
                break
            if pieces[ahead][0] == inner:
                end = ahead
        start = len(out)
        # Numbers just after a left-to-right word belong to it ("Windows 11"). They are drawn to
        # the word's right, so in a right-to-left line they have been passed already.
        for back in range(len(out) - 1, -1, -1) if from_right else ():
            if passed[back] == "N":
                start = back
            elif passed[back] != " ":
                break
        phrase = out[start:] + [text for _, text in pieces[index : end + 1]]
        out[start:] = reversed(phrase)
        passed[start:] = [inner] * len(phrase)
        index = end + 1
    return _brackets(re.sub(" +", " ", "".join(out)))


def _brackets(text: str) -> str:
    """Brackets are drawn mirrored in right-to-left text, and PDFium turns only some of them
    back. When a line's brackets don't pair up as they stand, they open and close in turn."""
    for opening, closing in _PAIRS:
        depth, paired = 0, True
        for char in text:
            depth += (char == opening) - (char == closing)
            paired &= depth >= 0
        count = text.count(opening) + text.count(closing)
        if (paired and depth == 0) or count % 2:
            continue
        turn = iter((opening, closing) * (count // 2))
        text = "".join(next(turn) if char in (opening, closing) else char for char in text)
    return text


def page_lines(textpage, text: str, area, rotation: int) -> str:
    """PDFium's text for a page (its visible ``area``) with every line in reading order."""
    if len(text) != textpage.count_chars():
        return text  # positions can't be matched to characters
    kinds = [_direction(char) for char in text]
    page_from_right = kinds.count("R") >= kinds.count("L")
    page_start, page_end = _span(area, rotation)
    lines, start = [], 0
    for line in text.split("\r\n"):
        ordered = None
        if has_right_to_left(line):
            boxes = [textpage.get_charbox(start + index) for index in range(len(line))]
            spans = [_span(box, rotation) for box in boxes]
            solid = [box for box, char in zip(boxes, line, strict=True) if not char.isspace()]
            width = max(box[2] for box in solid) - min(box[0] for box in solid)
            height = max(box[3] for box in solid) - min(box[1] for box in solid)
            # Text drawn sideways has no left and right here, so it stays as it is.
            if len(solid) < 3 or (height > width) == (rotation in (90, 270)):
                # A paragraph starts at its own side of the page; one in the middle runs as
                # most of the page does.
                before = min(_span(box, rotation)[0] for box in solid) - page_start
                after = page_end - max(_span(box, rotation)[1] for box in solid)
                aside = abs(before - after) > (page_end - page_start) / 10
                ordered = _line(line, spans, after < before if aside else page_from_right)
        elif len(line) > 1:
            ordered, at = "", start
            for row in re.split(f"(?<={LINE_END_HYPHEN})", line):
                boxes = [textpage.get_charbox(at + index) for index in range(len(row))]
                placed = _in_place(row, boxes, rotation) or row
                # Only at its end does the hyphen stand for the line break.
                ordered += (
                    row if row.endswith(LINE_END_HYPHEN) and placed[-1] != row[-1] else placed
                )
                at += len(row)
        lines.append(line if ordered is None else ordered)
        start += len(line) + 2
    return "\r\n".join(lines)


def _in_place(line: str, boxes: list, rotation: int) -> str | None:
    """A left-to-right line with its words where they stand on the page, from left to right.

    ``None`` when that is how it is, or when its words don't stand side by side in one row.
    """
    spans = [_span(box, rotation) for box in boxes]
    solid = [index for index, char in enumerate(line) if not char.isspace()]
    back = sum(spans[other][1] <= spans[one][0] for one, other in itertools.pairwise(solid))
    if not back or back > len(solid) / 2:
        return None  # nothing stands to the left of what came before, or it is drawn upside down
    rows = {index: _span(boxes[index], (rotation + 90) % 360) for index in solid}
    height = max(top - bottom for bottom, top in rows.values())
    # PDFium puts a space where a word ends, so letters without one between them belong together.
    # A mark such as an accent can stand on the letter before.
    words = [[solid[0]]]
    for one, other in itertools.pairwise(solid):
        step = spans[other][0] - spans[one][1]
        if other == one + 1 and spans[one][0] < spans[other][1] and step < height:
            words[-1].append(other)
        else:
            words.append([other])
    words.sort(key=lambda word: spans[word[0]][0])
    drawn_spaces = [
        sum(span) / 2
        for char, span in zip(line, spans, strict=True)
        if char.isspace() and span[1] > span[0]
    ]
    out = ""
    for one, other in itertools.pairwise([None, *words]):
        if one:
            end = max(spans[index][1] for index in one)
            begin = spans[other[0]][0]
            level = min(max(rows[index][1] for index in word) for word in (one, other)) - max(
                min(rows[index][0] for index in word) for word in (one, other)
            )
            if begin < end - height / 4 or level < -height / 2:
                return None
            if (
                begin - end > height / 6
                or (other[0] - one[-1] > 1 and line[one[-1] + 1 : other[0]].isspace())
                or any(end <= middle <= begin for middle in drawn_spaces)
            ):
                out += " "
        out += "".join(line[index] for index in other)
    return out


def _span(box, rotation: int) -> tuple[float, float]:
    """Where a box starts and ends from left to right, as the page is shown."""
    left, bottom, right, top = box
    if rotation in (90, 270):
        left, right = bottom, top
    return (-right, -left) if rotation in (180, 270) else (left, right)


def _line(line: str, spans: list[tuple[float, float]], from_right: bool) -> str:
    words: list[list[float]] = [[]]
    placed: list[tuple[float, int, str]] = []
    marks: list[tuple[float, str]] = []
    gaps: list[tuple[int, int]] = []
    for index, (char, (begin, end)) in enumerate(zip(line, spans, strict=True)):
        middle = (begin + end) / 2
        if char.isspace():
            if end > begin:
                placed.append((middle, index, " "))
            else:
                gaps.append((index, len(words)))  # PDFium's own space, drawn nowhere
            words.append([])
            continue
        words[-1].append(middle)
        if unicodedata.category(char) == "Mn":
            marks.append((middle, char))
        else:
            placed.append((middle, index, char))
    for index, after in gaps:
        if words[after - 1] and words[after]:
            one, other = sorted((words[after - 1], words[after]), key=min)
            placed.append(((max(one) + min(other)) / 2, index, " "))
    letters = [item for item in placed if item[2] != " "]
    if not letters:
        return line
    clusters = {index: char for _, index, char in placed}
    for middle, mark in marks:
        clusters[min(letters, key=lambda item: abs(item[0] - middle))[1]] += mark
    return reading_order([clusters[index] for _, index, _ in sorted(placed)], from_right)
