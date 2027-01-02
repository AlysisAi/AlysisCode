from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
import unicodedata
from pathlib import Path

import pytest
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import to_formatted_text

from alysis_code.cli_impl.chat_slash_completer import ChatSlashCompleter
from alysis_code.cli_impl.file_mention_completer import (
    ChatComposerCompleter,
    FileMentionCompleter,
    mention_at_cursor,
    quote_reference,
)
from alysis_code.cli_impl.workspace_file_index import (
    LONGER_SCAN_SECONDS,
    FileIndexSnapshot,
    WorkspaceFileIndex,
    scan_workspace,
)


class StaticIndex:
    def __init__(self, *paths, truncated=False):
        self.snapshot = FileIndexSnapshot(paths, truncated=truncated)

    def cached(self, root):
        return self.snapshot

    async def ready(self, root):
        return self.snapshot


def completions(text, *paths, cursor=None):
    completer = FileMentionCompleter(workdir_provider=lambda: Path.cwd(), index=StaticIndex(*paths))
    document = Document(text, cursor_position=cursor)
    return document, list(completer.get_completions(document, None))


@pytest.mark.parametrize("text", ["@src", "explain @src", "compare @docs/a.md with @src"])
def test_start_middle_multiple_mentions(text):
    document, items = completions(text, "src/main.py", "docs/a.md")
    assert [c.text for c in items] == ["@src/main.py"]
    buffer = Buffer(document=document)
    buffer.apply_completion(items[0])
    assert buffer.text == text[:-4] + "@src/main.py"


@pytest.mark.parametrize(
    "text", ["hi@example.com", r"explain \@src", "@src prose", "@../secret", "@/etc"]
)
def test_prose_emails_escaped_and_external_paths_are_not_mentions(text):
    assert mention_at_cursor(text, len(text)) is None


@pytest.mark.parametrize(
    "path", ["docs/hello world.md", "δοκιμή/σχέδιο.md", 'docs/a"b.md', "docs/a\\b.md"]
)
def test_quoting_unicode_spaces_and_escapes(path):
    document, items = completions("explain @", path)
    buffer = Buffer(document=document)
    buffer.apply_completion(items[0])
    reference = buffer.text.removeprefix("explain @")
    assert (json.loads(reference) if reference.startswith('"') else reference) == path


def test_incomplete_quoted_path():
    _, items = completions('explain @"docs/hello w', "docs/hello world.md")
    assert items[0].text == '@"docs/hello world.md"'


@pytest.mark.parametrize(
    "draft,cursor,path,expected",
    [
        ("explain @src then @docs", 12, "src/main.py", "explain @src/main.py then @docs"),
        ("explain @sr/main.py then @docs", 11, "src/main.py", "explain @src/main.py then @docs"),
        (
            'read @"docs/he world.md" then @src',
            14,
            "docs/hello world.md",
            'read @"docs/hello world.md" then @src',
        ),
    ],
)
def test_edit_earlier_mention_preserves_every_character_after_cursor(draft, cursor, path, expected):
    document, items = completions(draft, path, cursor=cursor)
    assert items
    buffer = Buffer(document=document)
    buffer.apply_completion(items[0])
    assert buffer.text == expected
    assert buffer.text.endswith(draft[cursor:])


def test_incompatible_suffix_is_not_duplicated_or_removed():
    _, items = completions("@src/wrong.py afterwards", "src/main.py", cursor=4)
    assert items == []


def test_visible_result_limits():
    completer = FileMentionCompleter(
        workdir_provider=Path.cwd, index=StaticIndex("a", "b", "c"), max_results=2
    )
    items = list(completer.get_completions(Document("@"), None))
    assert len(items) == 2
    assert "results limited" in "".join(t for _, t in to_formatted_text(items[0].display_meta))


def test_composite_preserves_slash_and_dollar_skill_completion():
    delegate = ChatSlashCompleter(skill_names_provider=lambda: ["demo"])
    composite = ChatComposerCompleter(
        delegate, workdir_provider=Path.cwd, index=StaticIndex("src/a.py")
    )
    for text in ["/co", "$de", "/skill de"]:
        document = Document(text)
        assert list(composite.get_completions(document, None)) == list(
            delegate.get_completions(document, None)
        )
    assert list(composite.get_completions(Document("ask @src"), None))[0].text == "@src/a.py"


def test_first_async_request_awaits_scan_and_synchronous_requests_never_scan_inline(tmp_path):
    started, release = threading.Event(), threading.Event()
    calls = []
    main_thread = threading.get_ident()

    def scanner(root, **kwargs):
        calls.append(threading.get_ident())
        started.set()
        assert release.wait(5)
        return FileIndexSnapshot(("src/a.py",))

    index = WorkspaceFileIndex(scanner=scanner)
    try:
        for _ in range(100):
            assert index.cached(tmp_path).paths == ()
        assert started.wait(5)
        assert calls == [calls[0]] and calls[0] != main_thread
        release.set()
        completer = FileMentionCompleter(workdir_provider=lambda: tmp_path, index=index)

        async def collect():
            return [c.text async for c in completer.get_completions_async(Document("@src"), None)]

        assert asyncio.run(collect()) == ["@src/a.py"]
        assert len(calls) == 1
    finally:
        release.set()
        index.close()


def test_root_switch_and_invalidation_cannot_reuse_previous_paths(tmp_path):
    calls = []

    def scanner(root, **kwargs):
        calls.append(root)
        return FileIndexSnapshot((root.name + ".txt",))

    index = WorkspaceFileIndex(scanner=scanner)
    try:
        assert asyncio.run(index.ready(tmp_path / "one")).paths == ("one.txt",)
        assert asyncio.run(index.ready(tmp_path / "two")).paths == ("two.txt",)
        index.invalidate()
        asyncio.run(index.ready(tmp_path / "two"))
        assert len(calls) == 3
    finally:
        index.close()


def test_expiration_refreshes_deleted_and_new_files(tmp_path, monkeypatch):
    import alysis_code.cli_impl.workspace_file_index as module

    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    contents = ["old.py"]
    index = WorkspaceFileIndex(scanner=lambda root, **kwargs: FileIndexSnapshot(tuple(contents)))
    try:
        assert asyncio.run(index.ready(tmp_path)).paths == ("old.py",)
        contents[:] = ["new.py"]
        clock[0] += 6
        assert asyncio.run(index.ready(tmp_path)).paths == ("new.py",)
    finally:
        index.close()


@pytest.mark.parametrize("found_first", [(), ("αρχή.txt",)])
def test_a_look_that_ran_out_of_time_is_repeated_before_nothing_is_shown(tmp_path, found_first):
    limits = []

    def scanner(root, *, cancelled, max_seconds=None):
        limits.append(max_seconds)
        if max_seconds is None:
            return FileIndexSnapshot(found_first, truncated=True, out_of_time=True)
        return FileIndexSnapshot((*found_first, "έγγραφα/σχέδιο.md"))

    index = WorkspaceFileIndex(scanner=scanner)
    completer = FileMentionCompleter(workdir_provider=lambda: tmp_path, index=index)

    async def collect(text):
        return [c.text async for c in completer.get_completions_async(Document(text), None)]

    try:
        if found_first:
            assert asyncio.run(collect("@αρχ")) == ["@αρχή.txt"]
            assert limits == [None]
        assert asyncio.run(collect("@έγγ")) == ["@έγγραφα/σχέδιο.md"]
        assert limits == [None, LONGER_SCAN_SECONDS]
    finally:
        index.close()


def test_the_longer_look_happens_once_for_all_that_is_typed_meanwhile(tmp_path):
    calls = []

    def scanner(root, **kwargs):
        calls.append(kwargs.get("max_seconds"))
        return FileIndexSnapshot(truncated=True, out_of_time=True)

    index = WorkspaceFileIndex(scanner=scanner)
    completer = FileMentionCompleter(workdir_provider=lambda: tmp_path, index=index)

    async def collect(text):
        return [c.text async for c in completer.get_completions_async(Document(text), None)]

    try:
        for text in ("@s", "@sr", "@src"):
            assert asyncio.run(collect(text)) == []
        assert calls == [None, LONGER_SCAN_SECONDS]
    finally:
        index.close()


@pytest.mark.parametrize("enough", [True, False])
def test_a_folder_that_needed_the_longer_look_gets_that_time_from_the_start(
    tmp_path, monkeypatch, enough
):
    import alysis_code.cli_impl.workspace_file_index as module

    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    limits = []

    def scanner(root, *, cancelled, max_seconds=None):
        limits.append((root.name, max_seconds))
        if max_seconds is None or not enough:
            return FileIndexSnapshot(truncated=True, out_of_time=True)
        return FileIndexSnapshot(("σχέδιο.md",))

    index = WorkspaceFileIndex(scanner=scanner)
    try:
        first = asyncio.run(index.ready(tmp_path / "a"))
        asyncio.run(index.ready(tmp_path / "a", after=first))
        clock[0] += 6
        asyncio.run(index.ready(tmp_path / "a"))
        asyncio.run(index.ready(tmp_path / "b"))
        assert limits == [
            ("a", None),
            ("a", LONGER_SCAN_SECONDS),
            ("a", LONGER_SCAN_SECONDS if enough else None),
            ("b", None),
        ]
    finally:
        index.close()


def test_a_scan_that_needs_many_looks_is_waited_for_once(tmp_path):
    """On a busy computer every look started anew, and a file far down never came."""
    names = ("αρχή.txt", "src/", "src/ä.py", "έγγραφα/", "έγγραφα/σχέδιο.md")
    resumed = []

    def scanner(root, *, cancelled, max_seconds=None, resume=0):
        resumed.append(resume)
        upto = resume + 1
        return FileIndexSnapshot(
            names[:upto],
            truncated=upto < len(names),
            out_of_time=upto < len(names),
            progress=upto,
            rest=upto,
        )

    index = WorkspaceFileIndex(scanner=scanner)
    completer = FileMentionCompleter(workdir_provider=lambda: tmp_path, index=index)

    async def collect(text):
        return [c.text async for c in completer.get_completions_async(Document(text), None)]

    try:
        assert asyncio.run(collect("@src/ä")) == ["@src/ä.py"]
        assert resumed == [0, 1, 2]
        assert asyncio.run(collect("@έγγραφα/σ")) == ["@έγγραφα/σχέδιο.md"]
        assert asyncio.run(collect("@λείπει")) == []
        assert resumed == [0, 1, 2, 3, 4]
        assert completer.note(Document("@λείπει")) == ""
    finally:
        index.close()


def test_an_unfinished_scan_goes_on_after_a_pause_but_not_after_a_long_one(tmp_path, monkeypatch):
    import alysis_code.cli_impl.workspace_file_index as module

    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    names = ("αρχή.txt", "έγγραφα/", "έγγραφα/σχέδιο.md")
    resumed = []

    def scanner(root, *, cancelled, max_seconds=None, resume=0):
        resumed.append(resume)
        upto = resume + 1
        more = upto if upto < len(names) else None
        return FileIndexSnapshot(names[:upto], out_of_time=bool(more), progress=upto, rest=more)

    index = WorkspaceFileIndex(scanner=scanner)
    completer = FileMentionCompleter(workdir_provider=lambda: tmp_path, index=index)

    async def collect(text):
        return [c.text async for c in completer.get_completions_async(Document(text), None)]

    try:
        assert asyncio.run(collect("@αρ")) == ["@αρχή.txt"]
        clock[0] += 60
        assert asyncio.run(collect("@έγγραφα/σ")) == ["@έγγραφα/σχέδιο.md"]
        assert resumed == [0, 1, 2]
        clock[0] += 6
        assert asyncio.run(collect("@αρ")) == ["@αρχή.txt"]
        clock[0] += 600
        assert asyncio.run(collect("@αρ")) == ["@αρχή.txt"]
        assert resumed == [0, 1, 2, 0, 0]
    finally:
        index.close()


def test_what_is_found_is_offered_while_the_scan_goes_on(tmp_path):
    release = threading.Event()

    def scanner(root, *, cancelled, max_seconds=None, resume=None):
        if resume is None:
            return FileIndexSnapshot(("οδηγός.md",), out_of_time=True, progress=1, rest=1)
        assert release.wait(10)
        return FileIndexSnapshot(("οδηγός.md", "src/tief/c.ts"), progress=2)

    index = WorkspaceFileIndex(scanner=scanner)
    completer = FileMentionCompleter(workdir_provider=lambda: tmp_path, index=index)

    async def collect(text):
        return [c.text async for c in completer.get_completions_async(Document(text), None)]

    async def scenario():
        deep = asyncio.ensure_future(collect("@src"))
        while not completer.note(Document("@src")):
            await asyncio.sleep(0.01)
        assert "looking" in completer.note(Document("@src"))
        assert await collect("@οδ") == ["@οδηγός.md"]
        assert index.cached(tmp_path).paths == ("οδηγός.md",)
        assert not deep.done()
        release.set()
        assert await deep == ["@src/tief/c.ts"]
        assert completer.note(Document("@src")) == ""

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        index.close()


@pytest.mark.parametrize("why", ["truncated", "unavailable"])
def test_an_empty_list_says_when_not_every_file_could_be_listed(tmp_path, why):
    index = WorkspaceFileIndex(scanner=lambda root, **kwargs: FileIndexSnapshot(**{why: True}))
    completer = FileMentionCompleter(workdir_provider=lambda: tmp_path, index=index)

    async def collect(text):
        return [c.text async for c in completer.get_completions_async(Document(text), None)]

    try:
        assert asyncio.run(collect("@σχέδιο")) == []
        assert "not every file" in completer.note(Document("@σχέδιο"))
        assert completer.note(Document("@σχέδι")) == ""
    finally:
        index.close()


@pytest.mark.skipif(shutil.which("git") is None, reason="Git ignore matcher unavailable")
@pytest.mark.parametrize("repository", [False, True])
def test_a_scan_goes_on_where_it_ran_out_of_time(tmp_path, monkeypatch, repository):
    import alysis_code.cli_impl.workspace_file_index as module

    for folder, count in (("flach", 90), ("dist", 30), ("α/β/γ", 5), ("ignored", 5)):
        (tmp_path / folder).mkdir(parents=True)
        for number in range(count):
            (tmp_path / folder / f"{number}.txt").touch()
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    if repository:
        subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    whole = scan_workspace(tmp_path, max_seconds=60)
    assert not whole.truncated and "α/β/γ/4.txt" in whole.paths
    assert ("dist/29.txt" in whole.paths) is repository

    # A computer so slow that a look ends after 25 glances at the clock.
    clock = [0.0]
    real = module.run_capture

    def monotonic():
        clock[0] += 1
        return clock[0]

    monkeypatch.setattr(module.time, "monotonic", monotonic)
    monkeypatch.setattr(
        module,
        "run_capture",
        lambda args, *, limit, **kwargs: real(
            args, limit=module.PatientLimit(quiet_s=60, longest_s=60), **kwargs
        ),
    )
    looks = [scan_workspace(tmp_path, max_seconds=25)]
    while looks[-1].out_of_time and len(looks) < 50:
        looks.append(scan_workspace(tmp_path, max_seconds=25, resume=looks[-1].rest))
        assert looks[-1].progress > looks[-2].progress
    assert 5 < len(looks) < 50
    assert (looks[-1].paths, looks[-1].visited) == (whole.paths, whole.visited)
    assert not looks[-1].truncated


@pytest.mark.skipif(os.name == "nt", reason="the stand-in for Git is a shell script")
def test_closing_ends_a_git_that_does_not_answer(tmp_path, monkeypatch):
    programs = tmp_path / "programs"
    programs.mkdir()
    git = programs / "git"
    git.write_text('#!/bin/sh\necho started >> "$0.log"\nsleep 30\n')
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    index = WorkspaceFileIndex(
        scanner=lambda root, **kwargs: scan_workspace(root, **{**kwargs, "max_seconds": 40})
    )
    index.cached(tmp_path)
    log = programs / "git.log"
    wait_until = time.monotonic() + 10
    while not log.exists() and time.monotonic() < wait_until:
        time.sleep(0.01)
    assert log.exists()
    closed = time.monotonic()
    index.close()
    index._executor.shutdown(wait=True)
    assert time.monotonic() - closed < 5


def test_a_slow_scan_rests_as_long_as_it_took(tmp_path, monkeypatch):
    import alysis_code.cli_impl.workspace_file_index as module

    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    calls = []

    def scanner(root, **kwargs):
        calls.append(clock[0])
        clock[0] += 12
        return FileIndexSnapshot(("a.py",))

    index = WorkspaceFileIndex(scanner=scanner)
    try:
        asyncio.run(index.ready(tmp_path))
        clock[0] += 11
        asyncio.run(index.ready(tmp_path))
        assert len(calls) == 1
        clock[0] += 2
        asyncio.run(index.ready(tmp_path))
        assert len(calls) == 2
    finally:
        index.close()


@pytest.mark.skipif(shutil.which("git") is None, reason="Git ignore matcher unavailable")
def test_a_scan_says_whether_time_or_the_number_of_entries_ended_it(tmp_path):
    for number in range(4):
        (tmp_path / f"{number}.txt").write_text("x")
    too_slow = scan_workspace(tmp_path, max_seconds=0)
    assert too_slow.truncated and too_slow.out_of_time
    too_many = scan_workspace(tmp_path, max_entries=2, max_seconds=60)
    assert too_many.truncated and not too_many.out_of_time


def test_workspace_switch_discards_in_flight_old_scan(tmp_path):
    started, release = threading.Event(), threading.Event()

    def scanner(root, **kwargs):
        if root.name == "old":
            started.set()
            assert release.wait(5)
        return FileIndexSnapshot((root.name + ".py",))

    index = WorkspaceFileIndex(scanner=scanner)
    try:
        assert index.cached(tmp_path / "old").paths == ()
        assert started.wait(5)
        assert index.cached(tmp_path / "new").paths == ()
        release.set()
        assert asyncio.run(index.ready(tmp_path / "new")).paths == ("new.py",)
    finally:
        release.set()
        index.close()


@pytest.mark.skipif(shutil.which("git") is None, reason="Git ignore matcher unavailable")
@pytest.mark.parametrize("repository", [False, True])
def test_scan_honors_nested_ignore_negation_and_generated_trees(tmp_path, repository):
    if repository:
        subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("*.secret\nignored/\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / ".gitignore").write_text("*.txt\n!keep.txt\n", encoding="utf-8")
    for name in ["src/drop.txt", "src/keep.txt", "src/code.py", "password.secret"]:
        (tmp_path / name).write_text("test", encoding="utf-8")
    for name in ["ignored", "node_modules", ".venv"]:
        (tmp_path / name).mkdir()
        (tmp_path / name / "secret.py").write_text("test", encoding="utf-8")
    snapshot = scan_workspace(tmp_path)
    assert not snapshot.unavailable
    assert "src/keep.txt" in snapshot.paths
    assert "src/code.py" in snapshot.paths
    assert "src/drop.txt" not in snapshot.paths
    assert "password.secret" not in snapshot.paths
    assert not any("secret.py" in p for p in snapshot.paths)


@pytest.mark.skipif(shutil.which("git") is None, reason="Git ignore matcher unavailable")
def test_a_folder_named_like_output_is_listed_when_it_is_the_projects_own(tmp_path, monkeypatch):
    import alysis_code.cli_impl.workspace_file_index as module

    def fill(folder, count):
        (tmp_path / folder).mkdir(parents=True)
        for number in range(count):
            (tmp_path / folder / f"{number}.txt").touch()

    tracked = ["εφαρμογή/build", "Projekt/dist", "coverage"]
    for folder in [*tracked, "other/build", "ignored/dist", "node_modules"]:
        fill(folder, 21)
    fill("notes/build/βήματα", 2)
    fill("small/coverage", 2)
    (tmp_path / "ignored" / ".gitignore").write_text("dist\n", encoding="utf-8")

    def listed(root=tmp_path):
        snapshot = scan_workspace(root, max_seconds=60)
        assert not snapshot.unavailable
        return {path for path in snapshot.paths if path.endswith("/")}, snapshot

    few = {"notes/build/", "notes/build/βήματα/"}
    others = {f"{name}/" for name in ("εφαρμογή", "Projekt", "other", "ignored", "notes", "small")}
    assert listed()[0] == few | others  # No repository: nobody can say what is tracked.

    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    add = ["git", "-C", str(tmp_path), "add", "--force", "εφαρμογή/build/3.txt", "Projekt/dist"]
    subprocess.run([*add, "coverage/2.txt", "node_modules"], check=True)
    commands = []
    real = module.run_capture

    def run_capture(args, **kwargs):
        commands.append(args)
        return real(args, **kwargs)

    monkeypatch.setattr(module, "run_capture", run_capture)
    folders, snapshot = listed()
    assert folders == few | others | {f"{folder}/" for folder in tracked}
    # All of it, as in any other folder: also the file made a moment ago.
    assert {"εφαρμογή/build/20.txt", "coverage/0.txt"} <= set(snapshot.paths)
    assert not snapshot.truncated
    assert sum("ls-files" in args for args in commands) == 1
    assert listed(tmp_path / "εφαρμογή")[0] == {"build/"}

    def failing(args, **kwargs):
        if "ls-files" in args:
            return subprocess.CompletedProcess(args, 128, b"", b"")
        return real(args, **kwargs)

    monkeypatch.setattr(module, "run_capture", failing)
    folders, snapshot = listed()
    assert folders == few | others and snapshot.truncated


@pytest.mark.skipif(shutil.which("git") is None, reason="Git ignore matcher unavailable")
def test_a_tracked_output_folder_costs_no_other_file_its_place(tmp_path, monkeypatch):
    import alysis_code.cli_impl.workspace_file_index as module

    (tmp_path / "dist" / "τμήματα").mkdir(parents=True)
    for number in range(60):
        (tmp_path / "dist" / "τμήματα" / f"{number}.js").touch()
    deep = "src/ä/β/σχέδιο.ts"
    (tmp_path / deep).parent.mkdir(parents=True)
    (tmp_path / deep).touch()
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)

    snapshot = scan_workspace(tmp_path, max_entries=20, max_seconds=60)
    assert deep in snapshot.paths and snapshot.truncated
    assert "dist/" in snapshot.paths and len(snapshot.paths) <= 20

    # What is found stays, too, when Git takes too long to say what it tracks.
    real = module.run_capture

    def slow(args, **kwargs):
        if "ls-files" in args:
            raise subprocess.TimeoutExpired(args, 1)
        return real(args, **kwargs)

    monkeypatch.setattr(module, "run_capture", slow)
    snapshot = scan_workspace(tmp_path, max_seconds=60)
    assert deep in snapshot.paths and "dist/" not in snapshot.paths
    assert snapshot.truncated and snapshot.out_of_time


@pytest.mark.skipif(shutil.which("git") is None, reason="Git ignore matcher unavailable")
def test_a_tracked_folder_is_found_when_git_writes_its_name_otherwise(tmp_path):
    """macOS keeps names decomposed where Git composes them; Windows keeps another case."""
    on_disk = unicodedata.normalize("NFD", "προβολές")
    folder = tmp_path / on_disk / "build"
    folder.mkdir(parents=True)
    for number in range(21):
        (folder / f"{number}.txt").touch()
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    blob = subprocess.run(
        ["git", "-C", str(tmp_path), "hash-object", "-w", str(folder / "1.txt")],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    entry = f"100644,{blob},{unicodedata.normalize('NFC', 'Προβολές')}/Build/1.txt"
    subprocess.run(
        ["git", "-C", str(tmp_path), "update-index", "--add", "--cacheinfo", entry], check=True
    )
    assert f"{on_disk}/build/20.txt" in scan_workspace(tmp_path, max_seconds=60).paths


@pytest.mark.skipif(shutil.which("git") is None, reason="Git ignore matcher unavailable")
def test_many_folders_take_one_question_to_git_per_level(tmp_path, monkeypatch):
    import alysis_code.cli_impl.workspace_file_index as module

    for number in range(60):
        folder = tmp_path / f"φάκελος {number}" / "κείμενα"
        folder.mkdir(parents=True)
        (folder / "σχέδιο.md").touch()
    commands = []
    real = module.run_capture

    def run_capture(args, **kwargs):
        commands.append(args)
        return real(args, **kwargs)

    monkeypatch.setattr(module, "run_capture", run_capture)
    snapshot = scan_workspace(tmp_path, max_seconds=60)
    assert len(snapshot.paths) == 180 and not snapshot.truncated
    assert sum("check-ignore" in args for args in commands) == 3


@pytest.mark.skipif(shutil.which("git") is None, reason="Git ignore matcher unavailable")
def test_one_folder_that_cannot_be_read_leaves_the_others(tmp_path, monkeypatch):
    for name in ("ανοιχτός", "κλειστός", "χαμένος"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.txt").touch()
    real = os.scandir

    refused = {
        tmp_path / "κλειστός": PermissionError(13, "Permission denied"),
        tmp_path / "χαμένος": FileNotFoundError(2, "No such file or directory"),
    }

    def scandir(path):
        if path in refused:
            raise refused[path]
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    snapshot = scan_workspace(tmp_path, max_seconds=60)
    assert "ανοιχτός/a.txt" in snapshot.paths
    assert snapshot.truncated and not snapshot.out_of_time and not snapshot.unavailable


def test_scan_has_deterministic_entry_budget(tmp_path):
    for number in range(100):
        (tmp_path / f"file-{number}.txt").touch()
    snapshot = scan_workspace(tmp_path, max_entries=17)
    assert snapshot.visited == 17
    assert len(snapshot.paths) <= 17
    assert snapshot.truncated


def test_scan_excludes_directory_and_file_symlinks(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").touch()
    try:
        (root / "linked-dir").symlink_to(outside, target_is_directory=True)
        (root / "linked-file").symlink_to(outside / "secret")
    except OSError:
        pytest.skip("Creating symlinks requires platform privileges")
    assert scan_workspace(root).paths == ()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction regression")
def test_windows_junction_never_traverses_outside_workspace(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.py").touch()
    junction = root / "linked"
    # All fixture paths are generated by pytest under the unique OS temp root.
    subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "New-Item -ItemType Junction -Path $env:MENTION_LINK -Target $env:MENTION_TARGET | Out-Null",
        ],
        check=True,
        capture_output=True,
        env={**os.environ, "MENTION_LINK": str(junction), "MENTION_TARGET": str(outside)},
    )
    try:
        assert scan_workspace(root).paths == ()
    finally:
        os.rmdir(junction)


def test_quoting_simple_reference():
    assert quote_reference("src/main.py") == "@src/main.py"
