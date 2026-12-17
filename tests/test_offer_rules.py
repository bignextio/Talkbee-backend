"""Pure tests of the offer rules, benefit limits and text rendering (no database)."""
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from app.models.coin_package import CoinPackage
from app.models.promotional_offer import OfferRuleConfig, OfferSettings
from app.services.offer_behavior_service import PlatformStats, UserBehaviorProfile
from app.services.personalized_offer_service import (
    DEFAULT_RULES,
    EvaluationContext,
    calculate_benefit,
    evaluate_rules,
    render_offer_text,
    validate_template,
    validate_thresholds,
)

NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)


def package(coins, price, bonus=0, name=None):
    return CoinPackage(id=uuid4(), name=name or f"P{coins}", description="", coin_amount=coins,
                       bonus_coins=bonus, price=Decimal(price), currency="INR", is_active=True)


PACKAGES = [package(100, "49"), package(250, "99", 25), package(600, "199", 100), package(1500, "449", 300)]


def settings(**overrides):
    values = dict(id=1, is_enabled=True, max_offers_per_user_per_day=2, max_active_offers_per_user=1,
                  max_conversions_per_user_per_30_days=4, max_bonus_coins=2000,
                  max_discount_percentage=Decimal("30"), min_final_price=Decimal("1.00"),
                  min_calls_for_eligibility=1, generation_interval_minutes=60)
    values.update(overrides)
    return OfferSettings(**values)


def rule(key, **overrides):
    defaults = DEFAULT_RULES[key]
    values = dict(rule_key=key, is_enabled=True, priority=defaults["priority"],
                  bonus_percentage=Decimal(defaults["bonus_percentage"]), discount_percentage=Decimal("0"),
                  max_bonus_coins=defaults["max_bonus_coins"], validity_minutes=defaults["validity_minutes"],
                  cooldown_hours=defaults["cooldown_hours"], eligible_package_ids=None,
                  thresholds=dict(defaults["thresholds"]), title_template=None, description_template=None)
    values.update(overrides)
    return OfferRuleConfig(**values)


def profile(**values):
    base = dict(user_id=uuid4(), computed_at=NOW, total_audio_calls=3)
    base.update(values)
    return UserBehaviorProfile(**base)


def matches(p, *keys, platform=None, **settings_overrides):
    ctx = EvaluationContext(p, PACKAGES, platform or PlatformStats(Decimal("0"), 0), settings(**settings_overrides))
    return [(m.rule_key, m.package) for m in evaluate_rules(ctx, [rule(k) for k in keys])]


# --- rules ---------------------------------------------------------------------------


def test_low_balance_matches_when_balance_below_daily_use():
    p = profile(paid_purchase_count=2, balance_coins=30, average_daily_coin_consumption=50.0,
                average_recharge_coins=275)
    [(key, chosen)] = matches(p, "low_balance")
    assert key == "low_balance"
    # Covers 7 days of use (350 coins) -> smallest package with >= 350 coins.
    assert chosen.coin_amount == 600


@pytest.mark.parametrize("values", [
    dict(paid_purchase_count=0, balance_coins=10, average_daily_coin_consumption=50.0),  # never bought
    dict(paid_purchase_count=1, balance_coins=60, average_daily_coin_consumption=50.0),  # enough coins
    dict(paid_purchase_count=1, balance_coins=0, average_daily_coin_consumption=0.0),    # not spending
])
def test_low_balance_does_not_match(values):
    assert matches(profile(**values), "low_balance") == []


@pytest.mark.parametrize(("spent", "expected"), [(69, False), (70, True), (85, True), (90, True), (91, False)])
def test_almost_exhausted_window(spent, expected):
    last = PACKAGES[0]
    p = profile(paid_purchase_count=1, last_purchase_package_id=last.id, last_purchase_total_coins=100,
                coins_spent_since_last_purchase=spent)
    result = matches(p, "almost_exhausted")
    assert bool(result) is expected
    if expected:
        assert result[0][1] is last  # recommends the package they bought last


def test_frequent_caller_recommends_a_bigger_package_and_video_variant():
    p = profile(calls_last_7_days=8, average_daily_coin_consumption=80.0, average_recharge_coins=275,
                total_audio_calls=2, total_video_calls=8)
    ctx = EvaluationContext(p, PACKAGES, PlatformStats(Decimal("0"), 0), settings())
    [match] = evaluate_rules(ctx, [rule("frequent_caller")])
    assert match.package.coin_amount == 600  # first package above 7 days of use (560 < 700)
    assert match.variant == "video"


def test_frequent_caller_needs_calls_and_consumption():
    assert matches(profile(calls_last_7_days=4, average_daily_coin_consumption=200.0), "frequent_caller") == []
    assert matches(profile(calls_last_7_days=9, average_daily_coin_consumption=10.0), "frequent_caller") == []


def test_high_value_is_relative_to_the_platform_average():
    usual = PACKAGES[1]
    p = profile(paid_purchase_count=4, amount_spent_last_90_days=Decimal("400"), most_frequent_package_id=usual.id)
    platform = PlatformStats(Decimal("200"), 20)
    [(key, chosen)] = matches(p, "high_value", platform=platform)
    assert key == "high_value" and chosen.coin_amount == 600  # one tier above their usual
    assert matches(p, "high_value", platform=PlatformStats(Decimal("300"), 20)) == []  # 400 < 450
    assert matches(p, "high_value", platform=PlatformStats(Decimal("100"), 2)) == []   # too few payers


@pytest.mark.parametrize(("days", "expected"), [(2.9, False), (3, True), (7, True), (7.5, False)])
def test_win_back_window(days, expected):
    p = profile(paid_purchase_count=1, days_since_last_activity=days, average_recharge_coins=100)
    assert bool(matches(p, "win_back")) is expected


def test_first_purchase_for_callers_who_never_bought():
    [(key, chosen)] = matches(profile(paid_purchase_count=0, total_audio_calls=1), "first_purchase")
    assert key == "first_purchase" and chosen is PACKAGES[0]
    assert matches(profile(paid_purchase_count=1), "first_purchase") == []
    assert matches(profile(paid_purchase_count=0, total_audio_calls=0), "first_purchase") == []


def test_rules_respect_priority_eligibility_and_disabled_rules():
    p = profile(paid_purchase_count=2, balance_coins=0, average_daily_coin_consumption=50.0,
                days_since_last_activity=4, average_recharge_coins=100)
    assert [k for k, _ in matches(p, "win_back", "low_balance")] == ["low_balance", "win_back"]
    ctx = EvaluationContext(p, PACKAGES, PlatformStats(Decimal("0"), 0), settings())
    assert evaluate_rules(ctx, [rule("low_balance", is_enabled=False)]) == []
    only = PACKAGES[3]
    [match] = evaluate_rules(ctx, [rule("low_balance", eligible_package_ids=[str(only.id)])])
    assert match.package is only
    # min_calls_for_eligibility gates every rule except first_purchase.
    quiet = profile(paid_purchase_count=2, balance_coins=0, average_daily_coin_consumption=50.0,
                    total_audio_calls=0)
    assert matches(quiet, "low_balance", min_calls_for_eligibility=1) == []


# --- benefit -------------------------------------------------------------------------


def test_bonus_is_a_percentage_of_package_coins_and_capped():
    big = package(10_000, "999")
    assert calculate_benefit(rule("low_balance"), PACKAGES[0], settings()).bonus_coins == 20
    assert calculate_benefit(rule("low_balance"), big, settings()).bonus_coins == 1000  # rule cap
    assert calculate_benefit(rule("low_balance", max_bonus_coins=None), big, settings(max_bonus_coins=1500)).bonus_coins == 1500


def test_discount_is_clamped_and_never_below_minimum_price():
    r = rule("low_balance", bonus_percentage=Decimal("0"), discount_percentage=Decimal("50"))
    benefit = calculate_benefit(r, PACKAGES[0], settings(max_discount_percentage=Decimal("30")))
    assert benefit.discounted_price == Decimal("34.30") and benefit.discount_percentage == Decimal("30.00")
    assert benefit.offer_type == "discount"
    cheap = package(10, "1.20")  # 30% off is 0.84, below the 1.00 floor
    floor = calculate_benefit(r, cheap, settings(min_final_price=Decimal("1.00")))
    assert floor.discounted_price == Decimal("1.00")
    # A discount that can't go below the minimum price and no bonus -> no offer.
    assert calculate_benefit(r, package(10, "1.00"), settings(min_final_price=Decimal("1.00"))) is None


def test_combined_benefit_type():
    r = rule("high_value", discount_percentage=Decimal("10"))
    benefit = calculate_benefit(r, PACKAGES[1], settings())
    assert benefit.offer_type == "bonus_discount"
    assert benefit.discounted_price == Decimal("89.10") and benefit.bonus_coins == 62


# --- validation and text -----------------------------------------------------------------


@pytest.mark.parametrize("template", [
    "{bonus_coins.__class__}", "{package_name[0]}", "{secret}", "{bonus_coins!r}", "{total_coins:>10}",
])
def test_templates_reject_unsafe_placeholders(template):
    with pytest.raises(ValueError):
        validate_template(template)


def test_templates_accept_known_fields():
    validate_template("Get {bonus_percentage}% on {package_name} ({total_coins} coins)")


def test_thresholds_validation():
    assert validate_thresholds("win_back", {"max_inactive_days": 10})["max_inactive_days"] == 10
    for bad in ({"nope": 1}, {"min_inactive_days": -1}, {"min_inactive_days": True},
                {"min_inactive_days": 9, "max_inactive_days": 4}):
        with pytest.raises(ValueError):
            validate_thresholds("win_back", bad)


def test_text_is_localized_and_custom_templates_are_used_verbatim():
    params = {"bonus_percentage": "20", "discount_percentage": "0", "bonus_coins": 20, "package_name": "Starter",
              "total_coins": 120, "coin_amount": 100}
    title, description = render_offer_text(rule("low_balance"), None, params, "en")
    assert title == "Running low on coins?" and "20% extra coins" in description and "120" in description
    ml_title, _ = render_offer_text(rule("low_balance"), None, params, "ml")
    assert ml_title != title
    custom = rule("low_balance", title_template="{bonus_percentage}% for you", description_template="{total_coins}!")
    assert render_offer_text(custom, None, params, "ml") == ("20% for you", "120!")
