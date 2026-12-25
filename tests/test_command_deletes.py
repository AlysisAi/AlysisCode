"""What a command deletes, found without running it (alysis_code.command_deletes)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from alysis_code.command_deletes import MAX_LISTED, command_deletes, files_deleted
from alysis_code.powershell_name_filters import NameFilter, take_name_filters


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    made = tmp_path / "φάκελος 旧"
    (made / "sub").mkdir(parents=True)
    for name in ("α.txt", "β.txt", "日志.log", "a,b.txt", "sub/x.txt", "sub/y.txt"):
        (made / name).write_text("x", encoding="utf-8")
    return made


def found(command: str, folder: Path, dialect: str, **more):
    return command_deletes(command, cwd=folder, dialect=dialect, **more)  # type: ignore[arg-type]


def names(paths, folder: Path) -> list[str]:
    return sorted(Path(path).relative_to(folder).as_posix() for path in paths)


KNOWN = [
    ("powershell", "Remove-Item *.txt", ["a,b.txt", "α.txt", "β.txt"]),
    (
        "powershell",
        "ri -LiteralPath 'α.txt', 'β.txt' -ErrorAction SilentlyContinue",
        ["α.txt", "β.txt"],
    ),
    ("powershell", "Remove-Item 'a,b.txt'", ["a,b.txt"]),
    ("powershell", "@('α.txt', '日志.log') | Remove-Item -Force", ["α.txt", "日志.log"]),
    ("powershell", "$n = 'α'; Remove-Item \"$n.txt\"", ["α.txt"]),
    (
        "powershell",
        "Get-ChildItem . -File -Filter *.log | ForEach-Object { Remove-Item $_.FullName }",
        ["日志.log"],
    ),
    (
        "powershell",
        "$old = gci -Path . -Filter *.log\nforeach ($f in $old) { rm $f.FullName }",
        ["日志.log"],
    ),
    (
        "powershell",
        "foreach ($f in 'α.txt','β.txt') { if (Test-Path $f) { del $f } }",
        ["α.txt", "β.txt"],
    ),
    (
        "powershell",
        "gci sub -Recurse -File | Sort-Object Name | Remove-Item",
        ["sub/x.txt", "sub/y.txt"],
    ),
    ("powershell", "[System.IO.File]::Delete('α.txt')", ["α.txt"]),
    ("powershell", 'powershell -Command "Remove-Item β.txt"', ["β.txt"]),
    ("posix", "rm -f α.txt 日志.log", ["α.txt", "日志.log"]),
    ("posix", "cd sub && rm *", ["sub/x.txt", "sub/y.txt"]),
    ("posix", 'for f in *.log; do rm "$f"; done', ["日志.log"]),
    (
        "posix",
        "find . -name '*.txt' -type f -delete",
        ["a,b.txt", "sub/x.txt", "sub/y.txt", "α.txt", "β.txt"],
    ),
    ("posix", "ls *.log | xargs rm", ["日志.log"]),
    ("posix", "sh -c 'rm α.txt'", ["α.txt"]),
    ("cmd", "del /q *.log", ["日志.log"]),
    ("cmd", 'for %f in (*.log) do del "%f"', ["日志.log"]),
]


@pytest.mark.parametrize("dialect, command, expected", KNOWN)
def test_the_files_are_named_and_counted(folder, dialect, command, expected) -> None:
    result = found(command, folder, dialect)
    assert result is not None and names(result.files, folder) == expected
    assert result.count == len(expected) and not result.patterns and not result.folders
    assert result.recoverable is False


@pytest.mark.parametrize(
    "dialect, command",
    [
        ("powershell", "Remove-Item sub, α.txt -Recurse"),
        ("posix", "rm -r sub α.txt"),
        ("posix", "rm -rf sub sub/x.txt α.txt"),
    ],
)
def test_a_whole_folder_counts_the_files_in_it(folder, dialect, command) -> None:
    result = found(command, folder, dialect)
    assert names(result.folders, folder) == ["sub"] and names(result.files, folder) == ["α.txt"]
    assert result.count == 3 and "with whole folders" in result.sentence()


@pytest.mark.parametrize(
    "dialect, command, pattern",
    [
        (
            "powershell",
            "gci . -Filter *.txt | ForEach-Object { $_.Target } | Remove-Item",
            "*.txt",
        ),
        ("powershell", "Remove-Item later.txt", "later.txt"),
        ("posix", "find . -name '*.txt' -mtime +3 -delete", "*.txt"),
        ("cmd", "rd /s /q build", "build"),
    ],
)
def test_what_cannot_be_listed_is_given_as_the_command_says_it(
    folder, dialect, command, pattern
) -> None:
    result = found(command, folder, dialect)
    assert result is not None and result.count is None and not result.files
    assert result.patterns == (str(folder / pattern),)
    assert result.sentence() == f"Deletes files for good: {folder / pattern}."


@pytest.mark.parametrize(
    "command",
    [
        *("del /s /q *.txt", "del /S/Q *.txt", "del/f/q/s *.txt", "del /a/s *.txt"),
        *("erase *.txt /S", "del *.txt /q/s", "del *.txt/s", 'del "*.txt"/F/S', "del /sq *.txt"),
        *("@del /s/q *.txt", "if exist α.txt del/s/q *.txt", "for %f in (*.txt) do del /s/q %f"),
    ],
)
@pytest.mark.parametrize("dialect", ["cmd", "powershell"])
def test_a_delete_in_all_folders_below_never_looks_like_one_folder(
    folder, command, dialect
) -> None:
    (folder / "Ω" / "κάτω").mkdir(parents=True, exist_ok=True)
    (folder / "Ω" / "κάτω" / "δ.txt").write_text("x", encoding="utf-8")
    if dialect == "powershell":
        command = f"cmd /c '{command}'"
    result = found(command, folder, dialect)
    assert result.count is None and not result.files
    assert result.patterns == (str(folder / "*.txt"),) and result.others
    assert result.sentence().endswith("*.txt, and others that can't be told beforehand.")


@pytest.mark.parametrize(
    ("dialect", "command", "longer"),
    [
        ("cmd", "del *.doc", "Σύμβαση.docx"),
        ("cmd", "del /q *.DOC", "plan.docx"),
        ("cmd", "for %f in (*.doc) do del %f", "plan.docm"),
        ("powershell", 'cmd /c "del *.doc"', "plan.docx"),
        ("powershell", "Get-ChildItem -Filter *.doc | Remove-Item", "plan.docx"),
        ("cmd", "del *1.doc", "Größe und Farbe.doc"),
    ],
)
def test_a_pattern_that_windows_also_reads_on_short_names_is_not_given_a_number(
    tmp_path, dialect, command, longer
) -> None:
    (tmp_path / "old1.DOC" if "DOC" in command else tmp_path / "old1.doc").write_text("x")
    before = found(command, tmp_path, dialect)
    assert before.count == 1 and not before.others
    (tmp_path / longer).write_text("x")
    result = found(command, tmp_path, dialect)
    assert result.count is None and result.others
    assert not any(longer in path for path in result.files)
    # The other shells and patterns look at the name as it is written.
    assert found("rm *.doc", tmp_path, "posix").others is False
    assert found("del *.do", tmp_path, "cmd").others is False


@pytest.mark.parametrize(
    "command, expected",
    [
        # As a model writes it: the folder and the list in variables, a check, then the delete.
        (
            "$folder='{}'; $targets=@(Get-ChildItem -LiteralPath $folder -File | Where-Object "
            "{ $_.Name.StartsWith('α', [System.StringComparison]::Ordinal) }); "
            "if ($targets.Count -ne 1) { throw 'x' }; $targets | Remove-Item -Force",
            ["α.txt"],
        ),
        ("gci -File | ? { $_.Extension -eq '.TXT' } | ri", ["a,b.txt", "α.txt", "β.txt"]),
        ("gci -File | ? { $_.Extension -ne '.txt' } | ri", ["日志.log"]),
        ("gci | where Name -like '日*' | ri", ["日志.log"]),
        ("gci | ? { $_.Name -match '^(α)' } | ri", None),
        ("gci | ? { $_.Name -match '^α|志\\.log$' } | ri", ["α.txt", "日志.log"]),
        ("gci -File | ? { $_.Name -notlike '*.txt' } | % { ri $_.FullName }", ["日志.log"]),
        (
            "gci | ? { -not $_.PSIsContainer -and ($_.BaseName -in @('α', 'Β')) } | ri",
            ["α.txt", "β.txt"],
        ),
        (
            "gci -File | ? { $_.BaseName -eq 'α' -or $_.Name -like '*.log' } | ri",
            ["α.txt", "日志.log"],
        ),
        ("$p = '日'; gci | ? { $_.Name.StartsWith($p, 'Ordinal') } | ri", ["日志.log"]),
        ("gci | ? { !$_.Name.Contains('.t') } | ? { $_.Name -like '*.log' } | ri", ["日志.log"]),
        (
            "$old = gci | ? { $_.Name.EndsWith('.log') }\nforeach ($f in $old) { del $f }",
            ["日志.log"],
        ),
        ("@(gci *.log) | ri", ["日志.log"]),
        ("$t = gci | ? { $_.Name -like 'β*' }; $t.Count; $t | ri", ["β.txt"]),
        ("$t = gci -File; $t = $t | ? { $_.Name -like 'β*' }; $t | ri", ["β.txt"]),
        # Nothing but the names is known beforehand, and no list is better than a wrong one.
        ("gci -File | ? { $_.Length -gt 9 } | ri", None),
        ("gci -File | ? { $_.Name -like '*.txt' -and $_.Length -gt 9 } | ri", None),
        (
            "gci -File | ? { $_.Name -like 'α*' -or $_.Name -like 'β*' -and $_.Name -like '*.log' } | ri",
            None,
        ),
        ("gci -File | ? { -not ($_.Name -like 'α*') } | ri", None),
        ("gci -File | ? { $_.Name -like $env:P } | ri", None),
        ('gci -File | ? { $_.Name -like "$p*" } | ri', None),
        ("$p='α'; $p+='β'; gci -File | ? { $_.Name.StartsWith($p) } | ri", None),
        ("$p='α.txt'; gci -File | ? { Test-Name($p) } | ri", None),
        ("gci -File | ? { $_.Name -like '[αβ]*' } | ri", None),
        ("gci -File | ? { $_.Name -like 'nothing*' } | ri", None),
        ("gci -File | Select-Object -First 1 | ri", None),
        ("gci -File -Exclude *.log | ri", None),
        ("Remove-Item * -Exclude *.log", None),
    ],
)
def test_a_pick_by_name_is_followed_and_any_other_is_some_of_the_folder(
    folder, command, expected
) -> None:
    result = found(command.replace("{}", str(folder)), folder, "powershell")
    if expected is not None:
        assert names(result.files, folder) == expected and result.count == len(expected)
        assert not result.patterns and not result.within and not result.folders
        return
    payload = result.as_payload()
    assert payload["within"] == [str(folder)] and payload["count"] is None
    assert not payload["files"] and not payload["folders"] and not payload["patterns"]
    assert result.sentence().startswith("Deletes some") and str(folder) in result.sentence()


def test_the_card_says_from_how_many_files_the_pick_is_made(folder) -> None:
    result = found("gci -File | ? { $_.Length -gt 9 } | ri", folder, "powershell")
    assert result.sentence() == f"Deletes some of the 4 files in {folder} for good."
    assert result.as_payload()["within_count"] == 4
    result = found("gci *.txt | ? { $_.Length -gt 9 } | ri; ri 日志.log", folder, "powershell")
    assert result.sentence() == (
        f"Deletes files for good: {folder / '日志.log'}, some of the 3 files named *.txt in {folder}."
    )
    # A folder among them could go with everything in it.
    result = found("gci | ? { $_.Length -gt 9 } | ri -Recurse", folder, "powershell")
    assert result.sentence() == f"Deletes some files in {folder} for good."
    # A path that isn't there may be made by the command: no folder to speak of.
    result = found("gci later | ? { $_.Length -gt 9 } | ri", folder, "powershell")
    assert not result.within and result.patterns == (str(folder / "later" / "*"),)


def test_a_name_alone_is_a_file_in_the_commands_own_folder(folder) -> None:
    assert found("gci *.log | % { ri $_.Name }", folder, "powershell").count is None
    assert found("gci -File | % { ri $_.Name }", folder, "powershell").count == 4
    assert found("gci sub | % { ri $_.Name }", folder, "powershell").count is None


@pytest.mark.parametrize(
    "test, name, picked",
    [
        ("$_.Name.StartsWith('Rechnung')", "Rechnung 1.pdf", True),
        ("$_.Name.StartsWith('Rechnung')", "rechnung 1.pdf", False),
        ("$_.Name.StartsWith('c')", "chleba.txt", None),  # one letter in Czech
        ("$_.Name.StartsWith('strasse')", "straße.txt", None),  # equal in Windows PowerShell
        ("$_.Name.StartsWith('é')", "e\u0301.txt", None),
        ("$_.Name.StartsWith('é', 'Ordinal')", "e\u0301.txt", False),
        ("$_.Name -like 'ΦΑΚΕΛΟΣ*'", "φακελος.txt", None),  # systems differ about the last ς
        ("$_.Name -like 'φακελος*'", "φακελος.txt", True),
        ("$_.Name -eq 'I.txt'", "ı.txt", None),
        ("$_.Name -eq 'a.txt'", "b.txt", False),
        ("$_.Name -match '.txt$'", "atxt", True),
        ("$_.Name -match '\\.txt$'", "atxt", False),
        ("$_.Extension -eq ''", "README", True),
        ("$_.BaseName -eq 'a.b'", "a.b.txt", True),
    ],
)
def test_a_name_that_systems_compare_differently_is_not_decided(test, name, picked) -> None:
    filters: list[NameFilter | str] = []
    take_name_filters(f"gci | ? {{ {test} }} | ri", "Mark", filters)
    assert filters[0].picks(name, folder=False) is picked


@pytest.mark.parametrize(
    "dialect, command",
    [
        ("powershell", "Remove-Item (Get-Content list.txt)"),
        ("powershell", 'foreach ($n in 1..9) { Remove-Item "f$n.txt" }'),
        ("posix", "rm $(cat list)"),
        ("posix", "cat list | xargs rm"),
        ("posix", "git clean -fdx"),
        ("posix", "python3 -c 'import os; os.remove(open(\"list\").read())'"),
        ("posix", "node -e 'require(\"fs\").rmSync(process.env.X)'"),
    ],
)
def test_a_delete_that_cannot_be_followed_is_still_said(folder, dialect, command) -> None:
    result = found(command, folder, dialect)
    assert result is not None and result.count is None and not result.files
    assert result.sentence().startswith("Deletes files for good")


@pytest.mark.parametrize(
    "dialect, command",
    [
        ("powershell", "Write-Output 'Remove-Item α.txt'; Get-ChildItem | Select-Object Name"),
        ("powershell", "Remove-Item *.txt -WhatIf"),
        ("posix", "echo rm α.txt; grep -r 'rm -rf' ."),
        ("posix", "git clean -n; git status"),
        ("posix", "rsync -a a/ b/"),
        ("cmd", "echo del α.txt"),
        ("posix", ""),
    ],
)
def test_a_command_that_deletes_nothing_says_nothing(folder, dialect, command) -> None:
    assert found(command, folder, dialect) is None


def test_the_recycle_bin_is_said(folder) -> None:
    result = found("trash α.txt", folder, "posix")
    assert result.recoverable is True and "to the recycle bin" in result.sentence()
    assert found("trash α.txt; rm β.txt", folder, "posix").recoverable is None


def test_folders_that_may_not_be_read_and_network_paths_are_not_looked_at(folder, monkeypatch):
    result = found("rm *.txt", folder, "posix", may_look=lambda path: False)
    assert result.patterns == (str(folder / "*.txt"),) and not result.files
    looked: list[str] = []
    real = os.lstat
    monkeypatch.setattr(os, "lstat", lambda path, **k: looked.append(str(path)) or real(path, **k))
    result = found(r"Remove-Item \\\\server\\share\\*.txt, \\\\server\\a.txt", folder, "powershell")
    assert len(result.patterns) == 2 and not any("server" in path for path in looked)


def test_a_very_large_folder_stays_bounded(folder, monkeypatch) -> None:
    monkeypatch.setattr("alysis_code.command_deletes._MAX_LOOKED_AT", 3)
    result = found("rm *.txt", folder, "posix")
    assert result.count is None and result.patterns


def test_the_list_is_bounded_and_the_count_is_not(tmp_path) -> None:
    result = files_deleted([f"{n}.txt" for n in range(MAX_LISTED + 5)], root=tmp_path)
    payload = result.as_payload()
    assert len(payload["files"]) == MAX_LISTED and payload["count"] == MAX_LISTED + 5


def test_a_name_cannot_break_the_line(tmp_path) -> None:
    sentence = files_deleted(["a\nApproved.txt"], root=tmp_path).sentence()
    assert "\n" not in sentence


FOLDER_CHANGES = [
    # The folder of the delete counts, not the one the command ends in.
    ("posix", "rm α.txt && cd sub && make", ["α.txt"]),
    ("posix", "cd sub && rm x.txt && cd .. && ls", ["sub/x.txt"]),
    ("posix", "cd sub\nrm x.txt\ncd ..\nrm α.txt", ["sub/x.txt", "α.txt"]),
    ("posix", "f=α.txt; cd sub; cd ..; rm $f", ["α.txt"]),
    ("powershell", "Remove-Item α.txt; Set-Location sub", ["α.txt"]),
    ("powershell", "$f = Get-Item α.txt; Set-Location sub; Remove-Item $f", ["α.txt"]),
    ("powershell", "$f = 'x.txt'; Set-Location sub; Remove-Item $f", ["sub/x.txt"]),
    ("powershell", "Set-Location sub; [IO.File]::Delete('α.txt')", ["α.txt"]),
    ("cmd", "del α.txt & cd sub", ["α.txt"]),
    # A change that ends with its group, shell, pipe or background job.
    ("posix", "(cd sub && ls); rm α.txt", ["α.txt"]),
    ("posix", "v=$(cd sub && pwd); rm α.txt", ["α.txt"]),
    ("posix", "sh -c 'cd sub'; rm α.txt", ["α.txt"]),
    ("posix", "cd sub | cat; rm α.txt", ["α.txt"]),
    ("posix", "cd sub & rm α.txt", ["α.txt"]),
    ("powershell", 'cmd /c "cd sub && del x.txt"; Remove-Item α.txt', ["sub/x.txt", "α.txt"]),
    # There and back.
    ("posix", "pushd sub; rm x.txt; popd; rm α.txt", ["sub/x.txt", "α.txt"]),
    ("powershell", "Push-Location sub; ri x.txt; Pop-Location; ri α.txt", ["sub/x.txt", "α.txt"]),
    ("cmd", "pushd sub & del x.txt & popd & del α.txt", ["sub/x.txt", "α.txt"]),
    ("posix", "cd sub || exit 1; rm x.txt", ["sub/x.txt"]),
]


@pytest.mark.parametrize("dialect, command, expected", FOLDER_CHANGES)
def test_a_file_is_named_in_the_folder_its_delete_runs_in(
    folder, dialect, command, expected
) -> None:
    result = found(command, folder, dialect)
    assert names(result.files, folder) == expected
    assert result.count == len(expected) and not result.patterns


@pytest.mark.parametrize(
    "dialect, command",
    [
        ("posix", "cd missing; rm α.txt"),
        ("posix", "true || cd sub && rm α.txt"),
        ("posix", "cd sub || rm α.txt"),
        ("posix", "test -e Ω && cd sub; rm α.txt"),
        ("posix", "if [ -e Ω ]; then cd sub; fi; rm α.txt"),
        ("posix", "case $1 in Ω) cd sub;; esac; rm α.txt"),
        ("posix", "for n in 1 2; do cd sub; rm α.txt; done"),
        ("posix", 'for d in sub 旧; do cd "$d"; rm α.txt; cd ..; done'),
        ("posix", "cd -; rm α.txt"),
        ("powershell", "if ($x) { Set-Location sub }; Remove-Item α.txt"),
        ("powershell", "foreach ($n in 1..3) { cd sub; ri α.txt }"),
        ("cmd", "if exist Ω cd sub\ndel α.txt"),
    ],
)
def test_no_folder_is_said_when_it_is_only_known_later(folder, dialect, command) -> None:
    result = found(command, folder, dialect)
    assert result.count is None and not result.files and result.patterns == ("α.txt",)
    assert result.sentence() == "Deletes files for good: α.txt (folder not certain)."


def test_a_folder_that_is_not_certain_is_not_mixed_with_one_that_is(folder) -> None:
    result = found("rm α.txt; cd missing; rm β.txt", folder, "posix")
    assert result.sentence() == (
        f"Deletes files for good: {folder / 'α.txt'}, β.txt (folder not certain)."
    )


def test_several_commands_each_start_in_the_same_folder(folder) -> None:
    result = command_deletes(["cd sub && ls", "rm α.txt"], cwd=folder, dialect="posix")
    assert names(result.files, folder) == ["α.txt"] and result.count == 1


@pytest.mark.parametrize(
    "dialect, command",
    [
        ("posix", "f=α.txt; read f; rm $f"),
        ("posix", "f=α; f+=.txt; rm $f"),
        ("posix", "f=α.txt; if [ -e Ω ]; then f=β.txt; fi; rm $f"),
        ("posix", "f=α.txt; test -e Ω && f=β.txt; rm $f"),
        ("powershell", "$f = 'α.txt'; if ($x) { $f = 'β.txt' }; Remove-Item $f"),
        ("cmd", "set f=α.txt & set /p f=Datei: & del %f%"),
    ],
)
def test_a_value_that_can_have_changed_names_no_file(folder, dialect, command) -> None:
    result = found(command, folder, dialect)
    assert result.count is None and not result.files and not result.patterns


@pytest.mark.parametrize(
    "dialect, command",
    [
        ("posix", 'for f in *.txt; do [ "$f" != α.txt ] && rm "$f"; done'),
        ("posix", 'for f in *.txt; do if [ "$f" = α.txt ]; then continue; fi; rm "$f"; done'),
        ("posix", 'for f in *.txt; do case "$f" in α*) ;; *) rm "$f";; esac; done'),
        ("powershell", "gci *.txt | % { if ($_.Name -ne 'α.txt') { ri $_.FullName } }"),
        ("powershell", "foreach ($f in gci *.txt) { if ($f.Length -gt 9) { continue }; ri $f }"),
        ("cmd", 'for %f in (*.txt) do if not "%f"=="α.txt" del "%f"'),
    ],
)
def test_a_loop_that_leaves_files_out_deletes_some_of_them(folder, dialect, command) -> None:
    result = found(command, folder, dialect)
    assert result.sentence() == f"Deletes some of the 3 files named *.txt in {folder} for good."


@pytest.mark.parametrize(
    "dialect, command, expected",
    [
        ("posix", "rm [^α]*.txt", ["a,b.txt", "β.txt"]),
        ("posix", "rm [!α]*.txt", ["a,b.txt", "β.txt"]),
        (
            "powershell",
            "Get-ChildItem *.txt -Recurse | Remove-Item",
            ["a,b.txt", "sub/x.txt", "sub/y.txt", "α.txt", "β.txt"],
        ),
        ("cmd", "if exist α.txt del α.txt", ["α.txt"]),
        ("cmd", 'if /i not "%1"=="Ω" del /q α.txt', ["α.txt"]),
        ("cmd", "for %f in (*.log) do if exist %f del %f", ["日志.log"]),
        ("posix", "env -u X rm α.txt", ["α.txt"]),
        ("posix", "sudo -u ana timeout -k 3 5 rm α.txt", ["α.txt"]),
    ],
)
def test_a_pattern_a_condition_or_a_runner_does_not_hide_which_files_go(
    folder, dialect, command, expected
) -> None:
    result = found(command, folder, dialect)
    assert names(result.files, folder) == expected and result.count == len(expected)


def test_git_rm_is_a_delete_unless_the_files_stay(folder) -> None:
    assert names(found("git rm -f α.txt", folder, "posix").patterns, folder) == ["α.txt"]
    assert found("git rm --cached α.txt", folder, "posix") is None
    assert found("command -v rm", folder, "posix") is None


def test_a_folder_inside_a_deleted_folder_is_not_counted_twice(folder) -> None:
    (folder / "sub" / "βαθιά").mkdir()
    (folder / "sub" / "βαθιά" / "z.txt").write_text("x", encoding="utf-8")
    result = found("rm -rf sub sub/βαθιά", folder, "posix")
    assert names(result.folders, folder) == ["sub"] and result.count == 3


@pytest.mark.parametrize(
    "command",
    [
        "rm -r sub; cd sub; rm x.txt",
        "mv sub Ω; cd sub; rm x.txt",
        "if test -e Ω; then pushd sub; else popd; fi; rm x.txt",
    ],
)
def test_a_folder_the_command_took_away_or_left_in_one_case_is_not_certain(folder, command) -> None:
    result = found(command, folder, "posix")
    assert "x.txt" in result.patterns and result.count is None


@pytest.mark.parametrize(
    ("dialect", "command"),
    [
        ("posix", "σβήσε(){ rm α.txt; }; cd sub; σβήσε"),
        ("posix", "function f {\n  rm α.txt\n}\ncd sub\nf"),
        ("posix", "go() { cd sub; }\ngo\nrm α.txt"),
        ("powershell", "function f($x) { Remove-Item α.txt }; cd sub; f 1"),
        ("powershell", "$f = { ri α.txt }; cd sub; & $f"),
        ("posix", "env --chdir=sub rm α.txt"),
        ("posix", "env -C sub rm α.txt"),
        ("posix", "sudo -D sub rm α.txt"),
        ("posix", "sudo -i rm α.txt"),
        ("posix", "cd missing/..; rm α.txt"),
        ("posix", "sudo -i sh -c 'rm α.txt'"),
        ("posix", "env --chdir=sub bash -c 'rm α.txt'"),
        ("posix", "f() { cd sub; }; eval f; rm α.txt"),
        ("posix", "CDPATH=sub; cd sub && rm α.txt"),
        ("powershell", "$f = { cd sub }; & $f; rm α.txt"),
        ("powershell", "$f = { cd sub }; $f.Invoke(); rm α.txt"),
    ],
)
def test_a_folder_that_is_only_known_later_is_not_guessed(folder, dialect, command) -> None:
    deletes = found(command, folder, dialect)
    assert deletes is not None and deletes.count is None
    assert not deletes.files and deletes.patterns == ("α.txt",)
    assert "folder not certain" in deletes.sentence()


@pytest.mark.parametrize(
    ("dialect", "command", "expected"),
    [
        ("posix", "timeout --signal KILL 5 rm α.txt", ["α.txt"]),
        ("posix", "sudo -nu ana rm α.txt", ["α.txt"]),
        ("posix", "env -S 'rm α.txt'", ["α.txt"]),
        ("posix", "env --chdir=sub true; rm α.txt", ["α.txt"]),
        ("posix", "# don't keep it\nrm α.txt  # it's old", ["α.txt"]),
        ("powershell", "<# don't #> # it's old\nri α.txt", ["α.txt"]),
        ("powershell", "@'\ndon't\n'@ | Set-Content x.md\nRemove-Item α.txt", ["α.txt"]),
        ("powershell", 'Write-Host "say `"don\'t`""; ri α.txt', ["α.txt"]),
        ("posix", "cat > run.sh <<'E'\ncd sub\nrm 日志.log # don't\nE\nrm α.txt", ["α.txt"]),
        ("posix", "bash <<E\ncd sub\nrm x.txt\nE\nrm α.txt", ["sub/x.txt", "α.txt"]),
        ("posix", "echo $((1<<2)); rm α.txt", ["α.txt"]),
        ("posix", "rm {α,β}.txt", ["α.txt", "β.txt"]),
        ("posix", "n=α; N=β; rm ${n}.txt", ["α.txt"]),
        ("cmd", "cd sub & cd..& del α.txt", ["α.txt"]),
        ("cmd", "@del α.txt", ["α.txt"]),
        ("cmd", "del/f/q α.txt", ["α.txt"]),
        ("posix", 'echo "$(printf "closes #12")" && rm α.txt', ["α.txt"]),
        ("posix", 'echo "$(echo "it\'s (x)")"; rm α.txt', ["α.txt"]),
        ("powershell", '"$(echo "a # b")"; rm α.txt', ["α.txt"]),
        ("powershell", "echo “see #12 here”; rm α.txt", ["α.txt"]),
        ("powershell", 'write-host "C:\\d``"; rm α.txt; write-host "ok"', ["α.txt"]),
        ("posix", "eval 'cd sub'; rm x.txt", ["sub/x.txt"]),
        ("posix", "v=α; export v=β; rm $v.txt", ["β.txt"]),
        ("posix", "ls -d *.log | xargs rm", ["日志.log"]),
        ("powershell", "function g { cd sub }; npm run g; rm α.txt", ["α.txt"]),
        ("cmd", "if exist α.txt @del α.txt", ["α.txt"]),
        ("cmd", 'for %f in (*.log) do @del "%f"', ["日志.log"]),
    ],
)
def test_text_is_no_command_and_every_spelling_of_one_is(
    folder, dialect, command, expected
) -> None:
    deletes = found(command, folder, dialect)
    assert deletes is not None
    assert names(deletes.files, folder) == expected and deletes.count == len(expected)


@pytest.mark.parametrize(
    "command",
    [
        "cat <<E | sh\nrm α.txt\nE",
        "(cat <<E\nrm α.txt\nE\n) | sh",
        "{ bash; } <<E\nrm α.txt\nE",
        "sudo -i <<E\nrm α.txt\nE",
        'bash -c "$(cat <<E\nrm α.txt\nE\n)"',
        "cat > σημ.txt <<E\n$(rm α.txt)\nE",
        "cat > run.sh <<'E'\nrm α.txt\nE\nsh run.sh",
        "echo `rm α.txt`",
        'echo "$(rm α.txt)"',
        "f() { d=sub; }; d=.; f; rm $d/x.txt",
        "ls s* | xargs rm",
    ],
)
def test_text_that_may_be_run_after_all_is_reported(folder, command) -> None:
    deletes = found(command, folder, "posix")
    assert deletes is not None and deletes.count is None and not deletes.files
    # Next to a delete that is known, the list says that it isn't all.
    both = found(f"rm 日志.log\n{command}", folder, "posix")
    assert both is not None and both.others and names(both.files, folder) == ["日志.log"]


def test_text_that_only_goes_to_a_file_is_no_delete(folder) -> None:
    for command in (
        "cat > run.sh <<'E'\nrm α.txt\nE",
        "tee run.sh <<E >/dev/null\nrm α.txt\nE",
        "cat > LÉEME.md <<'E'\nrm α.txt\nE\ngit add LÉEME.md",
        "cat > σημ.md <<E\nrm α.txt costs $(date)\nE",
        "git commit -m \"$(cat <<'E'\nArregla el título del informe, drop the rm call\nE\n)\"",
        "python3 - <<'E'\nprint('Resumen del mes')\nE",
    ):
        assert found(command, folder, "posix") is None


def test_a_delete_inside_a_text_that_cannot_be_read_is_still_reported(folder) -> None:
    for inside in (
        "ls\nrm α.txt",
        "find . -name 'α*' -exec rm {} +",
        "ls α* | xargs -r rm",
        "/bin/rm α.txt",
        "A=1 rm α.txt",
        "cd sub && rm γ.txt",
    ):
        deletes = found(f'echo "έγινε: $({inside})"', folder, "posix")
        assert deletes is not None, inside
        assert names(deletes.files, folder) == ["α.txt"] if deletes.count else not deletes.files


def test_a_typographic_quote_inside_a_name_stays_what_it_is(folder) -> None:
    for name in ("Ana’s notes.txt", "Ana's notes.txt"):
        (folder / name).write_text("x", encoding="utf-8")
    for command in ('Remove-Item "Ana’s notes.txt"', "gci “Ana’s*” | ri"):
        deletes = found(command, folder, "powershell")
        assert deletes is not None and names(deletes.files, folder) == ["Ana’s notes.txt"]


@pytest.mark.parametrize(
    "command, expected",
    [
        ("$f = 'α.txt',\n  'β.txt'; Remove-Item $f", ["α.txt", "β.txt"]),
        ("$f = @(\n  'α.txt'  # ένα\n  'β.txt'\n)\nRemove-Item $f", ["α.txt", "β.txt"]),
        ("$f = @(\r\n  'α.txt',\r\n  'β.txt'\r\n)\r\nri $f", ["α.txt", "β.txt"]),
        ("$f = 'α.txt'; $f += 'β.txt'; $f = 'β.txt'; ri $f", ["β.txt"]),
        ("$d = 'sub'; $f = \"$d/x.txt\", 'α.txt'; ri $f", ["sub/x.txt", "α.txt"]),
        ("gci *.txt |  # όλα\n  ? { $_.Name -ne 'α.txt' } |\n  ri -Force", ["a,b.txt", "β.txt"]),
        ("$n = 0; 'α.txt', 'β.txt' | % { ri $_; $n += 1 }", ["α.txt", "β.txt"]),
    ],
)
def test_a_powershell_list_is_read_whole(folder, command, expected) -> None:
    (folder / "sub" / "x.txt").write_text("x", encoding="utf-8")
    deletes = found(command, folder, "powershell")
    assert deletes is not None and names(deletes.files, folder) == expected
    assert deletes.count == len(expected)


@pytest.mark.parametrize(
    "value",
    [
        "@('α.txt'); $f += @('β.txt')",
        "@()\n$f += 'α.txt'\n$f += 'β.txt'",
        "@('α.txt'); $f += Get-ChildItem sub",
        "'α.txt'; $f+='β.txt'",
        "@(\n  Get-Item α.txt\n  Get-ChildItem sub\n)",
        "@('α.txt') + @('β.txt')",
        "'α' + '.txt'",
        "'α'+'.txt'",
        "'α.txt','β.txt' -replace 'txt','md'",
        "'α.txt'; $f = $f.Replace('α', 'β')",
        "'α.txt', (Join-Path sub x)",
        "Join-Path sub 'α.txt'",
        "[System.Collections.ArrayList]@('α.txt'); $f.Add('β.txt')",
    ],
)
def test_a_powershell_value_that_is_worked_out_names_no_file(folder, value) -> None:
    deletes = found(f"$f = {value}\nRemove-Item $f", folder, "powershell")
    assert deletes is not None and deletes.count is None
    assert not (deletes.files or deletes.folders or deletes.patterns)


def test_a_value_that_is_set_on_a_condition_is_not_certain(folder) -> None:
    for word in ("", "export "):
        command = f'd=α.txt; [ -n "$X" ] && {word}d=β.txt; rm "$d"'
        deletes = found(command, folder, "posix")
        assert deletes is not None and deletes.count is None and not deletes.files


def test_a_pattern_with_a_slash_at_its_end_picks_folders_only(folder) -> None:
    deletes = found("rm -rf */", folder, "posix")
    assert deletes is not None and not deletes.files
    assert names(deletes.folders, folder) == ["sub"] and deletes.count == 2


def test_what_a_trap_or_another_user_deletes_is_reported(folder) -> None:
    for command in ("trap 'rm -f α.txt' EXIT; ls", "su - ana -c 'rm α.txt'"):
        deletes = found(command, folder, "posix")
        assert deletes is not None and deletes.patterns == ("α.txt",)


@pytest.mark.parametrize(
    ("dialect", "command"),
    [
        ("posix", 'rm α.txt; rm -rf "$X"'),
        ("posix", "rm α.txt $(cat list)"),
        ("posix", "rm α.txt {1..3}.txt"),
        ("posix", "rm α.txt; ls sub | xargs rm"),
        ("posix", "rm α.txt; echo 'open\nrm β.txt"),
        ("cmd", 'del α.txt & rd /s /q "%X%"'),
        ("powershell", "Remove-Item α.txt; Remove-Item $env:TEMP\\x -Recurse"),
    ],
)
def test_a_list_that_misses_something_says_so(folder, dialect, command) -> None:
    deletes = found(command, folder, dialect)
    assert deletes is not None and deletes.count is None
    assert "α.txt" in deletes.sentence()
    assert deletes.sentence().endswith(", and others that can't be told beforehand.")
    assert deletes.as_payload()["others"] is True


def test_the_folder_above_a_link_is_the_one_the_shell_uses(folder) -> None:
    (folder / "far" / "deep").mkdir(parents=True)
    (folder / "far" / "α.txt").write_text("x", encoding="utf-8")
    try:
        (folder / "link").symlink_to(folder / "far" / "deep", target_is_directory=True)
    except OSError:
        pytest.skip("links can't be made here")
    expected = ["α.txt" if os.name == "nt" else "far/α.txt"]
    for command in ("rm link/../α.txt", "cd link && rm ../α.txt"):
        deletes = found(command, folder, "posix")
        assert deletes is not None and names(deletes.files, folder) == expected
    kept = found("cd link && cd .. && rm α.txt", folder, "posix")
    assert kept is not None and names(kept.files, folder) == ["α.txt"]


def test_a_very_long_command_is_answered_soon_and_never_as_complete(folder) -> None:
    rows = (f"$x{n} = gci | ? {{$_.Length -gt {n}}}\n$x{n} | ri\n" for n in range(20_000))
    started = time.monotonic()
    deletes = found("".join(rows), folder, "powershell")
    assert time.monotonic() - started < 20
    assert deletes is not None and deletes.count is None and deletes.others
