"""Tools that read many files leave out those that may hold passwords or keys, and name them."""

from __future__ import annotations

import io
import json
import os
import subprocess
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from dulwich.objects import Blob, Commit
from rich.console import Console
from test_approval_review import _Surface

from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.config import AppConfig
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision
from alysis_code.tools import git, git_readonly, search, test_discovery
from alysis_code.tools.repo_map import repo_map
from alysis_code.tools.symbols import symbol_search

SECRET = "κωδικός-geheim"
KEPT = {
    "id_rsa",
    "Schlüssel/server.pem",
    "credentials.json",
    "κλειδιά/secrets.yaml",
}


@pytest.fixture(params=["rg", "python"])
def backend(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(search, "_rg_available", lambda: False)
    elif not search._rg_available():
        pytest.skip("requires ripgrep")
    return request.param


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "έργο"
    for name in [*KEPT, ".env", "notizen.txt", ".env.example", ".aws/config"]:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{SECRET}\n", encoding="utf-8")
    return root


def _left_out(result):
    return set(result.get("secret_files_left_out", {}).get("files", []))


def test_a_search_names_them_whatever_is_in_them(project, backend):
    found = search.search_rg(root=project, pattern=SECRET)
    assert [match["path"] for match in found["matches"]] == ["notizen.txt"]
    assert _left_out(found) == KEPT
    assert found["secret_files_left_out"]["count"] == len(KEPT)
    # The same words, so that nobody can guess what is in them one search after the other.
    nothing = search.search_rg(root=project, pattern="δεν υπάρχει")
    assert nothing["matches"] == []
    assert nothing["secret_files_left_out"] == found["secret_files_left_out"]


@pytest.mark.parametrize(
    ("options", "matches", "left_out"),
    [
        ({"globs": [".env*"]}, {".env.example"}, {".env"}),
        ({"globs": ["*.txt"]}, {"notizen.txt"}, set()),
        ({"globs": ["*.pem"]}, set(), {"Schlüssel/server.pem"}),
        ({"root_path": "Schlüssel"}, set(), {"Schlüssel/server.pem"}),
        ({"root_path": "id_rsa"}, set(), {"id_rsa"}),
        (
            {"include_hidden": True},
            {"notizen.txt", ".env.example"},
            {*KEPT, ".env", ".aws/"},
        ),
    ],
)
def test_only_those_in_the_scope_are_named(project, backend, options, matches, left_out):
    found = search.search_rg(root=project, pattern=SECRET, **options)
    assert {match["path"] for match in found["matches"]} == matches
    assert _left_out(found) == left_out


def test_an_ignored_one_is_not_named(project, backend):
    (project / ".gitignore").write_text("*.pem\n", encoding="utf-8")
    found = search.search_rg(root=project, pattern=SECRET)
    assert _left_out(found) == KEPT - {"Schlüssel/server.pem"}


def test_a_big_project_costs_no_path_object_for_every_file(project, monkeypatch):
    if not search._rg_available():
        pytest.skip("requires ripgrep")
    folder = project / "φάκελος"
    folder.mkdir()
    for number in range(300):
        (folder / f"{number}.txt").write_text("nichts\n", encoding="utf-8")
    (folder / "κλειδί.pem").write_text(f"{SECRET}\n", encoding="utf-8")
    made = []

    def counted(*parts):
        made.append(parts)
        return Path(*parts)

    monkeypatch.setattr(search, "Path", counted)
    for root_path, left_out in (
        (".", {*KEPT, "φάκελος/κλειδί.pem"}),
        ("φάκελος", {"φάκελος/κλειδί.pem"}),
    ):
        made.clear()
        found = search.search_rg(root=project, pattern="δεν υπάρχει", root_path=root_path)
        assert _left_out(found) == left_out
        assert len(made) < 100


def test_a_search_in_a_folder_with_keys_names_that_folder(project, backend):
    found = search.search_rg(root=project, pattern=SECRET, root_path=".aws")
    assert found["matches"] == [] and _left_out(found) == {".aws/"}


def test_it_says_so_when_there_was_no_time_to_list_them(project, monkeypatch):
    if not search._rg_available():
        pytest.skip("requires ripgrep")

    def slow(command, **_options):
        raise subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr(search, "run_patiently", slow)
    found = search.search_rg(root=project, pattern="notizen|geheim")
    assert [match["path"] for match in found["matches"]] == ["notizen.txt"]
    assert "no time" in found["secret_files_left_out"]["note"]


def test_code_tools_leave_them_out(project):
    (project / "secrets.py").write_text("def σύνδεση(): pass\n", encoding="utf-8")
    (project / "app.py").write_text("def σύνδεση(): pass\n", encoding="utf-8")
    found = symbol_search(root=project, query="σύνδεση", include_references=True)
    assert [match["path"] for match in found["matches"]] == ["app.py"]
    assert _left_out(found) == {"secrets.py"}
    assert "secrets.py" not in json.dumps(found["matches"])

    seen = repo_map(root=project, symbols=["σύνδεση"], include_references=True)
    assert {reference["path"] for reference in seen["references"]} == {"app.py"}
    assert "secrets.py" in _left_out(seen)
    assert test_discovery._file_contains(project, "app.py", "σύνδεση")
    assert not test_discovery._file_contains(project, "secrets.py", "σύνδεση")


@pytest.fixture
def code(project):
    for name, text in {
        "src/secrets.py": "import βοήθεια\n\ndef σύνδεση(): pass\n",
        "src/app.py": "import secrets\n\ndef εφαρμογή(): pass\n",
        "tests/test_app.py": "import app\n",
        "tests/secrets.test.ts": 'import "../src/app"\n',
    }.items():
        (project / name).parent.mkdir(exist_ok=True)
        (project / name).write_text(text, encoding="utf-8")
    return project


@pytest.mark.parametrize(
    ("options", "left_out"),
    [
        ({"symbols": ["σύνδεση"]}, {"src/secrets.py", "tests/secrets.test.ts"}),
        # The same words, so that nobody can guess what is in them one symbol after the other.
        ({"symbols": ["δεν_υπάρχει"]}, {"src/secrets.py", "tests/secrets.test.ts"}),
        ({"paths": ["src/app.py"]}, {"src/secrets.py", "tests/secrets.test.ts"}),
        ({"paths": ["src/secrets.py"], "include_tests": False}, {"src/secrets.py"}),
        ({"paths": ["src/app.py"], "include_imports": False}, {"tests/secrets.test.ts"}),
        ({"paths": ["src/app.py"], "include_tests": False, "depth": 0}, set()),
        ({"paths": ["notizen.txt", ".env", "id_rsa"]}, set()),
    ],
)
def test_the_project_map_names_the_code_it_leaves_out(code, options, left_out):
    seen = repo_map(root=code, **options)
    assert not seen["references"] and not seen["symbol_matches"]
    assert _left_out(seen) == left_out
    assert not any(edge["from"].endswith("secrets.py") for edge in seen["import_edges"])


def test_the_test_finder_names_the_tests_it_did_not_read(code):
    found = test_discovery.test_discover(root=code, paths=["src/app.py"])
    assert [test["path"] for test in found["candidate_tests"]] == ["tests/test_app.py"]
    assert _left_out(found) == {"tests/secrets.test.ts"}
    # Here it goes by the names of the tests alone and reads none.
    assert not _left_out(test_discovery.test_discover(root=code, symbols=["app"]))


@pytest.mark.parametrize("include_references", [False, True])
def test_the_project_map_counts_all_of_them(code, include_references):
    for number in range(30):
        for name in (f"υπηρεσία{number}/secrets.py", f"tests/{number}/secrets.test.ts"):
            (code / name).parent.mkdir()
            (code / name).write_text("σύνδεση = 1\n", encoding="utf-8")
    seen = repo_map(root=code, symbols=["σύνδεση"], include_references=include_references)
    assert seen["secret_files_left_out"]["count"] == 62
    assert len(_left_out(seen)) == 20


@pytest.fixture
def repository(project):
    def run(*args):
        subprocess.run(
            ["git", "-c", "user.name=Ä", "-c", "user.email=a@example.org", *args],
            cwd=project,
            check=True,
            capture_output=True,
        )

    run("init", "-q")
    run("add", "-A", "-f")
    run("commit", "-q", "-m", "πρώτο")
    for name in [*KEPT, ".env", "notizen.txt"]:
        (project / name).write_text(f"{SECRET} νέο\n", encoding="utf-8")
    return SimpleNamespace(root=project, run=run)


@pytest.mark.parametrize("reader", [git, git_readonly])
@pytest.mark.parametrize("staged", [False, True])
def test_changes_come_without_theirs(repository, reader, staged):
    if staged:
        repository.run("add", "-A", "-f")
    shown = reader.git_diff(root=repository.root, staged=staged, without_secrets=True)
    assert shown["diff"].count(SECRET) == 2  # the old and the new line of one file
    assert _left_out(shown) == {*KEPT, ".env"}
    one = reader.git_diff(
        root=repository.root, staged=staged, path="notizen.txt", without_secrets=True
    )
    assert SECRET in one["diff"] and not _left_out(one)
    # A command's own diff stays as Git gives it.
    assert reader.git_diff(root=repository.root, staged=staged)["diff"].count(SECRET) == 12


@pytest.mark.parametrize("reader", [git, git_readonly])
def test_an_old_commit_comes_without_theirs(repository, reader):
    repository.run("mv", "id_rsa", "umbenannt.txt")
    repository.run("rm", "-q", "-f", "credentials.json")
    repository.run("commit", "-q", "-m", "δεύτερο")
    shown = reader.git_history(root=repository.root, mode="show", ref="HEAD", without_secrets=True)
    assert _left_out(shown) == {"id_rsa", "umbenannt.txt", "credentials.json"}
    assert not shown["patch_excerpt"]
    first = reader.git_history(
        root=repository.root, mode="show", ref="HEAD~1", without_secrets=True
    )
    assert first["patch_excerpt"].count(SECRET) == 2  # notizen.txt and .env.example
    assert _left_out(first) == {*KEPT, ".env", ".aws/"}


@pytest.mark.parametrize("reader", [git, git_readonly])
@pytest.mark.parametrize("old, new", [(".env", "ρυθμίσεις.env.txt"), ("Schlüssel.txt", ".env.neu")])
@pytest.mark.parametrize("changed", [False, True])
def test_a_renamed_file_is_left_out_under_both_names(project, reader, old, new, changed):
    def run(*args):
        named = ["git", "-c", "user.name=Ä", "-c", "user.email=a@example.org", *args]
        subprocess.run(named, cwd=project, check=True, capture_output=True)

    text = "".join(f"Zeile {number}: {SECRET}\n" for number in range(9))
    (project / old).write_text(text, encoding="utf-8")
    (project / "παλιό.txt").write_text("άσχετο κείμενο\n", encoding="utf-8")
    run("init", "-q")
    run("add", "-A", "-f")
    run("commit", "-q", "-m", "πρώτο")
    run("mv", old, new)
    if changed:
        (project / new).write_text(text + "μία γραμμή ακόμη\n", encoding="utf-8")
    (project / "νέο.txt").write_text("ganz andere Worte\n", encoding="utf-8")
    (project / "παλιό.txt").unlink()
    run("add", "-A", "-f")
    staged = reader.git_diff(root=project, staged=True, without_secrets=True)
    run("commit", "-q", "-m", "δεύτερο")
    shown = reader.git_history(root=project, mode="show", ref="HEAD", without_secrets=True)
    for answer, patch in ((staged, staged["diff"]), (shown, shown["patch_excerpt"])):
        assert SECRET not in patch
        assert _left_out(answer) == {old, new}
        # Other files that came or went in the same change are shown.
        assert "+ganz andere Worte" in patch and "-άσχετο κείμενο" in patch


class _CountedReads(dict):
    def __init__(self, texts):
        super().__init__((name, Blob.from_string(text)) for name, text in texts.items())
        self.reads = Counter()

    def __getitem__(self, name):
        self.reads[name] += 1
        return super().__getitem__(name)


def test_a_submodule_has_no_text_to_compare():
    changes = [_moved(b".aws", None, b"1"), _moved(None, b"b.txt", None, b"2")]
    store, left_out = {b"1": Commit(), b"2": Blob.from_string(b"a\n")}, set()
    kept = list(git_readonly._without_secrets(store, changes, None, left_out))
    assert kept == changes[1:] and left_out == {".aws"}


def _moved(old, new, old_text=None, new_text=None):
    return (old, new), (0o100644 if old else None, 0o100644 if new else None), (old_text, new_text)


def test_a_moved_folder_is_read_once():
    def text(number, line="γραμμή"):
        return "".join(f"{line} {number} {row}\n" for row in range(9)).encode()

    texts = {b"%d" % number: text(number) for number in range(60)}
    texts |= {b"k%d" % number: text(number, "κλειδί") for number in range(5)}
    # The same files under another name, some of them with a line more.
    texts |= {name + b"+": data + b"noch eine\n" for name, data in texts.items()}
    changes = []
    for name in list(texts):
        if name.endswith(b"+"):
            continue
        ending = b".pem" if name.startswith(b"k") else b".txt"
        changes.append(_moved(b"alt/" + name + ending, None, name))
        changes.append(_moved(None, b"neu/" + name + ending, None, name + b"+"))
    # One became an ordinary file, and an ordinary one became one of them.
    texts |= {b"a": texts[b"k3"] + b"mehr\n", b"b": texts[b"7"] + b"mehr\n"}
    changes.append(_moved(None, "neu/κλειδί.txt".encode(), None, b"a"))
    changes.append(_moved(None, b"neu/id_rsa", None, b"b"))
    store, left_out = _CountedReads(texts), set()
    kept = list(git_readonly._without_secrets(store, changes, None, left_out))
    assert max(store.reads.values()) == 1
    assert left_out == {
        *(f"{folder}/k{number}.pem" for folder in ("alt", "neu") for number in range(5)),
        "neu/κλειδί.txt",
        "neu/id_rsa",
        "alt/7.txt",
    }
    assert kept == [
        change
        for change in changes
        if (change[0][0] or change[0][1]).decode("utf-8") not in left_out
    ]


@pytest.mark.parametrize(
    ("secret", "ordinary", "same"),
    [
        (b"a\nb\nc\nd\n", b"a\nb\nx\ny\n", True),  # half of it
        (b"a\nb\nc\nd\n", b"a\nx\ny\nz\n", False),
        (b"a\na\na\nb\n", b"a\nx\ny\nz\n", False),  # a line counts as often as both have it
        (b"a\na\nb\n", b"b\na\na\n", True),
        (b"a\n" * 9, b"a\n" * 4, False),  # one is less than half as long
        (b"", b"", True),  # Git keeps the same text once
        (b"", b"a\n", False),
        ("κωδικός".encode(), "κωδικός".encode(), True),
    ],
)
def test_half_of_the_text_makes_it_the_same_file(secret, ordinary, same):
    names = b"1", b"1" if secret == ordinary else b"2"
    store = _CountedReads(dict(zip(names, (secret, ordinary), strict=True)))
    for old, new in ((".env", "b.txt"), ("b.txt", ".env")):
        shas = names if old == ".env" else names[::-1]
        changes = [
            _moved(old.encode(), None, shas[0]),
            _moved(None, new.encode(), None, shas[1]),
        ]
        left_out = set()
        kept = list(git_readonly._without_secrets(store, changes, None, left_out))
        assert left_out == ({".env", "b.txt"} if same else {".env"})
        assert len(kept) == (0 if same else 1)


@pytest.fixture
def releases(repository):
    """A commit whose first change is a rename, with ordinary and nested tags on it."""
    # Git lists a file by its new name: this one comes before every other.
    (repository.root / "!neu.txt").write_text("ganz andere Worte\n", encoding="utf-8")
    (repository.root / ".env").write_text(f"{SECRET} παλιό\n", encoding="utf-8")
    repository.run("add", "-A", "-f")
    repository.run("commit", "-q", "-m", "δεύτερο")
    repository.run("mv", "!neu.txt", "!alt.txt")
    (repository.root / ".env").write_text(f"{SECRET} νέο\n", encoding="utf-8")
    repository.run("add", "-A", "-f")
    repository.run("commit", "-q", "-m", "τρίτο")
    repository.run("tag", "-a", "v1", "-m", "έκδοση")
    repository.run("tag", "-a", "v2", "-m", "Ausgabe", "v1")
    return repository


@pytest.mark.parametrize(
    ("reader", "ref"),
    [
        *((reader, ref) for reader in (git, git_readonly) for ref in ("HEAD", "v1", "v2")),
        *((git, ref) for ref in ("HEAD~1..v2", "HEAD~1...v1", "v2^!")),
    ],
)
def test_a_tag_shows_its_commit_without_theirs(releases, reader, ref):
    shown = reader.git_history(root=releases.root, mode="show", ref=ref, without_secrets=True)
    assert _left_out(shown) == {".env"}
    assert SECRET not in shown["patch_excerpt"]
    assert "!alt.txt" in shown["patch_excerpt"]
    # One that is asked for by its path is shown.
    asked = reader.git_history(root=releases.root, mode="show", ref=ref, path=".env")
    assert asked["patch_excerpt"].count(SECRET) == 2


@pytest.mark.parametrize("reader", [git, git_readonly])
@pytest.mark.parametrize("ref", ["HEAD:.env", "αρχείο", "HEAD^{tree}", "φάκελος"])
def test_what_is_no_commit_is_not_shown(releases, reader, ref):
    # As many separators as an answer about a commit has.
    (releases.root / ".env").write_text("\x1f".join([SECRET] * 9), encoding="utf-8")
    releases.run("commit", "-q", "-a", "-m", "τέταρτο")
    releases.run("tag", "-a", "αρχείο", "-m", "ein Blob", "HEAD:.env")
    releases.run("tag", "-a", "φάκελος", "-m", "ein Baum", "HEAD^{tree}")
    with pytest.raises(git.GitError, match="invalid revision"):
        reader.git_history(root=releases.root, mode="show", ref=ref, without_secrets=True)


def test_a_merge_comes_without_a_file_that_one_side_renamed(repository):
    def write(name, line):
        lines = [f"Zeile {number}\n" for number in range(9)]
        (repository.root / name).write_text("".join([*lines, line, *lines]), encoding="utf-8")

    write(".env", "alt\n")
    repository.run("add", "-A", "-f")
    repository.run("commit", "-q", "-m", "δεύτερο")
    repository.run("branch", "πλευρά")
    repository.run("mv", ".env", "ρυθμίσεις.txt")
    write("ρυθμίσεις.txt", "eine Seite\n")
    repository.run("commit", "-q", "-a", "-m", "τρίτο")
    repository.run("checkout", "-q", "πλευρά")
    write(".env", f"{SECRET}\n")
    repository.run("commit", "-q", "-a", "-m", "τέταρτο")
    repository.run("checkout", "-q", "-")
    repository.run("merge", "-q", "--no-commit", "-s", "ours", "πλευρά")
    write("ρυθμίσεις.txt", "beide Seiten\n")
    (repository.root / "notizen.txt").write_text("ganz andere Worte\n", encoding="utf-8")
    repository.run("commit", "-q", "-a", "-m", "πέμπτο")
    shown = git.git_history(root=repository.root, mode="show", ref="HEAD", without_secrets=True)
    assert "Zeile" not in shown["patch_excerpt"]
    assert "ganz andere Worte" in shown["patch_excerpt"]
    assert _left_out(shown) == {".env", "ρυθμίσεις.txt"}


def test_a_list_of_names_that_cannot_be_read_shows_nothing(repository, monkeypatch):
    run = git._run_git_checked

    def with_words_before(**options):
        done = run(**options)
        if "--name-status" in options["args"]:
            done.stdout = f"λόγια\n{done.stdout}"
        return done

    monkeypatch.setattr(git, "_run_git_checked", with_words_before)
    with pytest.raises(git.GitError, match="could not be left out"):
        git.git_diff(root=repository.root, without_secrets=True)


def test_names_counted_from_a_subfolder_change_nothing(repository):
    folder = repository.root / "υποφάκελος"
    folder.mkdir()
    (folder / ".env").write_text(f"{SECRET}\n", encoding="utf-8")
    (folder / "a.txt").write_text("eins\n", encoding="utf-8")
    repository.run("add", "-A", "-f")
    repository.run("config", "diff.relative", "true")
    shown = git.git_diff(root=folder, staged=True, without_secrets=True)
    assert "+eins" in shown["diff"] and "υποφάκελος/.env" in _left_out(shown)


@pytest.mark.skipif(os.name == "nt", reason="names there are always Unicode")
def test_a_name_that_is_not_unicode_is_left_out_too(repository):
    name = os.path.join(os.fsencode(repository.root), b"Schl\xfcssel.pem")
    try:
        with open(name, "w", encoding="utf-8") as file:
            file.write(f"{SECRET}\n")
    except OSError:
        pytest.skip("this disk takes only Unicode names")
    repository.run("add", "-A", "-f")
    shown = git.git_diff(root=repository.root, staged=True, without_secrets=True)
    assert shown["diff"].count(SECRET) == 2
    assert any(name.startswith("Schl\ufffdssel") for name in _left_out(shown))


def test_too_many_to_leave_out_shows_nothing(repository, monkeypatch):
    monkeypatch.setattr(git, "_LONGEST_EXCLUSION_CHARS", 40)
    with pytest.raises(git.GitError, match="too many"):
        git.git_diff(root=repository.root, without_secrets=True)


@pytest.mark.parametrize("answer", [True, False])
def test_one_asked_for_by_its_path_needs_the_persons_yes(repository, tmp_path, answer):
    cards = []
    surface = _Surface()

    def answer_card(request):
        cards.append(request.files)
        return ApprovalDecision(answer)

    surface.request_approval = answer_card
    by_name = build_tools(
        root=repository.root,
        console=Console(file=io.StringIO()),
        surface=surface,
        store=SessionStore(
            enabled=False,
            sessions_dir=tmp_path / "sessions",
            repo_root=str(repository.root),
            cwd=str(repository.root),
            session_id="s",
        ),
        mode="review",
        yes=False,
        cfg=AppConfig(extra_fields={"shell_sandbox": {"mode": "off"}}),
        verification_enabled=False,
        skills_enabled=False,
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
    )
    whole = by_name["git_diff"].run({"without_secrets": False})
    assert whole["diff"].count(SECRET) == 2 and ".env" in _left_out(whole)
    searched = by_name["search_rg"].run({"pattern": SECRET, "globs": [".env"]})
    assert searched["matches"] == [] and _left_out(searched) == {".env"}
    assert cards == []

    for tool, args in [
        ("git_diff", {"path": ".env"}),
        ("git_history", {"mode": "show", "ref": "HEAD", "path": ".env"}),
        ("git_history", {"mode": "blame", "path": ".env", "start_line": 1, "end_line": 1}),
    ]:
        cards.clear()
        if answer:
            result = by_name[tool].run(args)
            assert SECRET in json.dumps(result, ensure_ascii=False)
            assert result["_alysis_output_policy"]["persist"] == "redact"
        else:
            with pytest.raises(AgentRuntimeError):
                by_name[tool].run(args)
        assert cards == [[".env"]]
    cards.clear()
    by_name["git_history"].run({"mode": "log", "path": ".env"})
    assert cards == []
