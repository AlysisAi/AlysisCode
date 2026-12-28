"""Which lines two texts share, also when both are long.

``difflib`` compares every line with every equal one and starts again on both sides of what it
found. For a file of 30,000 lines in which the same lines come back again and again, such as
pretty-printed JSON, that takes half a minute. Here only short stretches go to it. Long ones are
first cut at lines that are there equally often on both sides.
"""

from __future__ import annotations

import difflib
from bisect import bisect_left
from collections import Counter
from collections.abc import Sequence

# Up to this many pairs of lines ``difflib`` answers at once.
_MOST_PAIRS = 100_000
# So it does for two whole texts of some 3,000 lines each, unless too many of the pairs are equal.
_MOST_PAIRS_OF_TEXTS = 10_000_000
_MOST_EQUAL_PAIRS = 1_000_000


class LineMatcher(difflib.SequenceMatcher):
    """A ``SequenceMatcher`` for the lines of two texts that never takes long."""

    def __init__(self, a: Sequence, b: Sequence) -> None:
        super().__init__(None, "", "", autojunk=False)
        self.a, self.b = a, b

    def get_matching_blocks(self) -> list[difflib.Match]:
        if self.matching_blocks is None:
            blocks: list[list[int]] = []
            for i, j, size in _shared(self.a, self.b):
                if blocks and blocks[-1][0] + blocks[-1][2] == i and sum(blocks[-1][1:]) == j:
                    blocks[-1][2] += size
                else:
                    blocks.append([i, j, size])
            blocks.append([len(self.a), len(self.b), 0])
            self.matching_blocks = [difflib.Match(*block) for block in blocks]
        return self.matching_blocks


def unified_diff(old: Sequence[str], new: Sequence[str], *, before: str, after: str) -> list[str]:
    """The lines of ``difflib.unified_diff``, for two lists of lines with their endings."""
    lines: list[str] = []
    for group in LineMatcher(old, new).get_grouped_opcodes():
        if not lines:
            lines += [f"--- {before}\n", f"+++ {after}\n"]
        first, last = group[0], group[-1]
        lines.append(f"@@ -{_range(first[1], last[2])} +{_range(first[3], last[4])} @@\n")
        for tag, i, j, k, m in group:
            if tag == "equal":
                lines += [f" {line}" for line in old[i:j]]
                continue
            lines += [f"-{line}" for line in old[i:j]]
            lines += [f"+{line}" for line in new[k:m]]
    return lines


def _range(start: int, stop: int) -> str:
    size = stop - start
    if size == 1:
        return f"{start + 1}"
    return f"{start + 1 if size else start},{size}"


def _shared(a: Sequence, b: Sequence) -> list[tuple[int, int, int]]:
    found: list[tuple[int, int, int]] = []
    waiting = [(0, len(a), 0, len(b))]
    whole = True
    while waiting:
        a_from, a_to, b_from, b_to = waiting.pop()
        head = a_from
        shift = b_from - a_from
        while head < a_to and head + shift < b_to and a[head] == b[head + shift]:
            head += 1
        if head > a_from:
            found.append((a_from, b_from, head - a_from))
        a_from, b_from = head, head + shift
        tail = a_to
        shift = b_to - a_to
        while tail > a_from and tail + shift > b_from and a[tail - 1] == b[tail + shift - 1]:
            tail -= 1
        if tail < a_to:
            found.append((tail, tail + shift, a_to - tail))
        a_to, b_to = tail, tail + shift
        if a_from == a_to or b_from == b_to:
            continue
        pairs = (a_to - a_from) * (b_to - b_from)
        if pairs <= _MOST_PAIRS or (
            whole
            and pairs <= _MOST_PAIRS_OF_TEXTS
            and _equal_pairs(a[a_from:a_to], b[b_from:b_to]) <= _MOST_EQUAL_PAIRS
        ):
            matcher = difflib.SequenceMatcher(None, a[a_from:a_to], b[b_from:b_to], autojunk=False)
            found += [
                (a_from + i, b_from + j, size)
                for i, j, size in matcher.get_matching_blocks()
                if size
            ]
            continue
        whole = False
        i, j = a_from, b_from
        anchors = _anchors(a, range(a_from, a_to), b, range(b_from, b_to))
        if not anchors:
            # Nothing tells where the texts belong together, so half of one goes with half of
            # the other. A few equal lines can count as changed that way.
            i, j = (a_from + a_to) // 2, (b_from + b_to) // 2
            waiting += [(a_from, i, b_from, j), (i, a_to, j, b_to)]
            continue
        for left, right in anchors:
            found.append((left, right, 1))
            waiting.append((i, left, j, right))
            i, j = left + 1, right + 1
        waiting.append((i, a_to, j, b_to))
    return sorted(found)


def _equal_pairs(a: Sequence, b: Sequence) -> int:
    there = Counter(b)
    return sum(count * there[line] for line, count in Counter(a).items())


def _anchors(a: Sequence, left: range, b: Sequence, right: range) -> list[tuple[int, int]]:
    """Pairs of equal lines that keep their order, from lines both sides hold equally often."""
    here: dict[object, list[int]] = {}
    there: dict[object, list[int]] = {}
    for places, text, numbers in ((here, a, left), (there, b, right)):
        for number in numbers:
            places.setdefault(text[number], []).append(number)
    pairs = sorted(
        pair
        for line, numbers in here.items()
        if len(numbers) == len(there.get(line, ()))
        for pair in zip(numbers, there[line], strict=True)
    )
    # The longest run of pairs in which the second number rises as well.
    ends: list[int] = []
    last: list[int] = []
    before: list[int] = []
    for index, (_, number) in enumerate(pairs):
        place = bisect_left(ends, number)
        before.append(last[place - 1] if place else -1)
        if place == len(ends):
            ends.append(number)
            last.append(index)
        else:
            ends[place], last[place] = number, index
    chosen = []
    index = last[-1] if last else -1
    while index >= 0:
        chosen.append(pairs[index])
        index = before[index]
    return chosen[::-1]
