"""An account limited by one weekly usage budget: what the CLI reads and shows.

The server keeps the fields released clients require (5-hour, 7-day and credit
cycle) and adds ``weekly``. The fixtures below are built the way the server
builds them: the older fields carry the week.
"""

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from alysis_code import account_login

FIXTURES = Path(__file__).parent / "fixtures"
CATALOG = json.loads((FIXTURES / "paid-live-catalog-20261030.json").read_text(encoding="utf-8"))
RESETS = datetime.now(UTC).replace(microsecond=0) + timedelta(days=3, hours=4)


def weekly(budget, used, *, plan=None):
    """The account summary of a server that limits usage by the week alone."""
    paid_fixture = FIXTURES / "account-status-paid.json"
    free_fixture = FIXTURES / "account-status.json"
    source = paid_fixture if plan is not None else free_fixture
    billing = json.loads(source.read_text(encoding="utf-8"))["billing"]
    week = {
        "budget_microusd": budget,
        "used_microusd": used,
        "started_at": (RESETS - timedelta(days=7)).isoformat(),
        "resets_at": RESETS.isoformat(),
    }
    billing.update(
        weekly=week,
        burn_5h_microusd=used,
        burn_7d_microusd=used,
        cycle_burn_microusd=used,
        balance_microusd=max(budget - used, 0),
    )
    if plan is None:
        billing.update(
            tier="free",
            cap_5h_microusd=budget,
            cap_7d_microusd=budget,
            free_allowance_microusd=budget,
            free_granted_period=True,
            free_next_refill_at=week["resets_at"],
        )
        billing.pop("paid", None)
        return billing
    paid = copy.deepcopy(next(row for row in CATALOG["plans"] if row["plan"] == plan))
    paid.update(
        limits_version="weekly-v1",
        weekly=week,
        monthly_credits_microusd=budget,
        base_monthly_credits_microusd=budget,
        ledger_microusd_per_base_credit=10_000,
        max_usage_value_microusd=budget,
        credit_period_days=7,
        cap_5h_microusd=budget,
        burn_5h_microusd=used,
        cap_7d_microusd=budget,
        burn_7d_microusd=used,
        burn_day_microusd=None,
        credits_reset_at=week["resets_at"],
    )
    for model in paid["models"]:
        model.update(usage_allowance_microusd=budget, multiplier=1, credit_conversion_multiplier=1)
    billing.update(paid=paid, tier=plan, credits_reset_at=week["resets_at"])
    return billing


def status(billing):
    parsed = account_login._account_billing(billing)
    assert parsed is not None
    return account_login.TrialStatus(
        plan=parsed["tier"],
        email=None,
        trial_ends_at=None,
        tokens_total=None,
        tokens_used=None,
        tokens_remaining=None,
        billing=parsed,
    )


def local(moment):
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


@pytest.mark.parametrize(
    "plan,budget,used,percent",
    [
        (None, 500_000, 120_000, 24),
        ("plan_5", 3_000_000, 1_250_000, 41),
        ("plan_5", 3_000_000, 1, 1),
        ("plan_5", 3_000_000, 2_999_999, 99),
        ("plan_5", 3_000_000, 0, 0),
    ],
)
def test_every_plan_shows_one_weekly_line_with_its_reset(plan, budget, used, percent):
    current = status(weekly(budget, used, plan=plan))
    assert current.billing["weekly"] == {
        "budget_microusd": budget,
        "used_microusd": used,
        "resets_at": RESETS.isoformat(),
    }
    line = account_login.format_trial_status_line(current)
    assert line.endswith(f"{percent}% of this week's usage used · resets {local(RESETS)}")
    assert "credits" not in line


@pytest.mark.parametrize("plan,budget", [(None, 500_000), ("plan_5", 3_000_000)])
def test_the_reached_limit_is_named_with_the_time_it_lifts(plan, budget):
    for used in (budget, budget + 70_000):
        line = account_login.format_trial_status_line(status(weekly(budget, used, plan=plan)))
        assert line.endswith(f"weekly usage limit reached · resets {local(RESETS)}")


def test_paid_details_have_no_five_hour_window_credit_cycle_or_model_allowance():
    current = status(weekly(3_000_000, 1_250_000, plan="plan_5"))
    for detailed in (False, True):
        text = "\n".join(account_login.format_paid_plan_details(current, detailed=detailed))
        for retired in ("5 hours", "last 7 days", "shared credits", "every 7 days", "up to "):
            assert retired not in text.replace("Up to", ""), retired
        assert "Every model draws on the same weekly usage" in text
        for model in current.billing["paid"]["models"]:
            assert model["label"] in text
    detailed = "\n".join(account_login.format_paid_plan_details(current, detailed=True))
    first = current.billing["paid"]["models"][0]
    rates = first["microusd_per_million"]
    assert (
        f"USD per 1M tokens (input / cached / output): {rates['input'] / 1e6:g} / "
        f"{rates['cached_input'] / 1e6:g} / {rates['output'] / 1e6:g}"
    ) in detailed


def test_an_unlimited_account_is_not_shown_a_weekly_limit():
    billing = weekly(3_000_000, 3_000_000, plan="plan_5")
    billing["unlimited_credits"] = True
    assert account_login.format_trial_status_line(status(billing)).endswith("unlimited credits")


@pytest.mark.parametrize(
    "broken",
    [
        None,
        "weekly",
        {},
        {"budget_microusd": 0, "used_microusd": 0, "resets_at": RESETS.isoformat()},
        {"budget_microusd": 3_000_000, "used_microusd": -1, "resets_at": RESETS.isoformat()},
        {"budget_microusd": 3_000_000, "used_microusd": 1.5, "resets_at": RESETS.isoformat()},
        {"budget_microusd": True, "used_microusd": 0, "resets_at": RESETS.isoformat()},
        {"budget_microusd": 2**60, "used_microusd": 0, "resets_at": RESETS.isoformat()},
        {"budget_microusd": 3_000_000, "used_microusd": 0, "resets_at": "next week"},
        {"budget_microusd": 3_000_000, "used_microusd": 0},
    ],
)
def test_a_missing_or_malformed_week_falls_back_to_the_fields_older_servers_send(broken):
    billing = weekly(3_000_000, 1_250_000, plan="plan_5")
    billing["weekly"] = broken
    current = status(billing)
    assert "weekly" not in current.billing
    # The older fields still describe the same week, so nothing is lost.
    assert account_login.format_trial_status_line(current) == (
        f"Alpha: 175.0 credits left · resets {RESETS.date().isoformat()}"
    )
    assert account_login.format_paid_plan_details(current)[0] == (
        "Last 5 hours: 125 of 300 credits · last 7 days: 125 of 300"
    )


def test_an_older_server_without_a_week_reads_exactly_as_before():
    billing = json.loads((FIXTURES / "account-status-paid.json").read_text(encoding="utf-8"))[
        "billing"
    ]
    parsed = account_login._account_billing(billing)
    assert parsed is not None and "weekly" not in parsed


CLOUD = {"included_credits": 50, "separate_balance": True, "max_bots": None}
PAST_THEM = "for Cloud owls. Cloud time past them counts against your plan's usage."


@pytest.mark.parametrize(
    "section,line",
    [
        (
            {"charging_status": "active", "period_days": 7},
            f"50 Cloud credits each week {PAST_THEM}",
        ),
        (
            {"charging_status": "active", "period_days": 30},
            f"50 Cloud credits every 30 days {PAST_THEM}",
        ),
        ({"charging_status": "active"}, f"50 Cloud credits {PAST_THEM}"),
        ({"charging_status": "active", "period_days": "7"}, f"50 Cloud credits {PAST_THEM}"),
        (
            {"charging_status": "pending"},
            "50 cloud credits included in a separate balance. Cloud charging and bot limits are pending.",
        ),
    ],
)
def test_cloud_credits_are_shown_the_way_the_account_states_them(section, line):
    billing = weekly(3_000_000, 0, plan="plan_5")
    # Sections the server adds beside these are not the CLI's to judge.
    billing["paid"]["cloud"] = {
        **CLOUD,
        **section,
        "overflow_microusd_per_credit": 20_000,
        "storage_limit_bytes": 0,
    }
    for detailed in (False, True):
        assert line in account_login.format_paid_plan_details(status(billing), detailed=detailed)


@pytest.mark.parametrize(
    "change", [{"charging_status": "later"}, {"included_credits": 0}, {"included_credits": "50"}]
)
def test_cloud_credits_the_cli_cannot_read_or_a_plan_without_them_show_no_line(change):
    billing = weekly(3_000_000, 0, plan="plan_5")
    billing["paid"]["cloud"] = {**CLOUD, "charging_status": "active", "period_days": 7, **change}
    text = "\n".join(account_login.format_paid_plan_details(status(billing), detailed=True))
    assert "cloud credits" not in text.lower()
