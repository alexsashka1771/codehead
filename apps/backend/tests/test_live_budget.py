from types import SimpleNamespace

import pytest

from codehead.llm.live_config import configure_live, reserve_live
from codehead.llm.provider import ProviderFailure
from codehead.settings import Settings


def live_settings(**overrides):
    return Settings(
        **{
            "llm_provider": "openai",
            "llm_model": "fixture-model",
            "llm_api_key": "fixture-config-secret",
            "llm_price_version": "fixture-rates-v1",
            "llm_input_usd_per_million": "2",
            "llm_cached_input_usd_per_million": "1",
            "llm_output_usd_per_million": "8",
            "llm_max_tokens": "12000",
            "llm_max_cost_usd": "0.02",
            "llm_max_duration_seconds": "600",
            **overrides,
        }
    )


def test_live_profile_pins_tariff_and_limits_without_exposing_the_key():
    profile, reason = configure_live(live_settings())
    rotated, _ = configure_live(live_settings(llm_api_key="replacement-secret"))
    changed, _ = configure_live(live_settings(llm_output_usd_per_million="9"))

    assert reason is None
    assert profile.offer.limits.max_tokens == 12000
    assert profile.offer.configuration_id == rotated.offer.configuration_id
    assert profile.offer.configuration_id != changed.offer.configuration_id
    assert "fixture-config-secret" not in profile.offer.model_dump_json()


@pytest.mark.parametrize(
    "settings",
    [
        {"llm_api_key": ""},
        {"llm_provider": "unknown"},
        {"llm_max_cost_usd": ""},
        {"llm_max_duration_seconds": ""},
        {"llm_input_usd_per_million": "NaN"},
        {"llm_cached_input_usd_per_million": "3"},
    ],
)
def test_incomplete_or_invalid_configuration_disables_live(settings):
    profile, reason = configure_live(live_settings(**settings))
    assert profile is None
    assert reason and "fixture-config-secret" not in reason


def attempt(status, *, reservation=None, dispatched=True, usage=None):
    inputs, outputs, cost = usage or (None, None, None)
    return SimpleNamespace(
        id="fixture-attempt",
        status=status,
        started_at=object() if dispatched else None,
        parameters={"dispatched": dispatched, "reservation": reservation},
        input_tokens=inputs,
        output_tokens=outputs,
        cost_usd=cost,
    )


def test_reservation_includes_parallel_work_and_releases_the_unused_balance():
    profile, _ = configure_live(live_settings(llm_max_tokens="1500"))
    limits = profile.offer.limits.model_dump()
    first = reserve_live(profile, "X" * 400, 350, [], limits)
    assert first["input_tokens"] >= 400
    assert first["output_tokens"] == 350

    with pytest.raises(ProviderFailure, match="бюджет") as exceeded:
        reserve_live(profile, "Y" * 400, 350, [attempt("running", reservation=first)], limits)
    assert exceeded.value.code == "budget_exceeded"

    completed = attempt("succeeded", reservation=first, usage=(150, 120, "0.00126"))
    assert reserve_live(profile, "Y" * 400, 350, [completed], limits) == first


def test_missing_usage_blocks_additional_spend_and_undispatched_attempts_are_free():
    profile, _ = configure_live(live_settings())
    limits = profile.offer.limits.model_dump()
    with pytest.raises(ProviderFailure) as unknown:
        reserve_live(profile, "Next request", 300, [attempt("uncertain")], limits)
    assert unknown.value.code == "provider_usage_unknown"
    reserve_live(profile, "Next request", 300, [attempt("cancelled", dispatched=False)], limits)


def test_explicit_risk_acceptance_retains_the_unsettled_attempt_reservation():
    profile, _ = configure_live(live_settings(llm_max_tokens="1500"))
    limits = profile.offer.limits.model_dump()
    held = reserve_live(profile, "X" * 400, 350, [], limits)
    unknown = attempt("uncertain", reservation=held)

    small = reserve_live(
        profile, "Y" * 100, 100, [unknown], limits, acknowledged=frozenset({unknown.id})
    )
    assert small["output_tokens"] == 100
    with pytest.raises(ProviderFailure) as exceeded:
        reserve_live(
            profile, "Y" * 400, 350, [unknown], limits, acknowledged=frozenset({unknown.id})
        )
    assert exceeded.value.code == "budget_exceeded"
