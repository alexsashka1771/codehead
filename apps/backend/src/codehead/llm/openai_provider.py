"""Synchronous OpenAI Responses adapter for a single fenced worker attempt."""

import json
import re
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from codehead.contracts import FileProposal
from codehead.llm.live_prompt import build_prompt
from codehead.llm.provider import (
    ArtifactDraft,
    ProviderFailure,
    ProviderRequest,
    ProviderResult,
    ProviderUsage,
)
from codehead.llm.redaction import redact

RESPONSES_URL = "https://api.openai.com/v1/responses"
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_TRACE_BYTES = 262144
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
INCOMPLETE_REASONS = frozenset({"max_output_tokens", "max_messages", "content_filter", "steered"})


@dataclass(frozen=True)
class TokenPricing:
    version: str
    input: Decimal
    cached_input: Decimal
    output: Decimal

    def cost(self, input_tokens, output_tokens, cached_tokens=0):
        amount = (
            self.input * (input_tokens - cached_tokens)
            + self.cached_input * cached_tokens
            + self.output * output_tokens
        ) / 1_000_000
        return amount.quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1, max_length=4096)
    artifacts: list[ArtifactDraft] = Field(max_length=4)
    files: list[FileProposal] = Field(max_length=4)


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _reported_usage(response, rates):
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    details = usage.get("input_tokens_details")
    if not isinstance(details, dict):
        return None
    inputs, outputs, cached = (
        usage.get("input_tokens"),
        usage.get("output_tokens"),
        details.get("cached_tokens"),
    )
    if not all(
        type(value) is int and 0 <= value <= 10_000_000 for value in (inputs, outputs, cached)
    ):
        return None
    if cached > inputs:
        return None
    return ProviderUsage(inputs, outputs, cached, float(rates.cost(inputs, outputs, cached)))


def _message_content(response):
    output = response.get("output")
    if not isinstance(output, list):
        return "", False, False
    text = []
    refused = False
    complete = True
    for item in output:
        if not (
            isinstance(item, dict)
            and item.get("type") == "message"
            and item.get("role") == "assistant"
            and isinstance(item.get("content"), list)
        ):
            continue
        complete = complete and item.get("status") == "completed"
        for part in item["content"]:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                text.append(part["text"])
            elif part.get("type") == "refusal":
                refused = True
    return "".join(text), refused, complete


class OpenAIProvider:
    name = "openai"

    def __init__(self, model, api_key, pricing: TokenPricing, *, open_response=None, secrets=()):
        self.model = model
        self.pricing = pricing
        self._api_key = api_key
        self._secrets = (*secrets, api_key)
        self._open = open_response or build_opener(_NoRedirects()).open

    def prepare(self, request: ProviderRequest) -> str:
        return build_prompt(request, self._secrets)

    def _request_id(self, value):
        if isinstance(value, str) and REQUEST_ID.fullmatch(value):
            return redact(value, self._secrets)
        return None

    def _transport(self, request, started):
        body = {
            "model": self.model,
            "input": self.prepare(request),
            "max_output_tokens": request.max_output_tokens,
            "store": False,
            "truncation": "disabled",
            "service_tier": "default",
            "text": {"format": {"type": "json_object"}},
        }
        http_request = Request(
            RESPONSES_URL,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        request_id = None
        timeout = min(request.timeout_seconds, 120)
        deadline = started + timeout
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ProviderFailure("budget_exceeded", "Время вызова Live исчерпано перед отправкой.")
        try:
            with self._open(http_request, timeout=remaining) as response:
                request_id = self._request_id(response.headers.get("x-request-id"))
                data = bytearray()
                while len(data) <= MAX_RESPONSE_BYTES:
                    if monotonic() >= deadline:
                        raise TimeoutError("Provider response deadline reached")
                    chunk = response.read1(min(65536, MAX_RESPONSE_BYTES + 1 - len(data)))
                    if not chunk:
                        # HTTPResponse.read1 may reach EOF with a positive Content-Length remainder.
                        if getattr(response, "length", None):
                            raise HTTPException("Incomplete provider response")
                        break
                    data.extend(chunk)
        except HTTPError as error:
            with error:
                request_id = self._request_id(error.headers and error.headers.get("x-request-id"))
            code, message = {
                401: ("provider_credentials", "OpenAI отклонил ключ API."),
                403: ("provider_credentials", "Нет доступа к запрошенной модели OpenAI."),
                429: ("provider_rate_limited", "OpenAI отклонил запрос из-за лимита или квоты."),
            }.get(error.code, ("provider_request_rejected", "OpenAI отклонил запрос."))
            uncertain = error.code in {408, 409} or error.code >= 500
            if uncertain:
                code, message = "provider_outcome_unknown", "Исход запроса к OpenAI неизвестен."
            raise ProviderFailure(
                code,
                message,
                dispatched=True,
                uncertain=uncertain,
                request_id=request_id,
                latency_ms=(monotonic() - started) * 1000,
            ) from None
        except (OSError, HTTPException):
            raise ProviderFailure(
                "provider_outcome_unknown",
                "Связь с OpenAI прервана. Исход вызова неизвестен.",
                dispatched=True,
                uncertain=True,
                request_id=request_id,
                latency_ms=(monotonic() - started) * 1000,
            ) from None
        try:
            payload = json.loads(data.decode("utf-8")) if len(data) <= MAX_RESPONSE_BYTES else None
        except (ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            raise ProviderFailure(
                "provider_outcome_unknown",
                "Не удалось прочитать ответ OpenAI. Расход вызова неизвестен.",
                dispatched=True,
                uncertain=True,
                request_id=request_id,
                latency_ms=(monotonic() - started) * 1000,
            )
        return payload, request_id or self._request_id(payload.get("id"))

    def run(self, request: ProviderRequest) -> ProviderResult:
        started = monotonic()
        payload, request_id = self._transport(request, started)
        usage = _reported_usage(payload, self.pricing)
        raw, refused, message_complete = _message_content(payload)
        try:
            if "\x00" in raw:
                raise ValueError
            raw = redact(raw, self._secrets)
        except (ValueError, RecursionError):
            raise ProviderFailure(
                "invalid_provider_output",
                "Не удалось безопасно обработать тело ответа OpenAI.",
                dispatched=True,
                request_id=request_id,
                usage=usage,
                latency_ms=(monotonic() - started) * 1000,
            ) from None
        latency = (monotonic() - started) * 1000

        def fail(code, message, *, reason=None, uncertain=False):
            return ProviderFailure(
                code,
                message,
                dispatched=True,
                uncertain=uncertain,
                raw_response=raw if len(raw.encode("utf-8")) <= MAX_TRACE_BYTES else None,
                stop_reason=reason,
                request_id=request_id,
                usage=usage,
                latency_ms=latency,
            )

        status = payload.get("status")
        if status == "incomplete":
            details = payload.get("incomplete_details")
            reason = details.get("reason") if isinstance(details, dict) else None
            raise fail(
                "incomplete_provider_output",
                "OpenAI вернул незавершённый ответ.",
                reason=(
                    reason
                    if isinstance(reason, str) and reason in INCOMPLETE_REASONS
                    else "incomplete"
                ),
            )
        if refused:
            raise fail("provider_refused", "Модель отклонила задачу.", reason="refusal")
        if status != "completed":
            raise fail(
                "provider_outcome_unknown",
                "OpenAI не подтвердил завершение задачи.",
                uncertain=status not in ("failed", "cancelled"),
            )
        if not message_complete:
            raise fail(
                "incomplete_provider_output",
                "Сообщение в ответе OpenAI не завершено.",
                reason="message_incomplete",
            )
        if usage is None:
            raise fail("provider_usage_unknown", "OpenAI не подтвердил расход токенов.")
        try:
            if len(raw.encode("utf-8")) > MAX_TRACE_BYTES:
                raise ValueError
            output = _Output.model_validate_json(raw)
            if "\x00" in output.summary or any(
                "\x00" in draft.content for draft in output.artifacts
            ):
                raise ValueError
        except (ValidationError, ValueError):
            raise fail(
                "invalid_provider_output",
                "Ответ OpenAI не соответствует формату результата роли.",
                reason="stop",
            ) from None
        return ProviderResult(
            artifacts=tuple(output.artifacts),
            summary=output.summary,
            raw_response=raw,
            stop_reason="stop",
            request_id=request_id,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=usage.cost_usd,
            latency_ms=latency,
            files=tuple(output.files),
            cached_tokens=usage.cached_tokens,
        )
