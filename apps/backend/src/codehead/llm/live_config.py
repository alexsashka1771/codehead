"""Pin a Live configuration and reserve spend for attempts in the same run."""

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from codehead.contracts import LiveStartView, RunLimits
from codehead.llm.openai_provider import TokenPricing
from codehead.llm.provider import ProviderFailure

PROFILE_FIELD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}")


@dataclass(frozen=True)
class LiveConfig:
    offer: LiveStartView
    pricing: TokenPricing
    max_output_tokens: int


def configure_live(settings):
    if not settings.llm_provider:
        return None, "Укажите провайдера Live, модель, тариф и бюджет в настройках среды."
    if settings.llm_provider != "openai":
        return None, "Для указанного провайдера Live нет адаптера."
    key = settings.llm_api_key.get_secret_value()
    if not key or any(character.isspace() for character in key):
        return None, "Для Live требуется ключ API провайдера без пробелов и переводов строки."
    if not PROFILE_FIELD.fullmatch(settings.llm_model) or not PROFILE_FIELD.fullmatch(
        settings.llm_price_version
    ):
        return None, "Укажите модель и версию тарифа Live."
    try:
        rates = tuple(
            Decimal(value)
            for value in (
                settings.llm_input_usd_per_million,
                settings.llm_cached_input_usd_per_million,
                settings.llm_output_usd_per_million,
            )
        )
        if (
            not all(rate.is_finite() and 0 <= rate <= 100_000 for rate in rates)
            or rates[1] > rates[0]
        ):
            raise ValueError
        pricing = TokenPricing(settings.llm_price_version, *rates)
        limits = RunLimits(
            max_tokens=int(settings.llm_max_tokens),
            max_cost_usd=float(settings.llm_max_cost_usd),
            max_duration_seconds=int(settings.llm_max_duration_seconds),
        )
        max_output = int(settings.llm_max_output_tokens)
        if not 16 <= max_output <= 65536:
            raise ValueError
    except (InvalidOperation, OverflowError, ValueError):
        return None, "Укажите допустимые тарифы и лимиты токенов, расходов и времени Live."
    identity = json.dumps(
        {
            "adapter": "openai-responses-v1",
            "model": settings.llm_model,
            "price_version": pricing.version,
            "rates": [str(rate.normalize()) for rate in rates],
            "limits": limits.model_dump(mode="json"),
            "max_output_tokens": max_output,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    offer = LiveStartView(
        configuration_id=hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        provider="openai",
        model=settings.llm_model,
        price_version=pricing.version,
        limits=limits,
    )
    return LiveConfig(offer, pricing, max_output), None


def reserve_live(
    config: LiveConfig, prompt, output_tokens, attempts, limits, *, acknowledged=frozenset()
):
    # Text-only UTF-8 inputs need at most one token per byte, plus response framing.
    input_tokens = len(prompt.encode("utf-8")) + 256
    cost = config.pricing.cost(input_tokens, output_tokens)
    total_tokens = input_tokens + output_tokens
    total_cost = cost
    for attempt in attempts:
        pending = attempt.status in {"created", "running"}
        if not pending:
            if attempt.started_at is None or attempt.parameters.get("dispatched") is False:
                continue
            if None not in (attempt.input_tokens, attempt.output_tokens, attempt.cost_usd):
                total_tokens += attempt.input_tokens + attempt.output_tokens
                total_cost += Decimal(str(attempt.cost_usd))
                continue
        reserved = attempt.parameters.get("reservation")
        if reserved is None or not (pending or attempt.id in acknowledged):
            raise ProviderFailure(
                "provider_usage_unknown",
                "Расход предыдущего вызова неизвестен. Новый вызов Live заблокирован.",
            )
        total_tokens += reserved["input_tokens"] + reserved["output_tokens"]
        total_cost += Decimal(reserved["cost_usd"])
    if total_tokens > limits["max_tokens"] or total_cost > Decimal(str(limits["max_cost_usd"])):
        raise ProviderFailure("budget_exceeded", "Запрос превышает оставшийся бюджет Live.")
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, "cost_usd": str(cost)}


def exceeds_reservation(usage, reservation):
    return (
        usage.input_tokens > reservation["input_tokens"]
        or usage.output_tokens > reservation["output_tokens"]
        or Decimal(str(usage.cost_usd)) > Decimal(reservation["cost_usd"])
    )
