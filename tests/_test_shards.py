"""Split the suite into shards that CI runs side by side; each test file runs in exactly one."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable


def parse_shard(value: str) -> tuple[int, int]:
    """Read ``K/N``: shard K of N, counted from 1."""
    index_text, separator, count_text = value.strip().partition("/")
    if not separator or not index_text.isdigit() or not count_text.isdigit():
        raise ValueError(f"expected K/N, such as 1/2, not {value!r}")
    index, count = int(index_text), int(count_text)
    if not 1 <= index <= count:
        raise ValueError(f"shard {index} is not between 1 and {count}")
    return index, count


def assign_shards(test_files: Iterable[str], count: int) -> dict[str, int]:
    """Give every test file one shard, from 1, with about as many tests in each shard.

    ``test_files`` names the file of each collected test, once per test. A file is never
    split, so its module fixtures stay in one process. The files with the most tests go
    first, each to the shard with the fewest tests so far; ties go by path and then to the
    lower shard, so every shard of one checkout computes the same split.
    """
    if count < 1:
        raise ValueError("a suite needs at least one shard")
    tests_per_file = Counter(test_files)
    tests_per_shard = [0] * count
    shards: dict[str, int] = {}
    for path in sorted(tests_per_file, key=lambda path: (-tests_per_file[path], path)):
        shard = tests_per_shard.index(min(tests_per_shard))
        shards[path] = shard + 1
        tests_per_shard[shard] += tests_per_file[path]
    return shards
