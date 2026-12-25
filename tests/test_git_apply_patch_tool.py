from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from alysis_code.tools import git as git_module
from alysis_code.tools.git import GitError, git_apply_patch


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_patch_repo(repo: Path) -> Path:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    target = repo / "hello.txt"
    target.write_text("old\n", encoding="utf-8")
    _git(repo, "add", "hello.txt")
    _git(repo, "commit", "-m", "init")
    return target


def test_git_apply_patch_normalizes_crlf_and_applies(tmp_path: Path) -> None:
    target = _init_patch_repo(tmp_path)
    patch = (
        "diff --git a/hello.txt b/hello.txt\n"
        "--- a/hello.txt\n"
        "+++ b/hello.txt\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    ).replace("\n", "\r\n")

    result = git_apply_patch(root=tmp_path, patch=patch)

    assert result["applied"] is True
    assert target.read_text(encoding="utf-8") == "new\n"


def test_git_apply_patch_rejects_patch_without_headers(tmp_path: Path) -> None:
    _init_patch_repo(tmp_path)

    with pytest.raises(GitError, match="malformed patch: no file paths found"):
        git_apply_patch(
            root=tmp_path,
            patch="@@ -1 +1 @@\n-old\n+new\n",
        )


def test_git_apply_patch_rejects_placeholder_hunk_header(tmp_path: Path) -> None:
    _init_patch_repo(tmp_path)
    patch = (
        "diff --git a/hello.txt b/hello.txt\n"
        "--- a/hello.txt\n"
        "+++ b/hello.txt\n"
        "@@ ... @@\n"
        "-old\n"
        "+new\n"
    )

    with pytest.raises(GitError, match="placeholder hunk header"):
        git_apply_patch(root=tmp_path, patch=patch)


def test_git_apply_patch_preflight_blocks_invalid_context_without_mutation(
    tmp_path: Path,
) -> None:
    target = _init_patch_repo(tmp_path)
    patch = (
        "diff --git a/hello.txt b/hello.txt\n"
        "--- a/hello.txt\n"
        "+++ b/hello.txt\n"
        "@@ -1 +1 @@\n"
        "-not-old\n"
        "+new\n"
    )

    with pytest.raises(GitError, match="git apply preflight failed"):
        git_apply_patch(root=tmp_path, patch=patch)

    assert target.read_text(encoding="utf-8") == "old\n"


def test_git_apply_patch_rejects_file_changed_between_final_check_and_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _init_patch_repo(tmp_path)
    target.write_text("old\nstable\n", encoding="utf-8")
    patch = (
        "diff --git a/hello.txt b/hello.txt\n"
        "--- a/hello.txt\n"
        "+++ b/hello.txt\n"
        "@@ -1,2 +1,2 @@\n"
        "-old\n"
        "+agent\n"
        " stable\n"
    )
    original_run = git_module._run_git_checked
    mutating_apply_started = False

    def inject_human_edit_before_apply(**kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal mutating_apply_started
        args = kwargs.get("args")
        if isinstance(args, list) and "apply" in args and not {"--check", "--numstat"} & set(args):
            mutating_apply_started = True
            # Change a line outside the patch's replacement. Plain contextual
            # `git apply` would merge this; the whole-file CAS must reject it.
            target.write_text("old\nhuman\n", encoding="utf-8")
        return original_run(**kwargs)

    monkeypatch.setattr(git_module, "_run_git_checked", inject_human_edit_before_apply)

    with pytest.raises(GitError, match="stale_file: hello.txt"):
        git_apply_patch(root=tmp_path, patch=patch)

    assert mutating_apply_started is True
    assert target.read_text(encoding="utf-8") == "old\nhuman\n"


def test_git_apply_patch_serializes_conflicting_concurrent_calls(tmp_path: Path) -> None:
    target = _init_patch_repo(tmp_path)
    patches = [
        (
            "diff --git a/hello.txt b/hello.txt\n"
            "--- a/hello.txt\n"
            "+++ b/hello.txt\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            f"+{replacement}\n"
        )
        for replacement in ("first", "second")
    ]
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def apply(patch: str) -> None:
        barrier.wait(timeout=5)
        try:
            git_apply_patch(root=tmp_path, patch=patch)
        except GitError:
            outcomes.append("stale")
        else:
            outcomes.append("applied")

    threads = [threading.Thread(target=apply, args=(patch,)) for patch in patches]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert sorted(outcomes) == ["applied", "stale"]
    assert target.read_text(encoding="utf-8") in {"first\n", "second\n"}


def test_git_apply_patch_private_cas_index_does_not_change_developer_index(
    tmp_path: Path,
) -> None:
    target = _init_patch_repo(tmp_path)
    target.write_text("unstaged\n", encoding="utf-8")
    patch = (
        "diff --git a/hello.txt b/hello.txt\n"
        "--- a/hello.txt\n"
        "+++ b/hello.txt\n"
        "@@ -1 +1 @@\n"
        "-unstaged\n"
        "+patched\n"
    )
    cached_before = _git(tmp_path, "diff", "--cached", "--", "hello.txt").stdout

    git_apply_patch(root=tmp_path, patch=patch)

    assert target.read_text(encoding="utf-8") == "patched\n"
    assert _git(tmp_path, "diff", "--cached", "--", "hello.txt").stdout == cached_before


@pytest.mark.parametrize(
    ("original", "changed", "expected"),
    [
        (
            "α\r\nold\r\nlast",
            " α\n-old\n+new\n last\n\\ No newline at end of file\n",
            "new\r\nlast",
        ),
        (
            "α\r\nmid\r\nlast",
            " α\n mid\n-last\n\\ No newline at end of file\n+τέλος\n\\ No newline at end of file\n",
            "mid\r\nτέλος",
        ),
        (
            "α\r\nold\r\nlast\r\n",
            " α\n-old\n+a\u2028b\x0cc\x85d\n last\n",
            "a\u2028b\x0cc\x85d\r\nlast\r\n",
        ),
    ],
    ids=["context-without-final-newline", "last-line-without-newline", "unicode-separators"],
)
def test_git_apply_patch_edits_windows_files(
    tmp_path: Path, original: str, changed: str, expected: str
) -> None:
    target = _init_patch_repo(tmp_path)
    target.write_bytes(original.encode())
    old = sum(line[0] in " -" for line in changed.split("\n") if line)
    new = sum(line[0] in " +" for line in changed.split("\n") if line)
    header = f"--- a/hello.txt\n+++ b/hello.txt\n@@ -1,{old} +1,{new} @@\n"

    git_apply_patch(root=tmp_path, patch=header + changed)

    assert target.read_bytes() == f"α\r\n{expected}".encode()


_CHANGE = "diff --git a/hello.txt b/hello.txt\n--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-old\n+new\n"


@pytest.mark.parametrize(
    "unnamed",
    [
        "--- /dev/null\n+++ b/σημείωση.txt\n@@ -0,0 +1 @@\n+x\n",
        "diff --git a/hello.txt b/hello.txt\nsimilarity index 100%\n"
        "copy from hello.txt\ncopy to σημείωση.txt\n",
    ],
    ids=["header without a git line", "copy to a name the git line hides"],
)
def test_a_patch_can_not_change_a_file_its_headers_hide(tmp_path: Path, unnamed: str) -> None:
    target = _init_patch_repo(tmp_path)
    with pytest.raises(GitError):
        git_apply_patch(root=tmp_path, patch=_CHANGE + unnamed)
    assert target.read_text(encoding="utf-8") == "old\n"
    assert not (tmp_path / "σημείωση.txt").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows allows no such file names")
@pytest.mark.parametrize("name", [":!nothing", "*", "[a-z]*", ":(top,glob)**"])
@pytest.mark.parametrize("verb", ["rename", "copy"])
def test_a_patch_can_not_take_from_a_file_its_headers_hide(
    tmp_path: Path, name: str, verb: str
) -> None:
    """Git takes a rename's source from its own line. A listed file whose name Git could read as a
    pattern used to put every file into the index the patch is checked against."""
    _init_patch_repo(tmp_path)
    (tmp_path / name).write_text("one\n", encoding="utf-8")
    patch = (
        f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-one\n+two\n"
        "diff --git a/listed b/taken\nsimilarity index 100%\n"
        f"{verb} from hello.txt\n{verb} to taken\n"
    )
    with pytest.raises(GitError):
        git_apply_patch(root=tmp_path, patch=patch)
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "old\n"
    assert not (tmp_path / "taken").exists()
    assert (tmp_path / name).read_text(encoding="utf-8") == "one\n"


@pytest.mark.skipif(os.name == "nt", reason="Windows allows no such file names")
def test_a_patch_changes_a_file_whose_name_reads_as_a_pattern(tmp_path: Path) -> None:
    _init_patch_repo(tmp_path)
    for name in (":!nothing", "σημείωση [1].txt"):
        (tmp_path / name).write_text("one\n", encoding="utf-8")
        patch = f"--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-one\n+two\n"
        assert git_apply_patch(root=tmp_path, patch=patch) == {"applied": True}
        assert (tmp_path / name).read_text(encoding="utf-8") == "two\n"


@pytest.mark.skipif(os.name == "nt", reason="Links need a privilege on Windows")
def test_a_listed_link_does_not_stand_for_the_file_it_leads_to(tmp_path: Path) -> None:
    _init_patch_repo(tmp_path)
    (tmp_path / "link").symlink_to("σημείωση.txt")
    patch = (
        "diff --git a/hello.txt b/link\nsimilarity index 100%\n"
        "copy from hello.txt\ncopy to σημείωση.txt\n"
    )
    with pytest.raises(GitError, match="through a link"):
        git_apply_patch(root=tmp_path, patch=patch)
    assert not (tmp_path / "σημείωση.txt").exists()


@pytest.mark.skipif(os.name == "nt", reason="Links need a privilege on Windows")
@pytest.mark.parametrize("listed", ["link", "folder/hello.txt", "folder/../hello.txt"])
@pytest.mark.parametrize("how", ["rename", "copy"])
def test_a_listed_link_never_opens_the_file_it_leads_to(
    tmp_path: Path, listed: str, how: str
) -> None:
    _init_patch_repo(tmp_path)
    (tmp_path / "真").mkdir()
    for kept in (tmp_path / "真" / "hello.txt", tmp_path / ".env"):
        kept.write_text("hello\n", encoding="utf-8")
    (tmp_path / "link").symlink_to(".env")
    (tmp_path / "folder").symlink_to("真", target_is_directory=True)
    source = {"link": ".env", "folder/hello.txt": "真/hello.txt"}.get(listed, "hello.txt")
    patch = (
        f"diff --git a/{listed} b/σημείωση.txt\nsimilarity index 100%\n"
        f"{how} from {source}\n{how} to σημείωση.txt\n"
    )
    with pytest.raises(GitError, match="through a link"):
        git_apply_patch(root=tmp_path, patch=patch)
    assert (tmp_path / source).exists()
    assert not (tmp_path / "σημείωση.txt").exists()


@pytest.mark.parametrize("above", ["σχέδια", f"a{os.pathsep}b"])
@pytest.mark.parametrize("how", ["rename", "copy"])
def test_no_folder_name_lets_a_patch_in_a_repositorys_folder_make_an_unlisted_file(
    tmp_path: Path, above: str, how: str
) -> None:
    repository = tmp_path / above / "repository"
    folder = repository / "notes"
    folder.mkdir(parents=True)
    _init_patch_repo(repository)
    (folder / "hello.txt").write_text("old\n", encoding="utf-8")
    hidden = (
        "diff --git a/hello.txt b/hello.txt\nsimilarity index 100%\n"
        f"{how} from hello.txt\n{how} to .env\n"
    )
    with pytest.raises(GitError, match="do not name every file"):
        git_apply_patch(root=folder, patch=hidden)
    assert (folder / "hello.txt").exists() and not (folder / ".env").exists()

    plain = "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-old\n+νέο\n"
    assert git_apply_patch(root=folder, patch=plain) == {"applied": True}
    assert (folder / "hello.txt").read_text(encoding="utf-8") == "νέο\n"


def test_a_patch_names_files_in_any_script(tmp_path: Path) -> None:
    target = _init_patch_repo(tmp_path)
    new = (
        "diff --git a/ένα δύο.txt b/ένα δύο.txt\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/ένα δύο.txt\n@@ -0,0 +1 @@\n+x\n"
    )
    assert git_apply_patch(root=tmp_path, patch=_CHANGE + new) == {"applied": True}
    assert target.read_text(encoding="utf-8") == "new\n"
    assert (tmp_path / "ένα δύο.txt").read_text(encoding="utf-8") == "x\n"


@pytest.mark.parametrize("folder", ["notes", "σημειώσεις 2027/笔记"])
@pytest.mark.parametrize("git_header", [True, False])
def test_a_patch_changes_the_files_of_a_folder_inside_a_repository(
    tmp_path: Path, folder: str, git_header: bool
) -> None:
    top = _init_patch_repo(tmp_path)
    root = tmp_path / folder
    root.mkdir(parents=True)
    (root / "hello.txt").write_text("old\n", encoding="utf-8")
    change = "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-old\n+new\n"
    new = "--- /dev/null\n+++ b/sub/more.txt\n@@ -0,0 +1 @@\n+more\n"
    if git_header:
        change = "diff --git a/hello.txt b/hello.txt\n" + change
        new = "diff --git a/sub/more.txt b/sub/more.txt\nnew file mode 100644\n" + new

    assert git_apply_patch(root=root, patch=change + new) == {"applied": True}

    assert (root / "hello.txt").read_text(encoding="utf-8") == "new\n"
    assert (root / "sub" / "more.txt").read_text(encoding="utf-8") == "more\n"
    # The file of the same name at the top is another file.
    assert top.read_text(encoding="utf-8") == "old\n"
    assert _git(tmp_path, "diff", "--cached", "--name-only").stdout == ""
