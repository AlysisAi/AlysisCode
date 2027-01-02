"""A review can be given to one of several models, by what was asked for and what the change does."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from alysis_code.cancellation import CooperativeCancellationError
from alysis_code.cli_impl.tui import review_client
from alysis_code.code_review import CodeReviewEngine, ReviewLimits, ReviewRequest
from alysis_code.config import AppConfig, ConfigError
from alysis_code.ide.stdio_bridge import _code_review_request
from alysis_code.llm.types import LLMError
from alysis_code.profile_presets import PRESET_BY_KEY, make_profile_from_preset
from alysis_code.provider_auth import ProviderAuthError
from alysis_code.review_choice import CHOICE_SCHEMA, ReviewerChoice
from alysis_code.review_service import ReviewCancellationToken, make_request


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Review Test")
    _git(root, "config", "user.email", "review@example.invalid")
    (root / "REVIEW.md").write_text("Πληρωμές: πάντα σε βάθος.\n", encoding="utf-8")
    (root / "pay.py").write_text("fee = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "first")
    (root / "pay.py").write_text("fee = 2\n")
    (root / "long.txt").write_text("line\n" * 4_000)
    return root


class Reviewer:
    """Answers the question who reviews with ``picks``, and reviews with an empty report."""

    def __init__(self, *picks: object, fails: Exception | None = None) -> None:
        self.picks, self.fails = list(picks), fails
        self.asked: list[str] = []
        self.reviewed: list[str] = []

    def review(self, *, user_prompt: str, response_schema: object, **_: object) -> object:
        if response_schema is CHOICE_SCHEMA:
            self.asked.append(user_prompt)
            pick = self.picks.pop(0)
            if isinstance(pick, Exception):
                raise pick
            return pick if isinstance(pick, dict) else {"reviewer": pick, "reason": "Επειδή."}
        self.reviewed.append(user_prompt)
        if self.fails is not None:
            raise self.fails
        return {"verdict": "comment", "overview": "Read.", "findings": []}


def _review(repo: Path, ordinary: Reviewer, *others: Reviewer, instructions: str = "", **limits):
    choices = [
        ReviewerChoice(f"model {n}", lambda one=one: one, f"use {n}")
        for n, one in enumerate((ordinary, *others), start=1)
    ]
    engine = CodeReviewEngine(repo, ordinary, choices=choices, limits=ReviewLimits(**limits))
    request = replace(
        ReviewRequest.working_tree(), purpose="Raise the fee", instructions=instructions
    )
    return engine.review(request)


def test_the_picked_reviewer_reviews_and_the_result_says_why(repo: Path) -> None:
    ordinary, strong = Reviewer(2), Reviewer()
    result = _review(repo, ordinary, strong, instructions="Δες το σε βάθος")
    assert (len(ordinary.asked), len(ordinary.reviewed), len(strong.reviewed)) == (1, 0, 1)
    assert result.to_dict()["reviewer"] == {"name": "model 2", "reason": "Επειδή."}
    # The choice is made knowing what was asked, the team's rules, the purpose and the change.
    for known in (
        "1. model 1: use 1",
        "2. model 2: use 2",
        "σε βάθος",
        "Πληρωμές",
        "Raise the fee",
    ):
        assert known in ordinary.asked[0]
    assert "+fee = 2" in ordinary.asked[0]


def test_the_ordinary_reviewer_can_keep_the_change(repo: Path) -> None:
    ordinary, strong = Reviewer(1), Reviewer()
    result = _review(repo, ordinary, strong)
    assert len(ordinary.reviewed) == 1 and not strong.reviewed
    assert result.reviewer.name == "model 1"


def test_a_long_change_is_cut_for_the_choice_but_every_file_is_seen(repo: Path) -> None:
    ordinary = Reviewer(1)
    _review(repo, ordinary, Reviewer(), max_part_bytes=6_000)
    assert "+fee = 2" in ordinary.asked[0] and "long.txt" in ordinary.asked[0]
    assert "[ALYSIS: cut]" in ordinary.asked[0]
    assert len(ordinary.asked[0].encode()) < 6_000 + 4_000


@pytest.mark.parametrize("bad", ({"reviewer": 3, "reason": "x"}, {"reviewer": True, "reason": "x"}))
def test_a_wrong_answer_is_asked_again(repo: Path, bad: dict[str, object]) -> None:
    ordinary, strong = Reviewer(bad, 2), Reviewer()
    _review(repo, ordinary, strong)
    assert len(ordinary.asked) == 2 and len(strong.reviewed) == 1


def test_without_a_usable_choice_the_ordinary_one_reviews(repo: Path) -> None:
    for picks in ((LLMError("busy"),), ({}, {})):
        ordinary, strong = Reviewer(*picks), Reviewer()
        result = _review(repo, ordinary, strong)
        assert len(ordinary.reviewed) == 1 and not strong.reviewed
        assert result.reviewer.to_dict() == {"name": "model 1", "reason": ""}


def test_when_the_picked_one_fails_the_ordinary_one_reviews_and_the_result_says_so(repo: Path):
    ordinary, strong = Reviewer(2), Reviewer(fails=LLMError("this plan has no such model"))
    result = _review(repo, ordinary, strong)
    assert len(ordinary.reviewed) == 1
    assert result.reviewer.name == "model 1"
    assert "chosen_reviewer_failed" in result.summary.warnings


@pytest.mark.parametrize("problem", (ConfigError("no such protocol"), ProviderAuthError("sign in")))
def test_a_picked_one_that_cannot_be_made_leaves_the_review_to_the_ordinary_one(
    repo: Path, problem: Exception
) -> None:
    def refuse() -> Reviewer:
        raise problem

    ordinary = Reviewer(2)
    choices = [ReviewerChoice("cheap", lambda: ordinary), ReviewerChoice("strong", refuse)]
    result = CodeReviewEngine(repo, ordinary, choices=choices).review(ReviewRequest.working_tree())
    assert len(ordinary.reviewed) == 1 and result.reviewer.name == "cheap"
    assert "chosen_reviewer_failed" in result.summary.warnings


def test_a_review_cancelled_while_the_picked_one_is_made_ends(repo: Path) -> None:
    token = ReviewCancellationToken()

    def refuse() -> Reviewer:
        token.cancel_nonblocking()
        raise ProviderAuthError("sign in")

    ordinary = Reviewer(2)
    choices = [ReviewerChoice("cheap", lambda: ordinary), ReviewerChoice("strong", refuse)]
    engine = CodeReviewEngine(repo, ordinary, choices=choices)
    with pytest.raises(CooperativeCancellationError):
        engine.review(ReviewRequest.working_tree(), cancellation_token=token)
    assert not ordinary.reviewed


def test_a_cancelled_review_is_not_started_again(repo: Path) -> None:
    ordinary, strong = Reviewer(2), Reviewer(fails=CooperativeCancellationError())
    with pytest.raises(CooperativeCancellationError):
        _review(repo, ordinary, strong)
    assert not ordinary.reviewed


def test_one_reviewer_is_not_asked_to_choose_but_hears_what_is_wanted(repo: Path) -> None:
    only = Reviewer()
    result = _review(repo, only, instructions="Κοίτα μόνο τα τέλη")
    assert not only.asked and "Κοίτα μόνο τα τέλη" in only.reviewed[0]
    assert "reviewer" not in result.to_dict()


def test_every_way_to_start_a_review_takes_what_is_wanted() -> None:
    wanted = "schau auf die Gebühren"
    assert make_request("working_tree", instructions=f" {wanted} ").instructions == wanted
    asked = _code_review_request(
        {"scope": "commit", "revision": "HEAD", "instructions": wanted}, request_id="1"
    )
    assert asked.instructions == wanted


@pytest.fixture
def made(monkeypatch, tmp_path):
    monkeypatch.delenv("ALYSIS_MODEL_REVIEW", raising=False)
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "profile"))
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(review_client, "ModelRegistry", lambda **kw: object())
    monkeypatch.setattr(review_client, "evaluate_active_model_metadata_policy", lambda **kw: None)
    made: list[tuple[str, str | None]] = []

    class Client:
        closed = 0

        def close(self) -> None:
            Client.closed += 1

    def make(**settings):
        made.append((settings["model"], settings["fixed_reasoning_effort"]))
        return Client()

    monkeypatch.setattr(review_client, "make_llm_client", make)
    return made, Client


def _engine(repo: Path, review_models: object, *, stream: bool = True):
    profile = make_profile_from_preset(PRESET_BY_KEY["anthropic"], name="own")
    cfg = AppConfig(model="claude-haiku-5-5", stream=stream)
    cfg.extra_fields = {"profiles": {"own": profile.to_dict()}, "active_profile": "own"}
    if review_models is not None:
        cfg.extra_fields["review_models"] = review_models
    return review_client.create_review_engine(
        repo, cfg, ReviewCancellationToken(), api_key_override="synthetic-test-only"
    )


def test_the_setting_offers_models_and_makes_only_the_ones_that_are_used(repo: Path, made) -> None:
    asked_for, client = made
    engine = _engine(
        repo,
        [
            {"model": "claude-haiku-5-5", "effort": "Low", "use_for": "most changes"},
            {"model": "claude-opus-5-5", "effort": "no such level"},
            {"effort": "high"},
            "nonsense",
        ],
    )
    assert [choice.name for choice in engine.choices] == [
        "claude-haiku-5-5, thinking level low",
        "claude-opus-5-5",
    ]
    assert engine.choices[0].use_for == "most changes"
    assert asked_for == [("claude-haiku-5-5", "low")]
    engine.choices[1].open()
    assert asked_for[1:] == [("claude-opus-5-5", None)]
    engine.close()
    assert client.closed == 2


@pytest.mark.parametrize("stream", (True, False))
def test_every_reviewer_streams_or_not_as_the_person_set_it(repo: Path, made, stream) -> None:
    offered = [{"model": "claude-haiku-5-5"}, {"model": "claude-opus-5-5"}]
    engine = _engine(repo, offered, stream=stream)
    reviewers = [engine.reviewer, *(choice.open() for choice in engine.choices)]
    assert [reviewer._streaming.on for reviewer in reviewers] == [stream] * 3


@pytest.mark.parametrize("setting", (None, [], {"model": "x"}))
def test_without_the_setting_the_review_model_stays(repo: Path, made, setting: object) -> None:
    engine = _engine(repo, setting)
    assert made[0] == [("claude-haiku-5-5", None)] and len(engine.choices) == 1


def test_a_model_named_for_this_run_reviews_without_a_choice(repo: Path, made, monkeypatch) -> None:
    monkeypatch.setenv("ALYSIS_MODEL_REVIEW", "claude-sonnet-5-5")
    engine = _engine(repo, [{"model": "claude-haiku-5-5"}, {"model": "claude-opus-5-5"}])
    assert made[0] == [("claude-sonnet-5-5", None)] and len(engine.choices) == 1


@pytest.mark.parametrize(
    ("known", "offered"),
    [
        # The account lacks the ordinary one, so the usual review model does that part.
        ({"strong"}, ["usual", "strong"]),
        ({"strong", "usual"}, ["usual", "strong"]),
        ({"cheap", "strong"}, ["cheap", "strong"]),
        ({"cheap"}, ["cheap"]),
        (set(), []),
    ],
)
def test_a_missing_ordinary_model_leaves_no_costly_one_in_its_place(
    monkeypatch, known: set[str], offered: list[str]
) -> None:
    monkeypatch.delenv("ALYSIS_MODEL_REVIEW", raising=False)
    monkeypatch.setattr(
        review_client,
        "allowed_model_for_active_profile",
        lambda cfg, model: model if model in known else "",
    )
    cfg = AppConfig(model="usual")
    cfg.extra_fields = {"review_models": [{"model": "cheap"}, {"model": "strong"}]}
    assert [one.model for one in review_client._offered_models(cfg)] == offered


def test_the_usual_review_model_is_offered_once(monkeypatch) -> None:
    monkeypatch.delenv("ALYSIS_MODEL_REVIEW", raising=False)
    cfg = AppConfig(model="usual")
    cfg.extra_fields = {
        "review_models": [
            {"use_for": "names no model"},
            {"model": "strong"},
            {"model": "usual", "use_for": "most changes"},
        ]
    }
    offered = review_client._offered_models(cfg)
    assert [(one.model, one.use_for) for one in offered] == [
        ("usual", "most changes"),
        ("strong", ""),
    ]


def test_a_level_that_the_model_does_not_have_is_named_in_the_log(repo: Path, made, caplog) -> None:
    entry = {"model": "claude-haiku-5-5"}
    engine = _engine(repo, [{**entry, "effort": "hihg"}, {**entry, "effort": "Low"}])
    assert [choice.name for choice in engine.choices] == [
        "claude-haiku-5-5",
        "claude-haiku-5-5, thinking level low",
    ]
    (said,) = [r.getMessage() for r in caplog.records if r.name == review_client.__name__]
    assert "'hihg'" in said and "claude-haiku-5-5" in said and "review_models" in said


@pytest.mark.parametrize("unset", ("auto", "Default", " ", None))
def test_a_level_left_to_the_model_is_no_wrong_setting(repo: Path, made, caplog, unset) -> None:
    _engine(repo, [{"model": "claude-haiku-5-5", "effort": unset}])
    assert made[0] == [("claude-haiku-5-5", None)]
    assert not [r for r in caplog.records if r.name == review_client.__name__]
