from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from _test_shards import assign_shards, parse_shard

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(("value", "expected"), [("1/2", (1, 2)), ("2/2", (2, 2)), ("3/7", (3, 7))])
def test_parse_shard_reads_k_of_n(value: str, expected: tuple[int, int]) -> None:
    assert parse_shard(value) == expected


@pytest.mark.parametrize("value", ["", "2", "0/2", "3/2", "1/0", "a/2", "1/2/3", "-1/2"])
def test_parse_shard_rejects_anything_but_k_of_n(value: str) -> None:
    with pytest.raises(ValueError):
        parse_shard(value)


def _tests(counts: dict[str, int]) -> list[str]:
    return [path for path, count in counts.items() for _ in range(count)]


def test_every_file_lands_in_exactly_one_shard_and_the_shards_are_balanced() -> None:
    counts = {f"tests/test_{number:03}.py": (number * 37) % 50 + 1 for number in range(300)}
    for shard_count in (1, 2, 3, 5):
        shards = assign_shards(_tests(counts), shard_count)
        assert shards.keys() == counts.keys()
        assert set(shards.values()) == set(range(1, shard_count + 1))
        sizes = [
            sum(count for path, count in counts.items() if shards[path] == shard)
            for shard in range(1, shard_count + 1)
        ]
        # No shard is ahead of another by more than one file's worth of tests.
        assert max(sizes) - min(sizes) <= max(counts.values())


def test_the_split_does_not_depend_on_collection_order() -> None:
    counts = {
        "tests/test_a.py": 5,
        "tests/test_b.py": 5,
        "tests/test_c.py": 3,
        "tests/test_d.py": 1,
    }
    forward = assign_shards(_tests(counts), 2)
    assert assign_shards(list(reversed(_tests(counts))), 2) == forward
    assert forward == {
        "tests/test_a.py": 1,
        "tests/test_b.py": 2,
        "tests/test_c.py": 1,
        "tests/test_d.py": 2,
    }


def _collected(*arguments: str) -> list[str]:
    files = [
        "tests/test_ci_test_shards.py",
        "tests/test_completed_release_ci.py",
        "tests/test_docs_alignment.py",
    ]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        + [*arguments, *files],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [line for line in result.stdout.splitlines() if "::" in line]


def test_shards_of_a_real_collection_run_every_test_once_and_never_split_a_file() -> None:
    everything = _collected()
    first, second = _collected("--test-shard=1/2"), _collected("--test-shard=2/2")
    assert first and second
    assert sorted(first + second) == sorted(everything)
    files = {path.split("::")[0] for path in first}
    assert files.isdisjoint(path.split("::")[0] for path in second)


def test_an_impossible_shard_stops_pytest_before_it_runs_anything() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        + ["--test-shard=3/2"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert "--test-shard: shard 3 is not between 1 and 2" in result.stderr
