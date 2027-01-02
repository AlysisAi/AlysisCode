"""What a command prints about changed files comes without the text of files that may hold secrets."""

import random
import subprocess

import pytest

from alysis_code.background_runner import HostBackgroundRunner
from alysis_code.read_only_commands import git_shows_named_secret
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.secret_changes import SecretChangesFilter, without_secret_changes
from alysis_code.shell_command_lexer import host_dialect
from alysis_code.terminal_manager import TerminalManager
from alysis_code.tools.shell import shell_run

SECRET = "κωδικός-hunter2"
KEPT = [".env", "κλειδιά/.ssh/mein schlüssel", "一覧/id_rsa", "a b/secrets.yml"]


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "Έργο"
    root.mkdir()

    def git(*args, check=True):
        named = ["git", "-c", "user.name=Ä", "-c", "user.email=a@example.invalid", *args]
        done = subprocess.run(named, cwd=root, capture_output=True, check=check)
        return done.stdout.decode("utf-8", "replace")

    def write(name, text):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(text.encode("utf-8"))

    git("init", "-q", "-b", "main")
    for name in KEPT:
        write(name, "".join(f"{n}: {SECRET}\n" for n in range(30)))
    write(".env.example", "beispiel=1\n")
    write("εφαρμογή.py", "".join(f"zeile {n}\n" for n in range(60)))
    write("notes b/x.txt", "eins\n")
    git("add", "-A", "-f")
    git("commit", "-q", "-m", "πρώτο\n\ndiff --git a/.env b/.env\nsteht nur im Text")
    for name in KEPT:
        write(name, "".join(f"{n}: {SECRET}{'-neu' * (n % 9 == 0)}\n" for n in range(28)))
    write("εφαρμογή.py", "".join(f"zeile {n}{'!' * (n % 20 == 0)}\n" for n in range(60)))
    write(".env.example", "beispiel=2\n")
    write("notes b/x.txt", "eins\ndiff --git a/.env b/.env\n@@ -1 +1 @@\nzwei")
    git("add", "-A", "-f")
    git("commit", "-q", "-m", "δεύτερο")
    return type("Repo", (), {"root": root, "git": staticmethod(git), "write": staticmethod(write)})


@pytest.mark.parametrize("quoted", ["true", "false"])
@pytest.mark.parametrize(
    "words",
    [
        ("show", "HEAD"),
        ("show", "--stat", "-p", "HEAD"),
        ("show", "HEAD", "HEAD~1"),
        ("log", "-p"),
        ("log", "-p", "--graph"),
        ("log", "-p", "--color=always", "--graph"),
        ("log", "-p", "-U0"),
        ("log", "-p", "--decorate", "--parents"),
        ("log", "-p", "--word-diff"),
        ("log", "-p", "--color-words"),
        ("log", "-p", "--word-diff=porcelain"),
        ("log", "-p", "-R", "--no-prefix"),
        ("log", "-p", "-W", "--src-prefix=alt/", "--dst-prefix=neu/"),
        ("format-patch", "--root", "--stdout"),
        ("diff", "HEAD~1", "HEAD"),
        ("diff-tree", "-p", "HEAD"),
    ],
    ids=" ".join,
)
def test_only_the_text_of_secret_files_goes(repo, words, quoted):
    printed = repo.git("-c", f"core.quotepath={quoted}", *words)
    assert SECRET in printed or "κωδικός" in printed
    shown, names = without_secret_changes(printed)
    assert SECRET not in shown and "hunter2" not in shown
    assert {name.removeprefix("alt/").removeprefix("neu/") for name in names} == set(KEPT)
    # Everything about the other files stays, line by line, and so do the messages.
    others = [":(exclude)" + name for name in KEPT]
    rest = repo.git("-c", f"core.quotepath={quoted}", *words, "--", ".", *others)
    said = iter(shown.split("\n"))
    if any("word" in word for word in words):
        # Without a sign at each line, a file's own text can look like the start of another part.
        assert shown.count("zeile 59") == rest.count("zeile 59") > 0
        assert shown.count("beispiel") == rest.count("beispiel") > 0
        assert all(line in shown for line in rest.split("\n") if line.startswith("commit "))
    elif "--stat" not in words and words[0] != "format-patch":
        missing = [line for line in rest.split("\n") if not any(line == other for other in said)]
        assert not missing


def test_a_text_without_secret_files_stays_as_it_is(repo):
    for text in (
        repo.git("log", "-p", "--", "εφαρμογή.py", "notes b", ".env.example"),
        repo.git("log", "--stat"),
        "diff --git\r\n\n@@ -1,3 +1 @@\nκείμενο\x0b\x85\n",
        "",
    ):
        assert without_secret_changes(text) == (text, [])


def test_a_pager_that_writes_tabs_as_spaces_changes_no_name(repo):
    printed = repo.git("log", "-p").replace("\t", "   ")
    shown, names = without_secret_changes(printed)
    assert SECRET not in shown and set(names) == set(KEPT)


def test_a_merge_a_binary_file_and_a_new_name(repo):
    repo.git("checkout", "-q", "-b", "θέμα")
    repo.write(".env", f"links={SECRET}\n")
    repo.git("commit", "-q", "-am", "links")
    repo.git("checkout", "-q", "main")
    repo.write(".env", f"rechts={SECRET}\n")
    repo.write("neu.p12", "\0" + SECRET)
    repo.git("add", "-A", "-f")
    repo.git("commit", "-q", "-m", "rechts")
    repo.git("merge", "-q", "θέμα", check=False)
    in_conflict = repo.git("diff")
    repo.write(".env", f"beide={SECRET}\nund={SECRET}\n")
    repo.git("commit", "-q", "-am", "zusammen")
    repo.git("mv", "id_rsa" if (repo.root / "id_rsa").exists() else "一覧/id_rsa", "ρυθμίσεις.txt")
    repo.write("ρυθμίσεις.txt", (repo.root / "ρυθμίσεις.txt").read_text("utf-8") + "και άλλα\n")
    repo.git("commit", "-q", "-am", "umbenannt")
    for printed, name in (
        (in_conflict, ".env"),
        (repo.git("show", "HEAD~1"), ".env"),
        (repo.git("show", "--binary", "HEAD~2"), "neu.p12"),
        (repo.git("show", "HEAD"), "一覧/id_rsa"),
    ):
        shown, names = without_secret_changes(printed)
        assert name in names and SECRET not in shown and "literal" not in shown


FORMS = [(), ("--graph",), ("--word-diff=porcelain",), ("--word-diff=porcelain", "--graph")]


@pytest.mark.parametrize("form", FORMS, ids=" ".join)
def test_a_patch_quoted_in_a_message_ends_at_the_first_real_one(repo, form):
    quoted = "diff --git a/{0} b/{0}\n--- a/{0}\n+++ b/{0}\n@@ -1,99 +1,99 @@\n eins\n+zwei\n"
    for name in ("harmlos.txt", ".env"):
        repo.write(".env", f"{name}={SECRET}\n")
        repo.write("a.py", f"wichtig für {name}\n")
        repo.git("add", "-A", "-f")
        repo.git("commit", "-q", "-m", "τίτλος\n\n" + quoted.format(name))
        shown, names = without_secret_changes(repo.git("log", "-p", "-2", *form))
        assert SECRET not in shown
        assert ".env" in names and "wichtig" in shown and "a.py" in shown
        assert shown.count("commit ") == 2


@pytest.mark.parametrize("form", FORMS, ids=" ".join)
def test_text_that_goes_on_after_its_count_stays_hidden(repo, form):
    repo.write(".env", "password: a\n")
    repo.git("commit", "-q", "-am", "eins")
    repo.write(".env", "password: κρυφό\n")
    repo.write("z.txt", "danach\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "zwei")
    shown, _ = without_secret_changes(repo.git("log", "-p", "-1", *form))
    assert "κρυφό" not in shown and "password:" not in shown and "danach" in shown
    # Line ends of their own inside a line: the output is read with them as line ends.
    repo.write(".env", f"A={SECRET}\rB={SECRET}\r\rC={SECRET}\r")
    repo.git("commit", "-q", "-am", "drei")
    for cmd in (" ".join(["git log -p -1", *form]), " ".join(["git log -p -3", *form, "1>&2"])):
        result = shell_run(root=repo.root, cmd=cmd, runner=HostShellRunner())
        assert SECRET not in result["stdout"] + result["stderr"]
        assert result["secret_files_left_out"]["files"] == [".env"]
        assert "drei" in result["stdout"] + result["stderr"]


def test_parts_that_were_cut_short_do_not_hide_or_show_what_follows(repo):
    full = repo.git("show", "HEAD")
    graph = repo.git("log", "-p", "-1", "--graph")
    lines = full.split("\n")
    choice = random.Random(217)
    for _ in range(300):
        cut = "\n".join(lines[: choice.randrange(1, len(lines))])
        shown, _ = without_secret_changes(cut + "\n" + choice.choice([full, graph]))
        assert SECRET not in shown
        assert shown.count("+zeile 20!") >= 1 and shown.count("+beispiel=2") >= 1


IN_THE_HOST_SHELL = {
    "posix": [
        ("git log -p | cat", False),
        ("cat .env.example; git stash list; git show HEAD -- .", False),
        ("cat .env > /dev/null; git show HEAD", False),
        ("bash -c 'git diff HEAD~1 -- .env'", True),
    ],
    "cmd": [
        ("git log -p | more", False),
        ("type .env.example & git stash list & git show HEAD -- .", False),
        ("type .env > NUL & git show HEAD", False),
        ('cmd /c "git diff HEAD~1 -- .env"', True),
    ],
}[host_dialect()]


@pytest.mark.parametrize(
    "cmd, asked",
    [
        ("git show HEAD", False),
        ("git show HEAD -- .env", True),
        ("git show HEAD:.env", True),
        *IN_THE_HOST_SHELL,
    ],
)
def test_a_command_shows_them_only_when_it_names_one(repo, cmd, asked):
    assert git_shows_named_secret(cmd) is asked
    result = shell_run(root=repo.root, cmd=cmd, runner=HostShellRunner())
    assert result["exit_code"] == 0, result
    assert (SECRET in result["stdout"]) is asked
    left_out = result.get("secret_files_left_out", {})
    assert set(left_out.get("files", [])) == (
        set() if asked else {".env", "κλειδιά/.ssh/", *KEPT[2:]}
    )


def test_a_command_is_read_as_its_own_shell_reads_it(repo):
    # The sandbox on Windows runs PowerShell, where these quotes hold one word. For cmd they don't.
    cmd = "bash -c 'git show HEAD -- .env'"
    assert git_shows_named_secret(cmd, dialect="powershell")
    assert not git_shows_named_secret(cmd, dialect="cmd")

    class Runner:
        def run(self, *, cwd, **_options):
            done = subprocess.run(
                ["git", "show", "HEAD", "--", ".env"], cwd=cwd, capture_output=True
            )
            return subprocess.CompletedProcess(cmd, 0, done.stdout.decode("utf-8"), "")

    for dialect, shown in (("powershell", True), ("cmd", False)):
        result = shell_run(root=repo.root, cmd=cmd, runner=Runner(), dialect=dialect)
        assert (SECRET in result["stdout"]) is shown


def test_a_stash_is_shown_without_them(repo):
    repo.write(".env", f"neu={SECRET}\n")
    repo.write("notes b/x.txt", "τρία\n")
    repo.git("stash", "push", "-q")
    result = shell_run(root=repo.root, cmd="git stash show -p", runner=HostShellRunner())
    assert "τρία" in result["stdout"] and SECRET not in result["stdout"]
    assert result["secret_files_left_out"]["files"] == [".env"]


@pytest.mark.parametrize(
    "words", [("-p",), ("-p", "--graph"), ("-p", "--word-diff=porcelain"), ("-p", "--oneline")]
)
def test_an_output_read_in_pieces_shows_the_same(repo, words):
    printed = repo.git("log", *words)
    whole, names = without_secret_changes(printed)
    choice = random.Random(224)
    for longest in (1, 3, 40, 9000):
        read = SecretChangesFilter()
        shown = []
        for line in _lines(printed):
            while line:
                size = choice.randint(1, longest)
                shown += read.pieces(line[:size])
                assert SECRET not in "".join(shown)
                line = line[size:]
        shown += read.end()
        assert "".join(shown) == whole and read.names == names


def _lines(text):
    lines = [line + "\n" for line in text.split("\n")]
    return [*lines[:-1], lines[-1][:-1]]


@pytest.mark.parametrize(
    "cmd, asked",
    [("git show HEAD", False), ("git log -p -2 1>&2", False), ("git show HEAD -- .env", True)],
)
def test_a_command_in_the_background_shows_them_only_when_it_names_one(repo, cmd, asked):
    manager = TerminalManager(runner=HostBackgroundRunner(), settings=ShellSandboxSettings())
    process = manager.start(cmd=cmd, cwd=repo.root, root=repo.root)
    ended, late = manager.wait_for_output(process, timeout_s=30, until="process_exited")
    assert not late and ended.exit_code == 0
    text = "".join(line.text for line in ended.lines)
    assert (SECRET in text) is asked and ("beispiel=2" in text) is not asked
    assert set(ended.secret_files) == (set() if asked else set(KEPT))
    # Said once, with the lines that leave them out.
    assert manager.read(process, since=ended.next_seq).secret_files == ()
