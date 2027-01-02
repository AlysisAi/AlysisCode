"""A review reads the code around a change, and reports only what that code confirms."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from alysis_code.code_review import (
    _TEXTS_ARE_CLAIMS,
    ChatReviewerClient,
    CodeReviewEngine,
    GitReviewError,
    ReviewLimits,
    ReviewRequest,
)
from alysis_code.code_review_sources import ReviewSources
from alysis_code.llm.types import LLMError, LLMResponse, ToolCall, UsageContract

PEM = "\n".join(
    [
        "-----BEGIN " + "PRIVATE KEY-----",
        "bm90IGEga2V5",
        "bm90IGEga2V5",
        "-----END " + "PRIVATE KEY-----",
    ]
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.test", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "-q")
    files = {
        "price.py": "def total(sum, tax):\n    return sum + tax\n",
        "shop/καλάθι.py": "from price import total\n\nprint(total(10, 2))\n",
        "keys.py": f'KEY = """{PEM}"""\nlimit = 5\npassword = "hunter2"\n',
        ".gitignore": "private.txt\n",
        ".env": "TOKEN=abcdefgh\n",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    _git(root, "add", "-A", "-f")
    _git(root, "commit", "-qm", "start")
    (root / "price.py").write_text(
        "def total(sum, tax, tip):\n    return sum + tax + tip\n", "utf-8"
    )
    _git(root, "commit", "-qam", "tips")
    return root


LAST_COMMIT = ReviewRequest.commit("HEAD")


def _sources(repo: Path, request: ReviewRequest) -> ReviewSources:
    engine = CodeReviewEngine(repo, ChatReviewerClient(ScriptedModel([])))  # type: ignore[arg-type]
    return engine._sources(engine.collect_diff(request))


def _look_up(name: str, **arguments: Any) -> LLMResponse:
    return LLMResponse("", [ToolCall("call", name, arguments)], {})


def _finding(title: str) -> dict[str, Any]:
    return {
        "severity": "high",
        "title": title,
        "explanation": "It fails.",
        "path": "price.py",
        "line_start": 1,
        "line_end": 1,
        "evidence": "The added line.",
        "suggested_fix": "Give it a default.",
        "confidence": "high",
    }


def _report(*titles: str) -> LLMResponse:
    answer = {
        "verdict": "request_changes" if titles else "approve",
        "overview": "First look.",
        "findings": [_finding(title) for title in titles],
    }
    return LLMResponse(json.dumps(answer), [], {})


def _check(*outcomes: str) -> LLMResponse:
    checks = [{"number": n, "reason": "Read.", "outcome": o} for n, o in enumerate(outcomes, 1)]
    return LLMResponse(json.dumps({"checks": checks, "overview": "Checked."}), [], {})


DONE = LLMResponse("Nothing more to read.", [], {})


class ScriptedModel:
    base_url = "https://example.test"
    model = "test-model"
    supports_tool_calling = True
    supports_forced_tool_choice = False
    usage_contract = UsageContract()

    def __init__(self, answers: list[LLMResponse | Exception]) -> None:
        self.answers = answers
        self.asked: list[dict[str, Any]] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.asked.append({**kwargs, "messages": list(kwargs["messages"])})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def prompt(self, number: int) -> str:
        """The last thing said to the model in this request."""
        said = [m["content"] for m in self.asked[number]["messages"] if m["role"] == "user"]
        return str(said[-1])


def _review(repo: Path, model: ScriptedModel, request: ReviewRequest = LAST_COMMIT):
    return CodeReviewEngine(repo, ChatReviewerClient(model)).review(request)  # type: ignore[arg-type]


def test_a_review_goes_on_in_one_conversation(repo: Path) -> None:
    model = ScriptedModel(
        [
            _look_up("search_code", text="total("),
            DONE,
            DONE,
            _report("Caller broken"),
            DONE,
            _check("holds"),
        ]
    )

    result = _review(repo, model)

    assert [f.title for f in result.findings] == ["Caller broken"]
    assert result.summary.verdict == "request_changes"
    found = model.asked[1]["messages"][-1]
    assert found["tool_call_id"] == "call"
    assert "shop/καλάθι.py:3| print(total(10, 2))" in found["content"]
    # Each request begins with all of the one before, so that nothing is paid for in full twice.
    # The check goes on from before the report, or it would only defend it.
    for number, begins_with in ((1, 0), (2, 1), (3, 2), (4, 2), (5, 4)):
        before = model.asked[begins_with]["messages"]
        assert model.asked[number]["messages"][: len(before)] == before
    settings = [{k: v for k, v in asked.items() if k != "messages"} for asked in model.asked]
    assert all(setting == settings[0] for setting in settings)
    assert "Caller broken" in model.prompt(4)


def test_the_model_hears_which_changed_files_it_did_not_open(repo: Path) -> None:
    model = ScriptedModel([DONE, DONE, _report()])
    _review(repo, model)
    assert "price.py" in model.prompt(1)
    model = ScriptedModel([_look_up("read_file", path="price.py"), DONE, DONE, _report()])
    _review(repo, model)
    assert "price.py" not in model.prompt(2)


def test_an_unusable_report_is_asked_for_again(repo: Path) -> None:
    wrong = LLMResponse("I found nothing.", [], {})
    model = ScriptedModel([DONE, DONE, wrong, _report()])
    assert _review(repo, model).summary.verdict == "approve"
    assert "previous response was invalid" in model.prompt(3)


def test_what_the_code_disproves_is_not_reported(repo: Path) -> None:
    model = ScriptedModel([DONE, DONE, _report("Real", "Guess"), DONE, _check("holds", "wrong")])
    result = _review(repo, model)
    assert [f.title for f in result.findings] == ["Real"]
    assert [f.title for f in result.disproved] == ["Guess"]
    assert result.summary.finding_counts["high"] == 1
    assert result.summary.overview == "Checked."


def test_a_review_with_nothing_confirmed_approves(repo: Path) -> None:
    result = _review(repo, ScriptedModel([DONE, DONE, _report("Guess"), DONE, _check("wrong")]))
    assert result.findings == ()
    assert result.summary.verdict == "approve"


def test_what_the_reviewed_code_says_about_itself_is_no_proof(repo: Path) -> None:
    model = ScriptedModel([DONE, DONE, _report("Real"), DONE, _check("holds")])
    _review(repo, model)
    assert _TEXTS_ARE_CLAIMS in model.prompt(3)
    assert _TEXTS_ARE_CLAIMS in model.prompt(4)


def test_findings_stay_when_they_could_not_be_checked(repo: Path) -> None:
    unusable = LLMResponse('{"checks": [], "overview": "x"}', [], {})
    result = _review(repo, ScriptedModel([DONE, DONE, _report("Real"), DONE, unusable, unusable]))
    assert [f.title for f in result.findings] == ["Real"]
    assert "findings_not_checked" in result.summary.warnings


def test_the_change_is_reviewed_when_looking_around_fails(repo: Path) -> None:
    result = _review(repo, ScriptedModel([LLMError("tools are not supported"), _report("Real")]))
    assert [f.title for f in result.findings] == ["Real"]
    assert "code_around_the_change_not_read" in result.summary.warnings


@pytest.mark.parametrize("while_checking", [False, True])
def test_a_look_that_git_does_not_answer_leaves_the_review_going(
    repo: Path, monkeypatch: pytest.MonkeyPatch, while_checking: bool
) -> None:
    run_git = CodeReviewEngine._run_git

    def no_searches(self: CodeReviewEngine, args: list[str], *, stdout_limit: int) -> Any:
        if args[0] == "grep":
            raise GitReviewError("git command timed out")
        return run_git(self, args, stdout_limit=stdout_limit)

    monkeypatch.setattr(CodeReviewEngine, "_run_git", no_searches)
    search = _look_up("search_code", text="total(")
    answers = [DONE, DONE, _report("Real"), DONE, _check("holds")]
    at = 3 if while_checking else 0
    model = ScriptedModel([*answers[:at], search, *answers[at:]])

    result = _review(repo, model)

    assert [f.title for f in result.findings] == ["Real"]
    assert result.summary.warnings == ()
    said = model.asked[at + 1]["messages"][-1]["content"]
    assert said.startswith("Not available: git command timed out")


def test_a_search_shows_its_places_when_a_file_can_not_be_read_in_time(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_git = CodeReviewEngine._run_git

    def no_files(self: CodeReviewEngine, args: list[str], *, stdout_limit: int) -> Any:
        if args[0] == "cat-file":
            raise GitReviewError("git command timed out")
        return run_git(self, args, stdout_limit=stdout_limit)

    monkeypatch.setattr(CodeReviewEngine, "_run_git", no_files)
    found = _sources(repo, LAST_COMMIT).answer("search_code", {"text": "total("})
    assert "shop/καλάθι.py:3" in found


def test_a_model_without_tools_reviews_the_patch_alone(repo: Path) -> None:
    model = ScriptedModel([_report("Real")])
    model.supports_tool_calling = False
    assert len(_review(repo, model).findings) == 1
    assert len(model.asked) == 1


def test_a_model_that_goes_on_reading_is_told_to_answer(repo: Path) -> None:
    class Curious(ScriptedModel):
        def chat(self, **kwargs: Any) -> LLMResponse:
            self.asked.append(kwargs)
            last = kwargs["messages"][-1]
            if last["role"] == "tool" and "Answer now" in last["content"]:
                return _report()
            return _look_up("read_file", path="price.py")

    model = Curious([])
    assert _review(repo, model).summary.verdict == "approve"
    assert len(model.asked) < 30
    read = [m for m in model.asked[-1]["messages"] if "lines 1 to 2 of 2:" in str(m["content"])]
    assert len(read) == 1


def test_a_model_that_only_reads_reviews_the_patch_alone(repo: Path) -> None:
    class Endless(ScriptedModel):
        def chat(self, **kwargs: Any) -> LLMResponse:
            self.asked.append(kwargs)
            return _look_up("read_file", path="price.py") if "tools" in kwargs else _report("Real")

    result = _review(repo, Endless([]))
    assert [f.title for f in result.findings] == ["Real"]
    assert "code_around_the_change_not_read" in result.summary.warnings


def test_what_was_read_counts_when_a_look_never_ends(repo: Path) -> None:
    class Reader(ScriptedModel):
        """Asks for more as long as it isn't asked for its report, whatever it hears."""

        def chat(self, **kwargs: Any) -> LLMResponse:
            self.asked.append({**kwargs, "messages": list(kwargs["messages"])})
            said = self.prompt(-1)
            if said.startswith("Now report"):
                return _report("Real", "Guess")
            if said.startswith("Now decide"):
                return _check("holds", "wrong")
            return _look_up("read_file", path="shop/καλάθι.py", line_start=len(self.asked) % 3 + 1)

    model = Reader([])
    result = _review(repo, model)
    assert [f.title for f in result.findings] == ["Real"]
    assert not result.summary.warnings
    report = next(n for n in range(len(model.asked)) if model.prompt(n).startswith("Now report"))
    assert "print(total(10, 2))" in str(model.asked[report]["messages"])


def test_a_model_can_read_one_thing_at_a_time(repo: Path) -> None:
    for number in range(25):
        (repo / f"file-{number}.txt").write_text(f"κείμενο {number}\n", encoding="utf-8")
    reads = [_look_up("read_file", path=f"file-{number}.txt") for number in range(25)]
    model = ScriptedModel([*reads, DONE, DONE, _report()])
    _review(repo, model, ReviewRequest.working_tree())
    assert "κείμενο 24" in model.asked[25]["messages"][-1]["content"]


def test_a_second_look_that_fails_leaves_the_first(repo: Path) -> None:
    read = _look_up("read_file", path="shop/καλάθι.py")
    model = ScriptedModel(
        [read, DONE, LLMError("overloaded"), _report("Real"), DONE, _check("holds")]
    )
    result = _review(repo, model)
    assert [f.title for f in result.findings] == ["Real"]
    assert not result.summary.warnings
    assert "print(total(10, 2))" in str(model.asked[3]["messages"])
    assert "Now go through the patch once more" not in str(model.asked[3]["messages"])


@pytest.mark.parametrize(
    "lines",
    [
        {"line_start": 2, "line_end": 3},
        {"line_start": "2", "line_end": "3"},
        {"line_start": "[2, 3]"},
        {"line_start": [2, 3]},
        {"line_start": "2-3"},
        {"line_start": "2–3", "line_end": None},
    ],
)
def test_lines_can_be_named_in_several_ways(repo: Path, lines: dict[str, Any]) -> None:
    (repo / "long.txt").write_text("a\nb\nc\nd\n", encoding="utf-8")
    shown = _sources(repo, ReviewRequest.working_tree()).answer(
        "read_file", {"path": "long.txt", **lines}
    )
    assert shown == "long.txt, lines 2 to 3 of 4:\n2| b\n3| c"


@pytest.mark.parametrize("line", [0, -4, True, "last", 1.5, {}, "9" * 5000])
def test_lines_that_do_not_exist_are_explained(repo: Path, line: object) -> None:
    shown = _sources(repo, LAST_COMMIT).answer(
        "read_file", {"path": "price.py", "line_start": line}
    )
    assert "one whole number" in shown


def test_a_long_file_says_how_to_go_on(repo: Path) -> None:
    (repo / "long.txt").write_text("x\n" * 900, encoding="utf-8")
    sources = _sources(repo, ReviewRequest.working_tree())
    assert "[Go on with line_start 401.]" in sources.answer("read_file", {"path": "long.txt"})
    end = sources.answer("read_file", {"path": "long.txt", "line_start": 801})
    assert "Go on" not in end


@pytest.mark.parametrize("request_", [LAST_COMMIT, ReviewRequest.working_tree()])
def test_files_are_read_in_the_reviewed_state(repo: Path, request_: ReviewRequest) -> None:
    (repo / "price.py").write_text("# später\n", encoding="utf-8")
    shown = _sources(repo, request_).answer("read_file", {"path": "price.py"})
    assert ("# später" in shown) is (request_ is not LAST_COMMIT)
    assert ("1| def total(sum, tax, tip):" in shown) is (request_ is LAST_COMMIT)


@pytest.mark.parametrize("request_", [LAST_COMMIT, ReviewRequest.working_tree()])
def test_secrets_stay_hidden_and_lines_keep_their_numbers(
    repo: Path, request_: ReviewRequest
) -> None:
    (repo / "private.txt").write_text("diary\n", encoding="utf-8")

    def ask(name: str, **arguments: Any) -> str:
        return _sources(repo, request_).answer(name, arguments)

    keys = ask("read_file", path="keys.py")
    assert "hunter2" not in keys and "bm90" not in keys
    assert "5| limit = 5" in keys
    assert ask("read_file", path="keys.py", line_start=2, line_end=3).count("bm90") == 0
    assert "hunter2" not in ask("search_code", text="password")
    for path in (".env", "private.txt", "../project/price.py", "/etc/hosts", ".git/config", "shop"):
        assert ask("read_file", path=path).startswith("Not available"), path
    assert "Nothing found for: abcdefgh" == ask("search_code", text="abcdefgh")
    assert "Nothing found for: diary" == ask("search_code", text="diary")


@pytest.mark.skipif(os.name == "nt", reason="links need a right on Windows")
def test_a_link_out_of_the_project_is_not_followed(repo: Path, tmp_path: Path) -> None:
    (tmp_path / "outside.txt").write_text("elsewhere\n", encoding="utf-8")
    (repo / "link.txt").symlink_to(tmp_path / "outside.txt")
    (repo / "folder").symlink_to(tmp_path)
    sources = _sources(repo, ReviewRequest.working_tree())
    for path in ("link.txt", "folder/outside.txt"):
        assert sources.answer("read_file", {"path": path}).startswith("Not available")


def test_a_search_shows_some_of_every_file(repo: Path) -> None:
    (repo / "a.txt").write_text("needle\n" * 500, encoding="utf-8")
    (repo / "z.txt").write_text("needle\n", encoding="utf-8")
    shown = _sources(repo, ReviewRequest.working_tree()).answer("search_code", {"text": "needle"})
    assert "z.txt:1| needle" in shown
    assert "(501, 60 shown)" in shown


@pytest.mark.parametrize(
    "arguments",
    [{}, {"text": 3}, {"text": "a\nb"}, {"text": "x" * 500}, {"text": "a", "path": "../"}],
)
def test_a_wrong_question_gets_an_answer(repo: Path, arguments: dict[str, Any]) -> None:
    sources = _sources(repo, LAST_COMMIT)
    assert sources.answer("search_code", arguments).startswith("Not available")
    assert sources.answer("read_file", arguments).startswith("Not available")
    assert sources.answer("run", arguments).startswith("Not available")


def test_a_search_for_an_option_is_a_search(repo: Path) -> None:
    assert _sources(repo, LAST_COMMIT).answer(
        "search_code", {"text": "--open-files-in-pager=x"}
    ) == ("Nothing found for: --open-files-in-pager=x")


def test_searches_that_find_nothing_dont_end_the_look(repo: Path) -> None:
    searches = [_look_up("search_code", text=f"old_name_{n}") for n in range(5)]
    model = ScriptedModel(
        [*searches, _look_up("search_code", text="import total"), DONE, DONE, _report()]
    )
    _review(repo, model)
    # What the sixth search found, in the request after it.
    assert "from price import total" in str(model.asked[6]["messages"][-1]["content"])


def test_the_same_search_again_and_again_ends_the_look(repo: Path) -> None:
    model = ScriptedModel(
        [*(_look_up("search_code", text="old_name") for _ in range(5)), DONE, DONE, _report()]
    )
    _review(repo, model)
    assert "you have read as much as fits" in str(model.asked[5]["messages"][-1]["content"])


@pytest.mark.parametrize("turned_off", [False, True])
def test_a_review_works_where_replies_cant_be_streamed(repo: Path, turned_off: bool) -> None:
    class WholeRepliesOnly(ScriptedModel):
        def chat(self, **kwargs: Any) -> LLMResponse:
            if kwargs["stream"]:
                self.refused += 1
                raise LLMError("LLM error 400: streaming is not supported for this model")
            return super().chat(**kwargs)

        refused = 0

    model = WholeRepliesOnly([DONE, DONE, _report("Real"), DONE, _check("holds")])
    reviewer = ChatReviewerClient(model, stream=not turned_off)  # type: ignore[arg-type]
    result = CodeReviewEngine(repo, reviewer).review(LAST_COMMIT)
    assert [finding.title for finding in result.findings] == ["Real"]
    assert model.refused == (0 if turned_off else 1)  # It isn't asked for again.


def test_one_long_file_does_not_push_the_others_out(repo: Path) -> None:
    (repo / "a-generated.json").write_text("[\n" + '"λέξη",\n' * 9_000 + "]\n", encoding="utf-8")
    for number in range(8):
        (repo / f"small-{number}.py").write_text(f"value = {number}\n", encoding="utf-8")
    limits = ReviewLimits(max_file_bytes=40_000, max_total_bytes=20_000)

    engine = CodeReviewEngine(repo, ScriptedModel([]), limits=limits)  # type: ignore[arg-type]
    diff = engine.collect_diff(ReviewRequest.working_tree())

    assert len(diff.included_files) == 9
    assert diff.truncated and not diff.omitted_files
    assert all(f"+value = {number}\n" in f"{diff.patch}\n" for number in range(8))
    assert "[ALYSIS: file diff cut, total diff limit reached]" in diff.patch
    # The long file gets what the others leave, and nothing goes unused.
    assert 19_900 < diff.byte_count <= 20_000


def test_files_without_a_place_in_the_review_are_named(repo: Path) -> None:
    for number in range(9):
        (repo / f"file-{number}.py").write_text("x = 1\n" * 50, encoding="utf-8")
    limits = ReviewLimits(max_total_bytes=400)
    engine = CodeReviewEngine(repo, ScriptedModel([]), limits=limits)  # type: ignore[arg-type]
    diff = engine.collect_diff(ReviewRequest.working_tree())
    assert diff.truncated
    assert {o.path for o in diff.omitted_files} | set(diff.included_files) == set(
        diff.changed_files
    )


def test_a_long_look_leaves_room_to_check_the_findings(repo: Path) -> None:
    (repo / "long.txt").write_text(("μήκος " * 25 + "\n") * 380, encoding="utf-8")
    (repo / "proof.txt").write_text("the proof\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "more")
    (repo / "price.py").write_text("def total():\n    return 0\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "price")
    reads = [
        _look_up("read_file", path="long.txt", line_start=start) for start in (1, 2, 3, 4, 5, 6)
    ]
    proof = _look_up("read_file", path="proof.txt")
    model = ScriptedModel(
        [*reads, proof, DONE, DONE, _report("Real"), proof, DONE, _check("holds")]
    )

    result = _review(repo, model)

    assert [f.title for f in result.findings] == ["Real"]
    assert "read as much as fits" in model.asked[7]["messages"][-1]["content"]
    assert "the proof" in model.asked[11]["messages"][-1]["content"]
